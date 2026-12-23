"""The sim-time design guard (app.services.hdl_guard): checks RTL as Verilator parses it."""

import asyncio
import shutil
import subprocess
from pathlib import Path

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
    problems, read = problems_in_xml(xml)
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
    problems, _ = problems_in_xml(xml)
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


def test_check_design_with_no_sources_is_empty(tmp_path):
    assert asyncio.run(check_design(tmp_path, tmp_path, [])) == []


def test_guard_is_wired_into_the_simulator():
    import inspect

    from app.adapters import verilator_sim

    assert "check_design" in inspect.getsource(verilator_sim.VerilatorSimAdapter._run)
    assert hdl_guard.PARSE_TIMEOUT_S <= 120
