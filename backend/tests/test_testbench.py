"""The private copy of the testbench that a simulation works on: what is in it, and what comes back."""

import os
import threading

import pytest

from app.adapters.verilator_sim import VerilatorSimParams
from app.services import testbench
from app.services.testbench import (
    Stage,
    TestbenchError,
    copy_testbench,
    finish_build,
    publish,
)
from app.services.tool_jail import copy_beneath


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    (root / "tb").mkdir(parents=True)
    (root / "tb/Makefile").write_text("all:\n")
    return root


@pytest.fixture
def stage(tmp_path):
    made = Stage(tmp_path / "run")
    for d in testbench.SUBDIRS:
        (made.run_dir / d).mkdir(parents=True)
    return made


def _names(directory):
    return sorted(p.relative_to(directory).as_posix() for p in directory.rglob("*") if not p.is_dir())


def test_the_copy_has_the_testbench_without_what_a_run_leaves(ws, stage):
    tb = ws / "tb"
    for name, text in {"test_a.py": "import cocotb\n", "models/ref.py": "X = 1\n", "rom.hex": "01\n",
                       "results.xml": "old", "coverage.dat": "old", "dump.fst": "old", "models/dump.vcd": "old",
                       ".env": "secret", ".git/config": "secret", "sim_build/Vtop": "old", "__pycache__/a.pyc": "old",
                       }.items():
        (tb / name).parent.mkdir(exist_ok=True)
        (tb / name).write_text(text)
    copied = copy_testbench(ws, "tb", stage.tb)
    assert _names(stage.tb) == ["Makefile", "models/ref.py", "rom.hex", "test_a.py"]
    assert copied.files == 4 and copied.left_out == {}
    assert (stage.tb / "rom.hex").read_text() == "01\n"


REFUSED_PYTHON = {
    "imports_os.py": (b"import os\n", "os"),
    "opens.py": (b"open('/etc/passwd')\n", "open"),
    "not_text.py": (b"X = '\xff\xfe'\n", "not UTF-8 text"),
    "latin.py": (b"# coding: latin-1\nX = '\xe9'\n", "not UTF-8 text"),
    "broken.py": (b"def (:\n", "syntax error at line 1"),
    "deep.py": (b"X = " + b"-" * 200_000 + b"1\n", "nested too deeply"),
}


@pytest.mark.parametrize("name", REFUSED_PYTHON)
def test_python_is_checked_again_whoever_wrote_it(ws, stage, name):
    """It was only checked when the agent wrote it, by the rules of that day."""
    data, why = REFUSED_PYTHON[name]
    (ws / "tb/sub").mkdir()
    (ws / "tb/sub" / name).write_bytes(data)
    (ws / "tb/test_a.py").write_text("import cocotb\n")
    copied = copy_testbench(ws, "tb", stage.tb)
    assert list(copied.left_out) == [f"tb/sub/{name}"] and why in copied.left_out[f"tb/sub/{name}"]
    assert _names(stage.tb) == ["Makefile", "test_a.py"]
    # The user can take it all the same.
    for f in stage.tb.iterdir():
        f.unlink() if f.is_file() else f.rmdir()
    assert copy_testbench(ws, "tb", stage.tb, unchecked_python=True).left_out == {}
    assert (stage.tb / "sub" / name).read_bytes() == data


def test_compiled_python_is_left_out(ws, stage):
    for name in ("a.pyc", "cocotb.so", "b.abi3.so"):
        (ws / "tb" / name).write_bytes(b"\x7fELF")
    copied = copy_testbench(ws, "tb", stage.tb)
    assert sorted(copied.left_out) == ["tb/a.pyc", "tb/b.abi3.so", "tb/cocotb.so"]
    assert _names(stage.tb) == ["Makefile"]


def test_a_link_is_followed_only_to_a_file_of_the_workspace(ws, stage, tmp_path):
    (tmp_path / "secret").write_text("s")
    (ws / "data").mkdir()
    (ws / "data/rom.hex").write_text("02\n")
    (ws / "data/bad.py").write_text("import os\n")
    (ws / ".env").write_text("KEY=1")
    (ws / "build/formal/r1").mkdir(parents=True)
    (ws / "build/formal/r1/rom.hex").write_text("03")
    links = {"env.txt": "../.env", "run.hex": "../build/formal/r1/rom.hex", "in.hex": "../data/rom.hex", "bad.py": "../data/bad.py", "out.txt": tmp_path / "secret",
             "etc.txt": "/etc/passwd", "gone.txt": "nowhere", "dir": "../data", "etc": "/etc"}
    for name, target in links.items():
        (ws / "tb" / name).symlink_to(target)
    os.mkfifo(ws / "tb/fifo.txt")
    copied = copy_testbench(ws, "tb", stage.tb)
    assert _names(stage.tb) == ["Makefile", "in.hex"]
    assert not (stage.tb / "in.hex").is_symlink() and (stage.tb / "in.hex").read_text() == "02\n"
    assert set(copied.left_out) == {f"tb/{n}" for n in (*links, "fifo.txt")} - {"tb/in.hex"}


def test_a_directory_that_becomes_a_link_is_not_followed(ws, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out/secret").write_text("s")
    (ws / "tb/sub").symlink_to(tmp_path / "out")
    with pytest.raises(ValueError, match="not a directory|link"):
        copy_beneath(ws, "tb/sub/secret", tmp_path / "copy", 100)
    assert not (tmp_path / "copy").exists()


@pytest.mark.parametrize(("limit", "value", "message"), [
    ("MAX_FILES", 2, "more than 2 files"),
    ("MAX_BYTES", 2**20, "The files in tb/ have more than 1 MiB"),
    ("MAX_PYTHON_BYTES", 2**20, "The Python files in tb/ have more than 1 MiB"),
])
def test_a_testbench_that_is_too_large_is_not_run(ws, stage, monkeypatch, limit, value, message):
    monkeypatch.setattr(testbench, limit, value)
    for name in ("a.hex", "b.hex", "a.py", "b.py"):
        (ws / "tb" / name).write_text("#" * 600_000)
    with pytest.raises(TestbenchError, match=message):
        copy_testbench(ws, "tb", stage.tb)


def test_no_file_name_ends_a_line_of_the_log(ws, stage):
    (ws / "tb/a\nb.py").write_text("import os")
    (ws / "tb" / os.fsdecode(b"\xff.py")).write_text("import os")
    left = copy_testbench(ws, "tb", stage.tb).left_out
    assert len(left) == 2 and all(name.isprintable() and name.encode() for name in left)


def test_what_is_kept_of_a_run(stage):
    made = ("dump.fst", "a.vcd", "sub/coverage.dat", "sub/x.fst", "sub/deep/a.fst")
    refused = (".fst", ".h.fst", "a\nb.fst", "a b.fst", ".sub/a.fst", os.fsdecode(b"\xff.fst"))
    for name in (*made, *refused, "results.xml", "notes.txt"):
        (stage.tb / name).parent.mkdir(parents=True, exist_ok=True)
        (stage.tb / name).write_text("x")
    (stage.tb / "link.fst").symlink_to("/etc/passwd")
    (stage.tb / "dir.fst").mkdir()
    os.mkfifo(stage.tb / "fifo.fst")
    kept = testbench.outputs(stage)
    assert [p.relative_to(stage.tb).as_posix() for p in kept.waves] == ["dump.fst", "sub/x.fst", "sub/deep/a.fst", "a.vcd"]
    assert kept.coverage == stage.tb / "sub/coverage.dat"
    assert kept.not_kept == len(refused) + 2  # the link and the FIFO
    (stage.tb / "coverage.dat").write_text("x")
    for i in range(20):
        (stage.tb / f"many{i}.fst").write_text("x")
    kept = testbench.outputs(stage)
    assert kept.coverage == stage.tb / "coverage.dat" and len(kept.waves) == testbench.MAX_WAVES


def test_the_search_for_what_is_kept_has_an_end(stage, monkeypatch):
    monkeypatch.setattr(testbench, "MAX_WALKED", 50)
    for i in range(30):
        (stage.tb / f"d{i:02}").mkdir()
        for j in range(5):
            (stage.tb / f"d{i:02}/{j}.fst").write_text("x")
    kept = testbench.outputs(stage)
    assert len(kept.waves) + kept.not_kept == 20  # the 30 directories, then 20 of the files in them
    for i in range(100):  # one directory with many files, and the usual one among them
        (stage.tb / f"{i}.fst").write_text("x")
    (stage.tb / "coverage.dat").write_text("x")
    kept = testbench.outputs(stage)
    assert len(kept.waves) + kept.not_kept <= 50 and kept.coverage == stage.tb / "coverage.dat"
    (stage.tb / "coverage.dat").unlink()
    (stage.tb / "coverage.dat").symlink_to("/etc/passwd")
    assert testbench.outputs(stage).coverage is None


def test_the_copy_stops_when_it_is_told_to(ws, stage):
    stop = threading.Event()
    stop.set()
    with pytest.raises(InterruptedError):
        copy_testbench(ws, "tb", stage.tb, stop=stop)


def test_a_result_is_moved_to_the_workspace(ws, stage):
    (stage.tb / "results.xml").write_text("new")
    (ws / "tb/results.xml").write_text("old")
    publish(stage, stage.tb / "results.xml", ws, "tb/results.xml")
    assert (ws / "tb/results.xml").read_text() == "new" and not (stage.tb / "results.xml").exists()


def test_no_link_leads_a_result_in_or_out(ws, stage, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("s")
    (tmp_path / "elsewhere").mkdir()
    (stage.tb / "link.fst").symlink_to(secret)
    os.link(secret, stage.tb / "hard.fst")
    (stage.tb / "dir.fst").mkdir()
    (stage.tb / "sub").symlink_to(tmp_path)
    for source in ("link.fst", "hard.fst", "dir.fst", "sub/secret", "gone.fst"):
        with pytest.raises((ValueError, OSError)):
            publish(stage, stage.tb / source, ws, "tb/dump.fst")
    (stage.tb / "ok.fst").write_text("x")
    (ws / "out").symlink_to(tmp_path / "elsewhere")
    (ws / "tb/results.xml").symlink_to(secret)
    (ws / "tb/dir.fst").mkdir()
    for rel in ("out/ok.fst", "tb/results.xml", "tb/dir.fst"):
        with pytest.raises((ValueError, OSError)):
            publish(stage, stage.tb / "ok.fst", ws, rel)
    assert secret.read_text() == "s" and not any((tmp_path / "elsewhere").iterdir())
    assert not (ws / "tb/dump.fst").exists()


def test_only_a_file_that_was_built_becomes_a_program(stage, tmp_path):
    assert finish_build(stage) is False
    other = tmp_path / "other"
    other.write_text("x")
    other.chmod(0o600)
    (stage.build / "Vtop").symlink_to(other)
    assert finish_build(stage) is False and other.stat().st_mode & 0o777 == 0o600
    (stage.build / "Vtop").unlink()
    os.mkfifo(stage.build / "Vtop")
    assert finish_build(stage) is False
    (stage.build / "Vtop").unlink()
    (stage.build / "Vtop").write_text("x")
    assert finish_build(stage) is True and (stage.build / "Vtop").stat().st_mode & 0o777 == 0o700


def test_only_the_user_can_run_unchecked_python():
    assert VerilatorSimParams.model_json_schema()["properties"]["allow_unchecked_python"]["user_only"] is True
