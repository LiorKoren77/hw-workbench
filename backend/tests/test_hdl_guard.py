"""The sim-time design guard (app.services.hdl_guard): checks RTL as Verilator parses it."""

import asyncio
import io
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import hdl_guard, sandbox
from app.services.hdl_guard import (
    _const_text,
    _safe_relative,
    check_design,
    problems_in_xml,
)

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
    </module></netlist></verilator_xml>"""
    problems, read = problems_in_xml(io.StringIO(xml))
    assert read == ["rtl/top.sv"]
    text = "\n".join(problems)
    assert "rtl/top.sv:5: $system" in text
    assert "rtl/top.sv:6: $c" in text
    assert "rtl/top.sv:7:" in text and "/etc/passwd" in text
    assert "rtl/top.sv:8:" not in text  # a relative literal is fine
    assert "rtl/top.sv:9:" in text and "not a constant" in text
    assert "rtl/top.sv:10:" not in text  # $dumpvars(0)
    assert "rtl/top.sv:11:" in text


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
    ws = tmp_path / "ws"
    shutil.copytree(REPO / "workspace" / "rtl", ws / "rtl", ignore=shutil.ignore_patterns("functions"))
    (ws / "tb").mkdir()
    if top_body:
        top = ws / "rtl" / "soc_top.sv"
        top.write_text(top.read_text().replace("endmodule", top_body + "\nendmodule", 1))
    return ws, ws / "tb"


def _check(ws: Path, tb: Path) -> list[str]:
    return asyncio.run(check_design(ws, tb, sorted((ws / "rtl").glob("*.sv"))))


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_check_design_passes_the_workspace_rtl(tmp_path):
    ws, tb = _workspace(tmp_path)
    assert _check(ws, tb) == []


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


@needs_verilator
@pytest.mark.skipif(not _sandbox_usable(), reason="no network sandbox here")
def test_check_design_refuses_a_design_that_does_not_parse(tmp_path):
    ws, tb = _workspace(tmp_path, "this is not verilog;")
    problems = _check(ws, tb)
    assert problems and "does not parse" in problems[0]


def test_problems_in_xml_reads_a_file_node_by_its_first_argument_only():
    xml = """<x><netlist>
      <readmem loc="d,1"/>
      <readmem loc="d,2"><varref name="m"/><const name="&quot;rom.hex&quot;"/></readmem>
      <readmem loc="d,3"><const name="&quot;rom.hex&quot;"/><const name="&quot;/etc/x&quot;"/></readmem>
      <readmem loc="d,4"><cvtpackstring><const name="&quot;rom.hex&quot;"/></cvtpackstring></readmem>
      <writemem loc="d,5"><const name="&quot;/etc/x&quot;"><systemt loc="d,6"/></const></writemem>
      <systemt loc="d,7,1"/><systemt loc="d,7,9"/><systemt/>
    </netlist><files><file id="d" filename="a.sv"/><file id="e" filename="&lt;built-in&gt;"/></files></x>"""
    problems, read = problems_in_xml(io.StringIO(xml))  # the file names come last here
    assert [p.split(" ")[0] + p.split(" ")[1] for p in problems] == [
        "a.sv:1:$readmem", "a.sv:2:$readmem", "a.sv:4:$readmem", "a.sv:5:$writemem", "a.sv:6:$system",
        "a.sv:7:$system", "?:$system"]
    assert read == ["a.sv"]


# Stands in for Verilator: writes the XML of a design that reads the files given to it.
FAKE_VERILATOR = """
import sys
args = sys.argv[1:]
mdir, sources = args[args.index("--Mdir") + 1], [a for a in args if a.endswith((".sv", ".v"))]
with open(f"{mdir}/Vtop.xml", "w") as f:
    f.write("<verilator_xml><files>")
    f.writelines(f'<file id="{i}" filename="{s}"/>' for i, s in enumerate(sources))
    f.write("</files><netlist>" + '<assign loc="0,1,1,1,2"><const name="8&apos;h1"/></assign>' * NODES)
    f.write("<systemt loc='0,9,1,9,2'/></netlist></verilator_xml>")
"""


def _with_fake_verilator(monkeypatch, tmp_path, code):
    script = tmp_path / "fake_verilator.py"
    script.write_text(code)
    monkeypatch.setattr(hdl_guard, "without_network", lambda cmd: [sys.executable, str(script), *cmd[1:]])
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

    def slow_check(xml, stop):
        state.append("started")
        stopped = stop.wait(20)
        state.append((stopped, Path(xml.name).exists()))  # its directory is still there
        raise InterruptedError

    monkeypatch.setattr(hdl_guard, "problems_in_xml", slow_check)
    asyncio.run(cancel_when(lambda: state))
    assert state == ["started", (True, True)]


def test_a_check_told_to_stop_stops():
    stop = threading.Event()
    stop.set()
    with pytest.raises(InterruptedError):
        problems_in_xml(io.StringIO("<x/>"), stop)


def test_a_file_read_under_two_names_counts_once(monkeypatch, tmp_path):
    _with_fake_verilator(monkeypatch, tmp_path, FAKE_VERILATOR.replace("NODES", "0").replace(
        'if a.endswith((".sv", ".v"))]', 'if a.endswith((".sv", ".v"))] + ["../rtl/m.sv"]'))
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
        'if a.endswith((".sv", ".v"))]', 'if a.endswith((".sv", ".v"))] + ["../big.svh"]'))
    monkeypatch.setattr(hdl_guard, "MAX_DESIGN_BYTES", 1000)
    (tmp_path / "rtl/m.sv").write_text("module m; endmodule")
    (tmp_path / "big.svh").write_text("// " + "x" * 990)
    problems = _check(tmp_path, tmp_path / "tb")
    assert any("was not checked" in p for p in problems), problems


@pytest.mark.parametrize("code,why", [
    ("import sys; sys.stderr.write('%Error: ' + 'x' * 3_000_000 + '\\nlast line\\n'); sys.exit(1)", "last line"),
    (FAKE_VERILATOR.replace("NODES", "0").replace("</netlist>", ""), "cannot be read"),
    (FAKE_VERILATOR.replace("NODES", "40"), "too large to check"),
])
def test_a_parse_without_a_usable_answer_refuses_the_design(monkeypatch, tmp_path, code, why):
    _with_fake_verilator(monkeypatch, tmp_path, code)
    monkeypatch.setattr(hdl_guard, "MAX_XML_BYTES", 2000)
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


# --- What the simulator compiles: rtl/*.sv, rtl/*.v and bsc's rtl_gen/*.v ---


def test_sim_sources_take_sv_and_v_and_bsc_output(tmp_path):
    from app.adapters.verilator_sim import sim_sources

    for rel in ("rtl/b.sv", "rtl/a.v", "rtl/inc.vh", "rtl/sub/deep.sv", "rtl_gen/mkGCD.v",
                "rtl_gen/notes.txt", "rtl_gen/x.sv", "tb/test.v", "rtl/.hidden.v", "rtl_gen/.x.v"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    got = [p.relative_to(tmp_path).as_posix() for p in sim_sources(tmp_path / "tb")]
    assert got == ["rtl/b.sv", "rtl/a.v", "rtl_gen/mkGCD.v"]


def test_sim_sources_match_the_testbench_makefile():
    """The adapter gives make its own list, but a run by hand uses the Makefile's wildcard:
    keep the two in step, and keep the library lines the adapter relies on."""
    from app.adapters.verilator_sim import SIM_SOURCE_GLOBS

    text = (REPO / "workspace" / "tb" / "Makefile").read_text()
    live = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    sources = [ln for ln in live if re.match(r"VERILOG_SOURCES\b", ln)]
    assert sources == [
        "VERILOG_SOURCES += $(wildcard "
        + " ".join(f"$(CURDIR)/../{d}/{g}" for d, g in SIM_SOURCE_GLOBS) + ")"
    ]
    assert "EXTRA_ARGS += -y $(BSC_VERILOG_LIB)" in live
    assert any(ln.startswith("EXTRA_ARGS += --assert ") for ln in live)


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
    sources = sorted((ws / "rtl").glob("*.sv"))
    problems = asyncio.run(check_design(ws, tb, sources, [lib]))
    assert any("outside the workspace" in p and "Lib0.v" in p for p in problems), problems


def _capture_sim_cmd(tmp_path, monkeypatch, lib, extra=()):
    from app.adapters import verilator_sim

    (tmp_path / "tb").mkdir()
    (tmp_path / "tb" / "Makefile").write_text("")
    for rel in ("rtl/top.sv", "rtl_gen/mkQ.v", "rtl_gen/.planted.v", *extra):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    seen = {}

    async def guard(ws, tb, sources, lib_dirs=None):
        seen["sources"] = [str(p) for p in sources]
        seen["lib_dirs"] = lib_dirs
        return []

    async def spawn(self, cmd):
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
    from app.adapters.verilator_sim import BSC_WARNINGS_OFF

    seen = _capture_sim_cmd(tmp_path, monkeypatch, lib)
    ws = tmp_path.resolve()
    assert seen["sources"] == [str(ws / "rtl/top.sv"), str(ws / "rtl_gen/mkQ.v")]  # no dot file
    assert seen["lib_dirs"] == [lib]
    # Before them only the app's own warning settings, which hold no RTL.
    assert "VERILOG_SOURCES=" + " ".join([str(BSC_WARNINGS_OFF), *seen["sources"]]) in seen["cmd"]
    rules = [ln for ln in BSC_WARNINGS_OFF.read_text().splitlines() if ln and not ln.startswith("//")]
    assert rules[0] == "`verilator_config"
    assert all(re.fullmatch(r'lint_off (-rule [A-Z]+ )?-file "(/\*/|(?=rtl_gen))(rtl_gen|lib/Verilog)/\*\.v"', ln)
               for ln in rules[1:])
    assert f"BSC_VERILOG_LIB={lib}" in seen["cmd"]
    assert "SIM_BUILD=sim_build" in seen["cmd"]  # the directory that was emptied


def test_sim_without_bsc_passes_no_library(tmp_path, monkeypatch):
    seen = _capture_sim_cmd(tmp_path, monkeypatch, None)
    assert seen["lib_dirs"] is None
    assert not any(a.startswith("BSC_VERILOG_LIB") for a in seen["cmd"])


@pytest.mark.parametrize(("ccache", "cache"), [
    ("/usr/bin/ccache", {"OBJCACHE": "ccache", "CCACHE_MAXSIZE": "500M"}),
    (None, {}),
])
def test_sim_turns_assertions_on_through_the_environment(monkeypatch, ccache, cache):
    """In the environment, so a Makefile's own `EXTRA_ARGS +=` adds to it; on make's command
    line it would replace the Makefile's. ccache is used where it is installed."""
    from app.adapters import verilator_sim

    seen = {}

    async def spawn(cmd, **kw):
        seen.update(kw, cmd=cmd)

    monkeypatch.setenv("SOME_API_KEY", "secret")
    monkeypatch.setattr(verilator_sim, "without_network", lambda c: c)
    monkeypatch.setattr(verilator_sim, "spawn_contained", spawn)
    monkeypatch.setattr(verilator_sim.shutil, "which", lambda name, path=None: ccache)
    asyncio.run(verilator_sim.VerilatorSimAdapter()._spawn_process(["make", "-C", "tb"]))
    assert seen["cmd"] == ["make", "-C", "tb"]
    assert seen["env"] == {**sandbox.tool_env(), "EXTRA_ARGS": "--assert"} | cache  # and still no secrets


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
    monkeypatch.setattr(verilator_lint, "without_network", lambda c: c)
    monkeypatch.setattr(verilator_lint, "spawn_contained", spawn)

    async def go():
        return [x async for x in verilator_lint.VerilatorLintAdapter().run("r1", str(tmp_path), params)]

    asyncio.run(go())
    return seen["cmd"]


def test_lint_searches_rtl_gen_and_bsc_library(tmp_path, monkeypatch):
    from app.adapters.verilator_sim import BSC_WARNINGS_OFF

    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "top.sv").write_text("module top; endmodule\n")
    flags = ["verilator", "--lint-only", "-Wall", "--sv", "--timing"]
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
