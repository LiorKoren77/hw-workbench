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


# ---------------- line endings, and lines as the tools count them ----------------

def _edited(ws, raw: bytes, old_text: str, new_text: str) -> bytes:
    (ws._root / "rtl/x.sv").write_bytes(raw)
    ws.edit_file("rtl/x.sv", old_text, new_text, check=policy.check_write)
    return (ws._root / "rtl/x.sv").read_bytes()


def test_an_edit_keeps_the_line_endings(ws):
    crlf = b"module top;\r\n// note\r\nendmodule\r\n"
    assert _edited(ws, crlf, "// note", "// done") == b"module top;\r\n// done\r\nendmodule\r\n"
    # New lines end as the line they go to; the text can come with either ending.
    for old, new in (("// note\n", "// a\n// b\n"), ("// note\r\n", "// a\r\n// b\r\n")):
        assert _edited(ws, crlf, old, new) == b"module top;\r\n// a\r\n// b\r\nendmodule\r\n"
    assert _edited(ws, b"// a\n// b\n", "// b", "// c\r\n// d") == b"// a\n// c\n// d\n"


def test_an_edit_of_a_file_with_mixed_line_endings_changes_only_its_place(ws):
    # A line that ends with \r\r\n, as read_file shows it.
    assert _edited(ws, b"// a\r\r\n// b\r\n", "// a\r\n", "// a\n") == b"// a\r\n// b\r\n"
    mixed = b"// 1\r\n// 2\n// 3\r\n// 4\r\n// 5"
    assert _edited(ws, mixed, "// 2\n", "// x\n// y\n") == b"// 1\r\n// x\n// y\n// 3\r\n// 4\r\n// 5"
    assert _edited(ws, mixed, "3\n// 4", "3\n// x\n// y") == b"// 1\r\n// 2\n// 3\r\n// x\r\n// y\r\n// 5"
    # The last line has no ending: as the one before.
    assert _edited(ws, mixed, "// 5", "// 5\n// 6\n") == mixed + b"\r\n// 6\r\n"
    assert _edited(ws, mixed, "\n// 5", "") == b"// 1\r\n// 2\n// 3\r\n// 4"
    assert _edited(ws, b"// only", "only", "a\n// b") == b"// a\n// b"


@pytest.mark.parametrize("raw", [b"a <= 0;\na <= 0;\na <= 0;\n", b"a <= 0;\r\na <= 0;\r\na <= 0;\r\n"])
def test_a_match_that_overlaps_another_is_not_unique(ws, raw):
    path = ws._root / "rtl/x.sv"
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="at line 1 and at line 2"):
        ws.edit_file("rtl/x.sv", "a <= 0;\na <= 0;\n", "a <= 1;\n")
    assert path.read_bytes() == raw


def test_lines_are_counted_as_the_tools_count_them(ws):
    # Only \n ends a line for the EDA tools: not a form feed, and none of the Unicode line ends.
    (ws._root / "rtl/x.sv").write_bytes("// a\u2028b\x85c\r\n\f\r\nmodule top;\x0b\r\nendmodule\r\n".encode())
    r = wt._read_file(wt.ReadFileArgs(path="rtl/x.sv"), ws)
    assert r["total_lines"] == 4 and r["content"].split("\n")[2] == "3: module top;\x0b"
    assert ws.write_file("rtl/y.sv", "// a\n\f\nmodule top; endmodule")["lines"] == 3
    assert ws.write_file("rtl/y.sv", "")["lines"] == 0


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
