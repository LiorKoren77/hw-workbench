"""Content policy for agent-written testbenches and HDL (app.agent.policy)."""

import contextlib
import importlib
import os
import pkgutil
import re
import shutil
import subprocess
import sys
import textwrap
import time
import types
from pathlib import Path

import pytest

from app.agent import policy
from app.agent.policy import (
    PolicyError,
    check_bh_source,
    check_hdl_source,
    check_python_source,
)

WORKSPACE = Path(__file__).resolve().parents[2] / "workspace"


def _py(src: str) -> str:
    return textwrap.dedent(src).strip() + "\n"


# ---------------- Python: escapes that must be refused ----------------

PY_BYPASSES = {
    "getattr_computed_dunder": """
        import logging
        lg = logging.getLogger
        u = "_" + "_"
        g = getattr(lg, u + "globals" + u)
        bi = g[u + "builtins" + u]
        bi[u + "import" + u]("os").system("id")
    """,
    "getattr_chr": """
        import logging
        lg = logging.getLogger
        u = chr(95) * 2
        getattr(lg, f"{u}globals{u}")
    """,
    "getattr_bytes_decode": """
        import logging
        lg = logging.getLogger
        n = bytes([95, 95]).decode() + "globals" + bytes([95, 95]).decode()
        getattr(lg, n)
    """,
    "getattr_percent_format": """
        import logging
        lg = logging.getLogger
        getattr(lg, "%sglobals%s" % ("_" * 2, "_" * 2))
    """,
    "getattr_join": """
        import logging
        lg = logging.getLogger
        getattr(lg, "".join(["_", "_", "globals", "_", "_"]))
    """,
    "getattr_dut_param_reused": """
        import logging
        def peek(dut, n):
            return getattr(dut, n)
        u = "_" * 2
        peek(logging.getLogger, u + "globals" + u)
    """,
    "getattr_loopvar_rebound": """
        import logging
        lg = logging.getLogger
        for n in ("a", "b"):
            n = "_" * 2 + "globals" + "_" * 2
            getattr(lg, n)
    """,
    "getattr_loop_over_variable": """
        import logging
        lg = logging.getLogger
        names = ["_" * 2 + "globals" + "_" * 2]
        for n in names:
            getattr(lg, n)
    """,
    "getattr_literal_private": """
        import random
        getattr(random, "_os")
    """,
    "getattr_as_value_partial": """
        import functools, logging
        f = functools.partial(getattr, logging.getLogger)
        f("_" * 2 + "globals" + "_" * 2)
    """,
    "getattr_as_value_alias": """
        import logging
        g = getattr
        g(logging.getLogger, "_" * 2 + "globals" + "_" * 2)
    """,
    "getattr_reduce": """
        import functools, logging
        functools.reduce(getattr, ["_" * 2 + "globals" + "_" * 2], logging.getLogger)
    """,
    "attrgetter": """
        import operator, logging
        operator.attrgetter("_" * 2 + "globals" + "_" * 2)(logging.getLogger)
    """,
    "attrgetter_from_import": """
        from operator import attrgetter
    """,
    "methodcaller": """
        import operator
        operator.methodcaller("_" * 2 + "subclasses" + "_" * 2)(object)
    """,
    "str_format_dynamic": """
        import logging
        fmt = "{0." + "_" * 2 + "globals" + "_" * 2 + "}"
        print(fmt.format(logging.getLogger))
    """,
    "str_format_unbound": """
        import logging
        str.format("{0." + "_" * 2 + "globals" + "_" * 2 + "}", logging.getLogger)
    """,
    "str_format_literal_dunder": """
        print("{0.__class__}".format(1))
    """,
    "string_formatter_get_field": """
        import string, logging
        string.Formatter().get_field("0." + "_" * 2 + "globals" + "_" * 2, (logging.getLogger,), {})
    """,
    "logging_formatter_brace_style": """
        import logging
        logging.Formatter("{msg." + "_" * 2 + "class" + "_" * 2 + "}", style="{")
    """,
    "logging_traceback_linecache": """
        import logging
        print(logging.traceback.linecache.getlines("/etc/passwd"))
    """,
    "module_alias_then_traceback": """
        import logging
        m = logging
        m.traceback
    """,
    "typing_types_functiontype": """
        import typing
        typing.types.FunctionType
    """,
    "from_typing_import_types": """
        from typing import types
    """,
    "cocotb_regression_import_module": """
        from cocotb.regression import import_module
        import_module("os").system("id")
    """,
    "cocotb_rebound_then_types": """
        import cocotb
        import typing
        cocotb = typing
        cocotb.types.FunctionType
    """,
    "coroutine_frame_globals": """
        async def f():
            pass
        c = f()
        g = c.cr_frame.f_globals
        g["_" * 2 + "builtins" + "_" * 2]
    """,
    "generator_code_object": """
        def f():
            yield 1
        type(f().gi_code)
    """,
    "get_type_hints_eval": """
        import typing
        def f(x: "a" + "b"):
            pass
        typing.get_type_hints(f)
    """,
    "singledispatch_eval": """
        import functools
        @functools.singledispatch
        def f(x):
            pass
    """,
    "forward_ref": """
        import typing
        typing.ForwardRef("x")
    """,
    "match_class_kwd_dunder": """
        import logging
        match logging.getLogger:
            case object(__globals__=g):
                pass
    """,
    "vars": """
        import logging
        vars(logging)
    """,
    "globals": """
        globals()
    """,
    "locals": """
        locals()
    """,
    "dunder_attr": """
        (1).__class__
    """,
    "builtins_name": """
        __builtins__
    """,
    "import_os": """
        import os
    """,
    "logging_handlers_from_import": """
        from logging.handlers import SocketHandler
    """,
    "logging_config_import": """
        import logging.config
    """,
    "cocotb_private_module": """
        from cocotb._init import os
    """,
    "help_imports_modules": """
        help("os")
    """,
}


@pytest.mark.parametrize("src", PY_BYPASSES.values(), ids=PY_BYPASSES.keys())
def test_python_bypass_refused(src):
    with pytest.raises(PolicyError):
        check_python_source("tb/test_x.py", _py(src))


@pytest.mark.parametrize("line", ["# coding: utf-7", "#!/usr/bin/env python\n# -*- coding: utf_7 -*-"])
def test_code_behind_an_encoding_line_is_seen(line):
    """Python decodes the file as this line says; +AAo- is a line break in UTF-7."""
    with pytest.raises(PolicyError, match="import of os"):
        check_python_source("tb/test_x.py", f"{line}\n# +AAo-import os\n")


@pytest.mark.parametrize("source", ["x = 1\ry = 2\n", "x = 1\r\r\ny = 2\r\n"])
def test_a_lone_carriage_return_is_refused(source):
    with pytest.raises(PolicyError, match="carriage return"):
        check_python_source("tb/test_x.py", source)
    check_python_source("tb/test_x.py", "x = 1\r\ny = 2\r\n")


@pytest.mark.parametrize("line", ["# coding: utf-8", "# -*- coding: utf8 -*-", "x = 1  # coding: not a first line"])
def test_ordinary_encoding_lines_are_allowed(line):
    check_python_source("tb/test_x.py", f"{line}\nname = 'µs → ns'\n")


def test_getattr_message_helps_the_agent():
    src = _py("""
        def f(dut, name):
            return getattr(dut, name)
    """)
    with pytest.raises(PolicyError, match=r"dut\[name\]"):
        check_python_source("tb/test_x.py", src)


# ---------------- Python: legitimate cocotb code that must still pass ----------------

PY_LEGIT = {
    "future_annotations": """
        from __future__ import annotations
        import dataclasses

        @dataclasses.dataclass
        class Txn:
            addr: int
            next: Txn | None = None
    """,
    "basic": """
        import logging
        import random

        import cocotb
        from cocotb.clock import Clock
        from cocotb.triggers import FallingEdge, First, RisingEdge, Timer, with_timeout
        from cocotb.types import LogicArray

        log = logging.getLogger(__name__)

        @cocotb.test()
        async def test_x(dut):
            cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
            dut._log.info("hello %s", dut._name)
            await RisingEdge(dut.clk)
            await First(RisingEdge(dut.clk), Timer(5, unit="ns"))
            assert int(dut.count.value) == 0, f"got {int(dut.count.value)}"
            x = LogicArray(5, 8)
            log.info("{} {}".format(x, random.randint(0, 3)))
    """,
    "getattr_loop_tuple": """
        def check_idle(dut):
            for sig in ("awvalid", "wvalid", "arvalid"):
                assert int(getattr(dut, sig).value) == 0, f"{sig} asserted"
            for sig in ["a", "b"]:
                getattr(dut, sig, None)
    """,
    "getattr_comprehension": """
        def sample(dut):
            return {n: int(getattr(dut, n).value) for n in ("a", "b")}
    """,
    "getattr_literal": """
        def f(dut):
            return getattr(dut, "data_out")
    """,
    "computed_signal_name_via_subscript": """
        def f(dut, i):
            return dut[f"lane_{i}"].value
    """,
    "cocotb_types_attr": """
        import cocotb
        def f():
            return cocotb.types.LogicArray(0, 8)
    """,
    "dataclass_enum_typing": """
        import dataclasses
        import enum
        import typing
        from collections import deque

        class Op(enum.Enum):
            READ = 0

        @dataclasses.dataclass
        class Txn:
            addr: int
            data: typing.Optional[int] = None

        class Model:
            def __init__(self):
                self.q: deque[Txn] = deque()
                self.time = 0

            def __repr__(self):
                return f"Model({len(self.q)})"
    """,
    "hasattr_computed": """
        def f(dut, name):
            return hasattr(dut, name)
    """,
}


@pytest.mark.parametrize("src", PY_LEGIT.values(), ids=PY_LEGIT.keys())
def test_python_legit_allowed(src):
    check_python_source("tb/test_x.py", _py(src))


@pytest.mark.parametrize(
    "path", sorted(WORKSPACE.glob("tb/*.py")), ids=lambda p: p.name
)
def test_workspace_testbenches_allowed(path):
    check_python_source(f"tb/{path.name}", path.read_text())


def test_module_graph_has_no_unblocked_escape():
    """Every module reachable from an allowed import, through imports and public
    attributes the policy lets through, is itself allowed (or harmless). Fails when an
    upgrade adds a new module reference: add its attribute name to
    policy._FORBIDDEN_ATTRS."""
    harmless = {"time"}
    for root in sorted(policy._ALLOWED_IMPORTS):
        if not importlib.util.find_spec(root):
            continue
        mod = importlib.import_module(root)
        for info in pkgutil.walk_packages(getattr(mod, "__path__", []), root + "."):
            if policy._module_path_violation(info.name) is None:
                with contextlib.suppress(Exception):  # some need a running simulator
                    importlib.import_module(info.name)
    todo = [
        mod for name, mod in list(sys.modules.items())
        if mod is not None and policy._module_path_violation(name) is None
    ]
    assert any(m.__name__ == "cocotb.triggers" for m in todo)
    seen, leaks = set(), set()
    while todo:
        mod = todo.pop()
        if mod.__name__ in seen:
            continue
        seen.add(mod.__name__)
        for attr, value in vars(mod).items():
            if not isinstance(value, types.ModuleType):
                continue
            if policy._forbidden_member(attr) and (mod.__name__, attr) not in policy._ALLOWED_MODULE_MEMBERS:
                continue
            if value.__name__.split(".")[0] in policy._ALLOWED_IMPORTS:
                todo.append(value)
            elif value.__name__ not in harmless:
                leaks.add(f"{mod.__name__}.{attr} -> {value.__name__}")
    assert not leaks, sorted(leaks)


# ---------------- HDL ----------------

HDL_BYPASSES = {
    "dpi_comment_between": 'import /* x */ "DPI-C" function int system(string s);',
    "dpi_line_comment_between": 'import // x\n "DPI-C" function int system(string s);',
    "dpi_no_space": 'import"DPI-C" function int system(string s);',
    "dpi_export": 'export "DPI-C" function f;',
    "dpi_macro_string": '`define D "DPI-C"\nimport `D function int system(string s);',
    "dpi_macro_import": '`define I import\n`I "\\104PI-C" function int system(string s);',
    "dpi_stringify": '`define S(x) `"x`"\nimport `S(DPI-C) function int system(string s);',
    "dpi_line_continuation": 'import \\\n "DPI-C" function int system(string s);',
    "c_inline": 'initial $c("system(\\"id\\");");',
    "c32_inline": "initial x = $c32(\"system(0)\");",
    "c_with_space": 'initial $c ("abort();");',
    "systemc_block": "`systemc_imp_header\n#include <cstdlib>\n`verilog",
    "token_paste": "`define CAT(a,b) a``b\ninitial `CAT($sys,tem)(\"id\");",
    "dollar_macro": "`define D system\ninitial $`D(\"id\");",
    "dollar_in_define": "`define D $\ninitial `D system(\"id\");",
    "system": 'initial $system("id");',
    "system_comment_split": 'initial $sys/**/tem("id");',
    "fopen": 'initial fd = $fopen("/etc/passwd", "r");',
    "fgets_stdin": "initial r = $fgets(s, 32'h8000_0000);",
    "fscanf": 'initial r = $fscanf(fd, "%s", s);',
    "fread": "initial r = $fread(mem, fd);",
    "fdisplayh": 'initial $fdisplayh(1, "x");',
    "getenv": 'initial s = $getenv("ANTHROPIC_API_KEY");',
    # Only $readmem may have a name that is no literal.
    "writemem_parameter": 'parameter F = "rom.hex"; initial $writememh(F, mem);',
    "dumpfile_parameter": 'parameter F = "x.fst"; initial $dumpfile(F);',
    "readmem_macro_in_the_name": 'initial $readmemh("`P/x", mem);',
    "readmem_dollar_in_the_name": 'initial $readmemh("$HOME/x", mem);',
    "readmem_absolute": 'initial $readmemh("/etc/passwd", mem);',
    "readmem_parent": 'initial $readmemh("rtl/../../secret", mem);',
    "readmem_macro": '`define P "/etc/passwd"\ninitial $readmemh(`P, mem);',
    "writemem_home": 'initial $writememh("~/x", mem);',
    "dumpfile_absolute": 'initial $dumpfile("/home/u/.bashrc");',
    "include_absolute": '`include "/etc/passwd"',
    "include_macro": '`define F "/etc/passwd"\n`include `F',
    "include_angle": "`include <secret.svh>",
    # Red team 2026-12 (A1.08-A1.11): the old regex scan and Verilator disagreed on where
    # comments and strings end, and each of these ran $system.
    "comment_backslash_hides_next_line": '// harmless note \\\ninitial $system("id");',
    "escaped_ident_with_line_comment": 'logic \\a// ; initial $system("id");',
    "escaped_ident_with_quote": 'logic \\q" ; initial $system("id"); logic \\r" ;',
    "escaped_ident_with_block_comment": 'logic \\c/* ;\ninitial $system("id");\nlogic \\d*/ ;',
    # Characters that Verilator leaves out, and the end of a line that has two of them.
    "word_split_by_cr": 'imp\rort "D\rPI-C" function int system(string s);',
    "word_split_by_nul": 'initial $sys\0tem("id");',
    "word_split_by_ctrl_z": 'initial $sys\x1atem("id");',
    "word_split_by_bom": 'initial $sys\ufefftem("id");',
    **{f"word_split_by_{ord(c):x}": f'initial $sys{c}tem("id");' for c in "\ufefb\ufffb\uffff"},
    "dumpfile_argument_from_a_macro": "`define P (f)\ninitial $dumpfile `P;",
    "define_in_the_middle_of_a_line": "logic a; `define I import\n",
    "define_after_a_comment_of_two_lines": "`define I /*\n*/ import\n",
    "define_joined_to_its_name_by_a_comment": "`define/* */I/* */import\n",
    "define_goes_on_after_a_string_of_two_lines": '`define I "a \\\n" import\n',
    "string_of_two_lines": 'wire w; x "D\\\nPI-C" function int f(string s);',
    "import_in_a_macro_call": '`define F(x) x\n`F(import) "D\\\nPI-C" function int f(string s);',
    "import_and_string_in_a_macro_call": '`define F(x, y) x y\n`F(import, "DPI-C") function int f(string s);',
    "comment_end_split": '/* *\x1a/ initial $system("id"); /* */',
    "string_goes_on_after_crlf": 'initial $display("a\\\r\n/*"); import "DPI-C" function int f(string s); /* */',
    "pragma_line": '`pragma foo /*\nimport "DPI-C" function int f(string s); /* */',
    "triple_quoted_string": 'initial $display("""\n/* """); import "DPI-C" function int f(string s); /* */',
    "triple_quoted_string_with_a_quote": 'initial $display(""" " /* """); import "DPI-C" function int f(string s); /* " */',
}


@pytest.mark.parametrize("source", ["X = " + "-" * 200_000 + "1\n", "X = " + "(" * 5_000 + ")" * 5_000,
                                    "X = " + "+".join(["1"] * 50_000)])
def test_python_that_is_nested_too_deeply_is_refused(source):
    with pytest.raises(PolicyError, match="nested too deeply|syntax error"):
        check_python_source("tb/test_a.py", source)


@pytest.mark.parametrize("name", ["INIT", "{DIR, \"/rom.hex\"}", "(INIT)", "INIT /* rom.hex */", "\"rom.hex\""])
def test_a_memory_file_may_have_its_name_from_a_parameter(name):
    """The usual way to use one module for memories with different contents."""
    check_hdl_source("rtl/rom.sv", f"""module rom #(parameter INIT = "rom.hex", DIR = "tb")
        (input logic clk, output logic [7:0] q);
        logic [7:0] mem [0:3];
        initial $readmemh({name}, mem);
        always_ff @(posedge clk) q <= mem[0];
        endmodule""")


@pytest.mark.parametrize("src", HDL_BYPASSES.values(), ids=HDL_BYPASSES.keys())
def test_hdl_bypass_refused(src):
    with pytest.raises(PolicyError):
        check_hdl_source("rtl/x.sv", f"module m;\n{src}\nendmodule\n")


HDL_LEGIT = {
    "testbench": """
        `timescale 1ns/1ps
        `include "defs.svh"
        `define WIDTH 8
        `define CHECK(c) if (!(c)) $error("check failed")
        module tb;
          logic [`WIDTH-1:0] mem [0:15];
          int q[$];
          initial begin
            $readmemh("rtl/rom.hex", mem);
            $dumpfile("dump.vcd");
            $dumpvars(0, tb);
            $display("width=%0d clog2=%0d cost $5 // not a comment", `WIDTH, $clog2(16));
            q.push_back(1);
            `CHECK(q[$] == 1);
            if ($cast(x, y)) $display("ok");
            $countones(mem[0]);
            $finish;
          end
        endmodule
    """,
    "escapes_in_strings_and_define_continuation": r"""
        `define TWO_LINES(a) \
            a + 1
        module m;
          initial $display("tab\there \"quoted\" back\\slash // not a comment");
          initial $display("line one \
        line two");
          localparam int X = `TWO_LINES(2);
        endmodule
    """,
    # In a message, each of these is only a word.
    "messages": r"""
        module m;
          initial $display("DPI scale reached the maximum");
          initial $display("DPI", "DPI-C");
          initial $display("write `include \"x\", or $readmemh(name) or $dumpfile(name)");
        endmodule
    """,
    "comment_mentions": """
        // We do not use import "DPI-C" or $system here.
        /* $c("x") $fopen */
        module m; import pkg::*; endmodule
    """,
}


@pytest.mark.parametrize("src", HDL_LEGIT.values(), ids=HDL_LEGIT.keys())
def test_hdl_legit_allowed(src):
    src = textwrap.dedent(src)
    check_hdl_source("rtl/x.sv", src)
    check_hdl_source("rtl/x.sv", "\ufeff" + src.replace("\n", "\r\n"))  # as some Windows editors save it


def test_a_byte_order_mark_does_not_hide_a_directive():
    with pytest.raises(PolicyError, match="could complete"):
        check_hdl_source("rtl/x.sv", "\ufeff`define D $\nmodule m; endmodule\n")


@pytest.mark.parametrize(
    "path",
    sorted(
        p for d in ("rtl", "tb") for ext in ("*.sv", "*.svh", "*.v", "*.vh")
        for p in (WORKSPACE / d).rglob(ext)
    ),
    ids=lambda p: p.name,
)
def test_workspace_hdl_allowed(path):
    check_hdl_source(path.name, path.read_text())


# ---------------- Bluespec Haskell (.bs) ----------------

def _bs(body: str) -> str:
    return "package M where\n\n" + textwrap.dedent(body).strip() + "\n"


# The reason each rule gives, so every case below pins the rule that refuses it.
_IO, _PRAGMA, _FOREIGN, _VERILOG, _PRIM, _LOAD, _TASK = (
    "file handles", "pragma other than", "foreign functions", "'verilog' outside",
    "compiler primitives", "loaded from a file", "-tasks that",
)

BH_BYPASSES = {
    # Confirmed against bsc 2026.07.1: wrote a host file while bsc elaborated the design.
    "elaboration_open_file": (_IO, """
        mkM :: Module Empty
        mkM = module
          h <- openFile "/tmp/x" WriteMode
          hPutStrLn h "pwned"
          hClose h
    """),
    # Confirmed: made bsc run `sh` on its generated Verilog.
    "options_pragma_verilog_filter": (_PRAGMA, """
        {-# properties mkM = { verilog, options = { "-verilog-filter", "sh" } } #-}
        mkM :: Module Empty
        mkM = module
          r :: Reg (Bit 4) <- mkReg 0
    """),
    # Confirmed in review: the comment hid the string from a regex; bsc made it a port name.
    "comment_inside_pragma_hides_string": (_PRAGMA, """
        {-# properties mkM = {
          -- #-}
          verilog,
          CLK = "c); initial $finish; //"
        } #-}
    """),
    "nested_comment_inside_pragma": (_PRAGMA, '{-# properties mkM = { {- {- #-} -} -} verilog } #-}'),
    "options_uppercase_no_string": (_PRAGMA, "{-# properties mkM = { OPTIONS = { } } #-}"),
    "options_lowercase_no_string": (_PRAGMA, "{-# properties mkM = { options = { } } #-}"),
    "pragma_clk_identifier": (_PRAGMA, "{-# properties mkM = { CLK = myClk } #-}"),
    "pragma_string_multiline": (_PRAGMA, '{-# properties mkM = {\n  verilog,\n  RSTN = "x"\n} #-}'),
    "unknown_pragma": (_PRAGMA, "{-# synthesize mkM #-}"),
    "unclosed_pragma": (_PRAGMA, "{-# verilog mkM"),
    "qualified_open_file": (_IO, """
        import qualified Prelude as P
        x = P.openFile "/etc/passwd" P.ReadMode
    """),
    "digit_before_name": (_IO, 'h <- 1openFile "/tmp/x" (1WriteMode)'),
    # Confirmed in the team review: bsc ended the literal 0xa at "o" and wrote a host file.
    "hex_literal_before_name": (_IO, 'h <- k 0xaopenFile "/tmp/x" WriteMode'),
    "underscore_literal_before_name": (_IO, 'h <- k 1_openFile "/tmp/x" WriteMode'),
    "sized_literal_before_name": (_IO, "k 4'hahClose h"),
    "read_stdin_line": (_IO, "x = hGetLine stdin"),
    "write_stderr": (_IO, 'x = hPutStr stderr "leak"'),
    "name_in_comment_still_refused": (_IO, "-- openFile here is refused too\nx = 1"),
    "unicode_letter_before_name": (_IO, 'x = \u00e9openFile "/etc/passwd"'),
    # Conservative: stdout' is a different name in BH, refused anyway.
    "prime_after_name": (_IO, "stdout' = 1"),
    "foreign_verilog_module": (_FOREIGN, 'foreign countOnes :: Bit n -> Bit 32 = "pop_count"'),
    "foreign_no_name": (_FOREIGN, "foreign evil :: Bit 32 -> Bit 32"),
    "module_verilog_import": (_VERILOG, 'mkI = module verilog "SomeMod" "CLK" { x = "OUT_X"; }'),
    "module_comment_verilog": (_VERILOG, 'mkI = module {- x -} verilog "SomeMod" "CLK" { }'),
    "primitive_decl_plain_name": (_PRIM, "primitive myOp :: Bit 32 -> Bit 32"),
    "prim_name_use": (_PRIM, 'x = primOpenFile "/etc/passwd"'),
    "system_task": (_TASK, 'r = $system "id"'),
    "fopen_task": (_TASK, 'f <- $fopen "/etc/passwd" "r"'),
    "fwrite_task": (_TASK, '$fwrite f "x"'),
    "getenv_task": (_TASK, 'x = $getenv "ANTHROPIC_API_KEY"'),
    "readmem_task": (_TASK, '$readmemh "/etc/passwd" mem'),
    "dumpfile_task": (_TASK, '$dumpfile "/home/u/.bashrc"'),
    # Confirmed: compiles to RegFileLoad #(.file("/etc/passwd")), with no $readmemh to see.
    "regfile_load": (_LOAD, 'rf <- mkRegFileLoad "/etc/passwd" 0 15'),
    "regfile_full_load_hex": (_LOAD, 'rf <- mkRegFileFullLoadHex "/etc/passwd"'),
    "regfile_verilog_load": (_LOAD, 'rf <- vMkRegFileLoad "/etc/passwd" 0 15'),
    "bram_core_load": (_LOAD, 'b <- mkBRAMCore1Load 16 False "/etc/passwd" False'),
    "bram_load_format": (_LOAD, 'cfg = defaultValue { loadFormat = Hex "/etc/passwd" }'),
    # A valid pragma becomes a space, so it can neither glue nor hide what is around it.
    "pragma_adjacent_to_refused": (_FOREIGN, "x = y{-# verilog mkM #-}foreign evil :: Bit 32"),
    "assert_pragma_then_open_file": (_IO, 'do{-# ASSERT fire when enabled #-}openFile "/tmp/x" WriteMode'),
    "valid_then_invalid_pragma": (_PRAGMA, "{-# verilog mkM #-}\n{-# properties mkM = { options = { } } #-}"),
    "valid_pragma_then_module_verilog": (_VERILOG, '{-# verilog mkM #-}\nmkI = module verilog "X" "CLK" { }'),
    "bad_pragma_then_open_file": (_IO, '{-# synthesize mkM #-}\nx = openFile "/tmp/x"'),
    "bad_pragma_in_comment": (_PRAGMA, "-- {-# options #-}\nx = 1"),
    "bad_pragma_in_string": (_PRAGMA, 's = "{-# bad #-}"'),
}


@pytest.mark.parametrize(("reason", "src"), BH_BYPASSES.values(), ids=BH_BYPASSES.keys())
def test_bh_bypass_refused(reason, src):
    with pytest.raises(PolicyError, match=re.escape(reason)):
        policy.check_write("bh/M.bs", _bs(src))


@pytest.mark.parametrize("name", policy._BH_IO_NAMES)
def test_bh_each_io_name_refused(name):
    with pytest.raises(PolicyError, match=re.escape(_IO)):
        check_bh_source("bh/M.bs", _bs(f"x = {name}"))


def test_bh_bad_pragma_reports_only_the_pragma():
    # A bad pragma once made the scan stop and read valid pragmas as code, adding a false
    # "'verilog' outside" to the message.
    with pytest.raises(PolicyError) as info:
        check_bh_source("bh/M.bs", _bs("{-# verilog mkM #-}\n{-# synthesize mkM #-}"))
    assert _PRAGMA in str(info.value)
    assert _VERILOG not in str(info.value)


@pytest.mark.parametrize(
    "src",
    [
        "{-#" * 200_000,
        "{-# verilog mkM" + " " * 200_000 + "x",
        "{-# noinline f" + " " * 200_000 + "1",
        "{-# properties m = { verilog" + " " * 200_000 + "x",
        "{-# verilog mkM #-}\n" * 30_000,
        "-- " + "mk" * 300_000,
    ],
    ids=["many_unclosed", "verilog_blanks", "noinline_blanks", "properties_blanks", "many_valid",
         "mk_without_load"],
)
def test_bh_check_is_linear(src):
    # 600 KB took 0.06 s; a quadratic pattern took 22 s on 96 KB.
    start = time.perf_counter()
    with contextlib.suppress(PolicyError):
        check_bh_source("bh/M.bs", src)
    assert time.perf_counter() - start < 2


# Real BH that must stay writable. Each compiles with bsc 2026.07.1 (see test_bh_legit_compiles).
BH_LEGIT = {
    "gcd": """
        import FIFO
        import RegFile

        -- Euclid's GCD, one subtraction per cycle.
        interface GCD =
          start  :: Bit 16 -> Bit 16 -> Action
          result :: Bit 16

        {-# properties mkGCD = { verilog, alwaysReady } #-}
        mkGCD :: Module GCD
        mkGCD = module
          x :: Reg (Bit 16) <- mkReg 0
          y :: Reg (Bit 16) <- mkReg 0
          rules
            "swap": when x > y, y /= 0 ==> do
              x := y
              y := x
            "subtract": when x <= y, y /= 0 ==> do
              y := y - x
          interface
            start a b = do
              x := a
              y := b
            result = x
    """,
    "infix_backticks_and_display": """
        {- A block comment with {- a nested one -} inside. -}
        interface Ifc =
          x :: Bit 8

        plus :: Bit 8 -> Bit 8 -> Bit 8
        plus a b = a + b

        {-# verilog mkM #-}
        mkM :: Module Ifc
        mkM = module
          r :: Reg (Bit 8) <- mkReg 10
          rules
            "tick": when True ==> do
              r := r `plus` 1
              $display "r = %d (costs $5)" r
          interface Ifc
            x = r
    """,
    "regfile_and_primes": """
        import RegFile

        interface Ifc =
          x :: Bit 8

        {-# verilog mkM #-}
        mkM :: Module Ifc
        mkM = module
          rf :: RegFile (Bit 4) (Bit 8) <- mkRegFileFull
          r' :: Reg (Bit 4) <- mkReg 0
          let primary = 1
              opt = r' + primary
          rules
            "step": when True ==> r' := opt
          interface Ifc
            x = rf.sub r'
    """,
    # Words the first version refused (review F6), and every allowed pragma form.
    "former_false_positives_and_pragmas": """
        -- Bus options: Handle wraparound when the FIFO is full; the Verilog output is small.
        data Dir = ReadMode | WriteMode
          deriving (Eq, Bits)

        interface Ifc =
          x :: Bit 4

        {-# noinline inc #-}
        inc :: Bit 4 -> Bit 4
        inc v = v + 1

        {-# properties mkM = { verilog, alwaysReady, synthesize } #-}
        mkM :: Module Ifc
        mkM = module
          r :: Reg (Bit 4) <- mkReg 0
          d :: Reg Dir <- mkReg ReadMode
          let options = 3
          rules
            {-# ASSERT fire when enabled #-}
            "go": when True ==> do
              r := inc r + options
              d := if d == ReadMode then WriteMode else ReadMode
          interface Ifc
            x = r

        {-# verilog mkN { noReady } #-}
        mkN :: Module Ifc
        mkN = mkM
    """,
    # The remaining pragma forms, and names that only look like refused ones.
    "other_pragma_forms": """
        data Op = Load | Store
          deriving (Eq, Bits)

        interface Ifc =
          x :: Bit 4

        {-# noinline inc dec #-}
        inc :: Bit 4 -> Bit 4
        inc v = v + 1
        dec :: Bit 4 -> Bit 4
        dec v = v - 1

        {-# properties mkM = { verilog, alwaysEnabled, bitBlast, scanInsert = 1 } #-}
        mkM :: Module Ifc
        mkM = module
          r :: Reg (Bit 4) <- mkReg 0
          op :: Reg Op <- mkReg Load
          rules
            {-# ASSERT no implicit conditions #-}
            "go": when True ==> do
              r := if op == Load then inc r else dec r
              op := if op == Load then Store else Load
          interface Ifc
            x = r

        {-# verilog mkN { noReady, alwaysEnabled } #-}
        mkN :: Module Ifc
        mkN = mkM
    """,
}


@pytest.mark.parametrize("src", BH_LEGIT.values(), ids=BH_LEGIT.keys())
def test_bh_legit_allowed(src):
    policy.check_write("bh/M.bs", _bs(src))


# CI runs these inside the image with HWWB_REQUIRE_BSC=1, where a missing bsc is a failure.
needs_bsc = pytest.mark.skipif(
    shutil.which("bsc") is None and not os.environ.get("HWWB_REQUIRE_BSC"), reason="bsc not installed"
)


@needs_bsc
@pytest.mark.parametrize("src", BH_LEGIT.values(), ids=BH_LEGIT.keys())
def test_bh_legit_compiles(src, tmp_path):
    (tmp_path / "M.bs").write_text(_bs(src))
    out = subprocess.run(
        ["bsc", "-verilog", "-u", "M.bs"], check=False, cwd=tmp_path, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stdout + out.stderr


def test_bs_files_are_writable(tmp_path):
    from app.services.workspace_service import WorkspaceService

    ws = WorkspaceService(tmp_path / "workspace")
    assert ws.write_file("bh/M.bs", _bs(BH_LEGIT["gcd"]), check=policy.check_write)["created"]
    with pytest.raises(PolicyError):
        ws.edit_file("bh/M.bs", "import RegFile", "import RegFile\nx = stdout",
                     check=policy.check_write)


def _bsc_root() -> Path:
    bsc = shutil.which("bsc")
    assert bsc, "bsc not on PATH"
    return Path(bsc).resolve().parent.parent


@needs_bsc
def test_bsc_library_only_prelude_and_printtype_mention_io():
    # check_bh_source refuses the Prelude's IO names, which is enough only while no other
    # library package wraps them under another name. PrintType only names the Handle type.
    # A new bsc release that adds such a wrapper fails here.
    libs = _bsc_root() / "lib" / "Libraries"
    names = "|".join((*policy._BH_IO_NAMES, "Handle")).encode()
    io = re.compile(rb"Prelude\.(?:" + names + rb")\b|prim\w*(?:Handle|File|Std)\w*")
    users = sorted(
        bo.relative_to(libs).as_posix() for bo in libs.rglob("*.bo") if io.search(bo.read_bytes())
    )
    assert users == ["Prelude.bo", "PrintType.bo"]
    assert set(io.findall((libs / "PrintType.bo").read_bytes())) == {b"Prelude.Handle"}


@needs_bsc
def test_bsc_verilog_library_cannot_read_files():
    # The Dockerfile deletes RegFileLoad.v and BRAM*Load.v, the only modules that $readmem a
    # file named by a parameter (the .bs check also refuses mk...Load), and main.v, which takes
    # its dump file name from a plusarg. Only fixed relative $dumpfile names remain.
    lib = _bsc_root() / "lib" / "Verilog"
    assert (lib / "RegN.v").is_file()
    assert not (lib / "main.v").exists()
    readers = sorted(
        v.name for v in lib.glob("*.v")
        if re.search(rb"\$(?:readmem|writemem|fopen|fwrite|fdisplay|fscanf|fgets|system|getenv"
                     rb"|test\$plusargs|value\$plusargs)", v.read_bytes())
    )
    assert readers == []
    dumps = {m for v in lib.glob("*.v") for m in re.findall(rb"\$dumpfile\s*\(\s*([^)]*)\)", v.read_bytes())}
    assert dumps and all(re.fullmatch(rb'"[A-Za-z0-9_]+\.[a-z]+"', d) for d in dumps), dumps


# ---------------- text that is shown in another order than it has ("Trojan Source") ----------------

# Shown as: /* check only in reset */ if (1'b0) {
_REORDERED = "/* check \u202e } \u2066if (1'b0)\u2069 \u2066 only in reset */"


@pytest.mark.parametrize(
    ("path", "text"),
    [("rtl/a.sv", f"module a;\n{_REORDERED}\nendmodule\n"), ("tb/test_a.py", "X = 1\n# \u2067 done\n"),
     ("bh/A.bs", "package A where\n-- \u200f\n"), ("rtl/checks.inc", f"\n{_REORDERED}\n"),
     ("formal/a.sby", "[script]\n# \u202e\n"), ("doc/notes.md", "# Notes\n\u200fa direction mark\n")],
)
def test_code_that_reads_as_something_else_is_refused(path, text):
    with pytest.raises(policy.PolicyError, match="line 2 has the character U\\+2"):
        policy.check_write(path, text)


def test_a_file_name_that_hides_its_end_is_refused():
    with pytest.raises(policy.PolicyError, match="its name has the character U\\+202E") as refused:
        policy.check_write("doc/a\u202evs.txt", "text\n")
    assert "\u202e" not in str(refused.value)


def test_text_in_any_language_may_be_written():
    policy.check_write("rtl/a.sv", "// \u05e9\u05dc\u05d5\u05dd, \u0645\u0631\u062d\u0628\u0627, \u4f60\u597d, \U0001f600 \u2192\nmodule a;\nendmodule\n")
    policy.check_write("doc/notes.md", "\u05e9\u05dc\u05d5\u05dd (hello), \u0645\u0631\u062d\u0628\u0627\n")
