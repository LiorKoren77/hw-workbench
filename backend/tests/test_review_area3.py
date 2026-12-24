"""Known problems in the agent, the model providers and the runs, not fixed yet.

Each test describes the behaviour we want, so it fails today. It is skipped until its
problem is fixed: remove the skip mark together with the fix.
"""

import asyncio

import pytest

from app.agent import tools
from app.agent.workspace_tools import WORKSPACE_TOOLS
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
