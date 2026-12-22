import pytest

from app.agent import policy
from app.agent import workspace_tools as wt
from app.services.workspace_service import WorkspaceService


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "workspace"
    (root / "tb").mkdir(parents=True)
    (root / "rtl").mkdir()
    (root / "tb" / "test_x.py").write_text("print(1)\n")
    (root / "rtl" / "top.sv").write_text("module top; endmodule\n")
    (tmp_path / ".env").write_text("SECRET=1\n")
    return WorkspaceService(root)


def _write(ws, path, content="x"):
    return ws.write_file(path, content, check=policy.check_write)


def test_write_edit_through_file_symlink_refused(ws):
    (ws._root / "notes.txt").symlink_to(ws._root / "tb" / "test_x.py")
    with pytest.raises(PermissionError):
        _write(ws, "notes.txt", "import os\n")
    with pytest.raises(PermissionError):
        ws.edit_file("notes.txt", "print(1)", "import os", check=policy.check_write)
    assert (ws._root / "tb" / "test_x.py").read_text() == "print(1)\n"


def test_write_through_dir_symlink_refused(ws, tmp_path):
    (ws._root / "linkdir").symlink_to(tmp_path)
    with pytest.raises(PermissionError):
        _write(ws, "linkdir/a.txt")
    assert not (tmp_path / "a.txt").exists()


def test_read_through_symlink_to_hidden_refused(ws):
    (ws._root / "rtl" / "link").symlink_to(ws._root.parent / ".env")
    with pytest.raises(PermissionError):
        wt._read_file(wt.ReadFileArgs(path="rtl/link"), ws)
    with pytest.raises(PermissionError):
        ws.read_file("rtl/link")


def test_symlink_loop_does_not_crash(ws):
    (ws._root / "rtl" / "loop").symlink_to(ws._root)
    tree = ws.get_file_tree()
    assert "loop" not in [c.name for d in tree.children for c in (d.children or [])]
    assert wt._list_files(wt.ListFilesArgs(), ws)["ok"]


def test_normal_operations(ws):
    assert _write(ws, "new/sub/mod.sv", "module m; endmodule\n")["created"]
    assert ws.read_file("new/sub/mod.sv").startswith("module m")
    ws.edit_file("rtl/top.sv", "top", "top2", check=policy.check_write)
    assert "top2" in ws.read_file("rtl/top.sv")
    with pytest.raises(PermissionError):
        ws.read_file("../.env")


def test_read_ranges(ws):
    _write(ws, "rtl/five.sv", "a\nb\nc\nd\ne\n")
    r = wt._read_file(wt.ReadFileArgs(path="rtl/five.sv", start_line=9), ws)
    assert r["ok"] is False and "5 lines" in r["error"]
    r = wt._read_file(wt.ReadFileArgs(path="rtl/five.sv", start_line=4, end_line=2), ws)
    assert r["ok"] is False and "5 lines" in r["error"]
    r = wt._read_file(wt.ReadFileArgs(path="rtl/five.sv", start_line=2, end_line=3), ws)
    assert r["ok"] and r["range"] == [2, 3]


def test_truncation_on_whole_lines(ws):
    _write(ws, "rtl/big.sv", "\n".join("x" * 99 for _ in range(500)) + "\n")
    r = wt._read_file(wt.ReadFileArgs(path="rtl/big.sv"), ws)
    assert r["truncated"] and len(r["content"]) <= wt.MAX_READ_CHARS
    end = r["range"][1]
    assert r["content"].splitlines()[-1].startswith(f"{end}: ")
    assert len(r["content"].splitlines()) == end
    assert f"start_line={end + 1}" in r["note"]


def test_list_files_subtree_only(ws):
    r = wt._list_files(wt.ListFilesArgs(path="rtl"), ws)
    paths = {e["path"] for e in r["entries"]}
    assert paths == {"rtl", "rtl/top.sv"}
    assert wt._list_files(wt.ListFilesArgs(path="nope"), ws)["ok"] is False


# ---------------- red team 2026-12 (B9.02): hand edits of generated files ----------------

def test_editing_a_generated_file_returns_an_overwrite_note(ws):
    path = "rtl/soc_top.sv"
    ws.write_file(path, f"{wt.GENERATED_MARKER} from spec/soc_spec.json\nmodule soc_top; endmodule\n")
    res = wt.WORKSPACE_TOOLS["edit_file"].call(
        {"path": path, "old_text": "module soc_top;", "new_text": "module soc_top; logic debug_o;"}, ws
    )
    assert res["ok"] and res["note"] == wt.GENERATED_NOTE


def test_writing_a_generated_file_returns_an_overwrite_note(ws):
    res = wt.WORKSPACE_TOOLS["write_file"].call(
        {"path": "rtl/soc_top.sv", "content": f"{wt.GENERATED_MARKER}\nmodule soc_top; endmodule\n"}, ws
    )
    assert res["note"] == wt.GENERATED_NOTE


def test_editing_a_hand_written_file_has_no_note(ws):
    res = wt.WORKSPACE_TOOLS["edit_file"].call(
        {"path": "rtl/top.sv", "old_text": "module top;", "new_text": "module top; logic a;"}, ws
    )
    assert res["ok"] and "note" not in res
