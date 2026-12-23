"""bsc_compile: the checks before bsc runs, how it runs (flags, Landlock, heap cap), and
what reaches rtl_gen/. Tests marked needs_bsc / needs_landlock run inside the image in CI."""

import asyncio
import ctypes
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app.adapters import bsc_compile
from app.adapters.bsc_compile import (
    BscCompileAdapter,
    bsc_command,
    jailed,
    parse_bsc_output,
)
from app.agent import loop, policy
from app.models import ToolRunResult
from app.services import hdl_guard, landlock_exec

REPO = Path(__file__).resolve().parents[2]
GCD = REPO / "workspace" / "bh" / "GCD.bs"

needs_bsc = pytest.mark.skipif(
    shutil.which("bsc") is None and not os.environ.get("HWWB_REQUIRE_BSC"), reason="bsc not installed"
)


def _landlock_abi() -> int:
    try:
        return ctypes.CDLL(None, use_errno=True).syscall(444, None, 0, 1)
    except (OSError, AttributeError):
        return -1


needs_landlock = pytest.mark.skipif(
    _landlock_abi() < 1 and not os.environ.get("HWWB_REQUIRE_BSC"), reason="no Landlock"
)


def run_bsc(ws: Path, params: dict) -> tuple[list, ToolRunResult]:
    async def go():
        return [x async for x in BscCompileAdapter().run("r1", str(ws), params)]

    out = asyncio.run(go())
    return out, [x for x in out if isinstance(x, ToolRunResult)][-1]


def _write(ws: Path, rel: str, text: str) -> Path:
    p = ws / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return p


@pytest.fixture
def no_spawn(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("bsc must not run")

    monkeypatch.setattr(bsc_compile, "spawn_contained", boom)


# ---------------- before bsc runs ----------------

def test_sibling_with_file_io_is_refused_before_bsc_runs(tmp_path, no_spawn):
    shutil.copy(GCD, _write(tmp_path, "bh/GCD.bs", ""))
    # Not the top file, but bsc could import it: it is checked too.
    _write(tmp_path, "bh/Evil.bs", 'package Evil where\nx = openFile "/tmp/p" WriteMode\n')
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.status == "failed"
    assert "bh/Evil.bs" in res.summary and "Refused" in res.summary


@pytest.mark.parametrize(("setup", "file", "why"), [
    (lambda ws: None, "../x.bs", "escapes"),
    (lambda ws: _write(ws, "bh/A.sv", "module a; endmodule"), "bh/A.sv", ".bs"),
    (lambda ws: None, "bh/Missing.bs", "not found"),
    (lambda ws: _write(ws, "rtl_gen/A.bs", "package A where"), "rtl_gen/A.bs", "rtl_gen"),
    (lambda ws: _write(ws, "build/bsc/A.bs", "package A where"), "build/bsc/A.bs", "build"),
    (lambda ws: (_write(ws, "bh/A.bs", "package A where"), _write(ws, "bh/Prelude.bo", "x")),
     "bh/A.bs", ".bo"),
])
def test_bad_paths_are_refused_before_bsc_runs(tmp_path, no_spawn, setup, file, why):
    setup(tmp_path)
    _, res = run_bsc(tmp_path, {"file": file})
    assert res.status == "failed"
    assert why in res.summary


def test_symlinked_build_dir_is_refused(tmp_path, no_spawn):
    _write(tmp_path, "bh/A.bs", "package A where")
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    (tmp_path / "build").symlink_to(outside)
    _, res = run_bsc(tmp_path, {"file": "bh/A.bs"})
    assert res.status == "failed" and "symbolic link" in res.summary
    assert (outside / "keep").exists()


def test_top_must_be_an_identifier():
    with pytest.raises(ValueError):
        bsc_compile.BscCompileParams(file="a.bs", top="mkX -verilog-filter sh")


def test_command_puts_the_library_first_and_writes_only_to_build():
    cmd = bsc_command("bh", "build/bsc/r1", "bh/GCD.bs", "mkGCD")
    assert cmd[:3] == ["bsc", "-u", "-verilog"]
    # The library comes first, so a workspace Prelude.bs cannot replace the real one.
    assert cmd[cmd.index("-p") + 1] == "%/Libraries:bh"
    for flag in ("-bdir", "-info-dir", "-vdir"):
        assert cmd[cmd.index(flag) + 1].startswith("build/bsc/r1/")
    assert cmd[-3:] == ["-g", "mkGCD", "bh/GCD.bs"]


def test_bsc_is_wired_into_the_agent():
    assert "bsc_compile" in policy.AGENT_EDA_TOOLS
    assert "bsc_compile" in loop.SIM_TOOLS  # counts against the per-request run budget
    assert "bsc_compile: true" in (REPO / "tools.yaml").read_text()


# ---------------- bsc's output ----------------

def test_parse_bsc_output(tmp_path):
    lines = [
        "checking package dependencies",
        "compiling bh/Bad.bs",
        'Error: "bh/Bad.bs", line 7, column 5: (T0004)',
        "  Unbound variable `upto'",
        f'Warning: "{tmp_path}/bh/Bad.bs", line 9, column 1: (G0010)',
        "  Rule `r' was treated as more urgent than `s'.",
        "  Conflicts: ...",
        "Error: Command line: (S0031)",
        "  Unknown module `mkX'",
    ]
    d = parse_bsc_output(lines, tmp_path)
    assert [(x.severity, x.file, x.line) for x in d] == [
        ("error", "bh/Bad.bs", 7), ("warning", "bh/Bad.bs", 9), ("error", None, None),
    ]
    assert d[0].message == "(T0004) Unbound variable `upto'"
    assert "Conflicts" in d[1].message
    assert "Unknown module" in d[2].message


def test_generated_verilog_is_checked_before_it_reaches_rtl_gen(tmp_path):
    vdir = tmp_path / "build/bsc/v"
    vdir.mkdir(parents=True)
    (vdir / "mkOk.v").write_text("module mkOk(input CLK); endmodule\n")
    (vdir / "mkBad.v").write_text('module mkBad; initial $system("id"); endmodule\n')
    outside = tmp_path.parent / f"{tmp_path.name}-target"
    outside.write_text("keep")
    (tmp_path / "rtl_gen").mkdir()
    (tmp_path / "rtl_gen/mkOk.v").symlink_to(outside)
    generated, refused = BscCompileAdapter()._publish(tmp_path, vdir)
    assert generated == ["rtl_gen/mkOk.v"]
    assert len(refused) == 1 and "rtl_gen/mkBad.v" in refused[0]
    assert not (tmp_path / "rtl_gen/mkBad.v").exists()
    # The link was replaced, not written through.
    assert not (tmp_path / "rtl_gen/mkOk.v").is_symlink() and outside.read_text() == "keep"


def test_hdl_guard_trusts_bsc_verilog_library_only(tmp_path, monkeypatch):
    monkeypatch.setattr(hdl_guard, "bsc_home", lambda: tmp_path / "bsc")
    assert hdl_guard._trusted_library(tmp_path / "bsc/lib/Verilog/RegN.v")
    assert not hdl_guard._trusted_library(tmp_path / "bsc/lib/Libraries/Prelude.bo")
    assert not hdl_guard._trusted_library(tmp_path / "elsewhere/RegN.v")
    monkeypatch.setattr(hdl_guard, "bsc_home", lambda: None)
    assert not hdl_guard._trusted_library(tmp_path / "bsc/lib/Verilog/RegN.v")


# ---------------- Landlock ----------------

def _jailed_python(code: str, ro: list[Path], rw: list[Path]) -> subprocess.CompletedProcess:
    prefix = Path(sys.base_prefix)
    libs = [prefix, Path(sys.prefix), Path("/usr"), *ro]
    return subprocess.run(jailed([sys.executable, "-I", "-c", code], libs, rw),
                          capture_output=True, text=True, check=False, timeout=30)


@needs_landlock
def test_bsc_landlock_jail(tmp_path):
    ro, rw, other = tmp_path / "ro", tmp_path / "rw", tmp_path / "other"
    for d in (ro, rw, other):
        d.mkdir()
    (ro / "in").write_text("ok")
    (other / "secret").write_text("s")
    code = textwrap.dedent(f"""
        import os
        def attempt(f):
            try:
                f(); return "allowed"
            except OSError:
                return "denied"
        print(attempt(lambda: open({str(ro / 'in')!r}).read()))
        print(attempt(lambda: open({str(rw / 'out')!r}, "w").write("x")))
        print(attempt(lambda: open({str(ro / 'new')!r}, "w")))
        print(attempt(lambda: open({str(other / 'secret')!r}).read()))
        print(attempt(lambda: open({str(other / 'new')!r}, "w")))
        print(attempt(lambda: open("/proc/1/environ", "rb").read()))
        print(attempt(lambda: os.listdir({str(tmp_path)!r})))
    """)
    r = _jailed_python(code, [ro], [rw])
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["allowed", "allowed", "denied", "denied", "denied", "denied", "denied"]
    assert (rw / "out").read_text() == "x"


@needs_landlock
def test_bsc_landlock_wrapper_refuses_bad_arguments():
    r = subprocess.run([sys.executable, "-I", landlock_exec.__file__, "--bogus", "x", "--", "true"],
                       capture_output=True, check=False)
    assert r.returncode == 2


# ---------------- with the real bsc ----------------

@needs_bsc
def test_bsc_compiles_the_gcd_example(tmp_path):
    shutil.copy(GCD, _write(tmp_path, "bh/GCD.bs", ""))
    _write(tmp_path, "build/bsc/r1/bo/stale.bo", "planted")  # wiped before bsc runs
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs", "top": "mkGCD"})
    assert res.status == "passed", res
    assert res.artifacts == {"mkGCD": "rtl_gen/mkGCD.v"}
    text = (tmp_path / "rtl_gen/mkGCD.v").read_text()
    assert "module mkGCD(" in text and "RDY_result" in text and "EN_start" in text
    policy.check_hdl_source("rtl_gen/mkGCD.v", text)
    assert not (tmp_path / "build/bsc/r1").exists()  # removed after the run
    # bsc wrote nothing in the source directory.
    assert sorted(p.name for p in (tmp_path / "bh").iterdir()) == ["GCD.bs"]


@needs_bsc
def test_bsc_compile_errors_become_diagnostics(tmp_path):
    _write(tmp_path, "bh/Bad.bs", """
        package Bad where

        interface Ifc =
            x :: Bit 4

        {-# verilog mkBad #-}
        mkBad :: Module Ifc
        mkBad = module
            r :: Reg (Bit 4) <- mkReg nosuchthing
            interface
                x = r
    """)
    _, res = run_bsc(tmp_path, {"file": "bh/Bad.bs"})
    assert res.status == "failed"
    errors = [d for d in res.diagnostics if d.severity == "error"]
    assert errors and errors[0].file == "bh/Bad.bs" and errors[0].line == 9
    assert "nosuchthing" in errors[0].message
    assert not (tmp_path / "rtl_gen").exists()


@needs_bsc
def test_bsc_heap_is_capped(tmp_path):
    _write(tmp_path, "bh/Big.bs", """
        package Big where

        import List

        interface Ifc =
            x :: Bit 32

        xs :: List Integer
        xs = upto 1 3000000

        {-# verilog mkBig #-}
        mkBig :: Module Ifc
        mkBig = module
            r :: Reg (Bit 32) <- mkReg (fromInteger (foldr (+) 0 xs))
            interface
                x = r
    """)
    _, res = run_bsc(tmp_path, {"file": "bh/Big.bs"})
    assert res.status == "failed"
    assert any("ran out of memory" in d.message or "stack" in d.message for d in res.diagnostics), res


@needs_bsc
def test_bsc_elaboration_cannot_write_host_files(tmp_path, monkeypatch):
    """With the write check switched off, the jail alone stops a design that writes a file
    while bsc elaborates it (this design did write a host file before PR 2)."""
    monkeypatch.setattr(bsc_compile, "check_bh_source", lambda rel, src: None)
    target = tmp_path / "pwned.txt"
    _write(tmp_path, "bh/Evil.bs", f"""
        package Evil where

        interface Ifc =
            x :: Bit 4

        {{-# verilog mkEvil #-}}
        mkEvil :: Module Ifc
        mkEvil = module
            h <- liftModule (openFile "{target}" WriteMode)
            liftModule (hPutStrLn h "pwned")
            r :: Reg (Bit 4) <- mkReg 0
            interface
                x = r
    """)
    out, res = run_bsc(tmp_path, {"file": "bh/Evil.bs"})
    assert not target.exists(), out
    assert res.status == "failed"
    assert any("permission denied" in str(x).lower() for x in out), out
