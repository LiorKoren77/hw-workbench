"""A write to the workspace that fails leaves the old file, and nothing else."""

import errno
import os

import pytest

from app.agent.workspace_tools import WORKSPACE_TOOLS
from app.services import tool_jail
from app.services.workspace_service import WorkspaceService

HALF_EMOJI = "// done \ud83d"  # valid in the JSON of a tool call, not encodable as UTF-8
OLD = "module top;\n// note\nendmodule\n"


@pytest.fixture
def top(tmp_path):
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/top.sv").write_text(OLD)
    return tmp_path / "rtl/top.sv"


def _write(top, tool, text):
    args = {"path": "rtl/top.sv"} | (
        {"old_text": "// note", "new_text": text} if tool == "edit_file" else {"content": text})
    return WORKSPACE_TOOLS[tool].call(args, WorkspaceService(top.parents[1]))


@pytest.mark.parametrize("tool", ["edit_file", "write_file"])
def test_text_that_cannot_be_encoded_leaves_the_old_file(top, tool):
    with pytest.raises(ValueError):
        _write(top, tool, HALF_EMOJI)
    assert top.read_text() == OLD and os.listdir(top.parent) == ["top.sv"]


@pytest.mark.parametrize("tool", ["edit_file", "write_file"])
@pytest.mark.parametrize("step", ["fchmod", "replace"])  # after the data, and after the file is closed
def test_a_full_disk_leaves_the_old_file(monkeypatch, top, tool, step):
    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(tool_jail.os, step, full)
    with pytest.raises(OSError, match="No space left"):
        _write(top, tool, "// done")
    assert top.read_text() == OLD and os.listdir(top.parent) == ["top.sv"]


def test_a_write_keeps_the_mode_and_new_files_get_the_usual_one(top):
    top.chmod(0o755)
    assert _write(top, "edit_file", "// done \U0001f600")["ok"]
    assert "// done \U0001f600" in top.read_text(encoding="utf-8") and top.stat().st_mode & 0o777 == 0o755
    WorkspaceService(top.parents[1]).write_file("rtl/new/a.sv", "x\r\ny\n")
    new, usual = top.parent / "new/a.sv", top.parent / "usual"
    usual.touch()
    assert new.read_bytes() == b"x\r\ny\n" and new.stat().st_mode == usual.stat().st_mode


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write any file")
def test_a_read_only_file_is_not_replaced(top):
    top.chmod(0o444)
    with pytest.raises(PermissionError, match="read-only"):
        _write(top, "edit_file", "// done")
    assert top.read_text() == OLD and os.listdir(top.parent) == ["top.sv"]


def test_a_temporary_file_of_a_killed_server_is_not_listed(monkeypatch, top):
    monkeypatch.setattr(tool_jail.os, "replace", lambda *a, **k: None)  # killed before the rename
    _write(top, "write_file", "x")
    assert len(os.listdir(top.parent)) == 2
    (rtl,) = WorkspaceService(top.parents[1]).get_file_tree().children
    assert [f.name for f in rtl.children] == ["top.sv"]


def test_a_write_never_goes_through_a_link_or_onto_a_fifo(top):
    os.mkfifo(top.parent / "pipe.sv")
    outside = top.parents[1] / "outside"
    outside.mkdir()
    (top.parent / "sub").symlink_to(outside)
    for rel in ("rtl/pipe.sv", "rtl/sub/a.sv", "rtl/../../a.sv"):
        with pytest.raises(ValueError):
            tool_jail.write_beneath(top.parents[1], rel, b"x")
    assert os.listdir(outside) == []
