"""Known problems in the simulation and in the checks on written files, not fixed yet.

Each test describes the behaviour we want, so it fails today. It is skipped until its
problem is fixed: remove the skip mark together with the fix.
"""

import asyncio
import sys
from pathlib import Path

import pytest

from app.adapters import verilator_sim
from app.adapters.verilator_sim import VerilatorSimAdapter
from app.agent.policy import PolicyError, check_hdl_source, check_python_source
from app.models import ToolRunResult

# ---------------- A2-1: a very long output line crashes the run ----------------

async def _no_problems(*_args, **_kwargs):
    return []


def _min_workspace(tmp_path: Path) -> None:
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/top.sv").write_text("module top; endmodule\n")
    (tmp_path / "tb").mkdir()
    (tmp_path / "tb/Makefile").write_text("")


def _fake_spawn_printing(tmp_path: Path, nchars: int):
    """A _spawn_process stand-in: lay down a plausible passing build, then a subprocess
    that prints one line of nchars characters (no EDA tool involved)."""

    async def spawn(_self, _cmd):
        tb = tmp_path / "tb"
        (tb / "sim_build").mkdir(exist_ok=True)
        (tb / "sim_build/Vtop.mk").write_text("")
        (tb / "results.xml").write_text(
            '<testsuite><testcase classname="c" name="t"/></testsuite>'
        )
        return await asyncio.create_subprocess_exec(
            sys.executable, "-c", f"print('x' * {nchars}); print('done')",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )

    return spawn


def _collect(tmp_path: Path) -> list:
    async def go():
        return [x async for x in VerilatorSimAdapter().run("r1", str(tmp_path), {"coverage": False})]

    return asyncio.run(go())


@pytest.mark.skip(reason="A2-1: not fixed yet")
def test_a2_1_long_output_line_does_not_crash_the_run(tmp_path, monkeypatch):
    """A tool line past asyncio's 64 KiB stream limit (e.g. a wide $write dump or a big
    cocotb log) must not abort the adapter: the run should still report its real outcome,
    not a lost result. The short-line control confirms the harness reports a pass."""
    _min_workspace(tmp_path)
    monkeypatch.setattr(verilator_sim, "check_design", _no_problems)
    monkeypatch.setattr(verilator_sim, "bsc_verilog_lib", lambda: None)

    monkeypatch.setattr(VerilatorSimAdapter, "_spawn_process", _fake_spawn_printing(tmp_path, 100))
    control = [x for x in _collect(tmp_path) if isinstance(x, ToolRunResult)]
    assert control and control[-1].status == "passed", "control run should pass"

    monkeypatch.setattr(VerilatorSimAdapter, "_spawn_process", _fake_spawn_printing(tmp_path, 70000))
    try:
        out = _collect(tmp_path)
    except ValueError as exc:
        pytest.fail(f"a >64 KiB output line crashed the simulation run: {exc}")
    results = [x for x in out if isinstance(x, ToolRunResult)]
    assert results, "the run produced no ToolRunResult"
    assert results[-1].status == "passed", results[-1].summary


# ---------------- A2-2: parameterised $readmem/$dumpfile file names ----------------

@pytest.mark.skip(reason="A2-2: not fixed yet")
def test_a2_2_parameterised_readmem_path_is_allowed():
    """A memory initialised from a parameter is a standard, safe pattern; Verilator
    elaborates the parameter to a constant, so the sim-time guard sees the real path and
    can judge it. The write check should defer to the guard for a non-literal argument,
    not refuse the design outright. A literal path outside the workspace must still be
    refused, so the fix stays a narrow one."""
    param_rom = (
        'module rom #(parameter INIT = "rom.hex") (input logic clk, output logic [7:0] q);\n'
        "  logic [7:0] mem [0:3];\n"
        "  initial $readmemh(INIT, mem);\n"
        "  always_ff @(posedge clk) q <= mem[0];\n"
        "endmodule\n"
    )
    # This must still be refused (a literal absolute path), to pin the narrow fix.
    with pytest.raises(PolicyError):
        check_hdl_source("rtl/rom.sv", param_rom.replace("INIT, mem", '"/etc/passwd", mem'))

    # This is the false refusal the finding is about.
    check_hdl_source("rtl/rom.sv", param_rom)


# ---------------- A2-3: `from __future__ import annotations` ----------------

@pytest.mark.skip(reason="A2-3: not fixed yet")
def test_a2_3_future_annotations_import_is_allowed():
    """`from __future__ import annotations` is a safe, common companion to the typing and
    dataclasses imports the policy already allows; a typed cocotb testbench should be able
    to use it."""
    src = (
        "from __future__ import annotations\n"
        "import dataclasses\n"
        "@dataclasses.dataclass\n"
        "class Txn:\n"
        "    addr: int\n"
    )
    check_python_source("tb/test_x.py", src)
