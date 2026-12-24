"""Known problems in the agent, the model providers and the runs, not fixed yet.

Each test describes the behaviour we want, so it fails today. It is skipped until its
problem is fixed: remove the skip mark together with the fix. No network and no EDA tool:
the runs get fake adapters.
"""

import asyncio
import json
import re

import pytest

from app.adapters import verilator_sim
from app.adapters.base import EmptyParams
from app.adapters.verilator_sim import VerilatorSimAdapter
from app.agent import tools
from app.agent.workspace_tools import WORKSPACE_TOOLS
from app.models import ToolCapability, ToolRunResult
from app.services.run_service import RunService
from app.services.workspace_service import WorkspaceService

# ---------------- helpers ----------------


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "rtl").mkdir()
    return WorkspaceService(tmp_path)


def _call(ws, name, **args):
    """One workspace tool call, the way the agent loop makes it."""
    return asyncio.run(
        tools.dispatch_tool(
            name, args, allowed=frozenset(WORKSPACE_TOOLS), run_service=None, workspace_service=ws
        )
    )


class _Registry:
    def __init__(self, *adapters):
        self._adapters = {a.tool_id: a for a in adapters}

    def get(self, tool_id):
        return self._adapters.get(tool_id)

    def list_tools(self):
        return []


class _FakeAdapter:
    """Prints lines, then ends with the given diagnostics."""

    tool_id = "verilator_lint"
    capability = ToolCapability.LINTER
    params_model = EmptyParams

    def __init__(self, lines=(), diagnostics=()):
        self.lines, self.diagnostics = lines, list(diagnostics)

    async def run(self, run_id, workspace_dir, params):
        for line in self.lines:
            yield line
        yield ToolRunResult(
            run_id=run_id, tool_id=self.tool_id, capability=self.capability, status="failed",
            summary=f"Lint finished with {len(self.diagnostics)} diagnostic(s) (exit code 1).",
            diagnostics=self.diagnostics,
        )


def _eda_call(adapter, tmp_path):
    service = RunService(_Registry(adapter), workspace_dir=tmp_path)
    return asyncio.run(tools._run_eda_tool(adapter.tool_id, {}, service, None))


# ---------------- A3-10: waiting for another run is reported as a hanging test ----------------

@pytest.mark.skip(reason="A3-10: not fixed yet")
def test_a3_10_waiting_for_another_run_is_not_a_hanging_test(monkeypatch, tmp_path):
    slot = asyncio.Semaphore(1)
    monkeypatch.setattr(verilator_sim, "heavy_tool_slot", slot)
    monkeypatch.setattr(tools, "EDA_TIMEOUT_SEC", 0.3)
    service = RunService(_Registry(VerilatorSimAdapter()), workspace_dir=tmp_path)

    async def scenario():
        async with slot:  # somebody else's simulation
            call = asyncio.create_task(tools._run_eda_tool("verilator_sim", {"tb_dir": "tb"}, service, None))
            await asyncio.sleep(0.8)
        return await asyncio.wait_for(call, 5)

    out = json.dumps(asyncio.run(scenario()))
    # Either the call waited and then ran (and found no Makefile), or it says why it did not run.
    assert "No Makefile" in out or re.search(r"wait|queue|busy|another|did not start", out), out
    assert "never ends" not in out


# ---------------- A3-11: a cut log does not say so ----------------

@pytest.mark.skip(reason="A3-11: not fixed yet")
def test_a3_11_cut_log_is_marked(tmp_path):
    result = _eda_call(_FakeAdapter(lines=[f"check {i}: mismatches 1{i}" for i in range(3000)]), tmp_path)
    log = result["log_tail"]
    assert len(log) < 20_000
    text = json.dumps(result)
    assert re.search(r"\b(cut|truncated|earlier|dropped|omitted|last \d+)\b", text), (
        f"the log starts with {log[:20]!r} and nothing says it is only the end"
    )


# ---------------- A3-12: a small edit rewrites every line ending ----------------

@pytest.mark.skip(reason="A3-12: not fixed yet")
def test_a3_12_edit_keeps_crlf_line_endings(ws):
    path = ws._root / "rtl/top.sv"
    path.write_bytes(b"module top;\r\n// note\r\nendmodule\r\n")
    result = _call(ws, "edit_file", path="rtl/top.sv", old_text="// note", new_text="// done")
    assert result["ok"], result
    assert path.read_bytes() == b"module top;\r\n// done\r\nendmodule\r\n"


# ---------------- A3-13: overlapping matches count as one ----------------

@pytest.mark.skip(reason="A3-13: not fixed yet")
def test_a3_13_overlapping_matches_are_not_unique(ws):
    path = ws._root / "rtl/top.sv"
    before = "a <= 0;\na <= 0;\na <= 0;\n"
    path.write_text(before)
    result = _call(ws, "edit_file", path="rtl/top.sv", old_text="a <= 0;\na <= 0;\n", new_text="a <= 1;\n")
    assert not result["ok"], f"old_text matches at lines 1 and 2; line 1 was changed: {path.read_text()!r}"
    assert path.read_text() == before


# ---------------- A3-14: line numbers differ from the tools' ----------------

@pytest.mark.skip(reason="A3-14: not fixed yet")
def test_a3_14_line_numbers_match_the_tools(ws):
    # A form feed (page break) is common in older sources; no EDA tool counts it as a line end.
    (ws._root / "rtl/top.sv").write_text("// header\n\f\nmodule top;\nendmodule\n")
    result = _call(ws, "read_file", path="rtl/top.sv")
    assert result["total_lines"] == 4
    assert "3: module top;" in result["content"].splitlines()
