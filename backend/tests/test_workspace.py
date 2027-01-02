import pytest

from app.agent import policy
from app.agent import workspace_tools as wt
from app.services import cocotb_tests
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


# ---------------- edits by a model that does not copy exactly, or that names the test ----------------

TESTS = '''import cocotb


@cocotb.test()
async def test_a(dut):
    """First."""
    x = 1   # one

    assert x


@cocotb.test()
async def test_b(dut):
    assert True
'''


def _call(ws, tool, **args):
    return wt.WORKSPACE_TOOLS[tool].call(args, ws)


def _shown(ws, path, start, end):
    """Lines as the model sees them, and as it may copy them."""
    return wt._read_file(wt.ReadFileArgs(path=path, start_line=start, end_line=end), ws)["content"]


@pytest.fixture
def tests_file(ws):
    path = ws._root / "tb/test_y.py"
    path.write_text(TESTS)
    return path


@pytest.mark.parametrize("change", [
    lambda shown, text: shown, lambda shown, text: shown.replace(": \n", ":\n") + "\n",
    lambda shown, text: text.replace("\n", "  \n"), lambda shown, text: "\n" + text.rstrip("\n")])
def test_an_edit_finds_lines_with_numbers_or_other_spaces_at_their_end(ws, tests_file, change):
    old = change(_shown(ws, "tb/test_y.py", 4, 9), TESTS[TESTS.index("@cocotb"):TESTS.index("\n\n@cocotb.test()\nasync def test_b")])
    _call(ws, "edit_file", path="tb/test_y.py", old_text=old, new_text="")
    left = [line for line in tests_file.read_text().split("\n") if line]
    assert left == ["import cocotb", "@cocotb.test()", "async def test_b(dut):", "    assert True"]


def test_line_numbers_are_taken_off_the_new_text_only_with_those_of_the_old(ws, tests_file):
    _call(ws, "edit_file", path="tb/test_y.py", old_text='6:     """First."""\n7:     x = 1   # one',
          new_text='6:     """First."""\n7:     x = 2\n8:     x += 1')
    assert '    """First."""\n    x = 2\n    x += 1\n\n    assert x\n' in tests_file.read_text()
    (ws._root / "rtl/c.sv").write_text("case (s)\n0: q = 1;\n1: q = 2;\nendcase\n")
    _call(ws, "edit_file", path="rtl/c.sv", old_text="0: q = 1;  \n1: q = 2;", new_text="0: q = 3;\n1: q = 4;")
    assert (ws._root / "rtl/c.sv").read_text() == "case (s)\n0: q = 3;\n1: q = 4;\nendcase\n"


@pytest.mark.parametrize("old", ["0: q = 2;", "4: q = 1;", "2: q = 1;\n3: q = 2;", "9: q = 1;", "0: \n1: q = 1;"])
def test_a_case_arm_is_not_taken_for_a_line_with_its_number(ws, old):
    text = "q = 1;\nq = 2;\ncase (s)\n  0: q = 1; // hold\nendcase\n"
    (ws._root / "rtl/c.sv").write_text(text)
    with pytest.raises(ValueError, match="was not found"):
        _call(ws, "edit_file", path="rtl/c.sv", old_text=old, new_text="0: q = 0;")
    assert (ws._root / "rtl/c.sv").read_text() == text


def test_empty_lines_around_the_old_text_count(ws):
    (ws._root / "rtl/c.sv").write_text("a\n\nb \n\nb\n\nc\n")
    _call(ws, "edit_file", path="rtl/c.sv", old_text="b  \n\nc\n", new_text="")
    assert (ws._root / "rtl/c.sv").read_text() == "a\n\nb \n\n"
    _call(ws, "edit_file", path="rtl/c.sv", old_text="\nb\n\n", new_text="\nd\n\n")
    assert (ws._root / "rtl/c.sv").read_text() == "a\n\nd\n\n"


@pytest.mark.parametrize("old, left", [
    ("2: \n3: b\n4: b", "a\nX\n\nc\n"), ("3: b\n4: b\n5: ", "a\n\nX\nc\n"), ("3: b\n4: b\n5: \n", "a\n\nXc\n"), ("\n5:\n6: c\n", "a\n\nb\nb \nX")])
def test_an_empty_line_with_its_number_is_part_of_the_old_text(ws, old, left):
    (ws._root / "rtl/c.sv").write_text("a\n\nb\nb \n\nc\n")
    _call(ws, "edit_file", path="rtl/c.sv", old_text=old, new_text="X")
    assert (ws._root / "rtl/c.sv").read_text() == left
    with pytest.raises(ValueError, match="was not found"):  # an empty line that is not there
        _call(ws, "edit_file", path="rtl/c.sv", old_text="0: \n1: a", new_text="")


def test_an_edit_that_fits_nowhere_says_where_it_nearly_does(ws, tests_file):
    with pytest.raises(ValueError) as e:
        _call(ws, "edit_file", path="tb/test_y.py", old_text='async def test_a(dut):\n    """First."""\n    x = 1  # one\n', new_text="")
    assert "starts at line 5. Line 7 of the file is '    x = 1   # one', and old_text has '    x = 1  # one'" in str(e.value)
    assert "write_test" in str(e.value) and tests_file.read_text() == TESTS
    with pytest.raises(ValueError, match="No line of it is in the file"):
        _call(ws, "edit_file", path="tb/test_y.py", old_text="nothing like it", new_text="")


def test_places_that_differ_only_in_the_spaces_at_a_line_s_end_are_not_unique(ws):
    (ws._root / "rtl/d.sv").write_text("// a \n// b\n// a\n// b \n")
    with pytest.raises(ValueError, match="at line 1 and at line 3"):
        ws.edit_file("rtl/d.sv", "// a  \n// b\n", "")


NEW = '@cocotb.test()\nasync def test_c(dut):\n    """New."""\n    assert 1\n'


def test_a_test_is_added_replaced_and_deleted_by_its_name(ws, tests_file):
    def change(name, code):
        return _call(ws, "write_test", path="tb/test_y.py", name=name, code=code)

    tests_file.write_text(TESTS + "\n\n# --- the rest\ndef helper():\n    return 1\n")
    before = tests_file.read_text()
    r = change("test_c", NEW)
    assert r == {"ok": True, "action": "added", "path": "tb/test_y.py", "lines": 25,
                 "tests": ["test_a (4-9)", "test_b (12-14)", "test_c (17-20)"]}
    assert tests_file.read_text() == before.replace("\n\n\n# ---", f"\n\n\n{NEW}\n\n# ---")
    numbered = "\n".join(f"{i}: {line}" for i, line in enumerate(NEW.replace("assert 1", "assert 2").rstrip().split("\n"), 17))
    assert change("test_c", numbered)["action"] == "replaced"
    assert tests_file.read_text() == before.replace("\n\n\n# ---", f"\n\n\n{NEW}\n\n# ---").replace("assert 1", "assert 2")
    assert change("test_c", "")["action"] == "deleted"
    assert tests_file.read_text() == before
    assert change("test_a", " \n")["tests"] == ["test_b (4-6)"]
    assert tests_file.read_text().startswith("import cocotb\n\n\n@cocotb.test()\nasync def test_b")


@pytest.mark.parametrize("text", [TESTS, TESTS.rstrip("\n"), TESTS + "\n\n", "import cocotb\n", "import cocotb", TESTS.replace("\n", "\r\n")])
def test_a_test_at_the_end_of_the_file_comes_and_goes(ws, text):
    path = ws._root / "tb/test_y.py"
    path.write_bytes(text.encode())
    _call(ws, "write_test", path="tb/test_y.py", name="test_c", code=NEW)
    now = path.read_bytes().decode()
    assert now.replace("\r\n", "\n").rstrip("\n") == text.replace("\r\n", "\n").rstrip("\n") + "\n\n\n" + NEW.rstrip("\n")
    assert now.count("\r\n") == (now.count("\n") if "\r" in text else 0)
    _call(ws, "write_test", path="tb/test_y.py", name="test_c", code="")
    assert path.read_bytes().decode().rstrip("\r\n") == text.rstrip("\r\n")


@pytest.mark.parametrize("name, code, said", [
    ("test_primes", "", r"no test test_primes. The tests in the file: test_a, test_b\."), ("x" * 101, "", "at most 100"),
    ("test_c", NEW.replace("@cocotb.test()\n", ""), "one whole test"), ("test_d", NEW, "one whole test"),
    ("test_c", "import cocotb\n" + NEW, "one whole test"), ("test_c", NEW + "X = 1\n", "one whole test"),
    ("test_c", NEW + "\n\n" + NEW, "one whole test"),
    ("test_c", NEW.replace("    assert", "   assert"), r"cannot be read as Python \(line 4"),
    ("test_c", NEW + "\n\n" + NEW.replace("test_c", "test_d"), "one whole test"),
    ("test_c", "(" * 500 + NEW, "cannot be read as Python"), ("helper", "", "not a cocotb test")])
def test_a_wrong_change_of_a_test_changes_nothing(ws, tests_file, name, code, said):
    tests_file.write_text(text := TESTS + "\n\ndef helper():\n    return 1\n")
    with pytest.raises(ValueError, match=said):
        _call(ws, "write_test", path="tb/test_y.py", name=name, code=code)
    assert tests_file.read_text() == text


def test_a_file_that_python_cannot_read_is_left_to_edit_file(ws, tests_file):
    deep = TESTS + f"\n\n@x{'.y' * 1500}\ndef helper(): pass\n"
    assert cocotb_tests.list_tests(deep) in ([], ["test_a (4-9)", "test_b (12-14)"])  # Python's own limit differs
    tests_file.write_text(twice := TESTS + "\n\n" + TESTS[TESTS.rindex("@cocotb"):])
    for code in ("", NEW.replace("test_c", "test_b")):
        with pytest.raises(ValueError, match="2 tests are called test_b, at the lines 12-14 and 17-19"):
            _call(ws, "write_test", path="tb/test_y.py", name="test_b", code=code)
    assert tests_file.read_text() == twice
    for text in (TESTS + "def (\n", TESTS + "#" * 100_000, TESTS.replace("# one", "# \f"), TESTS.replace("# one", "# \r# two")):
        tests_file.write_bytes(text.encode())
        with pytest.raises(ValueError, match="Cannot find the tests .* Use edit_file"):
            _call(ws, "write_test", path="tb/test_y.py", name="test_a", code="")
        assert "tests" not in wt._read_file(wt.ReadFileArgs(path="tb/test_y.py"), ws)
    with pytest.raises(ValueError, match="not a Python file"):
        _call(ws, "write_test", path="rtl/x.sv", name="test_a", code="")


def test_read_file_names_the_tests_also_when_it_shows_a_part(ws, tests_file):
    shown = wt._read_file(wt.ReadFileArgs(path="tb/test_y.py", end_line=1), ws)
    assert shown["tests"] == ["test_a (4-9)", "test_b (12-14)"]
    tests_file.write_text("import cocotb\n" + "".join(f"@cocotb.test()\nasync def test_{i}(dut): pass\n" for i in range(60)))
    assert wt._read_file(wt.ReadFileArgs(path="tb/test_y.py"), ws)["tests"][49:] == ["test_49 (100-101)", "... and 10 more"]
    with pytest.raises(ValueError, match=r"test_49, \.\.\. and 10 more\."):
        _call(ws, "write_test", path="tb/test_y.py", name="other", code="")


def test_a_changed_test_passes_the_same_checks(ws, tests_file):
    with pytest.raises(policy.PolicyError):
        _call(ws, "write_test", path="tb/test_y.py", name="test_c", code=NEW.replace("assert 1", "open('/etc/passwd')"))
    assert tests_file.read_text() == TESTS
    (ws._root / ".hidden.py").write_text("SECRET = 1\n@cocotb.test()\nasync def test_SECRET(dut): pass\n")
    for tool, args in (("edit_file", {"old_text": "SECRET ", "new_text": ""}), ("write_test", {"name": "x", "code": ""})):
        for path in (".hidden.py", "../.env"):
            with pytest.raises((policy.PolicyError, PermissionError)) as e:
                _call(ws, tool, path=path, **args)
            assert "SECRET" not in str(e.value)


def test_write_file_does_not_replace_a_long_file_by_a_part_of_it(ws, tests_file):
    long = TESTS + "\n\ndef helper():\n    return 1\n" + "# more\n" * 50
    tests_file.write_text(long)
    (ws._root / "rtl/long.sv").write_text(rtl := "// x\n" * 60)
    for path, text, said in (
        ("tb/test_y.py", TESTS, "has 68 lines, and write_file would put your 14 lines .* without helper. Nothing was changed. Use write_test"),
        ("tb/test_y.py", long.replace("def test_a", "def test_c"), "without test_a"),
        ("tb/test_y.py", long.replace("def test_a", "def test_c").replace("\n", "\r\n"), "without test_a"), ("rtl/long.sv", "// y\n" * 29, "your 29 lines")):
        with pytest.raises(ValueError, match=said):
            _call(ws, "write_file", path=path, content=text)
    assert (tests_file.read_text(), (ws._root / "rtl/long.sv").read_text()) == (long, rtl)
    _call(ws, "write_file", path="tb/test_y.py", content=long + NEW)
    _call(ws, "write_file", path="rtl/long.sv", content="// y\n" * 30)
    _call(ws, "write_file", path="rtl/long.sv", content="// z\n")  # a short file
    _call(ws, "write_file", path="rtl/new.sv", content="// z\n")
    (ws._root / "tb/odd.txt").write_bytes(b"\0" * 200)
    assert _call(ws, "write_file", path="tb/odd.txt", content="x")["created"] is False
