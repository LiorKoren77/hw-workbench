"""Known problems of bsc_compile, formal_check and the lint of bsc's output, found by a review
of these tools (A4-2 to A4-12): each test states the correct behaviour and is skipped until
its problem is fixed. needs_tools marks the ones that need the real tools, so the image."""

import asyncio
import os
import shutil
import textwrap
import time
from pathlib import Path

import pytest

from app.adapters import bsc_compile, formal_check
from app.adapters.bsc_compile import BscCompileAdapter
from app.adapters.formal_check import FormalCheckAdapter
from app.adapters.verilator_lint import VerilatorLintAdapter
from app.models import ToolRunResult

needs_tools = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("bsc", "sby", "z3", "verilator")) and not os.environ.get("HWWB_REQUIRE_BSC"),
    reason="bsc, sby, z3 or verilator not installed",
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


# ---------------- bsc's output in the other tools ----------------

@pytest.mark.skip(reason="A4-2: not fixed yet")
@needs_tools
def test_a4_2_bsc_output_with_display_lints(tmp_path):
    """The prompt says bsc's output, and RTL that instantiates it, lints as is."""
    _write(tmp_path, "bh/S.bs", """
        package S where

        {-# verilog mkS #-}
        mkS :: Module (Reg (Bit 8))
        mkS = module
            r :: Reg (Bit 8) <- mkReg 0
            rules
                "full": when r == 255 ==> $display "full"
            return r
    """)
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/S.bs"})
    assert res.status == "passed", res.summary
    res, _ = _run(VerilatorLintAdapter, tmp_path, {"files": ["rtl_gen/mkS.v"]})
    assert res.status == "passed", f"{res.summary} {res.diagnostics[0].message}"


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


@pytest.mark.skip(reason="A4-4: not fixed yet")
def test_a4_4_cancelled_run_leaves_no_run_directory(tmp_path, quick_bsc, monkeypatch):
    real = bsc_compile.new_run_dir

    def slow(*args):
        time.sleep(0.4)
        return real(*args)

    monkeypatch.setattr(bsc_compile, "new_run_dir", slow)

    async def go():
        await _cancelled(tmp_path, 0.2)
        await asyncio.sleep(0.6)

    asyncio.run(go())
    monkeypatch.setattr(bsc_compile, "new_run_dir", real)
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/P.bs"})  # a later run may do the cleaning
    assert res.status == "passed", res.summary
    left = sorted(p.name for p in (tmp_path / "build/bsc").iterdir())
    assert left == [], f"left behind for good: {left}"


@pytest.mark.skip(reason="A4-5: not fixed yet")
def test_a4_5_nothing_is_published_after_a_run_was_cancelled(tmp_path, quick_bsc, monkeypatch):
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


@pytest.mark.skip(reason="A4-6: not fixed yet")
def test_a4_6_failed_publish_changes_nothing(tmp_path, quick_bsc):
    _write(tmp_path, "rtl_gen/mkA.v", "module mkA; endmodule // old\n")
    (tmp_path / "rtl_gen/mkB.v").mkdir()  # a directory where the second file goes
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/P.bs"})
    assert res.status == "failed"
    assert "old" in (tmp_path / "rtl_gen/mkA.v").read_text(), "the compile failed, but mkA.v was replaced"


# ---------------- ordinary designs and their messages ----------------

@pytest.mark.skip(reason="A4-7: not fixed yet")
@needs_tools
def test_a4_7_memory_with_an_initial_file_can_be_checked(tmp_path):
    _write(tmp_path, "rtl/rom.sv", """
        module rom(input logic clk, input logic [1:0] a, output logic [7:0] q);
          logic [7:0] mem [0:3];
          initial $readmemh("rtl/rom.hex", mem);
          assign q = mem[a];
        `ifdef FORMAL
          always_ff @(posedge clk) assert (q < 8'd5);
        `endif
        endmodule
    """)
    _write(tmp_path, "rtl/rom.hex", "01\n02\n03\n04\n")
    runs = [_run(FormalCheckAdapter, tmp_path, {"files": files, "top": "rom", "depth": 3})[0]
            for files in (["rtl/rom.sv", "rtl/rom.hex"], ["rtl/rom.sv"])]
    assert "passed" in [r.status for r in runs], [r.summary for r in runs]


@pytest.mark.skip(reason="A4-8: not fixed yet")
@needs_tools
def test_a4_8_package_named_like_a_library_package(tmp_path):
    """Compile it, or say which file of the design has to be renamed."""
    _write(tmp_path, "bh/Vector.bs", "package Vector where\n\nflip :: Bit 4 -> Bit 4\nflip x = invert x\n")
    _write(tmp_path, "bh/Top.bs", """
        package Top where
        import Vector
        import BuildVector

        {-# verilog mkTop #-}
        mkTop :: Module (Reg (Bit 4))
        mkTop = mkReg (flip 0)
    """)
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/Top.bs"})
    said = [f"{d.file}: {d.message}" for d in res.diagnostics if d.severity == "error"]
    assert res.status == "passed" or any("bh/Vector.bs" in s for s in said), said


@pytest.mark.skip(reason="A4-9: not fixed yet")
@needs_tools
def test_a4_9_a_message_that_starts_with_dpi_compiles(tmp_path):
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


@pytest.mark.skip(reason="A4-10: not fixed yet")
@needs_tools
def test_a4_10_non_ascii_message_is_compiled_or_explained(tmp_path):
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
    where = [(d.file, d.line) for d in res.diagnostics if d.severity == "error"]
    assert res.status == "passed" or ("bh/T.bs", 8) in where, f"{where}: {res.diagnostics[0].message[:120]}"


@pytest.mark.skip(reason="A4-11: not fixed yet")
@needs_tools
def test_a4_11_messages_name_the_workspace_file(tmp_path):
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
    res, _ = _run(BscCompileAdapter, tmp_path, {"file": "bh/S.bs"})
    stale = [d.message for d in res.diagnostics if "build/bsc/" in d.message]
    assert not stale, stale[0][-90:]


@pytest.mark.skip(reason="A4-12: not fixed yet")
def test_a4_12_equivalence_skill_covers_uninitialised_state():
    """A RegFile design compared with itself fails: each copy starts with its own contents."""
    text = (Path(formal_check.__file__).parents[1] / "skills/formal-equivalence/SKILL.md").read_text()
    assert any(w in text for w in ("RegFile", "mkRegU", "uninitialised", "uninitialized")), (
        "the skill does not say what to do about memories and registers without a reset value")
