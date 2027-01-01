"""bsc_compile: the checks before bsc runs, how it runs (flags, Landlock, heap cap, output
caps), and what reaches rtl_gen/. Tests marked needs_bsc / needs_landlock run inside the
image in CI, under production's seccomp profile and limits."""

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
from app.services import bsc_sources, hdl_guard, landlock_exec, tool_jail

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


def _gcd(ws: Path, rel: str = "bh/GCD.bs") -> None:
    (ws / rel).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(GCD, ws / rel)


@pytest.fixture
def no_spawn(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("bsc must not run")

    monkeypatch.setattr(bsc_compile, "spawn_contained", boom)


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path.parent / f"{tmp_path.name}-bsc"
    (home / "bin").mkdir(parents=True)
    monkeypatch.setattr(bsc_compile, "bsc_home", lambda: home)
    return home


# ---------------- before bsc runs ----------------

def test_sibling_with_file_io_is_refused_before_bsc_runs(tmp_path, no_spawn):
    _gcd(tmp_path)
    # Not the top file, but bsc could import it: it is checked too.
    _write(tmp_path, "bh/Evil.bs", 'package Evil where\nx = openFile "/tmp/p" WriteMode\n')
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.status == "failed"
    assert "bh/Evil.bs" in res.summary and "Refused" in res.summary


@pytest.mark.parametrize(("setup", "file", "why"), [
    (lambda ws: None, "../x.bs", "escapes"),
    (lambda ws: _write(ws, "bh/A.sv", "module a; endmodule"), "bh/A.sv", ".bs"),
    (lambda ws: _write(ws, "bh/-g.bs", "package X where"), "bh/-g.bs", ".bs"),
    (lambda ws: None, "bh/Missing.bs", "not found"),
    (lambda ws: _write(ws, "rtl_gen/A.bs", "package A where"), "rtl_gen/A.bs", "rtl_gen"),
    (lambda ws: _write(ws, "build/bsc/A.bs", "package A where"), "build/bsc/A.bs", "build"),
])
def test_bad_paths_are_refused_before_bsc_runs(tmp_path, no_spawn, setup, file, why):
    setup(tmp_path)
    _, res = run_bsc(tmp_path, {"file": file})
    assert res.status == "failed"
    assert why in res.summary


def test_only_checked_bs_bytes_are_staged(tmp_path):
    _gcd(tmp_path)
    for other in ("Foo.bsv", "Prelude.bo", "Foo.ba", "notes.txt", "a-b.bs"):
        _write(tmp_path, f"bh/{other}", "anything")
    top, sources = BscCompileAdapter()._read_sources(tmp_path.resolve(), "bh/GCD.bs")
    assert top.name == "GCD.bs"
    assert list(sources) == ["GCD.bs"]  # bsc gets a copy of these only
    assert sources["GCD.bs"] == GCD.read_text()


def test_linked_or_special_sibling_is_refused_without_reading_it(tmp_path, no_spawn):
    _gcd(tmp_path)
    (tmp_path / "bh/Zero.bs").symlink_to("/dev/zero")
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.status == "failed" and "Zero.bs" in res.summary
    (tmp_path / "bh/Zero.bs").unlink()
    os.mkfifo(tmp_path / "bh/Pipe.bs")  # would block an ordinary open()
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.status == "failed" and "Pipe.bs" in res.summary and "regular" in res.summary


def test_oversized_source_is_refused(tmp_path, no_spawn):
    _write(tmp_path, "bh/Big.bs", "-- x\n" * (bsc_compile.MAX_SOURCE_BYTES // 5 + 10))
    _, res = run_bsc(tmp_path, {"file": "bh/Big.bs"})
    assert res.status == "failed" and "larger than" in res.summary


def test_symlinked_build_dir_is_refused(tmp_path, no_spawn, fake_home):
    _gcd(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    (tmp_path / "build").symlink_to(outside)
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.status == "failed" and "symbolic link" in res.summary
    assert sorted(p.name for p in outside.iterdir()) == ["keep"]


def test_top_must_be_an_identifier():
    with pytest.raises(ValueError):
        bsc_compile.BscCompileParams(file="a.bs", top="mkX -verilog-filter sh")


def test_command_puts_the_library_first_and_uses_only_the_run_dir():
    cmd = bsc_command("/opt/bsc/bin/bsc", "build/bsc/r1-x", "GCD.bs", "mkGCD")
    assert cmd[:3] == ["/opt/bsc/bin/bsc", "-u", "-verilog"]
    # The library comes first, so a Prelude.bs cannot replace the real one.
    assert cmd[cmd.index("-p") + 1] == "%/Libraries:build/bsc/r1-x/src"
    for flag in ("-bdir", "-info-dir", "-vdir"):
        assert cmd[cmd.index(flag) + 1].startswith("build/bsc/r1-x/out/")
    assert cmd[-3:] == ["-g", "mkGCD", "build/bsc/r1-x/src/GCD.bs"]


def test_bsc_is_wired_into_the_agent():
    assert "bsc_compile" in policy.AGENT_EDA_TOOLS
    assert "bsc_compile" in loop.SIM_TOOLS  # counts against the per-request run budget
    assert "bsc_compile: true" in (REPO / "tools.yaml").read_text()


# ---------------- a fake bsc: how the adapter runs it ----------------

class _FakeStdout:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def read(self, n):
        if not self.chunks:
            return b""
        c = self.chunks.pop(0)
        if c is None:  # never answers
            await asyncio.sleep(3600)
        return c


class FakeProc:
    def __init__(self, chunks, rc=0, hang=False):
        self.stdout = _FakeStdout(chunks)
        self._rc, self.hang = rc, hang
        self.returncode = None
        self.pid = 999999

    async def wait(self):
        if self.hang:
            await asyncio.sleep(3600)
        self.returncode = self._rc
        return self._rc


@pytest.fixture
def fake_bsc(monkeypatch, fake_home):
    seen: dict = {}

    def install(proc):
        async def spawn(cmd, **kw):
            seen.update(cmd=cmd, env=kw["env"], cwd=kw["cwd"])
            seen["run_dir"] = Path(kw["cwd"]) / cmd[cmd.index("-p") + 1].split(":")[1].removesuffix("/src")
            return proc

        async def killed(p, grace=0):  # like kill_process_group: an exit code stays
            seen["killed"] = True
            if p.returncode is None:
                p.returncode = -9

        monkeypatch.setattr(bsc_compile, "spawn_contained", spawn)
        monkeypatch.setattr(bsc_compile, "without_network", lambda c: c)
        monkeypatch.setattr(bsc_compile, "kill_process_group", killed)
        return seen

    return install


def test_bsc_gets_the_heap_cap_and_a_jail(tmp_path, fake_bsc, fake_home):
    _gcd(tmp_path)
    seen = fake_bsc(FakeProc([b"ok\n"]))
    run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert seen["env"]["GHCRTS"] == f"-M{bsc_compile.HEAP_CAP}" == "-M512m"
    cmd = seen["cmd"]
    assert cmd[2] == landlock_exec.__file__
    jail = cmd[:cmd.index("--")]
    ro = [jail[i + 1] for i, a in enumerate(jail) if a == "--ro"]
    rw = [jail[i + 1] for i, a in enumerate(jail) if a == "--rw"]
    run_dir = seen["run_dir"]
    assert str(run_dir / "src") in ro and str(tmp_path.resolve()) not in ro
    assert rw == [str(run_dir / "out"), os.devnull]
    assert cmd[cmd.index("--") + 1] == str(fake_home / "bin" / "bsc")
    assert not run_dir.exists()  # removed after the run


def test_long_and_endless_output_is_capped(tmp_path, fake_bsc, monkeypatch):
    _gcd(tmp_path)
    monkeypatch.setattr(bsc_compile, "MAX_LOG_LINES", 50)
    chunks = [b"x" * 200_000] + [b"line\n" * 1000] * 3  # no newline for 200 KB, then 3000 lines
    fake_bsc(FakeProc(chunks, rc=1))
    out, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    lines = [x for x in out if isinstance(x, str)]
    assert len(lines) < 60 and all(len(x) <= bsc_compile.MAX_LINE_CHARS + 50 for x in lines)
    assert any("more output line(s) not shown" in x for x in lines)
    assert res.status == "failed"


def test_bsc_that_never_finishes_is_killed(tmp_path, fake_bsc, monkeypatch):
    _gcd(tmp_path)
    monkeypatch.setattr(bsc_compile, "COMPILE_TIMEOUT_S", 0.2)
    seen = fake_bsc(FakeProc([b"started\n"], hang=True))  # closes its output, keeps running
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.status == "failed" and "did not finish" in res.summary
    assert seen.get("killed")


def test_no_landlock_is_reported(tmp_path, fake_bsc):
    _gcd(tmp_path)
    fake_bsc(FakeProc([b"landlock_exec: Landlock is not available\n"], rc=landlock_exec.LANDLOCK_UNAVAILABLE))
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.status == "failed" and "no Landlock" in res.diagnostics[0].message


def test_a_failure_without_bsc_errors_still_explains_itself(tmp_path, fake_bsc):
    _gcd(tmp_path)
    fake_bsc(FakeProc([b"landlock_exec: cannot open a path to allow\n"], rc=1))
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.diagnostics[0].severity == "error"
    assert "cannot open a path" in res.diagnostics[0].message


def test_files_written_by_a_compromised_bsc_never_reach_rtl_gen(tmp_path, fake_bsc):
    """bsc exits 0 but left a link to the server's environment and a FIFO among its
    output: nothing is published, nothing is followed, nothing blocks."""
    _gcd(tmp_path)
    seen = fake_bsc(FakeProc([b"Verilog file created\n"]))

    async def spawn(cmd, **kw):
        run_dir = Path(kw["cwd"]) / cmd[cmd.index("-p") + 1].split(":")[1].removesuffix("/src")
        v = run_dir / "out" / "v"
        (v / "mkOk.v").write_text("module mkOk(input CLK); endmodule\n")
        (v / "env.v").symlink_to("/proc/self/environ")
        os.mkfifo(v / "hang.v")
        seen["run_dir"] = run_dir
        return FakeProc([b"done\n"])

    bsc_compile.spawn_contained = spawn  # restored by monkeypatch in fake_bsc
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.status == "failed"
    assert not (tmp_path / "rtl_gen").exists()
    text = " ".join(d.message for d in res.diagnostics)
    assert "env.v" in text and "hang.v" in text


# ---------------- bsc's output ----------------

def test_parse_bsc_output():
    lines = [
        "checking package dependencies",
        "compiling bh/Bad.bs",
        'Warning: "bh/Bad.bs", line 9, column 1: (G0010)',
        "  Rule `r' was treated as more urgent than `s'.",
        "",
        "  Conflicts: ...",
        'Error: "bh/Bad.bs", line 7, column 5: (T0004)',
        "  Unbound variable `upto'",
        'Error: "bh/Bad.bs", line 34: (P0005)',  # at the end of the file, bsc gives no column
        "  Unexpected end of file; expected \"=\"",
        "Error: Command line: (S0031)",
        "  Unknown module `mkX'",
    ]
    d = parse_bsc_output(lines)
    assert [(x.severity, x.file, x.line) for x in d] == [  # errors first
        ("error", "bh/Bad.bs", 7), ("error", "bh/Bad.bs", 34), ("error", None, None), ("warning", "bh/Bad.bs", 9),
    ]
    assert d[0].message == "(T0004) Unbound variable `upto'"
    assert "Unknown module" in d[2].message
    assert "Conflicts" in d[3].message  # kept across the blank line


def test_errors_survive_many_warnings():
    lines = []
    for i in range(80):
        lines += [f'Warning: "a.bs", line {i}, column 1: (G0010)', "  w"]
    lines += ['Error: "a.bs", line 99, column 1: (T0004)', "  e"]
    d = parse_bsc_output(lines)
    assert len(d) == bsc_compile.MAX_DIAGNOSTICS and d[0].severity == "error" and d[0].line == 99


def test_generated_verilog_is_published_all_or_nothing(tmp_path):
    vdir = tmp_path / "v"
    vdir.mkdir()
    (vdir / "mkOk.v").write_text("module mkOk(input CLK); endmodule\n")
    (vdir / "mkBad.v").write_text('module mkBad; initial $system("id"); endmodule\n')
    generated, refused = BscCompileAdapter()._publish(tmp_path, vdir)
    assert generated == [] and len(refused) == 1 and "rtl_gen/mkBad.v" in refused[0]
    assert not (tmp_path / "rtl_gen").exists()


def test_published_files_replace_links_and_never_follow_them(tmp_path):
    vdir = tmp_path / "v"
    vdir.mkdir()
    (vdir / "mkOk.v").write_text("module mkOk(input CLK); endmodule\n")
    outside = tmp_path.parent / f"{tmp_path.name}-target"
    outside.write_text("keep")
    (tmp_path / "rtl_gen").mkdir()
    (tmp_path / "rtl_gen/mkOk.v").symlink_to(outside)
    generated, refused = BscCompileAdapter()._publish(tmp_path, vdir)
    assert (generated, refused) == (["rtl_gen/mkOk.v"], [])
    assert not (tmp_path / "rtl_gen/mkOk.v").is_symlink() and outside.read_text() == "keep"
    assert sorted(p.name for p in (tmp_path / "rtl_gen").iterdir()) == ["mkOk.v"]  # no temp left


def test_publish_refuses_odd_names_and_oversized_files(tmp_path, monkeypatch):
    vdir = tmp_path / "v"
    vdir.mkdir()
    (vdir / ".hidden.v").write_text("module x; endmodule\n")
    _, refused = BscCompileAdapter()._publish(tmp_path, vdir)
    assert refused and "unexpected file" in refused[0]
    (vdir / ".hidden.v").unlink()
    monkeypatch.setattr(bsc_compile, "MAX_VERILOG_BYTES", 10)
    (vdir / "mkBig.v").write_text("module mkBig; endmodule\n")
    _, refused = BscCompileAdapter()._publish(tmp_path, vdir)
    assert refused and "larger than" in refused[0]


def test_run_dir_removal_survives_chmod_000(tmp_path):
    run = tmp_path / "run"
    (run / "out" / "locked").mkdir(parents=True)
    (run / "out" / "locked" / "f").write_text("x")
    os.chmod(run / "out" / "locked", 0)
    os.chmod(run / "out", 0o500)
    tool_jail.remove_tree(run)
    assert not run.exists()


def test_hdl_guard_trusts_only_bsc_library_modules(tmp_path, monkeypatch):
    monkeypatch.setattr(hdl_guard, "bsc_home", lambda: tmp_path / "bsc")
    lib = tmp_path / "bsc/lib/Verilog"
    assert hdl_guard._trusted_library(lib / "RegN.v")
    assert not hdl_guard._trusted_library(lib / "main.v")
    assert not hdl_guard._trusted_library(lib / "sub/RegN.v")
    assert not hdl_guard._trusted_library(lib / "RegN.sv.inc")
    assert not hdl_guard._trusted_library(tmp_path / "bsc/lib/Libraries/Prelude.bo")
    assert not hdl_guard._trusted_library(tmp_path / "elsewhere/RegN.v")
    monkeypatch.setattr(hdl_guard, "bsc_home", lambda: None)
    assert not hdl_guard._trusted_library(lib / "RegN.v")


# ---------------- Landlock ----------------

def _jailed_python(code: str, ro: list[Path], rw: list[Path]) -> subprocess.CompletedProcess:
    libs = [Path(sys.base_prefix), Path(sys.prefix), Path("/usr"), *ro]
    return subprocess.run(jailed([sys.executable, "-I", "-S", "-c", code], libs, rw),
                          capture_output=True, text=True, check=False, timeout=30)


@needs_landlock
def test_bsc_landlock_jail(tmp_path):
    ro, rw, other = tmp_path / "ro", tmp_path / "rw", tmp_path / "other"
    for d in (ro, rw, other):
        d.mkdir()
    (ro / "in").write_text("ok")
    (other / "secret").write_text("s")
    shutil.copy("/bin/true", rw / "prog")
    code = textwrap.dedent(f"""
        import os
        def attempt(f):
            try:
                f(); return "allowed"
            except OSError:
                return "denied"
        rw = {str(rw)!r}
        print(attempt(lambda: open({str(ro / 'in')!r}).read()))
        print(attempt(lambda: open(rw + "/out", "w").write("x")))
        print(attempt(lambda: os.mkdir(rw + "/d")))
        print(attempt(lambda: open({str(ro / 'new')!r}, "w")))
        print(attempt(lambda: open({str(other / 'secret')!r}).read()))
        print(attempt(lambda: open({str(other / 'new')!r}, "w")))
        print(attempt(lambda: open("/proc/1/environ", "rb").read()))
        print(attempt(lambda: os.listdir({str(tmp_path)!r})))
        print(attempt(lambda: os.symlink("/proc/self/environ", rw + "/env.v")))
        print(attempt(lambda: os.mkfifo(rw + "/f.v")))
        print(attempt(lambda: os.link({str(other / 'secret')!r}, rw + "/hard")))
        print(attempt(lambda: os.execv(rw + "/prog", ["prog"])))
    """)
    r = _jailed_python(code, [ro], [rw])
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["allowed", "allowed", "allowed"] + ["denied"] * 9
    assert (rw / "out").read_text() == "x"


@needs_landlock
def test_a_jailed_tool_cannot_change_a_file_s_metadata(tmp_path):
    """Landlock has no right for it. The calls say that they worked: tools copy files with their mode."""
    rw, other = tmp_path / "rw", tmp_path / "other"
    rw.mkdir()
    other.write_text("x")
    other.chmod(0o640)
    os.utime(other, (1000, 1000))
    code = textwrap.dedent(f"""
        import ctypes, os
        fd = os.open({str(rw)!r}, os.O_RDONLY)
        for f in ({str(other)!r}, {str(rw)!r}, fd):
            os.chmod(f, 0)
            os.utime(f, (1, 1))
            os.chown(f, os.getuid(), os.getgid())
            os.setxattr(f, "user.x", b"1")
        os.utime({str(other)!r}, (1, 1), follow_symlinks=False)
        os.lchown({str(other)!r}, os.getuid(), os.getgid())
        libc = ctypes.CDLL(None)
        print(libc.syscall(452, -100, {str(other).encode()!r}, 0, 0))  # fchmodat2
        # The same calls as the kernel's x32 interface has them.
        print(libc.syscall(0x40000000 + 90, {str(other).encode()!r}, 0) if os.uname().machine == "x86_64" else -1)
        print(os.waitstatus_to_exitcode(os.system("chmod 0 {other}")))
        # The attribute flags: done with no file at all, so nothing was done. Another request is an error.
        print([libc.ioctl(-1, ctypes.c_ulong(n), 0) for n in (0x40086602, 0x401C5820, 0x40806685, 0x80086601)])
    """)
    r = _jailed_python(code, [], [rw])
    assert (r.returncode, r.stdout.split()) == (0, ["0", "-1", "0", "[0,", "0,", "0,", "-1]"]), r.stderr
    info = other.stat()
    assert (info.st_mode & 0o777, info.st_mtime) == (0o640, 1000) and rw.stat().st_mode & 0o700 == 0o700
    assert os.listxattr(rw) == []


@needs_landlock
def test_the_kernel_ends_a_tool_before_the_server_when_memory_runs_out(tmp_path):
    proc = subprocess.Popen(jailed(["/bin/sh", "-c", "echo; read x"], [Path("/usr"), Path("/bin"), Path("/lib"),
                            *(p for p in (Path("/lib64"),) if p.exists())], []),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert proc.stdout.readline() == b"\n"
        assert Path(f"/proc/{proc.pid}/oom_score_adj").read_text().strip() == "1000"
    finally:
        proc.communicate(b"\n", timeout=10)


@needs_landlock
def test_a_cache_directory_is_written_but_no_program_is_run_from_it(tmp_path):
    cache, rw, ro = tmp_path / "cache", tmp_path / "rw", tmp_path / "ro"
    for d in (cache, rw, ro):
        (d / "sub").mkdir(parents=True)
        (d / "f").write_text("x")
    shutil.copy("/bin/true", cache / "prog")
    code = textwrap.dedent(f"""
        import os
        def attempt(f):
            try:
                f(); return "allowed"
            except OSError:
                return "denied"
        cache, rw, ro = {str(cache)!r}, {str(rw)!r}, {str(ro)!r}
        print(attempt(lambda: os.rename(cache + "/f", cache + "/sub/f")))
        print(attempt(lambda: os.symlink("x", cache + "/link")))
        print(attempt(lambda: os.rename(rw + "/f", rw + "/sub/f")))
        print(attempt(lambda: os.symlink("x", rw + "/link")))
        print(attempt(lambda: os.rename(cache + "/sub/f", ro + "/f2")))
        print(attempt(lambda: os.execv(cache + "/prog", ["prog"])))
    """)
    libs = [Path(sys.base_prefix), Path(sys.prefix), Path("/usr"), ro]
    r = subprocess.run(jailed([sys.executable, "-I", "-S", "-c", code], libs, [rw], [cache]),
                       capture_output=True, text=True, check=False, timeout=30)
    first = "allowed" if _landlock_abi() >= 2 else "denied"  # moving between directories came with ABI 2
    assert r.returncode == 0 and r.stdout.split() == [first, "allowed"] + ["denied"] * 4, r


def test_bsc_landlock_wrapper_fails_closed(tmp_path, monkeypatch):
    """Without Landlock the wrapper exits 97 and never runs the command."""
    marker = tmp_path / "ran"

    class Fn:
        def __call__(self, *a):
            return -1

    class NoLandlock:
        def __init__(self, *a, **k):
            self.syscall, self.prctl = Fn(), Fn()

    monkeypatch.setattr(landlock_exec.ctypes, "CDLL", NoLandlock)
    monkeypatch.setattr(landlock_exec.os, "execvp", lambda *a: marker.write_text("x"))
    monkeypatch.setattr(landlock_exec, "end_first", lambda: None)  # it would mark pytest itself
    with pytest.raises(SystemExit) as exc:
        landlock_exec.main(["--rw", str(tmp_path), "--", "touch", str(marker)])
    assert exc.value.code == landlock_exec.LANDLOCK_UNAVAILABLE
    assert not marker.exists()


def test_bsc_landlock_wrapper_refuses_bad_arguments():
    r = subprocess.run([sys.executable, "-I", landlock_exec.__file__, "--bogus", "x", "--", "true"],
                       capture_output=True, check=False)
    assert r.returncode == 2


# ---------------- with the real bsc ----------------

@needs_bsc
def test_bsc_compiles_the_gcd_example(tmp_path):
    _gcd(tmp_path)
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs", "top": "mkGCD"})
    assert res.status == "passed", res
    assert res.artifacts == {"mkGCD": "rtl_gen/mkGCD.v"}
    text = (tmp_path / "rtl_gen/mkGCD.v").read_text()
    assert "module mkGCD(" in text and "RDY_result" in text and "EN_start" in text
    policy.check_hdl_source("rtl_gen/mkGCD.v", text)
    assert list((tmp_path / "build/bsc").iterdir()) == []  # the run directory is gone
    assert sorted(p.name for p in (tmp_path / "bh").iterdir()) == ["GCD.bs"]


needs_cocotb = pytest.mark.skipif(
    shutil.which("cocotb-config") is None and not os.environ.get("HWWB_REQUIRE_BSC"),
    reason="cocotb not installed",
)


@needs_bsc
@needs_cocotb
def test_bsc_output_simulates_with_cocotb(tmp_path):
    """bsc's Verilog in rtl_gen/, using a bsc library module (FIFO2), goes through the
    design guard and builds and runs under verilator_sim, with the workspace's Makefile."""
    from app.adapters.verilator_sim import VerilatorSimAdapter

    _write(tmp_path, "bh/Q.bs", """
        package Q where

        import FIFO

        interface Q =
            put :: Bit 8 -> Action
            get :: ActionValue (Bit 8)

        {-# verilog mkQ #-}
        mkQ :: Module Q
        mkQ =
          module
            f :: FIFO (Bit 8) <- mkFIFO
            interface
              put v = f.enq v
              get = do
                  f.deq
                  return f.first
    """)
    _, res = run_bsc(tmp_path, {"file": "bh/Q.bs"})
    assert res.status == "passed", res
    assert "FIFO2" in (tmp_path / "rtl_gen/mkQ.v").read_text()

    tb = tmp_path / "tb_q"
    tb.mkdir()
    makefile = (REPO / "workspace/tb/Makefile").read_text()
    makefile = makefile.replace("TOPLEVEL = soc_top", "TOPLEVEL = mkQ").replace("MODULE = test_soc", "MODULE = test_q")
    (tb / "Makefile").write_text(makefile)
    _write(tmp_path, "tb_q/test_q.py", """
        import cocotb
        from cocotb.clock import Clock
        from cocotb.triggers import FallingEdge, RisingEdge

        @cocotb.test()
        async def fifo_roundtrip(dut):
            cocotb.start_soon(Clock(dut.CLK, 10, unit="ns").start())
            dut.RST_N.value = 0
            dut.EN_put.value = 0
            dut.EN_get.value = 0
            for _ in range(3):
                await RisingEdge(dut.CLK)
            dut.RST_N.value = 1
            await FallingEdge(dut.CLK)
            assert dut.RDY_get.value == 0
            assert dut.RDY_put.value == 1
            dut.put_1.value = 0x5A
            dut.EN_put.value = 1
            await FallingEdge(dut.CLK)
            dut.EN_put.value = 0
            assert dut.RDY_get.value == 1
            assert dut.get.value == 0x5A
    """)

    async def go():
        return [x async for x in VerilatorSimAdapter().run("r2", str(tmp_path), {"tb_dir": "tb_q", "coverage": False})]

    out = asyncio.run(go())
    sim = [x for x in out if isinstance(x, ToolRunResult)][-1]
    log = "\n".join(str(x) for x in out if isinstance(x, str))
    assert sim.status == "passed", (sim, log[-3000:])
    assert sim.metadata["tests"]["passed"] == 1
    assert "Checking 1 RTL file(s)" in log
    assert "BSC_VERILOG_LIB=" in log and "VERILOG_SOURCES=" in log


# Everyday library modules that Verilator warns about.
LIB_BS = """
        package Lib where

        import FIFO
        import RegFile
        import BRAMCore

        interface Lib =
            sized :: FIFO (Bit 8)
            loopy :: FIFO (Bit 8)
            regs  :: RegFile (Bit 4) (Bit 8)
            mem   :: BRAM_DUAL_PORT (Bit 4) (Bit 8)

        {-# verilog mkLib #-}
        mkLib :: Clock -> Reset -> Module Lib
        mkLib clkB rstB = module
            clkA <- exposeCurrentClock
            rstA <- exposeCurrentReset
            s :: FIFO (Bit 8) <- mkSizedFIFO 8
            l :: FIFO (Bit 8) <- mkLFIFO
            r :: RegFile (Bit 4) (Bit 8) <- mkRegFileFull
            m :: BRAM_DUAL_PORT (Bit 4) (Bit 8) <- mkSyncBRAMCore2 16 False clkA rstA clkB rstB
            interface
                sized = s
                loopy = l
                regs = r
                mem = m

        {-# verilog mkOther #-}
        mkOther :: Module (RegFile (Bit 4) (Bit 8))
        mkOther = mkRegFileFull
    """


@needs_bsc
@needs_cocotb
def test_cocotb_sim_of_bsc_library_modules(tmp_path):
    """Everyday library modules that Verilator warns about: a sized and a one-place FIFO, a
    RegFile, a memory with two clocks. No warning in bsc's own code stops the build, also not
    one in a module this testbench does not use, and the design works."""
    _write(tmp_path, "bh/Lib.bs", LIB_BS)
    _, res = run_bsc(tmp_path, {"file": "bh/Lib.bs"})
    assert res.status == "passed", res
    text = (tmp_path / "rtl_gen/mkLib.v").read_text()
    assert all(f"  {m} " in text for m in ("SizedFIFO", "FIFOL1", "RegFile", "BRAM2")), text
    assert (tmp_path / "rtl_gen/mkOther.v").is_file()

    makefile = (REPO / "workspace/tb/Makefile").read_text()
    makefile = makefile.replace("TOPLEVEL = soc_top", "TOPLEVEL = mkLib").replace("MODULE = test_soc", "MODULE = test_l")
    _write(tmp_path, "tb/Makefile", makefile)
    _write(tmp_path, "tb/test_l.py", """
        import cocotb
        from cocotb.clock import Clock
        from cocotb.triggers import FallingEdge

        async def reset(dut):
            for name in ("sized_enq", "sized_deq", "sized_clear", "loopy_enq", "loopy_deq",
                         "loopy_clear", "regs_upd", "mem_a_put", "mem_b_put"):
                dut["EN_" + name].value = 0
            dut.RST_N.value = 0
            dut.RST_N_rstB.value = 0
            cocotb.start_soon(Clock(dut.CLK, 10, unit="ns").start())
            cocotb.start_soon(Clock(dut.CLK_clkB, 14, unit="ns").start())
            for _ in range(4):
                await FallingEdge(dut.CLK)
            dut.RST_N.value = 1
            dut.RST_N_rstB.value = 1
            await FallingEdge(dut.CLK)

        @cocotb.test()
        async def fifos_keep_the_order(dut):
            await reset(dut)
            dut.EN_sized_enq.value = 1
            for v in range(1, 9):
                assert dut.RDY_sized_enq.value == 1
                dut.sized_enq_1.value = v
                await FallingEdge(dut.CLK)
            dut.EN_sized_enq.value = 0
            assert dut.RDY_sized_enq.value == 0  # full
            dut.EN_sized_deq.value = 1
            for v in range(1, 9):
                assert dut.sized_first.value == v
                await FallingEdge(dut.CLK)
            dut.EN_sized_deq.value = 0
            assert dut.RDY_sized_deq.value == 0  # empty

            assert dut.RDY_loopy_deq.value == 0
            dut.loopy_enq_1.value = 0x5A
            dut.EN_loopy_enq.value = 1
            await FallingEdge(dut.CLK)
            dut.loopy_enq_1.value = 0xC3  # in, while the first one leaves
            dut.EN_loopy_deq.value = 1
            assert dut.loopy_first.value == 0x5A
            await FallingEdge(dut.CLK)
            assert dut.loopy_first.value == 0xC3

        @cocotb.test()
        async def memories_hold_what_was_written(dut):
            await reset(dut)
            dut.regs_upd_1.value = 3
            dut.regs_upd_2.value = 0xAB
            dut.EN_regs_upd.value = 1
            await FallingEdge(dut.CLK)
            dut.EN_regs_upd.value = 0
            dut.regs_sub_1.value = 3
            await FallingEdge(dut.CLK)
            assert dut.regs_sub.value == 0xAB

            ports = ((dut.CLK, "a", 2, 0x11), (dut.CLK_clkB, "b", 5, 0x22))
            for write in (1, 0):  # each port writes its word, then reads the other port's
                for (clk, port, own, value), (_, _, other, expected) in zip(ports, ports[::-1], strict=True):
                    await FallingEdge(clk)
                    dut[f"mem_{port}_put_write"].value = write
                    dut[f"mem_{port}_put_address"].value = own if write else other
                    dut[f"mem_{port}_put_datain"].value = value
                    dut[f"EN_mem_{port}_put"].value = 1
                    await FallingEdge(clk)
                    dut[f"EN_mem_{port}_put"].value = 0
                    if not write:
                        assert dut[f"mem_{port}_read"].value == expected
    """)
    res, log = _simulate(tmp_path, coverage=False)
    assert res.status == "passed", (res, log)
    assert res.metadata["tests"]["passed"] == 2, (res, log)


@needs_bsc
def test_bsc_output_lints_as_is(tmp_path):
    """What the prompt promises: bsc's output, and hand-written RTL that instantiates it, lint
    without a word about bsc's own code. Hand-written RTL still gets its warnings."""
    from app.adapters.verilator_lint import VerilatorLintAdapter

    def lint(**params):
        async def go():
            return [x async for x in VerilatorLintAdapter().run("r2", str(tmp_path), params)]

        return asyncio.run(go())[-1]

    _write(tmp_path, "bh/Lib.bs", LIB_BS)
    _write(tmp_path, "bh/Say.bs", """
        package Say where

        import FIFO

        {-# verilog mkSay #-}
        mkSay :: Module (FIFO (Bit 8))
        mkSay = module
            f :: FIFO (Bit 8) <- mkSizedFIFO 8
            rules
                "say": when f.first == 255 ==> $display "full"
            return f
    """)
    for package in ("Lib", "Say"):
        _, res = run_bsc(tmp_path, {"file": f"bh/{package}.bs"})
        assert res.status == "passed", res
    assert "#0;" in (tmp_path / "rtl_gen/mkSay.v").read_text()
    for files in (["rtl_gen/mkLib.v"], ["rtl_gen/mkOther.v"], ["rtl_gen/mkSay.v"], ["rtl_gen/mkLib.v", "rtl_gen/mkSay.v"]):
        res = lint(files=files)
        assert res.status == "passed", (files, res)

    top = """
        module top (
            input logic CLK, RST_N, put, get, clear,
            input logic [7:0] d,
            output logic [7:0] q,
            output logic full, empty
        );
            logic can_put, can_get, can_clear, valid;
            mkSay u_say (
                .CLK, .RST_N, .enq_1(d), .EN_enq(put), .RDY_enq(can_put), .EN_deq(get), .RDY_deq(can_get),
                .first(q), .RDY_first(valid), .EN_clear(clear), .RDY_clear(can_clear)
            );
            assign full = !can_put;
            assign empty = !(can_get && valid && can_clear);
        endmodule
    """
    _write(tmp_path, "rtl/top.sv", top)
    res = lint()
    assert res.status == "passed", res
    _write(tmp_path, "rtl/top.sv", top.replace("logic can_put,", "logic forgotten, can_put,"))
    res = lint()
    assert res.status == "failed", res
    assert [d.file for d in res.diagnostics] == ["rtl/top.sv"] and "forgotten" in res.diagnostics[0].message, res


@needs_cocotb
def test_violated_rtl_assertion_fails_the_simulation(tmp_path):
    """The cocotb test itself passes; only the RTL's own assertion sees the bad value. The
    Makefile here lacks --assert: the adapter turns assertions on for any testbench."""
    from app.adapters.verilator_sim import VerilatorSimAdapter

    _write(tmp_path, "rtl/chk.sv", """
        module chk(input logic clk, input logic [3:0] a);
            always_ff @(posedge clk) begin
                holds: assert (a != 4'd8);
                no_nine: assert (a != 4'd9) else $error("a is %0d", a);
            end
        endmodule
    """)
    makefile = (REPO / "workspace/tb/Makefile").read_text().replace("--assert ", "")
    makefile = makefile.replace("TOPLEVEL = soc_top", "TOPLEVEL = chk").replace("MODULE = test_soc", "MODULE = test_a")
    _write(tmp_path, "tb/Makefile", makefile)
    _write(tmp_path, "tb/test_a.py", """
        import cocotb
        from cocotb.clock import Clock
        from cocotb.triggers import ClockCycles

        @cocotb.test()
        async def drives_nine(dut):
            dut.a.value = 9
            cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
            await ClockCycles(dut.clk, 3)
    """)

    async def go():
        return [x async for x in VerilatorSimAdapter().run("r3", str(tmp_path), {"coverage": False})]

    out = asyncio.run(go())
    log = "\n".join(str(x) for x in out if isinstance(x, str))
    assert out[-1].status == "failed", (out[-1], log[-3000:])
    chk = tmp_path / "rtl/chk.sv"
    line = 1 + chk.read_text().splitlines().index(next(ln for ln in chk.read_text().splitlines() if "no_nine" in ln))
    first = out[-1].diagnostics[0]
    assert (first.severity, first.file, first.line) == ("error", str(chk), line), (out[-1], log[-3000:])
    assert "no_nine" in first.message and "a is 9" in first.message


CNT = """
    `include "cfg.svh"
    module cnt(input logic clk, output logic [7:0] q);
        initial q = 0;
        always_ff @(posedge clk) q <= q + `STEP;
    endmodule
"""


def _cnt_workspace(ws: Path, rtl: str = CNT) -> None:
    """A counter, and a test that passes only if it counts by one."""
    _write(ws, "rtl/cnt.sv", rtl)
    _write(ws, "tb/cfg.svh", "`define STEP 8'd1\n")
    makefile = (REPO / "workspace/tb/Makefile").read_text()
    makefile = makefile.replace("TOPLEVEL = soc_top", "TOPLEVEL = cnt").replace("MODULE = test_soc", "MODULE = test_c")
    _write(ws, "tb/Makefile", makefile)
    _write(ws, "tb/test_c.py", """
        import cocotb
        from cocotb.clock import Clock
        from cocotb.triggers import ClockCycles

        @cocotb.test()
        async def counts_by_one(dut):
            cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
            await ClockCycles(dut.clk, 2)
            before = int(dut.q.value)
            await ClockCycles(dut.clk, 1)
            assert int(dut.q.value) == before + 1
    """)


def _simulate(ws: Path, **params) -> tuple[ToolRunResult, str]:
    from app.adapters.verilator_sim import VerilatorSimAdapter

    async def go():
        return [x async for x in VerilatorSimAdapter().run("r4", str(ws), params)]

    out = asyncio.run(go())
    return out[-1], "\n".join(x for x in out if isinstance(x, str))[-3000:]


@needs_cocotb
def test_a_memory_file_has_one_name_in_the_simulation_and_the_formal_check(tmp_path):
    from app.adapters.formal_check import FormalCheckAdapter

    _cnt_workspace(tmp_path, """
        module cnt(input logic clk, output logic [7:0] q);
            logic [7:0] step [0:0];
            initial $readmemh("first.txt", step);
            initial q = 0;
            always_ff @(posedge clk) q <= q + step[0];
            always_ff @(posedge clk) assert (step[0] == 8'd1);
        endmodule
    """)
    files = {"files": ["rtl/cnt.sv", "tb/first.txt"], "top": "cnt", "depth": 3}

    def formal():
        async def go():
            return [x async for x in FormalCheckAdapter().run("r5", str(tmp_path), files)][-1]
        return asyncio.run(go())

    _write(tmp_path, "tb/first.txt", "01\n")
    res, log = _simulate(tmp_path, coverage=False)
    assert res.status == "passed", (res, log)
    assert formal().status == "passed"
    (tmp_path / "tb/first.txt").unlink()
    res, log = _simulate(tmp_path, coverage=False)
    assert res.status == "failed" and any(
        d.severity == "error" and "$readmem file not found" in d.message for d in res.diagnostics), (res, log)


@needs_cocotb
def test_cocotb_sim_is_built_from_the_files_as_they_are_now(tmp_path):
    """Changes that file times do not show: an included header, and a source replaced by
    one with an older time. Then no source at all, with the last build still there. The
    Makefile sets its own build directory, which must not matter."""
    _cnt_workspace(tmp_path)
    makefile = tmp_path / "tb/Makefile"
    makefile.write_text("SIM_BUILD = other\n" + makefile.read_text())
    res, log = _simulate(tmp_path, coverage=False)
    assert res.status == "passed", (res, log)

    (tmp_path / "tb/cfg.svh").write_text("`define STEP 8'd2\n")
    res, log = _simulate(tmp_path, coverage=False)
    assert res.status == "failed" and "1/1 tests failed" in res.summary, (res, log)

    (tmp_path / "tb/cfg.svh").write_text("`define STEP 8'd1\n")
    older = _write(tmp_path, "rtl/cnt.sv", CNT.replace("q + `STEP", "q - `STEP"))
    os.utime(older, (1, 1))
    res, log = _simulate(tmp_path, coverage=False)
    assert res.status == "failed" and "1/1 tests failed" in res.summary, (res, log)

    older.unlink()
    res, log = _simulate(tmp_path, coverage=False)
    assert res.status == "failed" and "No RTL source files" in res.summary, (res, log)


@needs_cocotb
def test_cocotb_sim_uses_the_flags_and_the_top_of_this_run(tmp_path):
    """Another TOPLEVEL in the Makefile, and coverage switched on. The C++ file with main()
    is not part of the design, but coverage changes how it is compiled."""
    _cnt_workspace(tmp_path)
    _write(tmp_path, "rtl/stuck.sv", CNT.replace("module cnt", "module stuck").replace("q + `STEP", "q"))
    makefile = tmp_path / "tb/Makefile"
    text = makefile.read_text()
    makefile.write_text(text.replace("TOPLEVEL = cnt", "TOPLEVEL = stuck"))
    res, log = _simulate(tmp_path, coverage=False)
    assert res.status == "failed" and "1/1 tests failed" in res.summary, (res, log)

    makefile.write_text(text)
    _write(tmp_path, "rtl/cnt.sv", """
        module cnt(input logic clk, output logic [7:0] q, output logic [19:0] wide, output logic still);
            initial begin q = 0; wide = 0; still = 0; end
            always_ff @(posedge clk) begin
                q <= q + 8'd1;
                wide <= ~wide;
                if (q == 8'd201) q <= 8'd7;
                else if (q == 8'd202) q <= 8'd8;
                case (q[7:6])
                    2'd0: still <= 1'b0;
                    default: still <= 1'b1;
                endcase
            end
        endmodule
    """)
    res, log = _simulate(tmp_path, coverage=True)
    assert res.status == "passed", (res, log)
    # What did not run, by the kind of point; no declaration is a line, no bit is a branch.
    cov = res.metadata["coverage"]
    source = (tmp_path / "rtl/cnt.sv").read_text().splitlines()
    line = {text: f"rtl/cnt.sv:{next(i for i, s in enumerate(source, 1) if text in s)}"
            for text in ("module", "'d201", "'d202", "default")}
    assert cov["uncovered"] == [line["'d201"], line["'d202"], line["default"]], (cov, log)
    assert cov["uncovered_branches"] == [
        line["'d201"] + " (if)", line["'d202"] + " (if)", line["default"] + " (case arm)"], (cov, log)
    assert (cov["branches_hit"], cov["branches_found"]) == (2, 5), (cov, log)
    assert line["module"] + " still (1/1 bits)" in cov["toggle"]["missed"], (cov, log)
    assert not any("wide" in signal for signal in cov["toggle"]["missed"]), (cov, log)
    assert cov["skipped_records"] == 0, (cov, log)


@needs_cocotb
def test_cocotb_sim_with_a_verilator_warning_fails_every_time(tmp_path):
    _cnt_workspace(tmp_path, CNT.replace("logic [7:0] q)", "logic [7:0] q, input logic [15:0] wide, output logic [7:0] low)")
                   .replace("endmodule", "    assign low = wide;\nendmodule"))
    first, log = _simulate(tmp_path, coverage=False)
    assert first.status == "failed" and "no tests ran" in first.summary, (first, log)
    assert [d.severity for d in first.diagnostics] == ["warning"], (first, log)
    again, log = _simulate(tmp_path, coverage=False)
    assert (again.status, again.summary) == (first.status, first.summary), (again, log)
    assert again.diagnostics == first.diagnostics


@needs_bsc
def test_bsc_compiles_a_top_level_design_without_reading_the_workspace(tmp_path):
    _gcd(tmp_path, "GCD.bs")
    _write(tmp_path, "Foo.bsv", "this is not read")  # bsc would import a .bsv it could see
    _, res = run_bsc(tmp_path, {"file": "GCD.bs"})
    assert res.status == "passed", res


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


@pytest.mark.parametrize("last, rc, ended", [
    (b"", -9, True), (b"", 137, True),
    (b"unshare: sigprocmask unblock failed: Invalid argument\n", 1, True),
    (b"Error: something else\n", 1, False)])
def test_a_bsc_that_was_ended_for_its_memory_is_explained(tmp_path, fake_bsc, last, rc, ended):
    _write(tmp_path, "bh/Top.bs", "package Top where\n")
    fake_bsc(FakeProc([b"Warning: unfolding steps\n", last], rc=rc))
    _, res = run_bsc(tmp_path, {"file": "bh/Top.bs"})
    assert res.status == "failed"
    assert ("took more than this server has" in res.diagnostics[0].message) is ended


@pytest.mark.parametrize("last, said", [
    (b"unshare: sigprocmask unblock failed: Invalid argument\n\n", "took more than this server has"),
    (b"bsc: Heap exhausted;\nbye\n", "heap capped at"), (b"Stack space overflow: current size 1\n", "stack overflowed")])
def test_why_bsc_ended_is_found_after_a_long_output(tmp_path, fake_bsc, monkeypatch, last, said):
    monkeypatch.setattr(bsc_compile, "MAX_LOG_LINES", 50)
    _write(tmp_path, "bh/Top.bs", "package Top where\n")
    fake_bsc(FakeProc([b"Warning: unfolding steps\n" * 60, last], rc=1))
    _, res = run_bsc(tmp_path, {"file": "bh/Top.bs"})
    assert res.status == "failed" and said in res.diagnostics[0].message


@needs_bsc
def test_bsc_heap_is_capped(tmp_path, monkeypatch):
    # foldl keeps the 3M-element list alive without deep recursion: this hits the heap cap
    # (bsc reports the maximum), not the stack limit. With the real cap, bsc and pytest together
    # can reach the container's limit first.
    monkeypatch.setattr(bsc_compile, "HEAP_CAP", "300m")
    _write(tmp_path, "bh/Big.bs", """
        package Big where

        import List

        interface Ifc =
            x :: Bit 32

        xs :: List (Bit 32)
        xs = map fromInteger (upto 1 3000000)

        {-# verilog mkBig #-}
        mkBig :: Module Ifc
        mkBig = module
            r :: Reg (Bit 32) <- mkReg (foldl (+) 0 xs + head (reverse xs))
            interface
                x = r
    """)
    out, res = run_bsc(tmp_path, {"file": "bh/Big.bs"})
    assert res.status == "failed"
    assert "heap capped at 300mB" in res.diagnostics[0].message, res
    assert any("300 MB" in str(x) for x in out)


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


# ---------------- verify round 1 ----------------

def test_closing_the_run_early_kills_bsc_and_cleans_up(tmp_path, fake_bsc):
    _gcd(tmp_path)
    seen = fake_bsc(FakeProc([b"one\n", b"two\n", None], hang=True))

    async def go():
        agen = BscCompileAdapter().run("r1", str(tmp_path), {"file": "bh/GCD.bs"})
        async for item in agen:
            if item == "one":
                break
        await agen.aclose()
        return bsc_compile._compile_slots.locked()

    still_locked = asyncio.run(go())
    assert seen.get("killed")  # before the run directory went away
    assert not seen["run_dir"].exists()
    assert not still_locked


def test_publish_caps_file_count_and_total_size(tmp_path, monkeypatch):
    vdir = tmp_path / "v"
    vdir.mkdir()
    for i in range(5):
        (vdir / f"mk{i}.v").write_text(f"module mk{i}; endmodule\n" + "// pad\n" * 20)
    monkeypatch.setattr(bsc_compile, "MAX_VERILOG_FILES", 4)
    _, refused = BscCompileAdapter()._publish(tmp_path, vdir)
    assert refused and "more than 4" in refused[0]
    monkeypatch.setattr(bsc_compile, "MAX_VERILOG_FILES", 64)
    monkeypatch.setattr(bsc_compile, "MAX_VERILOG_TOTAL", 300)
    _, refused = BscCompileAdapter()._publish(tmp_path, vdir)
    assert refused and "in all" in refused[0]
    assert not (tmp_path / "rtl_gen").exists()


def test_publish_failure_leaves_no_temp_file(tmp_path, monkeypatch):
    vdir = tmp_path / "v"
    vdir.mkdir()
    (vdir / "mkOk.v").write_text("module mkOk; endmodule\n")

    def full(*args, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(bsc_compile.os, "replace", full)
    with pytest.raises(OSError):
        BscCompileAdapter()._publish(tmp_path, vdir)
    assert list((tmp_path / "rtl_gen").iterdir()) == []


def test_a_removed_output_dir_fails_the_run_cleanly(tmp_path, fake_bsc):
    _gcd(tmp_path)
    seen = fake_bsc(None)

    async def spawn(cmd, **kw):
        run_dir = Path(kw["cwd"]) / cmd[cmd.index("-p") + 1].split(":")[1].removesuffix("/src")
        shutil.rmtree(run_dir / "out" / "v")
        seen["run_dir"] = run_dir
        return FakeProc([b"done\n"])

    bsc_compile.spawn_contained = spawn  # restored by monkeypatch in fake_bsc
    _, res = run_bsc(tmp_path, {"file": "bh/GCD.bs"})
    assert res.status == "failed" and "Could not publish" in res.diagnostics[0].message


@needs_bsc
def test_the_verilog_is_compared_with_the_sources_it_was_compiled_from(tmp_path):
    top = """
        package Top where
        import Lib
        {-# verilog mkTop #-}
        mkTop :: Module (Reg (Bit 8))
        mkTop = module
          r :: Reg (Bit 8) <- mkReg start
          return r
    """
    lib = "package Lib where\nstart :: Bit 8\nstart = 1\n"
    _write(tmp_path, "bh/Top.bs", top)
    _write(tmp_path, "bh/Lib.bs", lib)
    _write(tmp_path, "bh/Alone.bs", "package Alone where\nx :: Bit 8\nx = 1\n")

    def outdated() -> dict:
        files = [f"rtl_gen/{p.name}" for p in sorted((tmp_path / "rtl_gen").glob("*.v"))]
        fresh = bsc_sources.check(tmp_path, files)
        assert files and not fresh.unknown
        return fresh.outdated

    out, res = run_bsc(tmp_path, {"file": "bh/Top.bs"})
    assert res.status == "passed" and res.summary == "Compiled bh/Top.bs: rtl_gen/mkTop.v.", (res, out)
    assert outdated() == {}
    _write(tmp_path, "bh/Alone.bs", "package Alone where\nx :: Bit 8\nx = 2\n")  # not imported
    assert outdated() == {}

    _write(tmp_path, "bh/Lib.bs", lib.replace("= 1", "= nothing"))  # imported, and it does not compile
    changed = {"rtl_gen/mkTop.v": "bh/Lib.bs has changed"}
    assert outdated() == changed
    assert run_bsc(tmp_path, {"file": "bh/Top.bs"})[1].status == "failed"
    assert outdated() == changed
    _write(tmp_path, "bh/Lib.bs", lib.replace("= 1", "= 2"))
    assert run_bsc(tmp_path, {"file": "bh/Top.bs"})[1].status == "passed"
    assert outdated() == {}

    # Renamed: every simulation would still build the old module.
    _write(tmp_path, "bh/Top.bs", top.replace("mkTop", "mkRenamed"))
    _, res = run_bsc(tmp_path, {"file": "bh/Top.bs"})
    assert res.status == "passed", res
    assert res.summary == ("Compiled bh/Top.bs: rtl_gen/mkRenamed.v. "
                           "Removed rtl_gen/mkTop.v: no longer in the source."), res
    assert outdated() == {} and not (tmp_path / "rtl_gen/mkTop.v").exists()
