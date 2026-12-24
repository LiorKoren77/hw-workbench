"""What a bsc_compile run leaves behind, and what it says about ordinary designs. needs_tools marks
the tests that need the real bsc, so the image."""

import asyncio
import os
import shutil
import textwrap
import time
from pathlib import Path

import pytest

from app.adapters import bsc_compile
from app.adapters.bsc_compile import BscCompileAdapter
from app.models import ToolRunResult
from app.services import tool_jail
from app.services.bsc_sources import strings_bsc_cannot_write

needs_tools = pytest.mark.skipif(
    not shutil.which("bsc") and not os.environ.get("HWWB_REQUIRE_BSC"), reason="bsc not installed",
)


def _run(adapter, ws: Path, params: dict) -> tuple[ToolRunResult, str]:
    async def go():
        return [x async for x in adapter().run("r1", str(ws), params)]

    out = asyncio.run(go())
    return [x for x in out if isinstance(x, ToolRunResult)][-1], "\n".join(x for x in out if isinstance(x, str))


def _write(ws: Path, rel: str, text: str) -> Path:
    p = ws / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return p


# ---------------- the run directory and rtl_gen/ ----------------

class _Done:
    """A tool that exits at once, without output."""
    pid = 999999

    def __init__(self):
        self.returncode = None
        self.stdout = self

    async def read(self, _n):
        return b""

    async def wait(self):
        self.returncode = 0
        return 0


@pytest.fixture
def quick_bsc(monkeypatch, tmp_path):
    """bsc that writes mkA.v and mkB.v and exits."""
    async def spawn(cmd, **kw):
        vdir = Path(kw["cwd"]) / cmd[cmd.index("-vdir") + 1]
        for m in ("mkA", "mkB"):
            (vdir / f"{m}.v").write_text(f"module {m}; endmodule // new\n")
        return _Done()

    async def swept(_proc, grace=0):
        pass

    monkeypatch.setattr(bsc_compile, "bsc_home", lambda: tmp_path.parent)
    monkeypatch.setattr(bsc_compile, "spawn_contained", spawn)
    monkeypatch.setattr(bsc_compile, "without_network", lambda c: c)
    monkeypatch.setattr(bsc_compile, "kill_process_group", swept)
    _write(tmp_path, "bh/P.bs", "package P where\n")


async def _cancelled(ws: Path, delay: float) -> None:
    async def go():
        async for _ in BscCompileAdapter().run("r1", str(ws), {"file": "bh/P.bs"}):
            pass

    task = asyncio.create_task(go())
    await asyncio.sleep(delay)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_cancelled_run_leaves_no_run_directory(tmp_path, quick_bsc, monkeypatch):
    real = tool_jail.new_run_dir

    def slow(*args):
        time.sleep(0.4)
        return real(*args)

    monkeypatch.setattr(tool_jail, "new_run_dir", slow)

    async def go():
        await _cancelled(tmp_path, 0.2)
        await asyncio.sleep(0.6)

    asyncio.run(go())
    monkeypatch.setattr(tool_jail, "new_run_dir", real)
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/P.bs"})  # a later run may do the cleaning
    assert res.status == "passed", res.summary
    left = sorted(p.name for p in (tmp_path / "build/bsc").iterdir())
    assert left == [], f"left behind for good: {left}"


def test_nothing_is_published_after_a_run_was_cancelled(tmp_path, quick_bsc, monkeypatch):
    real = os.replace

    def slow(*args, **kw):
        time.sleep(0.3)
        real(*args, **kw)

    monkeypatch.setattr(bsc_compile.os, "replace", slow)

    def published():
        return sorted(p.name for p in (tmp_path / "rtl_gen").glob("*.v"))

    async def go():
        await _cancelled(tmp_path, 0.2)
        at_the_end = published()
        await asyncio.sleep(1)
        return at_the_end, published()

    at_the_end, later = asyncio.run(go())
    assert later == at_the_end, f"the run had ended with {at_the_end}; later rtl_gen/ held {later}"
    assert at_the_end in ([], ["mkA.v", "mkB.v"])
    # With what was published, its record.
    assert (tmp_path / "rtl_gen/.sources.json").exists() == bool(at_the_end)


def test_a_cancel_before_the_first_rename_publishes_nothing(tmp_path, quick_bsc, monkeypatch):
    real = bsc_compile.check_hdl_source

    def slow(*args):
        time.sleep(0.2)
        real(*args)

    monkeypatch.setattr(bsc_compile, "check_hdl_source", slow)
    asyncio.run(_cancelled(tmp_path, 0.2))
    assert list((tmp_path / "rtl_gen").iterdir()) == [] and list((tmp_path / "build/bsc").iterdir()) == []


def test_failed_publish_changes_nothing(tmp_path, quick_bsc):
    _write(tmp_path, "rtl_gen/mkA.v", "module mkA; endmodule // old\n")
    (tmp_path / "rtl_gen/mkB.v").mkdir()  # a directory where the second file goes
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/P.bs"})
    assert res.status == "failed"
    assert "old" in (tmp_path / "rtl_gen/mkA.v").read_text(), "the compile failed, but mkA.v was replaced"
    assert "rtl_gen/mkB.v is a directory" in res.diagnostics[0].message
    assert sorted(p.name for p in (tmp_path / "rtl_gen").iterdir()) == ["mkA.v", "mkB.v"]


# ---------------- ordinary designs and their messages ----------------

TOP = """
    package Top where
    import {name}
    import BuildVector

    {{-# verilog mkTop #-}}
    mkTop :: Module (Reg (Bit 4))
    mkTop = mkReg ({value})
"""


@needs_tools
@pytest.mark.parametrize("name", ["Vector", "Prelude"])
def test_package_that_takes_the_place_of_a_library_package(tmp_path, name):
    _write(tmp_path, f"bh/{name}.bs", f"package {name} where\n\nflip :: Bit 4 -> Bit 4\nflip x = invert x\n")
    _write(tmp_path, "bh/Top.bs", TOP.format(name=name, value="flip 0"))
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/Top.bs"})
    assert res.status == "failed" and res.diagnostics[0].severity == "error"
    assert res.diagnostics[0].file == f"bh/{name}.bs" and "rename it" in res.diagnostics[0].message


@needs_tools
def test_package_named_like_a_library_package_that_no_other_needs(tmp_path):
    counter = _write(tmp_path, "bh/Counter.bs", "package Counter where\n\nstart :: Bit 4\nstart = 3\n")
    _write(tmp_path, "bh/Top.bs", TOP.format(name="Counter", value="start"))
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/Top.bs"})
    assert res.status == "passed", res.summary
    # It fails for another reason: a hint, after the error.
    counter.write_text("package Counter where\n\nbegin :: Bit 4\nbegin = 3\n")
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/Top.bs"})
    assert "Unbound variable `start'" in res.diagnostics[0].message
    assert [d.file for d in res.diagnostics if "library package Counter" in d.message] == ["bh/Counter.bs"]


@needs_tools
def test_a_message_that_starts_with_dpi_compiles(tmp_path):
    _write(tmp_path, "bh/S.bs", """
        package S where

        {-# verilog mkS #-}
        mkS :: Module (Reg (Bit 8))
        mkS = module
            r :: Reg (Bit 8) <- mkReg 0
            rules
                "full": when r == 255 ==> $display "DPI scale reached the maximum"
            return r
    """)
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/S.bs"})
    assert res.status == "passed", res.summary + " " + res.diagnostics[0].message


def test_strings_that_bsc_cannot_write():
    source = """package T where
        -- a → b, "→"
        {- "→" {- → -} "→" -}
        a = "µ and °C"
        b = "temperature → %d" ++ '"' ++ "≤"
        c = "say \\"→\\""
    """
    assert strings_bsc_cannot_write(source) == [(5, "→"), (5, "≤"), (6, "→")]


def test_only_files_that_bsc_compiled_are_named(tmp_path):
    """The directory has other .bs files too."""
    for name in ("Alpha", "Lib", "Top"):
        (tmp_path / f"{name}.bs").write_text(f'package {name} where\nx = "→"\n')
    lines = ["checking package dependencies", "compiling ./Lib.bs", "compiling Top.bs",
             "Internal Bluespec Compiler Error:"]
    found = bsc_compile._explained([], lines, tmp_path, tmp_path, "bh")
    assert [(d.file, d.line) for d in found] == [("bh/Lib.bs", 2), ("bh/Top.bs", 2)]


@needs_tools
def test_non_ascii_message_is_explained(tmp_path):
    _write(tmp_path, "bh/T.bs", """
        package T where

        {-# verilog mkT #-}
        mkT :: Module (Reg (Bit 8))
        mkT = module
            r :: Reg (Bit 8) <- mkReg 0
            rules
                "hot": when r > 90 ==> $display "temperature → %d" r
            return r
    """)
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/T.bs"})
    assert (res.status, res.diagnostics[0].file, res.diagnostics[0].line) == ("failed", "bh/T.bs", 8)
    assert "U+2192" in res.diagnostics[0].message


@needs_tools
def test_messages_name_the_workspace_file(tmp_path):
    _write(tmp_path, "bh/S.bs", """
        package S where

        interface S =
            go :: Bit 8 -> Action

        {-# verilog mkS #-}
        mkS :: Module S
        mkS = module
            interface
                go x = $display "go %d" x
    """)
    res, log = _run(BscCompileAdapter, tmp_path, {"file": "bh/S.bs"})
    assert 'at "bh/S.bs", line' in res.diagnostics[0].message
    assert "/src/" not in log and "compiling bh/S.bs" in log
