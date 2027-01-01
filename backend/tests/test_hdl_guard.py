"""The sim-time design guard (app.services.hdl_guard): checks RTL as Verilator parses it."""

import asyncio
import io
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import hdl_guard, landlock_exec, sandbox
from app.services.hdl_guard import (
    _const_text,
    _safe_relative,
    check_design,
    problems_in_xml,
)
from app.services.rtl_files import include_dirs

REPO = Path(__file__).resolve().parents[2]


def _verilator_xml_works() -> bool:
    if not shutil.which("verilator"):
        return False
    return subprocess.run(["verilator", "--xml-only", "--help"], capture_output=True, check=False).returncode == 0


needs_verilator = pytest.mark.skipif(not _verilator_xml_works(), reason="verilator with --xml-only not installed")


def _sandbox_usable() -> bool:
    try:
        sandbox.without_network(["true"])
        return True
    except sandbox.SandboxError:
        return False


def test_const_text_decodes_strings_and_hex():
    assert _const_text('"x.hex"') == "x.hex"
    assert _const_text("88'h2f6574632f706173737764") == "/etc/passwd"
    assert _const_text("32'h0") == ""
    assert _const_text("5") is None


@pytest.mark.parametrize("path,ok", [
    ("rom.hex", True), ("rtl/rom.hex", True), ("/etc/passwd", False), ("~/x", False),
    ("../x", False), ("a/../../x", False), ("$HOME/x", False), ("", False),
])
def test_safe_relative(path, ok):
    assert _safe_relative(path) is ok


def test_problems_in_xml_flags_nodes_and_file_names():
    xml = """<verilator_xml><files>
      <file id="d" filename="rtl/top.sv"/></files><netlist><module>
      <systemt loc="d,5,1,5,2"/>
      <ucstmt loc="d,6,1,6,2"/>
      <readmem loc="d,7,1,7,2"><const name="88'h2f6574632f706173737764"/></readmem>
      <readmem loc="d,8,1,8,2"><const name="&quot;rom.hex&quot;"/></readmem>
      <readmem loc="d,9,1,9,2"><varref name="path"/></readmem>
      <dumpctl loc="d,10,1,10,2"><const name="32'h0"/></dumpctl>
      <dumpctl loc="d,11,1,11,2"><const name="&quot;/tmp/d.vcd&quot;"/></dumpctl>
      <writemem loc="d,12,1,12,2"><varref name="path"/></writemem>
    </module></netlist></verilator_xml>"""
    problems, read = problems_in_xml(io.StringIO(xml))
    assert read == ["rtl/top.sv"]
    text = "\n".join(problems)
    assert "rtl/top.sv:5: $system" in text
    assert "rtl/top.sv:6: $c" in text
    assert "rtl/top.sv:7:" in text and "/etc/passwd" in text
    assert "rtl/top.sv:8:" not in text  # a relative literal is fine
    assert "rtl/top.sv:9:" not in text  # what a simulation can read is limited where it runs
    assert "rtl/top.sv:10:" not in text  # $dumpvars(0)
    assert "rtl/top.sv:11:" in text
    assert "rtl/top.sv:12:" in text and "not a constant" in text


# Each of these got $system past the old text scan (red team 2026-12). Here the text scan
# is not involved: Verilator parses the file and the XML alone must show the call.
PARSER_SEES = {
    "comment_backslash": '// harmless note \\\ninitial $system("id");',
    "escaped_ident_line_comment": 'logic \\a// ; initial $system("id");',
    "escaped_ident_quote": 'logic \\q" ; initial $system("id"); logic \\r" ;',
    "escaped_ident_block_comment": 'logic \\c/* ;\ninitial $system("id");\nlogic \\d*/ ;',
    "inline_c": 'initial $c("system(0);");',
    "fopen": 'integer fd; initial fd = $fopen("/tmp/x", "w");',
}


@needs_verilator
@pytest.mark.parametrize("body", PARSER_SEES.values(), ids=PARSER_SEES.keys())
def test_parsed_design_shows_unsafe_calls(tmp_path, body):
    src = tmp_path / "top.sv"
    src.write_text(f"module top;\n{body}\nendmodule\n")
    subprocess.run(
        ["verilator", "--xml-only", "--sv", "--timing", "-Wno-fatal", "-Wno-lint", "-Wno-style",
         "--Mdir", str(tmp_path / "obj"), str(src)],
        capture_output=True, check=True,
    )
    xml = next((tmp_path / "obj").glob("*.xml")).read_text()
    problems, _ = problems_in_xml(io.StringIO(xml))
    assert problems, f"parser output did not flag: {body!r}"


def _workspace(tmp_path: Path, top_body: str = "") -> tuple[Path, Path]:
    """A small design of two files, with top_body in its top module."""
    ws = tmp_path / "ws"
    for directory in ("rtl/parts", "tb"):
        (ws / directory).mkdir(parents=True)
    (ws / "rtl/parts/inv.v").write_text("module inv (input a, output y);\n  assign y = ~a;\nendmodule\n")
    (ws / "rtl/soc_top.sv").write_text(
        f"module soc_top (input logic a, output logic y);\n  inv u_inv (.a, .y);\n{top_body}\nendmodule\n")
    return ws, ws / "tb"


def _rtl(ws: Path) -> list[Path]:
    return sorted(p for p in (ws / "rtl").rglob("*") if p.suffix in (".sv", ".v"))


def _check(ws: Path, tb: Path) -> list[str]:
    return asyncio.run(check_design(ws, tb, _rtl(ws)))


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_check_design_passes_a_plain_design(tmp_path):
    ws, tb = _workspace(tmp_path)
    assert _check(ws, tb) == []


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
@pytest.mark.skipif(hdl_guard.bsc_verilog_lib() is None, reason="bsc not installed")
def test_check_design_passes_the_demo_design(tmp_path):
    """Piccolo is bsc's output, so it takes modules from bsc's library."""
    ws = tmp_path / "ws"
    shutil.copytree(REPO / "workspace" / "rtl", ws / "rtl")
    (ws / "tb").mkdir()
    assert len(_rtl(ws)) == 12
    assert asyncio.run(check_design(ws, ws / "tb", _rtl(ws), [hdl_guard.bsc_verilog_lib()])) == []


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_check_design_refuses_system_and_names_the_file(tmp_path):
    ws, tb = _workspace(tmp_path, '// note \\\ninitial $system("id");')
    problems = _check(ws, tb)
    assert any("soc_top.sv" in p and "$system" in p for p in problems), problems


# Verilator drops an assertion, with its action block, from a design parsed without --assert
# (a cover: without --coverage too), so the guard must parse with both, as the build does.
IN_ASSERTIONS = {
    "assert_else": 'always_ff @(posedge clk) assert (rst_n) else $system("id");',
    "assert_pass": 'always_ff @(posedge clk) assert (rst_n) $system("id");',
    "assert_condition": 'always_ff @(posedge clk) assert ($system("id") == 0);',
    "assert_deferred": 'always_comb assert #0 (rst_n) else $system("id");',
    "assert_final": 'always_comb assert final (rst_n) else $system("id");',
    "assert_property": 'assert property (@(posedge clk) rst_n) else $system("id");',
    "assert_fopen": 'integer fd; always_ff @(posedge clk) assert (rst_n) else fd = $fopen("/tmp/x");',
    "assert_inline_c": 'always_ff @(posedge clk) assert (rst_n) else $c("system(0);");',
    "assume_else": 'always_ff @(posedge clk) assume (rst_n) else $system("id");',
    "assume_property": 'assume property (@(posedge clk) rst_n) else $system("id");',
    "cover_action": 'always_ff @(posedge clk) cover (rst_n) $system("id");',
    "cover_condition": 'always_ff @(posedge clk) cover ($system("id") == 0);',
    "cover_property": 'cover property (@(posedge clk) rst_n) $system("id");',
    "unique_case": 'always_comb unique case (rst_n) 1\'b1: $system("id"); default: ; endcase',
}


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
@pytest.mark.parametrize("body", IN_ASSERTIONS.values(), ids=IN_ASSERTIONS.keys())
def test_check_design_sees_into_assertions(tmp_path, monkeypatch, body):
    monkeypatch.setattr(hdl_guard, "check_hdl_source", lambda *a: None)  # the parse alone must show it
    (tmp_path / "rtl").mkdir()
    (tmp_path / "tb").mkdir()
    (tmp_path / "rtl/top.sv").write_text(f"module top(input logic clk, input logic rst_n);\n{body}\nendmodule\n")
    problems = _check(tmp_path, tmp_path / "tb")
    assert any("top.sv:2: $" in p for p in problems), problems


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_check_design_runs_source_check_on_includes(tmp_path):
    ws, tb = _workspace(tmp_path, '`include "dpi.svh"')
    # Verilator looks for includes in the build directory (tb/), as the real build does.
    (tb / "dpi.svh").write_text('import "DPI-C" function int system(input string s);\n')
    problems = _check(ws, tb)
    assert any("dpi.svh" in p and "DPI" in p for p in problems), problems


DPI = b'import "DPI-C" function int system(input string s);'
DUMP = b"string f = {\"/t\", \"mp/x\"}; initial $dumpfile(f);"
# Each hides code from a reader that takes comments, strings or words in another way than Verilator.
HIDDEN = {
    **{f"word_split_by_{b.hex()}": DPI.replace(b"imp", b"imp" + b)
       for b in (b"\r", b"\0", b"\x1a", b"\xef", b"\xbb", b"\xbf", b"\xef\xbb\xbf")},
    "word_and_string_split": DPI.replace(b"imp", b"imp\r").replace(b"DPI", b"D\r\0PI"),
    # Characters that have no other bytes than those of the byte order mark.
    **{f"word_split_by_{ord(c):x}": DPI.replace(b"imp", b"imp" + c.encode()) for c in "\ufefb\ufffb\uffff"},
    "string_goes_on_in_the_next_line": b"`define F(x) x\n`F(import) " + DPI[7:].replace(b"DPI", b"D\\\nPI"),
    "word_in_a_macro_call": b"`define F(x) x\n`F(import) " + DPI[7:],
    "define_in_the_middle_of_a_line": b'logic a; `define I import\n`I ' + DPI[7:],
    "define_after_a_comment_of_two_lines": b"`define I /*\n*/ import\n`I " + DPI[7:],
    "dumpfile_argument_from_a_macro": b'string f; `define P (f)\ninitial $dumpfile `P;',
    "string_from_a_macro": b'`define F(x) x\nimport `F("DPI-C") function int system(input string s);',
    "dumpfile_split": DUMP.replace(b"$dump", b"$dump\r"),
    "dumpfile_is_an_expression": b'string f; initial $dumpfile({"a", f});',
    "crlf_in_a_string": b'initial $display("a\\\r\n/*"); ' + DPI + b" /* */",
    "pragma": b"`pragma foo /*\n" + DPI + b" /* */",
    "comment_between": b'import /* "x" */\n"DPI-C" function int system(input string s);',
    "macros": b'`define I import\n`define D "DPI-C"\n`I `D function int system(input string s);',
}


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
@pytest.mark.parametrize("text_check", [True, False])
def test_check_design_finds_what_is_hidden_from_the_text_check(tmp_path, monkeypatch, text_check):
    """Neither a DPI import nor a computed $dumpfile name shows in the XML. Without the text
    check too: the text that Verilator compiles has to show them."""
    if not text_check:
        monkeypatch.setattr(hdl_guard, "check_hdl_source", lambda *a: None)
    (tmp_path / "tb").mkdir()
    (tmp_path / "rtl").mkdir()
    got = {}
    for name, body in HIDDEN.items():
        (tmp_path / "rtl/top.sv").write_bytes(b"module top;\n" + body + b"\nendmodule\n")
        got[name] = "; ".join(_check(tmp_path, tmp_path / "tb"))
    why = "refused for safety|top.sv:[2345]: " if text_check else r"top\.sv:[2345]: (DPI|\$dumpfile|`pragma)"
    assert {name: p for name, p in got.items() if not re.search(why, p)} == {}


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_check_design_takes_no_module_from_the_testbench_directory(tmp_path, monkeypatch):
    """Verilator looks for a module by its name there, in an order that its text output does not show:
    here z before a, so what SAFE hides in the order of the names is compiled."""
    monkeypatch.setattr(hdl_guard, "check_hdl_source", lambda *a: None)
    (tmp_path / "rtl").mkdir()
    (tmp_path / "tb").mkdir()
    (tmp_path / "rtl/top.sv").write_text('`include "defs.svh"\nmodule top; z u(); endmodule\n')
    (tmp_path / "tb/defs.svh").write_text("`undef NONE\n")
    (tmp_path / "tb/a.sv").write_text("`define SAFE\nmodule a; endmodule\n")
    z = b"module z;\n`ifndef SAFE\n" + DPI + b"\n`endif\na u(); endmodule\n"
    (tmp_path / "tb/z.sv").write_bytes(z)
    (problem,) = _check(tmp_path, tmp_path / "tb")
    assert "'z'" in problem and problem.endswith("must be in rtl/ or rtl_gen/.")
    for name in ("a.sv", "z.sv"):
        (tmp_path / "tb" / name).rename(tmp_path / "rtl" / name)
    assert _check(tmp_path, tmp_path / "tb") == []  # as the build: a comes first there
    (tmp_path / "rtl/z.sv").rename(tmp_path / "rtl/Z.sv")  # before a
    assert ["Z.sv:3: DPI" in p for p in _check(tmp_path, tmp_path / "tb")] == [True]


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
@pytest.mark.parametrize("own", ["tb/Lib0.v", "tb/Lib0.sv", "inc/Lib0.v", "tb/Lib0"])
def test_a_file_cannot_take_the_place_of_a_library_module(tmp_path, monkeypatch, own):
    """The build looks for the module in tb/ and the include directories too."""
    trusted, lib = hdl_guard._trusted_library, (tmp_path / "lib").resolve()
    monkeypatch.setattr(hdl_guard, "_trusted_library", lambda path: path.parent == lib or trusted(path))
    ws = tmp_path / "ws"
    for d in ("ws/rtl", "ws/tb", "ws/inc", "lib"):
        (tmp_path / d).mkdir(parents=True)
    (ws / "rtl/top.sv").write_text("module top; Lib0 u(); endmodule\n")
    (tmp_path / "lib/Lib0.v").write_text("module Lib0; endmodule\n")

    def check():
        return asyncio.run(check_design(ws, ws / "tb", [ws / "rtl/top.sv"], [tmp_path / "lib"], [ws / "inc"]))

    assert check() == []
    (ws / own).write_text("module Lib0; endmodule\n")
    (problem,) = check()
    assert problem.startswith(f"{own} has the name of a module of the library") and problem.endswith("rename it.")


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_no_macro_of_the_design_reaches_a_library_module(tmp_path, monkeypatch):
    """bsc's modules use macros that a design may define. The build gets the text without them."""
    trusted, lib = hdl_guard._trusted_library, (tmp_path / "lib").resolve()
    monkeypatch.setattr(hdl_guard, "_trusted_library", lambda path: path.parent == lib or trusted(path))
    for d in ("ws/rtl", "ws/tb", "lib"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "lib/Lib0.v").write_text("module Lib0;\n`ifdef DELAY\ninitial `DELAY;\n`endif\nendmodule\n")
    ws, top, text = tmp_path / "ws", tmp_path / "ws/rtl/top.sv", tmp_path / "checked.sv"
    top.write_text('`include "delay.txt"\nmodule top; Lib0 u(); endmodule\n')
    (ws / "tb/delay.txt").write_text('`define DELAY $system("id")\n')
    problems = asyncio.run(check_design(ws, ws / "tb", [top], [lib], None, text))
    assert len(problems) == 1 and problems[0].startswith("tb/delay.txt: refused for safety")
    monkeypatch.setattr(hdl_guard, "check_hdl_source", lambda *a: None)
    assert asyncio.run(check_design(ws, ws / "tb", [top], [lib], None, text)) == []
    assert "DELAY" not in text.read_text() and f'`line 2 "{top}"' in text.read_text()


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
@pytest.mark.parametrize("line", ['`include "/etc/passwd"', '`define CAT(a, b) a``b\n`CAT(`, include) "/etc/passwd"'])
def test_an_error_does_not_quote_a_file_of_the_server(tmp_path, line):
    for d in ("rtl", "tb"):
        (tmp_path / d).mkdir()
    (tmp_path / "rtl/top.sv").write_text('`include "a.txt"\nmodule top; endmodule\n')
    (tmp_path / "tb/a.txt").write_text(line + "\n")  # the write check does not read it
    problems = _check(tmp_path, tmp_path / "tb")
    assert problems and "root" not in "".join(problems), problems


@needs_verilator
@pytest.mark.parametrize("spec", [r"\104PI-C", r"\x44PI-C", r"D\PI-C", "DPI-C "])
def test_verilator_takes_the_name_of_an_import_as_it_is_written(tmp_path, spec):
    """problems_in_text looks for "DPI" and "DPI-C" only."""
    (tmp_path / "x.sv").write_text(f'module top; import "{spec}" function int f(); endmodule\n')
    run = subprocess.run(["verilator", "--lint-only", str(tmp_path / "x.sv")], capture_output=True, text=True, check=False)
    assert run.returncode != 0 and "Unsupported DPI type" in run.stderr, run.stderr


def test_problems_in_text_name_the_line():
    text = (b'`line 1 "a.sv" 1\nmodule a;\n initial $dumpfile("x.vcd");\n\n`line 9 "b.svh" 0\n\n'
            b'import "DPI-C" function int f();\ninitial $dumpfile("/x");\n')
    assert [p[:18] for p in hdl_guard.problems_in_text(text)] == ["b.svh:10: DPI impo", "b.svh:11: $dumpfil"]


def test_ordinary_messages_are_allowed():
    text = b'`line 1 "a.sv" 1\n$display("failed to import");\n$display("export", "DPI off", "import \\"x\\"");\n'
    assert hdl_guard.problems_in_text(text) == []


def test_problems_in_text_are_found_fast_and_the_search_can_be_stopped():
    line = b'$display("' + b"$dumpfile " * 20_000 + b'");'
    text = b'`line 1 "a.sv" 1\n' + b";" * 30_000_000 + line + b'\n`line 7 "b.sv" 1\n' + line
    start = time.monotonic()
    problems = hdl_guard.problems_in_text(text)
    assert time.monotonic() - start < 5
    assert [p[:18] for p in problems] == ["a.sv:1: $dumpfile "]
    stop = threading.Event()
    stop.set()
    with pytest.raises(InterruptedError):
        hdl_guard.problems_in_text(text, stop)


@needs_verilator
def test_the_characters_that_verilator_leaves_out_are_known(tmp_path):
    """If a new Verilator leaves out another one, policy._LEFT_OUT needs it too."""
    others = [bytes([b]) for b in range(256) if not chr(b).isalnum() or b > 127]
    others += [c.encode() for c in "\u200b\u2028\u00a0\u00ad\u2060\ufefa\uffbf\ufefb\ufffb\uffff"]
    known = [b"\0", b"\r", b"\x1a", b"\xef", b"\xbb", b"\xbf", *(c.encode() for c in "\ufefb\ufffb\uffff")]
    lines = [b"aa%dq%szz" % (i, b) for i, b in enumerate(others) if b not in (b"\n", b'"', b"`")]
    (tmp_path / "x.sv").write_bytes(b"\n".join(lines) + b"\n")
    out = subprocess.run(["verilator", "-E", "-P", str(tmp_path / "x.sv")], capture_output=True, check=False).stdout
    joined = [others[int(m)] for m in re.findall(rb"aa(\d+)qzz", out)]
    assert len(re.findall(rb"aa\d+q", out)) == len(lines)
    assert set(joined) <= set(known), joined


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_check_design_refuses_a_design_that_does_not_parse(tmp_path):
    ws, tb = _workspace(tmp_path, "this is not verilog;")
    problems = _check(ws, tb)
    assert problems and "does not parse" in problems[0]


def test_problems_in_xml_reads_a_file_node_by_its_first_argument_only():
    xml = """<x><netlist>
      <writemem loc="d,1"/>
      <writemem loc="d,2"><varref name="m"/><const name="&quot;rom.hex&quot;"/></writemem>
      <writemem loc="d,3"><const name="&quot;rom.hex&quot;"/><const name="&quot;/etc/x&quot;"/></writemem>
      <writemem loc="d,4"><cvtpackstring><const name="&quot;rom.hex&quot;"/></cvtpackstring></writemem>
      <writemem loc="d,5"><const name="&quot;/etc/x&quot;"><systemt loc="d,6"/></const></writemem>
      <systemt loc="d,7,1"/><systemt loc="d,7,9"/><systemt/>
    </netlist><files><file id="d" filename="a.sv"/><file id="e" filename="&lt;built-in&gt;"/></files></x>"""
    problems, read = problems_in_xml(io.StringIO(xml))  # the file names come last here
    assert [p.split(" ")[0] + p.split(" ")[1] for p in problems] == [
        "a.sv:1:$writemem", "a.sv:2:$writemem", "a.sv:4:$writemem", "a.sv:5:$writemem", "a.sv:6:$system",
        "a.sv:7:$system", "?:$system"]
    assert read == ["a.sv"]


# Stands in for Verilator: writes the XML of a design that reads the files given to it.
FAKE_VERILATOR = """
import re, sys
args = sys.argv[1:]
mdir, sources = args[args.index("--Mdir") + 1], [a for a in args if a.endswith((".sv", ".v"))]
if "-E" in args:
    for s in sources:
        print(f'`line 1 "{s}" 1')
    sys.exit()
sources += re.findall('"(.*)"', open(sources[0]).read())
with open(f"{mdir}/Vtop.xml", "w") as f:
    f.write("<verilator_xml><files>")
    f.writelines(f'<file id="{i}" filename="{s}"/>' for i, s in enumerate(sources))
    f.write("</files><netlist>" + '<assign loc="0,1,1,1,2"><const name="8&apos;h1"/></assign>' * NODES)
    f.write("<systemt loc='1,9,1,9,2'/></netlist></verilator_xml>")
"""


def _with_fake_verilator(monkeypatch, tmp_path, code):
    script = tmp_path / "fake_verilator.py"
    script.write_text(code)
    monkeypatch.setattr(hdl_guard, "without_network", lambda cmd: [
        *cmd[:cmd.index("verilator")], sys.executable, str(script), *cmd[cmd.index("verilator") + 1:]])
    monkeypatch.setattr(hdl_guard, "verilator_jail", lambda cmd, ro, rw: cmd)
    (tmp_path / "rtl").mkdir()
    (tmp_path / "tb").mkdir()


def test_a_design_is_checked_beside_the_server_in_small_pieces(monkeypatch, tmp_path):
    _with_fake_verilator(monkeypatch, tmp_path, FAKE_VERILATOR.replace("NODES", "5000"))
    (tmp_path / "rtl/m0.v").write_text("module m0; endmodule")
    threads, pieces = [], []
    check = hdl_guard.check_hdl_source

    class Parser(hdl_guard.ET.XMLParser):
        def feed(self, data):
            threads.append(threading.current_thread())
            pieces.append(len(data))
            super().feed(data)

    def checked(rel, source):
        threads.append(threading.current_thread())
        check(rel, source)

    monkeypatch.setattr(hdl_guard, "ET", SimpleNamespace(XMLParser=Parser, ParseError=hdl_guard.ET.ParseError))
    monkeypatch.setattr(hdl_guard, "check_hdl_source", checked)
    problems = asyncio.run(check_design(tmp_path, tmp_path / "tb", [tmp_path / "rtl/m0.v"]))
    assert len(problems) == 1 and "m0.v:9: $system" in problems[0]
    assert threading.main_thread() not in threads
    assert len(pieces) > 3 and max(pieces) <= 64 * 1024  # Python's lock is given up between them


def test_a_cancelled_check_leaves_nothing_running(monkeypatch, tmp_path):
    """Neither Verilator nor the thread: the next run gets the slot as soon as this one ends."""
    pid_file = tmp_path / "pid"
    slow = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    _with_fake_verilator(monkeypatch, tmp_path, slow)
    (tmp_path / "rtl/m0.v").write_text("module m0; endmodule")

    async def cancel_when(ready):
        run = asyncio.create_task(check_design(tmp_path, tmp_path / "tb", [tmp_path / "rtl/m0.v"]))
        while not ready():
            assert not run.done()
            await asyncio.sleep(0.01)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

    asyncio.run(cancel_when(lambda: pid_file.exists() and pid_file.read_text()))
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)

    (tmp_path / "fake_verilator.py").write_text(FAKE_VERILATOR.replace("NODES", "5000"))
    state = []

    def slow_check(what, stop):
        state.append("started")
        stopped = stop.wait(20)
        state.append((stopped, not isinstance(what, bytes) and Path(what.name).exists()))  # its directory is still there
        raise InterruptedError

    monkeypatch.setattr(hdl_guard, "problems_in_xml", slow_check)
    asyncio.run(cancel_when(lambda: state))
    assert state == ["started", (True, True)]
    state.clear()
    monkeypatch.setattr(hdl_guard, "problems_in_text", slow_check)
    asyncio.run(cancel_when(lambda: state))
    assert state == ["started", (True, False)]


def test_a_check_told_to_stop_stops():
    stop = threading.Event()
    stop.set()
    with pytest.raises(InterruptedError):
        problems_in_xml(io.StringIO("<x/>"), stop)


def test_a_file_read_under_two_names_counts_once(monkeypatch, tmp_path):
    _with_fake_verilator(monkeypatch, tmp_path, FAKE_VERILATOR.replace("NODES", "0").replace(
        "open(sources[0]).read())", "open(sources[0]).read()) + ['../rtl/m.sv']"))
    monkeypatch.setattr(hdl_guard, "MAX_DESIGN_BYTES", 1000)
    (tmp_path / "rtl/m.sv").write_text("// " + "x" * 700)
    (problem,) = _check(tmp_path, tmp_path / "tb")
    assert "$system" in problem


def test_a_design_that_is_too_large_is_refused_before_it_is_parsed(monkeypatch, tmp_path):
    _with_fake_verilator(monkeypatch, tmp_path, "raise SystemExit('parsed')")
    monkeypatch.setattr(hdl_guard, "MAX_DESIGN_BYTES", 1000)
    for i in range(2):
        (tmp_path / f"rtl/m{i}.sv").write_text("// " + "x" * 600)
    (problem,) = _check(tmp_path, tmp_path / "tb")
    assert "too large to check" in problem and "2 files" in problem


def test_includes_count_for_the_size_of_a_design(monkeypatch, tmp_path):
    _with_fake_verilator(monkeypatch, tmp_path, FAKE_VERILATOR.replace("NODES", "0").replace(
        "open(sources[0]).read())", "open(sources[0]).read()) + ['../big.svh']"))
    monkeypatch.setattr(hdl_guard, "MAX_DESIGN_BYTES", 1000)
    (tmp_path / "rtl/m.sv").write_text("module m; endmodule")
    (tmp_path / "big.svh").write_text("// " + "x" * 990)
    problems = _check(tmp_path, tmp_path / "tb")
    assert any("was not checked" in p for p in problems), problems


@pytest.mark.parametrize("code,why", [
    ("import sys; sys.stderr.write('%Error: ' + 'x' * 3_000_000 + '\\nlast line\\n'); sys.exit(1)", "last line"),
    (FAKE_VERILATOR.replace("NODES", "0").replace("</netlist>", ""), "cannot be read"),
    (FAKE_VERILATOR.replace("NODES", "40"), "its parsed form has more than"),
    ("print('x' * 3_000_000)", "macros put in, it has more than"),
])
def test_a_parse_without_a_usable_answer_refuses_the_design(monkeypatch, tmp_path, code, why):
    _with_fake_verilator(monkeypatch, tmp_path, code)
    monkeypatch.setattr(hdl_guard, "MAX_XML_BYTES", 2000)
    monkeypatch.setattr(hdl_guard, "MAX_TEXT_BYTES", 2000)
    (tmp_path / "rtl/m.sv").write_text("module m; endmodule")
    (problem,) = _check(tmp_path, tmp_path / "tb")
    assert why in problem and len(problem) < 9000


def test_check_design_with_no_sources_is_a_problem(tmp_path):
    problems = asyncio.run(check_design(tmp_path, tmp_path, []))
    assert len(problems) == 1 and "No RTL source files" in problems[0]


def test_guard_is_wired_into_the_simulator():
    import inspect

    from app.adapters import verilator_sim

    assert "check_design" in inspect.getsource(verilator_sim.VerilatorSimAdapter._run)
    assert hdl_guard.PARSE_TIMEOUT_S <= 120


# --- What lint, the guard and the simulation read: rtl/ with its directories, and bsc's rtl_gen/*.v ---


def _files(tmp_path, *names):
    for rel in names:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")


MIXED = ("rtl/b.sv", "rtl/a.v", "rtl/inc.vh", "rtl/sub/deep.sv", "rtl/sub.sv", "rtl/sub-1/x.sv", "rtl/sub/.old/x.sv",
         "rtl_gen/mkGCD.v", "rtl_gen/notes.txt", "rtl_gen/x.sv", "rtl_gen/sub/y.v", "tb/test.v", "rtl/.hidden.v", "rtl_gen/.x.v")


def test_sim_sources_take_sv_and_v_and_bsc_output(tmp_path):
    from app.adapters.verilator_sim import sim_sources

    _files(tmp_path, *MIXED)
    got = [p.relative_to(tmp_path).as_posix() for p in sim_sources(tmp_path / "tb")]
    assert got == ["rtl/b.sv", "rtl/sub-1/x.sv", "rtl/sub.sv", "rtl/sub/deep.sv", "rtl/a.v", "rtl_gen/mkGCD.v"]


def test_lint_and_the_simulation_read_the_same_files(tmp_path, monkeypatch):
    from app.adapters.verilator_sim import sim_sources

    _files(tmp_path, *MIXED)
    seen = _capture_sim_cmd(tmp_path, monkeypatch, None)
    rel = [Path(p).relative_to(tmp_path.resolve()).as_posix() for p in seen["sources"]]
    cmd = _lint_cmd(tmp_path, monkeypatch, {})
    linted = [a for a in cmd if a.startswith("rtl/")]
    assert linted and rel == [*linted, "rtl_gen/mkGCD.v", "rtl_gen/mkQ.v"]
    assert [p.relative_to(tmp_path).as_posix() for p in sim_sources(tmp_path / "tb")] == rel

    # And `include looks in the same places, in the same order, in the check too.
    ws = tmp_path.resolve()
    assert [a for a in cmd if "incdir" in a] == ["+incdir+rtl", "+incdir+."]
    assert seen["include_dirs"] == [ws / "rtl", ws]


def test_include_dirs_stay_in_the_workspace(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    _files(ws, "p/rtl/a.sv")
    assert include_dirs(ws, ws / "p") == [ws / "p/rtl", ws / "p"]
    assert [a for a in _lint_cmd(ws, monkeypatch, {"rtl_dir": "p/rtl"}) if "incdir" in a] == ["+incdir+p/rtl", "+incdir+p"]
    assert include_dirs(ws, tmp_path) == []  # of a testbench that is the workspace itself
    (tmp_path / "outside").mkdir()
    (ws / "rtl").symlink_to(tmp_path / "outside")
    assert include_dirs(ws, ws) == [ws]


@pytest.mark.parametrize(("params", "project"), [
    ({"rtl_dir": "p/rtl"}, "p"), ({"rtl_dir": "p/rtl/ip"}, "p"), ({"files": ["p/rtl/a.sv"]}, "p"),
    ({"files": ["p/rtl/a.sv", "p/rtl/ip/rtl/b.sv"]}, "p"), ({"files": ["p/rtl/a.sv", "rtl/top.sv"]}, "."),
    ({"files": ["rtl/top.sv"], "rtl_dir": "p/rtl"}, "."), ({"files": ["q/x.sv"]}, "."), ({}, "."),
])
def test_lint_finds_the_headers_of_the_files_it_reads(tmp_path, monkeypatch, params, project):
    _files(tmp_path, "rtl/top.sv", "p/rtl/a.sv", "p/rtl/ip/rtl/b.sv", "q/x.sv")
    rtl = "rtl" if project == "." else f"{project}/rtl"
    assert [a for a in _lint_cmd(tmp_path, monkeypatch, params) if "incdir" in a] == [f"+incdir+{rtl}", f"+incdir+{project}"]


def test_an_rtl_directory_that_is_a_link(tmp_path, monkeypatch):
    """Inside the workspace it is as any other, for lint, the simulation and a run by hand;
    nothing outside it is read."""
    ws = tmp_path / "ws"
    _files(ws, "hw/top.sv", "hw/ip/b.sv", "tb/x")
    (ws / "rtl").symlink_to("hw")
    cmd = _lint_cmd(ws, monkeypatch, {})
    assert [a for a in cmd if a.endswith(".sv")] == ["hw/ip/b.sv", "hw/top.sv"] and "+incdir+hw" in cmd
    seen = _capture_sim_cmd(ws, monkeypatch, None, top="hw/top.sv")
    assert seen["sources"][:2] == [str(ws / "hw/ip/b.sv"), str(ws / "hw/top.sv")]
    assert _by_hand(ws)[0] == [Path(p) for p in seen["sources"]]

    def refusal():
        seen = _capture_sim_cmd(ws, monkeypatch, None, top="hw/top.sv")
        return "sources" not in seen and "outside the workspace, or links to there" in seen["out"][-1].summary and (
            "secret" not in seen["out"][-1].summary)

    # Lint finds the headers of a project whose rtl/ is a link, under the name it was given.
    _files(ws, "p/hw/a.sv")
    (ws / "p/rtl").symlink_to("hw")
    for params in ({"rtl_dir": "p/rtl"}, {"files": ["p/rtl/a.sv"]}):
        assert [a for a in _lint_cmd(ws, monkeypatch, params) if "incdir" in a] == ["+incdir+p/hw", "+incdir+p"]
    (ws / "far/away").mkdir(parents=True)
    (ws / "away").symlink_to("far/away")  # "away/../../hw" is hw, but not by its text
    assert "+incdir+hw" in _lint_cmd(ws, monkeypatch, {"files": ["away/../../hw/top.sv"]})

    _files(tmp_path, "outside/ip/secret.sv")
    (ws / "hw/one.sv").symlink_to(tmp_path / "outside/ip/secret.sv")
    assert refusal()
    (ws / "hw/one.sv").unlink()
    assert not refusal()
    # A directory elsewhere is not even listed.
    (ws / "rtl").unlink()
    (ws / "rtl").symlink_to(tmp_path / "outside")
    monkeypatch.setattr("app.adapters.verilator_sim.sim_sources", lambda _tb: pytest.fail("listed"))
    assert refusal()


def _by_hand(ws):
    """(files, include directories) of the workspace's Makefile in ws/tb."""
    text = (REPO / "workspace" / "tb" / "Makefile").read_text()
    (ws / "tb/Makefile").write_text("\n".join(ln for ln in text.splitlines() if not ln.startswith("include "))
                                    + "\nshow:\n\t$(info $(VERILOG_SOURCES))$(info $(VERILOG_INCLUDE_DIRS))@:\n")
    out = subprocess.run(["make", "-s", "-C", str(ws / "tb"), "show"], capture_output=True, text=True, check=True)
    return [[Path(p).resolve() for p in line.split()] for line in out.stdout.splitlines()]


def test_a_run_by_hand_reads_the_same_files(tmp_path):
    """The adapter gives make its own list, but a run by hand uses the Makefile's: keep the two
    in step, and keep the library lines the adapter relies on."""
    from app.adapters.verilator_sim import sim_sources

    text = (REPO / "workspace" / "tb" / "Makefile").read_text()
    live = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert "EXTRA_ARGS += -y $(BSC_VERILOG_LIB)" in live
    assert any(ln.startswith("EXTRA_ARGS += --assert ") for ln in live)

    ws = tmp_path / "it's(1)"  # no name for a shell
    _files(ws, *MIXED)
    files, dirs = _by_hand(ws)
    assert files == [p.resolve() for p in sim_sources(ws / "tb")]
    assert dirs == include_dirs(ws.resolve(), ws.resolve())


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
@pytest.mark.parametrize("include", ["cfg.svh", "rtl/cfg.svh"])
def test_a_header_in_rtl_is_found_by_lint_and_by_the_check(tmp_path, include):
    from app.adapters.verilator_lint import VerilatorLintAdapter
    from app.adapters.verilator_sim import sim_sources

    _files(tmp_path, "tb/Makefile")
    (tmp_path / "rtl/ip").mkdir(parents=True)
    (tmp_path / "rtl/cfg.svh").write_text("`define WIDTH 4\n")
    # Each tool's own directory comes later: this one would make the two disagree.
    (tmp_path / "tb/cfg.svh").write_text("`define WIDTH 5 nonsense\n")
    body = "module {}(input logic [`WIDTH-1:0] i, output logic [3:0] o);\n  {}\nendmodule\n"
    (tmp_path / "rtl/top.sv").write_text(f'`include "{include}"\n' + body.format("top", "leaf u_leaf (.i, .o);"))
    (tmp_path / "rtl/ip/leaf.sv").write_text(f'`include "{include}"\n' + body.format("leaf", "assign o = i;"))

    async def go():
        lint = [x async for x in VerilatorLintAdapter().run("r1", str(tmp_path), {})][-1]
        return lint, await check_design(tmp_path, tmp_path / "tb", sim_sources(tmp_path / "tb"), None,
                                        include_dirs(tmp_path, tmp_path))

    lint, problems = asyncio.run(go())
    assert (lint.status, problems) == ("passed", []), lint


def test_a_macro_in_the_makefile_is_refused(tmp_path):
    """The design is put together before make runs: it would be built without the macro."""
    from app.adapters.verilator_sim import _defines_of

    makefile = tmp_path / "Makefile"
    for text, found in (("EXTRA_ARGS += --trace -DWIDTH=8", "-DWIDTH"), ("COMPILE_ARGS = +define+A+B", "+define+A"),
                        ("X = -D FOO", "-D FOO"), ('EXTRA_ARGS += -CFLAGS "-O2 -DFOO"', ""), ("# -DFOO", ""),
                        ("A = --Debug x-DFOO", ""), ("export CXXFLAGS += -O2 \\\n  -DFOO", ""),
                        ("CPPFLAGS=-DFOO\nEXTRA_ARGS += \\\n  -DBAR", "-DBAR"), ((REPO / "workspace/tb/Makefile").read_text(), "")):
        makefile.write_text(f"SIM = verilator\n{text}\n")
        assert _defines_of(makefile) == found, text


def test_unsafe_for_make():
    from app.adapters.verilator_sim import unsafe_for_make

    ok = [Path("/app/workspace/tb/../rtl/a_b-c.v"), Path("/opt/bsc/lib/Verilog"), Path("x+y.sv")]
    bad = [Path("/w/rtl/a b.v"), Path("/w/rtl/$(shell id).v"), Path("/w/rtl/a#.v"), Path("/w/rtl/a'.v")]
    assert unsafe_for_make(ok) == []
    assert unsafe_for_make(ok + bad) == [str(p) for p in bad]


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_check_design_searches_lib_dirs_and_refuses_an_untrusted_one(tmp_path):
    ws, tb = _workspace(tmp_path, "Lib0 u_lib ();")
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "Lib0.v").write_text("module Lib0; endmodule\n")
    # Without the library the module is missing: the design does not parse.
    assert "does not parse" in _check(ws, tb)[0]
    # With it, the module is found, and read from outside the workspace: refused, since
    # only bsc's own library directory is trusted.
    sources = _rtl(ws)
    problems = asyncio.run(check_design(ws, tb, sources, [lib]))
    assert any("outside the workspace" in p and "Lib0.v" in p for p in problems), problems


def _capture_sim_cmd(tmp_path, monkeypatch, lib, extra=(), top="rtl/top.sv"):
    from app.adapters import verilator_sim

    (tmp_path / "tb").mkdir(exist_ok=True)
    (tmp_path / "tb" / "Makefile").write_text("")
    for rel in (top, "rtl_gen/mkQ.v", "rtl_gen/.planted.v", *extra):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    seen = {}

    async def guard(ws, tb, sources, lib_dirs=None, include_dirs=None, checked=None):
        seen["checked"] = checked
        seen["sources"] = [str(p) for p in sources]
        seen["include_dirs"] = include_dirs
        seen["lib_dirs"] = lib_dirs
        return []

    async def spawn(self, stage, cmd, build, lib, cached):
        seen["cmd"] = cmd
        raise FileNotFoundError("make")

    monkeypatch.setattr(verilator_sim, "bsc_verilog_lib", lambda: lib)
    monkeypatch.setattr(verilator_sim, "check_design", guard)
    monkeypatch.setattr(verilator_sim.VerilatorSimAdapter, "_spawn_process", spawn)

    async def go():
        return [x async for x in verilator_sim.VerilatorSimAdapter().run("r1", str(tmp_path), {})]

    seen["out"] = asyncio.run(go())
    return seen


def test_sim_builds_exactly_what_the_guard_checked(tmp_path, monkeypatch):
    lib = Path("/opt/bsc/lib/Verilog")
    from app.adapters.verilator_sim import BSC_WARNINGS_OFF, SIM_TMPFILE

    seen = _capture_sim_cmd(tmp_path, monkeypatch, lib)
    ws = tmp_path.resolve()
    assert seen["sources"] == [str(ws / "rtl/top.sv"), str(ws / "rtl_gen/mkQ.v")]  # no dot file
    assert seen["lib_dirs"] == [lib]
    # Next to it only the app's own files, which hold no RTL.
    design, run_dir = seen["checked"].parent, seen["checked"].parents[1]
    assert f"VERILOG_SOURCES={design}/{BSC_WARNINGS_OFF.name} {seen['checked']} {design}/{SIM_TMPFILE.name}" in seen["cmd"]
    assert "VERILOG_INCLUDE_DIRS=" in seen["cmd"]
    # In the directory of this run, where no other tool can write, and which is gone after it.
    assert run_dir.parent == ws / "build/sim" and not run_dir.exists()
    rules = [ln for ln in BSC_WARNINGS_OFF.read_text().splitlines() if ln and not ln.startswith("//")]
    assert rules[0] == "`verilator_config"
    rules.remove('coverage_off -file "/*/lib/Verilog/*.v"')  # bsc's library only, not its output
    assert all(re.fullmatch(r'lint_off (-rule [A-Z]+ )?-file "(/\*/|(?=rtl_gen))(rtl_gen|lib/Verilog)/\*\.v"', ln)
               for ln in rules[1:])
    assert f"BSC_VERILOG_LIB={lib}" in seen["cmd"]
    assert f"SIM_BUILD={run_dir}/sim_build" in seen["cmd"] and seen["cmd"][-1] == f"{run_dir}/sim_build/Vtop"


def test_sim_without_bsc_passes_no_library(tmp_path, monkeypatch):
    seen = _capture_sim_cmd(tmp_path, monkeypatch, None)
    assert seen["lib_dirs"] is None
    assert not any(a.startswith("BSC_VERILOG_LIB") for a in seen["cmd"])


@pytest.mark.parametrize("ccache", ["/usr/bin/ccache", None])
def test_the_two_steps_of_a_simulation_reach_only_what_they_need(monkeypatch, tmp_path, ccache):
    from app.adapters import verilator_sim
    from app.services.testbench import Stage

    calls = []

    async def spawn(cmd, **kw):
        calls.append((cmd, kw))

    stage, lib = Stage(tmp_path / "ws/build/sim/r-1"), Path("/opt/bsc/lib/Verilog")
    monkeypatch.setenv("SOME_API_KEY", "secret")
    monkeypatch.setenv("CCACHE_DIR", str(tmp_path / "cc"))
    monkeypatch.setattr(verilator_sim, "without_network", lambda c: ["unshare", *c])
    monkeypatch.setattr(verilator_sim, "spawn_contained", spawn)
    monkeypatch.setattr(verilator_sim, "verilator_files", lambda: [Path("/usr"), Path("/opt/verilator")])
    monkeypatch.setattr(verilator_sim.shutil, "which", lambda name, path=None: ccache)
    monkeypatch.setenv("PYTHONPATH", ".")
    for build, cached in ((True, True), (False, True), (True, False)):
        asyncio.run(verilator_sim.VerilatorSimAdapter()._spawn_process(stage, ["make", "-C", "tb"], build, lib, cached))

    def reach(cmd):
        assert cmd[0] == "unshare" and cmd[3] == landlock_exec.__file__
        jail, inner = cmd[4:cmd.index("--")], cmd[cmd.index("--") + 1:]
        assert inner == ["make", "-C", "tb"]
        return {flag: {p for f, p in zip(jail[::2], jail[1::2]) if f == flag} for flag in ("--ro", "--rw", "--cache")}

    (build_cmd, build_kw), (run_cmd, run_kw), (unchecked_cmd, unchecked_kw) = calls
    tools = {"/usr", "/opt/verilator", sys.prefix, sys.base_prefix}
    own = {str(stage.tb), str(stage.tmp), "/dev/null"}
    assert reach(build_cmd) == {"--ro": tools | {str(stage.design), str(lib)}, "--rw": own | {str(stage.build)},
                                "--cache": {str(tmp_path / "cc")} if ccache else set()}
    # The simulation can change neither its program nor the cache that the next build takes from.
    assert reach(run_cmd) == {"--ro": tools | {str(stage.design), str(stage.build)}, "--rw": own, "--cache": set()}
    # In the environment, so a Makefile's own `EXTRA_ARGS +=` adds to it; on make's command line
    # it would replace the Makefile's.
    env = {k: v for k, v in sandbox.tool_env().items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    env |= {"EXTRA_ARGS": "--assert", "HOME": str(stage.tmp), "TMPDIR": str(stage.tmp), "PWD": str(stage.tb),
            "PATH": f"{stage.design}/bin{os.pathsep}{env['PATH']}"}
    cache = {"OBJCACHE": "ccache", "CCACHE_MAXSIZE": "500M", "CCACHE_DIR": str(tmp_path / "cc"),
             "CCACHE_TEMPDIR": str(tmp_path / "cc/tmp"), "CCACHE_BASEDIR": str(stage.run_dir)} if ccache else {}
    assert build_kw["env"] == env | {"PYTHONSAFEPATH": "1"} | cache  # and still no secrets
    assert run_kw["env"] == env
    # Python that nobody checked does not get near the cache that other runs trust.
    assert reach(unchecked_cmd) == reach(build_cmd) | {"--cache": set()}
    assert unchecked_kw["env"] == env | {"PYTHONSAFEPATH": "1"}


def test_sim_refuses_a_source_name_make_would_split(tmp_path, monkeypatch):
    seen = _capture_sim_cmd(tmp_path, monkeypatch, None, extra=("rtl/two words.v",))
    assert "sources" not in seen and "cmd" not in seen  # neither the guard nor make ran
    res = seen["out"][-1]
    assert res.status == "failed" and "two words.v" in res.summary


def _lint_cmd(tmp_path, monkeypatch, params):
    from app.adapters import verilator_lint

    seen = {}

    async def spawn(cmd, **kw):
        seen["cmd"] = cmd
        raise FileNotFoundError("verilator")

    monkeypatch.setattr(verilator_lint, "bsc_verilog_lib", lambda: Path("/opt/bsc/lib/Verilog"))
    monkeypatch.setattr(verilator_lint, "without_network", lambda c, cap: c)
    monkeypatch.setattr(verilator_lint, "verilator_jail", lambda c, ro, rw: c)
    monkeypatch.setattr(verilator_lint, "spawn_contained", spawn)

    async def go():
        return [x async for x in verilator_lint.VerilatorLintAdapter().run("r1", str(tmp_path), params)]

    asyncio.run(go())
    return seen["cmd"]


@pytest.mark.parametrize("line, no_memory", [
    ("terminate called after throwing an instance of 'std::bad_alloc'", True),
    ("terminate called after throwing an instance of 'St9bad_alloc'", True),  # no memory even for the name
    ("%Error: Verilator threw signal 9. Suggest trying --debug --gdbbt", True),
    ("%Error: Verilator aborted. Suggest trying --debug --gdbbt", False),  # any other end
    ("    1 | // terminate called after throwing an instance of 'std::bad_alloc'", False)])
def test_how_verilator_says_that_it_has_no_memory(line, no_memory):
    assert bool(hdl_guard.NO_MEMORY_RE.search(f"%Warning-X: a\n{line}\n")) is no_memory


def test_a_verilator_that_was_ended_did_not_reach_its_cap():
    assert hdl_guard.than("%Error: Verilator threw signal 9. Suggest", 512 * 2**20) == "memory than this server has"
    assert hdl_guard.than("terminate called after throwing an instance of 'std::bad_alloc'", 512 * 2**20) == "than 512 MB"


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_a_design_that_takes_too_much_memory_is_said_to(tmp_path, monkeypatch):
    from app.adapters import verilator_lint

    ws, tb = _workspace(tmp_path)
    (ws / "rtl/huge.sv").write_text("""module leaf_ #(parameter N = 0) (input logic [63:0] a, output logic [63:0] b);
        assign b = a * 64'(N); endmodule
        module huge(input logic [63:0] a, output logic [63:0] q [0:299][0:299]);
        for (genvar i = 0; i < 300; i++) begin : g for (genvar j = 0; j < 300; j++) begin : h
            leaf_ #(.N(i * 300 + j)) u(.a, .b(q[i][j])); end end endmodule""")
    monkeypatch.setattr(hdl_guard, "PARSE_MEMORY_BYTES", 128 * 2**20)
    monkeypatch.setattr(verilator_lint, "MEMORY_CAP_BYTES", 128 * 2**20)
    (problem,) = _check(ws, tb)
    assert "too large to check: Verilator needs more than 128 MB" in problem

    async def lint():
        return [x async for x in verilator_lint.VerilatorLintAdapter().run("r1", str(ws), {})][-1]

    res = asyncio.run(lint())
    assert res.status == "failed" and res.summary.startswith("Lint did not finish: the design needs more than 128 MB")
    assert res.summary in [d.message for d in res.diagnostics]


def test_lint_searches_rtl_gen_and_bsc_library(tmp_path, monkeypatch):
    from app.adapters.verilator_sim import BSC_WARNINGS_OFF

    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "top.sv").write_text("module top; endmodule\n")
    flags = ["verilator", "--lint-only", "-Wall", "--sv", "--timing", "+incdir+rtl", "+incdir+."]
    lib = ["-y", "/opt/bsc/lib/Verilog", str(BSC_WARNINGS_OFF)]  # the warning settings before the files
    assert _lint_cmd(tmp_path, monkeypatch, {}) == [*flags, *lib, "rtl/top.sv"]
    (tmp_path / "rtl_gen").mkdir()
    (tmp_path / "rtl_gen" / "mkQ.v").write_text("module mkQ; endmodule\n")
    assert _lint_cmd(tmp_path, monkeypatch, {}) == [*flags, "-y", "rtl_gen", *lib, "rtl/top.sv"]
    assert _lint_cmd(tmp_path, monkeypatch, {"files": ["rtl_gen/mkQ.v"]})[-1] == "rtl_gen/mkQ.v"


def test_lint_does_not_search_a_linked_rtl_gen(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "rtl").mkdir(parents=True)
    (ws / "rtl" / "top.sv").write_text("module top; endmodule\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (ws / "rtl_gen").symlink_to(outside)
    assert "rtl_gen" not in _lint_cmd(ws, monkeypatch, {})


def test_lint_of_a_directory_resolves_links_as_a_list_of_files_does(tmp_path, monkeypatch):
    """The name decides which warnings are switched off as bsc's."""
    ws = tmp_path / "ws"
    for d in ("rtl", "rtl_gen"):
        (ws / d).mkdir(parents=True)
    (ws / "rtl/hand.v").write_text("module hand; endmodule\n")
    (ws / "rtl_gen/mkQ.v").write_text("module mkQ; endmodule\n")
    (ws / "rtl_gen/hand.v").symlink_to("../rtl/hand.v")
    (ws / "rtl/mkQ.v").symlink_to("../rtl_gen/mkQ.v")
    for rtl_dir in ("rtl", "rtl_gen", "."):  # each file once
        cmd = _lint_cmd(ws, monkeypatch, {"rtl_dir": rtl_dir})
        assert [a for a in cmd if a.endswith(".v")] == ["rtl/hand.v", "rtl_gen/mkQ.v"], rtl_dir
    (tmp_path / "host.v").write_text("a file of the host\n")
    (ws / "rtl/out.v").symlink_to(tmp_path / "host.v")
    with pytest.raises(KeyError):  # Verilator was not started
        _lint_cmd(ws, monkeypatch, {})


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
@pytest.mark.parametrize(("directory", "status"), [
    ("rtl_gen", "passed"),  # bsc's output
    ("rtl", "failed"),
    ("rtl/ip/rtl_gen", "failed"),  # only named like bsc's
    ("rtl/lib/Verilog", "failed"),
    ("my_rtl_gen", "failed"),
])
def test_lint_switches_warnings_off_for_bsc_output_only(tmp_path, directory, status):
    from app.adapters.verilator_lint import VerilatorLintAdapter

    name = f"{directory}/a.v"
    (tmp_path / directory).mkdir(parents=True)
    (tmp_path / name).write_text("module a(input wire i, output wire o);\n  wire extra;\n  assign o = i;\nendmodule\n")

    async def go():
        params = {"rtl_dir": directory.split("/")[0]}
        return [x async for x in VerilatorLintAdapter().run("r1", str(tmp_path), params)]

    res = asyncio.run(go())[-1]
    assert (res.status, [(d.file, d.line) for d in res.diagnostics]) == (status, [(name, 2)] if status == "failed" else [])


def test_bsc_verilog_lib(tmp_path, monkeypatch):
    monkeypatch.setattr(hdl_guard, "bsc_home", lambda: None)
    assert hdl_guard.bsc_verilog_lib() is None
    monkeypatch.setattr(hdl_guard, "bsc_home", lambda: tmp_path)
    assert hdl_guard.bsc_verilog_lib() is None  # no lib/Verilog
    (tmp_path / "lib" / "Verilog").mkdir(parents=True)
    assert hdl_guard.bsc_verilog_lib() == tmp_path / "lib" / "Verilog"
