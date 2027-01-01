"""formal_check: the job it writes, the files it reads, sby's output, and (with sby
installed, as in CI inside the image) real checks under the jail."""

import asyncio
import ctypes
import json
import os
import shutil
import textwrap
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.adapters import formal_check
from app.adapters.formal_check import (
    FormalCheckAdapter,
    FormalCheckParams,
    parse_sby_output,
    sby_job,
)
from app.agent import loop, policy
from app.models import ToolRunResult
from app.services import (
    bsc_sources,
    landlock_exec,
    tool_jail,
    trace_table,
    waveform_slicer,
)


def _landlock_abi() -> int:
    try:
        return ctypes.CDLL(None, use_errno=True).syscall(444, None, 0, 1)
    except (OSError, AttributeError):
        return -1


needs_sby = pytest.mark.skipif(
    (shutil.which("sby") is None or _landlock_abi() < 1) and not os.environ.get("HWWB_REQUIRE_BSC"),
    reason="sby or Landlock not available",
)


def run_formal(ws: Path, params: dict) -> tuple[list, ToolRunResult]:
    async def go():
        return [x async for x in FormalCheckAdapter().run("r1", str(ws), params)]

    out = asyncio.run(go())
    return out, [x for x in out if isinstance(x, ToolRunResult)][-1]


def _write(ws: Path, rel: str, text: str) -> Path:
    p = ws / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return p


COUNTER = """
    module counter(input clk, input rst, output reg [3:0] cnt);
      always @(posedge clk) if (rst) cnt <= 0; else if (cnt == 9) cnt <= 0; else cnt <= cnt + 1;
    `ifdef FORMAL
      reg init = 1;
      always @(posedge clk) begin
        init <= 0;
        if (init) assume(rst);
        if (!init) assert(cnt LIMIT);
        cover(cnt == 5);
      end
    `endif
    endmodule
"""


def _counter(ws: Path, limit: str = "<= 9", rel: str = "rtl/counter.sv") -> None:
    _write(ws, rel, COUNTER.replace("LIMIT", limit))


# ---------------- parameters and the job ----------------

def test_engine_must_fit_the_mode():
    FormalCheckParams(files=["a.sv"], top="a", mode="prove", engine="abc_pdr")
    for mode, engine in (("bmc", "abc_pdr"), ("cover", "abc_pdr"), ("prove", "abc_bmc3"), ("cover", "abc_bmc3")):
        with pytest.raises(ValidationError, match="cannot run mode"):
            FormalCheckParams(files=["a.sv"], top="a", mode=mode, engine=engine)


@pytest.mark.parametrize("bad", [
    {"top": "a b"}, {"top": "a;shell"}, {"depth": 0}, {"depth": formal_check.MAX_DEPTH + 1},
    {"mode": "live"}, {"engine": "smtbmc yices"}, {"files": []},
    {"files": [f"f{i}.sv" for i in range(formal_check.MAX_FILES + 1)]},
])
def test_parameters_are_validated(bad):
    with pytest.raises(ValidationError):
        FormalCheckParams.model_validate({"files": ["a.sv"], "top": "a", **bad})


def test_the_job_holds_only_checked_names(tmp_path):
    cfg = FormalCheckParams(files=["rtl/a.sv", "inc/d.vh"], top="a", mode="prove", engine="abc_pdr", depth=7)
    files, libdir = ["rtl/a.sv", "inc/d.vh"], Path("/opt/bsc/lib/Verilog")
    read = ["[script]", "read -formal rtl/a.sv", "hierarchy -libdir /opt/bsc/lib/Verilog -top a"]
    listed = ["", "[files]", "rtl/a.sv src/rtl/a.sv", "inc/d.vh src/inc/d.vh"]
    assert sby_job(cfg, files, libdir).splitlines() == [
        "[options]", "mode prove", "depth 8", f"timeout {formal_check.SBY_TIMEOUT_S}", "aigsmt z3", "",
        "[engines]", "abc pdr", "",
        *read, *formal_check._WRITE_NAMES, "prep -top a", *formal_check._WRITE_PROPS, *listed,
    ]
    # The job that only checks the assumptions.
    assert sby_job(cfg, files, libdir, assume_timeout=9).splitlines() == [
        "[options]", "mode bmc", "depth 8", "timeout 9", "", "[engines]", "smtbmc z3", "",
        *read, "prep -top a", "chformal -assert -remove", *listed,
    ]
    smt = sby_job(FormalCheckParams(files=["a.sv"], top="a", mode="cover"), ["a.sv"], None)
    assert "aigsmt" not in smt and "smtbmc z3" in smt and "libdir" not in smt


def test_data_files_are_copied_but_not_read_as_verilog():
    files = ["rtl/rom.sv", "rtl/a.hex", "tb/b.txt", "p/tb/c.mem", "tb/x.sv", "d.dat"]
    job = sby_job(FormalCheckParams(files=files, top="rom"), files, None)
    assert [ln for ln in job.splitlines() if ln.startswith("read ")] == ["read -formal rtl/rom.sv", "read -formal tb/x.sv"]
    # What is in tb/ is there under the name that the simulation uses too.
    assert job.split("[files]\n")[1].splitlines() == [*(f"{f} src/{f}" for f in files), "b.txt src/tb/b.txt"]


@pytest.mark.parametrize(("text", "line"), [
    ("@0 01 fF\n/* two\n * lines **/ x_z // $system(1); \\\n1Z\n", None), ("", None), ("01\n02\nassign a = 1;\n", 3),
    ('// a \\\n$system("id");\n', 2), ("01 /* no end\n", 1), ("`include \"x.vh\"", 1), ("/*/ 01 */ 02 */", 1),
    ("/*" * 400_000, 1), ("/* */" * 200_000 + "g", 1), ("0" * 1_000_000 + "\0", 1),
], ids=range(10))
def test_a_data_file_holds_only_data(tmp_path, monkeypatch, text, line):
    monkeypatch.setattr(formal_check, "spawn_contained", _boom)
    _counter(tmp_path)
    (tmp_path / "rom.txt").write_text(text)
    start = time.monotonic()
    _, problems = FormalCheckAdapter()._load(tmp_path, ["rtl/counter.sv", "rom.txt"])
    assert time.monotonic() - start < 2
    assert [p.split(": ")[0] for p in problems] == ([f"rom.txt:{line}"] if line else [])


@pytest.mark.parametrize("files", [["rom.hex", "tb/rom.hex"], ["tb/rom.hex", "rom.hex"], ["tb/tb/rom.hex", "tb/rom.hex"]])
def test_two_data_files_with_one_name_are_refused(tmp_path, monkeypatch, files):
    monkeypatch.setattr(formal_check, "spawn_contained", _boom)
    _counter(tmp_path)
    for f in files:
        _write(tmp_path, f, "00\n")
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv", *files], "top": "counter"})
    assert res.status == "failed" and "list only the one to load" in res.summary


@pytest.mark.parametrize("path", [
    "../x.hex", "/etc/x.txt", ".ssh/x.txt", "a b.hex", "build/x.mem", "passwd", "x.bin", "x.hex;y.hex",
    "../x.sv", "/etc/x.sv", "a/../b.sv", ".hidden.sv", "a/.git/x.sv", "x.py", "x.sby", "a b.sv",
    "a;b.sv", "a#b.sv", "-x.sv", 'a".sv', "a\nread -formal /etc/passwd.sv", "build/formal/x.sv",
    "build/x.sv", "x.sv/", "",
])
def test_unsafe_paths_are_refused_before_anything_runs(tmp_path, path, monkeypatch):
    monkeypatch.setattr(formal_check, "spawn_contained", _boom)
    _, res = run_formal(tmp_path, {"files": [path], "top": "a"})
    assert res.status == "failed"
    assert not (tmp_path / "build").exists()


async def _boom(*a, **k):
    raise AssertionError("sby must not run")


def test_files_are_read_without_following_links(tmp_path, monkeypatch):
    monkeypatch.setattr(formal_check, "spawn_contained", _boom)
    secret = tmp_path.parent / f"{tmp_path.name}-outside"
    secret.mkdir()
    _counter(secret, rel="x.sv")
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "link.sv").symlink_to(secret / "x.sv")
    (tmp_path / "dirlink").symlink_to(secret, target_is_directory=True)
    os.mkfifo(tmp_path / "rtl" / "fifo.sv")
    for rel in ("rtl/link.sv", "dirlink/x.sv", "rtl/fifo.sv", "rtl/missing.sv"):
        _, res = run_formal(tmp_path, {"files": [rel], "top": "counter"})
        assert res.status == "failed" and "Cannot read" in res.summary, rel


def test_size_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(formal_check, "spawn_contained", _boom)
    _write(tmp_path, "big.sv", "// x\n" * (formal_check.MAX_FILE_BYTES // 5 + 10))
    _, res = run_formal(tmp_path, {"files": ["big.sv"], "top": "a"})
    assert res.status == "failed" and "larger than" in res.summary
    monkeypatch.setattr(formal_check, "MAX_TOTAL_BYTES", 100)
    _write(tmp_path, "a.sv", "// " + "x" * 60 + "\n")
    _write(tmp_path, "b.sv", "// " + "x" * 60 + "\n")
    _, res = run_formal(tmp_path, {"files": ["a.sv", "b.sv"], "top": "a"})
    assert res.status == "failed" and "in all" in res.summary


def test_every_file_passes_the_hdl_write_check(tmp_path, monkeypatch):
    monkeypatch.setattr(formal_check, "spawn_contained", _boom)
    _counter(tmp_path)
    _write(tmp_path, "rtl/evil.sv", 'module e; initial $system("id"); endmodule\n')
    _write(tmp_path, "rtl/inc.sv", '`include "/etc/passwd"\nmodule i; endmodule\n')
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv", "rtl/evil.sv", "rtl/inc.sv"], "top": "counter"})
    assert res.status == "failed" and res.summary.startswith("Refused to check")
    assert "rtl/evil.sv" in res.summary and "rtl/inc.sv" in res.summary


# ---------------- the run, with a fake sby ----------------

class _FakeStdout:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def read(self, n):
        if not self.chunks:
            return b""
        c = self.chunks.pop(0)
        if c is None:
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


def _sby(*lines: str) -> bytes:
    return "".join(f"SBY 12:00:00 [out/work] {ln}\n" for ln in lines).encode()


READ = "base: finished (returncode=0)"  # Yosys has read the design, and written these two files:


def prop(flavor: str, clk=2, en="1", src="rtl/counter.sv:8.16-8.34") -> dict:
    return {"type": "$check", "attributes": {"src": src}, "connections": {"EN": [en], "TRG": [clk]},
            "parameters": {"FLAVOR": flavor, "TRG_ENABLE": "0" * 31 + "1", "TRG_POLARITY": "1"}}


def module(cells: dict, nets: dict | None = None, src: str = "rtl/counter.sv:1.1-20.10", **net_src: str) -> dict:
    nets = {"clk": [2], **(nets or {})}
    return {"attributes": {"src": src}, "ports": {"clk": {}}, "cells": cells, "netnames": {
        n: {"bits": bits, "hide_name": 0, "attributes": {"src": net_src.get("net_src", src)}}
        for n, bits in nets.items()}}


def read_files(props: dict, names: dict | None = None) -> dict[str, str]:
    """What the job's own Yosys commands write: props, the flattened top; names, the modules."""
    return {f"out/work/{formal_check.NAMES}": json.dumps({"modules": names or {"counter": props}}),
            f"out/work/{formal_check.PROPS}": json.dumps({"modules": {"counter": props}})}


ONE_EACH = module({"a": prop("assert"), "c": prop("cover")})


@pytest.fixture
def fake_sby(monkeypatch, tmp_path):
    seen: dict = {}
    tools = tmp_path.parent / f"{tmp_path.name}-tools"
    tools.mkdir()
    real_which = shutil.which
    monkeypatch.setattr(formal_check.shutil, "which", lambda name: {
        "sby": str(tools / "sby"), "prlimit": "/usr/bin/prlimit", "bsc": None}.get(name, real_which(name)))

    def install(proc, writes: dict[str, str | bytes | Path] | None = None, assume_proc=None):
        """proc stands in for sby, which writes `writes` ({path in the run dir: content})
        when it starts, and by default what Yosys read (one assertion, one cover); assume_proc
        for the second sby run, on the assumptions. The trace slicer runs for real, outside
        the jail."""
        async def spawn(cmd, **kw):
            if str(Path(waveform_slicer.__file__).resolve()) in cmd:
                seen["slicer_cmd"], seen["slicer_env"] = cmd, kw["env"]
                return await asyncio.create_subprocess_exec(*cmd[cmd.index("--") + 1:], **kw)
            run_dir = Path(kw["cwd"])
            if cmd[-1] == "assume.sby":
                seen.update(assume_cmd=cmd, assume_env=kw["env"], assume_job=(run_dir / "assume.sby").read_text())
                return assume_proc
            for rel, content in {**read_files(ONE_EACH), **(writes or {})}.items():
                dest = run_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, Path):
                    dest.symlink_to(content)
                else:
                    dest.write_bytes(content.encode() if isinstance(content, str) else content)
            seen.update(cmd=cmd, env=kw["env"], run_dir=run_dir,
                        job=(run_dir / "job.sby").read_text(),
                        src={p.relative_to(run_dir / "src").as_posix(): p.read_bytes()
                             for p in (run_dir / "src").rglob("*") if p.is_file()})
            seen["sby_spawns"] = seen.get("sby_spawns", 0) + 1
            return proc

        async def killed(p, grace=0):
            seen["killed"] = True
            seen.setdefault("swept", []).append(p.returncode)
            if p.returncode is None:
                p.returncode = -9

        def no_network(cmd):
            seen.setdefault("no_network", []).append(cmd)
            return cmd

        for module in (formal_check, trace_table):
            monkeypatch.setattr(module, "spawn_contained", spawn)
            monkeypatch.setattr(module, "without_network", no_network)
            monkeypatch.setattr(module, "kill_process_group", killed)
        seen["sby"] = str(tools / "sby")
        return seen

    return install


PASS_OUT = _sby(READ, "summary: engine_0 (abc pdr) returned PASS", "DONE (PASS, rc=0)")


def test_sby_runs_jailed_on_a_copy_with_a_memory_cap(tmp_path, fake_sby):
    _counter(tmp_path)
    _write(tmp_path, "inc/defs.vh", "`define X 1\n")
    seen = fake_sby(FakeProc([PASS_OUT]))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv", "inc/defs.vh"], "top": "counter",
                                   "mode": "prove", "engine": "abc_pdr"})
    assert res.status == "passed" and res.summary.startswith("PASS: Proved")
    cmd, run_dir = seen["cmd"], seen["run_dir"]
    assert run_dir.parent == tmp_path.resolve() / "build" / "formal"
    assert cmd[2] == landlock_exec.__file__
    jail, inner = cmd[:cmd.index("--")], cmd[cmd.index("--") + 1:]
    ro = [jail[i + 1] for i, a in enumerate(jail) if a == "--ro"]
    rw = [jail[i + 1] for i, a in enumerate(jail) if a == "--rw"]
    assert str(run_dir / "src") in ro and str(run_dir / "job.sby") in ro
    assert str(tmp_path.resolve()) not in ro and rw == [str(run_dir / "out"), os.devnull]
    assert inner[:3] == ["/usr/bin/prlimit", f"--as={formal_check.MEMORY_CAP_BYTES}", "--"]
    assert inner[4:] == ["-I", seen["sby"], "-f", "-d", "out/work", "job.sby"]
    assert seen["src"] == {"rtl/counter.sv": (tmp_path / "rtl/counter.sv").read_bytes(),
                           "inc/defs.vh": (tmp_path / "inc/defs.vh").read_bytes()}
    assert "read -formal rtl/counter.sv" in seen["job"] and "read -formal inc/defs.vh" not in seen["job"]
    env = seen["env"]
    assert env["PATH"].split(os.pathsep)[0] == str(Path(formal_check.sys.executable).parent)
    assert env["TMPDIR"] == str(run_dir / "out" / "tmp") and "PYTHONPATH" not in env
    assert not run_dir.exists()  # removed after the run


def test_a_check_of_out_of_date_verilog_is_refused_unless_the_user_forces_it(tmp_path, fake_sby):
    _write(tmp_path, "bh/A.bs", "package A where\n")
    _counter(tmp_path, rel="rtl_gen/mkA.v")
    bsc_sources.record(tmp_path, "bh/A.bs", tmp_path / "bh", {"A"}, ["mkA"])
    params = {"files": ["rtl_gen/mkA.v"], "top": "counter", "mode": "prove", "engine": "abc_pdr"}

    seen = fake_sby(FakeProc([PASS_OUT]))
    _, res = run_formal(tmp_path, params)
    assert res.status == "passed" and res.summary.startswith("PASS: Proved") and "Note" not in res.summary

    _write(tmp_path, "bh/A.bs", "package A where\n-- a bug\n")
    seen = fake_sby(FakeProc([PASS_OUT]))
    spawns = seen.get("sby_spawns")
    _, res = run_formal(tmp_path, params)
    assert res.status == "failed" and seen.get("sby_spawns") == spawns
    assert "rtl_gen/mkA.v is out of date (bh/A.bs has changed)" in res.summary
    assert res.diagnostics[0].severity == "error" and res.diagnostics[0].file == "rtl_gen/mkA.v"

    _, res = run_formal(tmp_path, {**params, "allow_outdated": True})
    assert res.status == "passed" and res.summary.startswith("ON OUT-OF-DATE VERILOG (rtl_gen/mkA.v is out of")
    assert "PASS: Proved" in res.summary and res.diagnostics[-1].severity == "warning"


def test_a_fail_is_reported_at_its_file_line_and_step(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby(
        "engine_0: ##   0:00:00  Assert failed in counter: rtl/counter.sv:8.16-8.34 (_witness_.check_x)",
        "summary: engine_0 (smtbmc z3) returned FAIL",
        "summary:   failed assertion counter._witness_.check_rtl_counter_sv_8_assert_7 at rtl/counter.sv:8.16-8.34 step 11",
        "summary:   failed assertion counter.p_named at rtl/counter.sv:9.3-9.20 step 4",
        "DONE (FAIL, rc=2)")], rc=2))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed"
    assert res.summary == "FAIL: an assertion of counter fails at rtl/counter.sv:8, step 11 (bmc, smtbmc, depth 20)."
    d0, d1 = res.diagnostics[:2]
    assert (d0.severity, d0.file, d0.line, d0.message) == ("error", "rtl/counter.sv", 8, "Assertion fails at step 11.")
    assert (d1.file, d1.line, d1.message) == ("rtl/counter.sv", 9, "Assertion (p_named) fails at step 4.")
    assert res.metadata["result"] == "FAIL" and res.metadata["failed_assertions"][0]["step"] == 11


def test_induction_that_does_not_close_is_unknown_not_fail(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby(
        "summary: engine_0 (smtbmc z3) returned pass for basecase",
        "summary: engine_0 (smtbmc z3) returned FAIL for induction",
        "summary:   failed assertion ind2._witness_.check_a at rtl/counter.sv:4.25-4.40",
        "DONE (UNKNOWN, rc=4)")], rc=4))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "prove", "depth": 2})
    assert res.status == "failed" and res.summary.startswith("UNKNOWN") and "induction" in res.summary
    assert [d.severity for d in res.diagnostics] == ["warning"]
    assert "abc_pdr" in res.diagnostics[0].message and res.diagnostics[0].line == 4


def test_cover_reports_reached_and_unreached(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby(
        "summary: cover trace: out/work/engine_0/trace0.vcd",
        "summary:   reached cover statement lab.c_seven at rtl/lab.sv:6.5-6.25 step 2",
        "summary: unreached cover statements:",
        "summary:   lab.c_never at rtl/lab.sv:7.5-7.50",
        "DONE (FAIL, rc=2)")], rc=2))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "cover", "depth": 5})
    assert res.summary.startswith("FAIL: 1 cover statement(s)")
    msgs = [(d.severity, d.line, d.message) for d in res.diagnostics]
    assert msgs == [("error", 7, "Cover statement (c_never) not reached within 5 clock cycles."),
                    ("info", 6, "Cover statement (c_seven) reached at step 2.")]


MANY_COVERS = [f"  lab.c{i} at rtl/lab.sv:{i}.5-{i}.50" for i in range(1, 13)]


@pytest.mark.parametrize("file", [True, False], ids=["with sby's file", "without it"])
def test_all_covers_count_not_only_the_five_that_sby_prints(tmp_path, fake_sby, file):
    _counter(tmp_path)
    reached = [f"  reached cover statement lab.r{i} at rtl/lab.sv:2{i}.5-2{i}.9 step {i}" for i in range(7)]
    out = ["cover trace: out/work/engine_0/trace0.vcd", *reached[:5], "  and 2 further cover statements",
           "unreached cover statements:", *MANY_COVERS[:5], "  and 7 further properties", "see out/work/FAIL for a complete summary"]
    full = ["cover trace: engine_0/trace0.vcd", *reached, "unreached cover statements:", *MANY_COVERS]
    fake_sby(FakeProc([_sby(READ, *(f"summary: {x}" for x in out), "DONE (FAIL, rc=2)")], rc=2),
             {"out/work/FAIL": "\n".join(full)} if file else None)
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "cover", "depth": 5})
    assert res.summary.startswith("FAIL: 12 cover statement(s) of counter not reached")
    assert res.metadata["unreached_total"] == 12
    errors = [d.line for d in res.diagnostics if d.severity == "error"]
    if file:
        assert errors == list(range(1, 13)) == [int(u["name"].removeprefix("lab.c")) for u in res.metadata["unreached_covers"]]
        assert len(res.diagnostics) == 19
    else:
        assert errors == [1, 2, 3, 4, 5]
        assert res.diagnostics[-1].message == (
            "Not all are listed here. In all: 12 unreached cover statement(s), 7 reached cover statement(s).")


def _trace(i):
    return [f"counterexample trace: engine_0/trace{i}.vcd", f"counterexample trace: engine_0/trace{i}.yw",
            f"  failed assertion m.a{i} at rtl/m.sv:{i}.1-{i}.9 step {i}"]


FIVE_TRACES = [line for i in range(5) for line in (
    f"counterexample trace: out/work/engine_0/trace{i}.vcd", f"  failed assertion m.a{i} at rtl/m.sv:{i}.1-{i}.9 step {i}")]


@pytest.mark.parametrize(("extra", "failed", "note"), [
    # The file has the traces that are not in the output, each one in two formats.
    ([*_trace(5), *_trace(6)], 7, None),
    # One of them has no failed assertion, only a violated assumption.
    ([*_trace(5), _trace(6)[0]], 6, None),
    (_trace(5), 5, "In all: 5 failed assertion(s), and what is in 2 more trace(s)."),
    ([], 5, "In all: 5 failed assertion(s), and what is in 2 more trace(s)."),
    (None, 5, "In all: 5 failed assertion(s), and what is in 2 more trace(s)."),
    (["  and 90 further assertions"], 5, "In all: 5 failed assertion(s), and what is in 2 more trace(s)."),
    (["  failed assertion m.a5 at rtl/m.sv:5.1-5.9 step " + "9" * 5000], 5, "and what is in 2 more trace(s)."),
], ids=["with sby's file", "an assumption", "one is missing", "both are missing", "without it", "a shortened file",
        "a number that is none"])
def test_traces_that_sby_leaves_out(tmp_path, extra, failed, note):
    parser = formal_check.SbyParser()
    for line in [*FIVE_TRACES, "and 2 further traces"]:
        parser.summary(line)
    parser.res["status"] = "FAIL"
    if extra is not None:
        _write(tmp_path, "out/work/FAIL", "\n".join([*(x.replace("out/work/", "") for x in FIVE_TRACES), *extra]))
    formal_check.complete_lists(tmp_path, parser.res)
    assert parser.res["count"]["failed"] == len(parser.res["failed"]) == failed
    last = formal_check.diagnostics_for(parser.res, FormalCheckParams(files=["a.sv"], top="a"))[-1]
    assert (note or "Assertion (a") in last.message


@pytest.mark.parametrize(("change", "listed"), [
    (lambda covers: covers, 12),
    (lambda covers: [*covers, "  lab.c13 at rtl/lab.sv:13.5-13.50"], 5),  # one more than sby counted
    (lambda covers: covers[:-1], 5),
    (lambda covers: [*covers[1:], "  lab.other at rtl/lab.sv:1.1-1.2"], 5),  # without one that it printed
    (lambda covers: [*covers, "x\r  lab.c13 at rtl/lab.sv:13.5-13.50\u2028  lab.c14 at rtl/lab.sv:14.5-14.50"], 12),
], ids=["fits", "more", "fewer", "others", "line breaks of other kinds"])
def test_a_summary_file_is_used_only_if_it_fits_the_output(tmp_path, change, listed):
    parser = formal_check.SbyParser()
    for line in ["unreached cover statements:", *MANY_COVERS[:5], "  and 7 further properties"]:
        parser.summary(line)
    parser.res["status"] = "FAIL"
    _write(tmp_path, "out/work/FAIL", "\n".join(["unreached cover statements:", *change(MANY_COVERS)]))
    formal_check.complete_lists(tmp_path, parser.res)
    assert (parser.res["count"]["unreached"], len(parser.res["unreached"])) == (12, listed)


def test_a_step_in_the_place_of_a_property_is_not_its_step():
    """The place is text of the design."""
    parser = formal_check.SbyParser()
    for place in ("a.sv:1.1-1.2 steps 0", "a.sv:1.1-1.2 step 0"):
        parser.summary(f"  failed assertion m.a at {place} step 5")
        parser.summary(f"  reached cover statement m.a at {place} step 5")
    assert parser.res["failed"] == parser.res["reached"] == []


def test_a_file_with_more_properties_than_are_kept_fits_too(tmp_path):
    """The one of the second trace is after the first 200."""
    covers = [f"  reached cover statement m.r{i} at rtl/m.sv:{i + 1}.1-{i + 1}.9 step 1" for i in range(202)]
    parser = formal_check.SbyParser()
    traces = [f"cover trace: engine_0/trace{i}.vcd" for i in (0, 1)]
    for line in [traces[0], *covers[:5], "  and 196 further cover statements", traces[1], covers[201],
                 "unreached cover statements:", *MANY_COVERS[:5], "  and 7 further properties"]:
        parser.summary(line)
    parser.res["status"] = "FAIL"
    _write(tmp_path, "out/work/FAIL", "\n".join(
        [traces[0], *covers[:201], traces[1], covers[201], "unreached cover statements:", *MANY_COVERS]))
    formal_check.complete_lists(tmp_path, parser.res)
    assert {k: (parser.res["count"][k], len(parser.res[k])) for k in ("reached", "unreached")} == {
        "reached": (202, 200), "unreached": (12, 12)}


@pytest.mark.parametrize("n", [48, 49, 50, 51, 60])
def test_the_number_of_all_stays_after_the_last_error(tmp_path, fake_sby, n):
    _counter(tmp_path)
    reached = [f"summary:   reached cover statement m.r{i} at rtl/m.sv:{i + 1}.1-{i + 1}.9 step {i}" for i in range(n)]
    fake_sby(FakeProc([_sby(READ, *reached, "DONE (PASS, rc=0)")], rc=1))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "cover"})
    assert res.diagnostics[0].severity == "error" and len(res.diagnostics) == min(n + 1, formal_check.MAX_DIAGNOSTICS)
    assert [d.line for d in res.diagnostics[1:49]] == list(range(1, 49))
    assert res.diagnostics[-1].message == {48: "Cover statement (r47) reached at step 47.", 49: "Cover statement (r48) reached at step 48."}.get(
        n, f"Not all are listed here. In all: {n} reached cover statement(s).")


def test_more_diagnostics_than_are_listed_are_counted():
    parser = formal_check.SbyParser()
    for i in range(60):
        parser.summary(f"  failed assertion m.a{i} at rtl/m.sv:{i + 1}.1-{i + 1}.9 step 3")
    diags = formal_check.diagnostics_for(parser.res, FormalCheckParams(files=["a.sv"], top="a"))
    assert len(diags) == formal_check.MAX_DIAGNOSTICS - 1 and diags[-2].severity == "error"
    assert diags[-1].message == "Not all are listed here. In all: 60 failed assertion(s)."


@pytest.mark.parametrize(("steps", "first"), [("", None), (" step 4", 4), (" steps 4, 9", 4), (" steps 4, 5, 6, 7, 8 and 3 further steps", 4)])
def test_a_property_that_is_hit_in_several_steps(steps, first):
    parser = formal_check.SbyParser()
    parser.summary(f"  failed assertion m.a at rtl/m.sv:1.1-1.9{steps}")
    assert parser.res["failed"] == [{"name": "m.a", "where": "rtl/m.sv:1.1-1.9", "step": first}]
    parser.summary(f"  reached cover statement m.c at rtl/m.sv:2.1-2.9{steps}")
    assert [r["step"] for r in parser.res["reached"]] == [first or 0]


def test_a_property_that_is_hit_at_step_0():
    """sby leaves the step out of its line then, as it does for a failure of the induction."""
    parser = formal_check.SbyParser()
    for line in ("engine_0 (smtbmc z3) returned FAIL for induction",
                 "counterexample trace [induction]: out/work/engine_0/trace_induct.vcd",
                 "  failed assertion m.a at rtl/m.sv:1.1-1.9",
                 "engine_0 (smtbmc z3) returned FAIL for basecase",
                 "counterexample trace [basecase]: out/work/engine_0/trace.vcd",
                 "  failed assertion m.b at rtl/m.sv:2.1-2.9",
                 "cover trace: out/work/engine_0/trace0.vcd",
                 "  reached cover statement m.c at rtl/m.sv:3.1-3.9"):
        parser.summary(line)
    assert [(f["name"], f["step"]) for f in parser.res["failed"]] == [("m.a", None), ("m.b", 0)]
    assert [r["step"] for r in parser.res["reached"]] == [0]


@needs_sby
@pytest.mark.parametrize("params", [{"engine": "smtbmc"}, {"engine": "abc_bmc3"}, {"mode": "prove"},
                                    {"mode": "prove", "engine": "abc_pdr"}])
def test_real_failure_at_step_0(tmp_path, params):
    _write(tmp_path, "rtl/m.sv", """
        module m(input clk, output reg [3:0] q);
          always @(posedge clk) q <= q + 1;
          always @(*) assert (q != 4'd9);
        endmodule
    """)
    res = _real(tmp_path, {"files": ["rtl/m.sv"], "top": "m", "depth": 3, **params})
    assert res.summary.startswith("FAIL: an assertion of m fails at rtl/m.sv:3, step 0"), res.summary
    assert res.diagnostics[0].message == "Assertion fails at step 0."
    assert "fails" in res.metadata["counterexample"]["table"]


@needs_sby
@pytest.mark.parametrize("block", ["always @(*)", "always @(posedge clk)"])
@pytest.mark.parametrize("engine", ["smtbmc", "abc_bmc3"])
def test_real_depth_counts_the_cycles_of_a_clocked_assertion_too(tmp_path, engine, block):
    """c is 7 in the eighth cycle: a check of 8 cycles has to see it."""
    _write(tmp_path, "rtl/m.sv", f"""
        module m(input clk);
          reg [3:0] c = 0;
          always @(posedge clk) c <= c + 1;
          {block} assert (c != 7);
          {block} cover (c == 7);
        endmodule
    """)
    params = {"files": ["rtl/m.sv"], "top": "m", "engine": engine}
    assert _real(tmp_path, {**params, "depth": 8}).metadata["result"] == "FAIL"
    assert _real(tmp_path, {**params, "depth": 6}).status == "passed"
    if engine == "smtbmc":
        assert _real(tmp_path, {**params, "mode": "cover", "depth": 8}).status == "passed"


@needs_sby
def test_real_traces_that_sby_leaves_out(tmp_path):
    """Eight covers, no two in one trace: sby names five of the traces."""
    covers = "\n".join(f"always @(posedge clk) cover (n == {i});" for i in range(8))
    _write(tmp_path, "rtl/m.sv", f"module m(input clk, input [3:0] n);\n{covers}\nendmodule\n")
    res = _real(tmp_path, {"files": ["rtl/m.sv"], "top": "m", "mode": "cover", "depth": 3})
    assert res.status == "passed", (res.summary, res.diagnostics)
    assert sorted(d.line for d in res.diagnostics) == list(range(2, 10)), res.diagnostics


@needs_sby
def test_real_lists_are_complete(tmp_path):
    never = "\n".join(f"            n{i}: cover(r == 4'd{i} && x[0] && !x[0]);" for i in range(9))
    fails = "\n".join(f"            f{i}: assert(r != 4'd9 || x == 4'd{i});" for i in range(8))
    _write(tmp_path, "rtl/lab.sv", f"""
        module lab(input clk, input [3:0] x);
          reg [3:0] r = 0;
          always @(posedge clk) r <= r + 4'd1;
          always @(posedge clk) begin
{never}
{fails}
          end
        endmodule
    """)
    res = _real(tmp_path, {"files": ["rtl/lab.sv"], "top": "lab", "mode": "cover", "depth": 5})
    assert res.summary.startswith("FAIL: 9 cover statement(s) of lab not reached"), res.summary
    assert sorted(u["name"] for u in res.metadata["unreached_covers"]) == [f"lab.n{i}" for i in range(9)]
    res = _real(tmp_path, {"files": ["rtl/lab.sv"], "top": "lab", "mode": "bmc", "depth": 15})
    assert res.metadata["result"] == "FAIL" and len(res.metadata["failed_assertions"]) == res.metadata["failed_total"] >= 7, res


@pytest.mark.parametrize("chunks,rc,why", [
    ([_sby(READ, "DONE (PASS, rc=0)")], 2, "exit code disagrees"),
    ([_sby(READ, "summary: all good")], 0, "no DONE line"),
    ([_sby(READ, "base: DONE (PASS, rc=0)")], 0, "yosys output, not sby's"),
    ([_sby(READ), b"DONE (PASS, rc=0)\n"], 0, "no sby prefix"),
    ([_sby(READ), _sby("DONE (PASS, rc=0)").replace(b"out/work", b"other")], 0, "another work directory"),
    ([_sby("DONE (PASS, rc=0)")], 0, "what was read is not known"),
    ([_sby("prep: finished (returncode=0)", f"base: {READ}", "DONE (PASS, rc=0)")], 0, "another step's end"),
])
def test_pass_needs_sby_own_done_line_and_matching_exit_code(tmp_path, fake_sby, chunks, rc, why):
    _counter(tmp_path)
    fake_sby(FakeProc(chunks, rc=rc))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed", why
    assert any(d.severity == "error" for d in res.diagnostics)


@pytest.mark.parametrize("time", ["12:00:00", " 1:12:39"])
def test_the_result_is_read_at_any_hour(tmp_path, fake_sby, time):
    """sby pads the hour with a space, so before 10:00 its lines have two after SBY."""
    _counter(tmp_path)
    fake_sby(FakeProc([PASS_OUT.replace(b"12:00:00", time.encode())]))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "passed", res


def test_the_result_survives_long_output(tmp_path, fake_sby, monkeypatch):
    _counter(tmp_path)
    monkeypatch.setattr(formal_check, "MAX_LOG_LINES", 50)
    noise = b"".join(b"SBY 12:00:00 [out/work] base: line %d\n" % i for i in range(5000))
    fake_sby(FakeProc([noise, b"x" * 100_000, b"\n", PASS_OUT]))
    out, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "passed"
    lines = [x for x in out if isinstance(x, str)]
    assert len(lines) < 60 and any("more output line(s) not shown" in x for x in lines)
    assert all(len(x) <= formal_check.MAX_LINE_CHARS + 60 for x in lines)


def test_out_of_memory_is_explained(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby("base: terminate called after throwing an instance of 'std::bad_alloc'",
                            "base: task failed. ERROR.", "DONE (ERROR, rc=16)")], rc=16))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed" and "ran out of memory" in res.summary and "768 MB" in res.summary


GONE = "engine_0.induction: ##   0:00:04  Unexpected EOF response from solver."


@pytest.mark.parametrize("lines, why", [
    (["aig: finished (returncode=-9)"], "ran out of memory (it took more than this server has)"),
    ([GONE], "has no result: its solver ended early, most likely because it took more memory than this server has"),
    # A solver that came to its own cap says so, and sby then misses it too.
    (["engine_0.induction: std::bad_alloc", GONE], "ran out of memory (capped at 768 MB per process)"),
    (["aig: finished (returncode=1)"], None),
    (["prep: note: aig: finished (returncode=-9)"], None)])  # what the design prints
def test_a_step_that_was_ended_for_its_memory_is_explained(tmp_path, fake_sby, lines, why):
    """By memory_guard or the kernel, before it came to its own cap."""
    _counter(tmp_path)
    fake_sby(FakeProc([_sby(*lines, "DONE (ERROR, rc=16)")], rc=16))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed"
    assert res.summary.startswith(f"Formal check of counter {why} (") if why else "memory" not in res.summary


def test_a_time_limit_while_the_design_is_read_is_explained(tmp_path, fake_sby):
    """sby then ends with an error of its own."""
    _counter(tmp_path)
    end = _sby("Reached TIMEOUT (230 seconds). Terminating all subprocesses.", "base: terminating process")
    fake_sby(FakeProc([end, b"AttributeError: 'NoneType' object has no attribute 'hierarchy'\n"], rc=1))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed" and "stopped after its time limit" in res.summary
    # What the design prints does not count.
    fake_sby(FakeProc([_sby("base: Reached TIMEOUT (230 seconds). Terminating all subprocesses.")], rc=1))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed" and "did not report a result" in res.summary


def test_errors_become_diagnostics(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby("base: rtl/counter.sv:3: ERROR: syntax error, unexpected TOK_ID",
                            "base: ERROR: Module `foo' referenced in module `counter' is not part of the design.",
                            "DONE (ERROR, rc=16)")], rc=16))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.summary.startswith("sby stopped with an error") and "syntax error" in res.summary
    assert [(d.file, d.line) for d in res.diagnostics] == [("rtl/counter.sv", 3), (None, None)]


def test_sby_that_never_finishes_is_killed(tmp_path, fake_sby, monkeypatch):
    _counter(tmp_path)
    monkeypatch.setattr(formal_check, "RUN_TIMEOUT_S", 0.2)
    seen = fake_sby(FakeProc([b"started\n"], hang=True))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed" and "time limit" in res.summary and res.metadata["result"] == "TIMEOUT"
    assert seen.get("killed") and not seen["run_dir"].exists()


def test_no_landlock_is_reported(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([b"landlock_exec: Landlock is not available\n"], rc=landlock_exec.LANDLOCK_UNAVAILABLE))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed" and "no Landlock" in res.summary


def test_closing_the_run_early_kills_sby_and_cleans_up(tmp_path, fake_sby):
    _counter(tmp_path)
    seen = fake_sby(FakeProc([b"one\n", b"two\n", None], hang=True))

    async def go():
        agen = FormalCheckAdapter().run("r1", str(tmp_path), {"files": ["rtl/counter.sv"], "top": "counter"})
        async for item in agen:
            if item == "one":
                break
        await agen.aclose()
        return tool_jail.heavy_tool_slot.locked()

    assert not asyncio.run(go())
    assert seen.get("killed") and not seen["run_dir"].exists()


def test_a_symlinked_build_dir_is_refused(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([PASS_OUT]))
    elsewhere = tmp_path.parent / f"{tmp_path.name}-elsewhere"
    elsewhere.mkdir()
    (tmp_path / "build").symlink_to(elsewhere, target_is_directory=True)
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed" and "symbolic link" in res.summary
    assert not any(elsewhere.iterdir())


def test_parse_ignores_other_steps_and_keeps_errors_first():
    res = parse_sby_output([
        "SBY 1:00:00 [out/work] engine_0: summary:   failed assertion x at a.sv:1.1-1.2 step 1",
        "SBY 1:00:00 [out/work] summary:   failed assertion t.a at a.sv:2.1-2.2 step 3",
        "SBY 1:00:00 [out/work] DONE (FAIL, rc=2)",
    ])
    assert res["status"] == "FAIL" and [f["where"] for f in res["failed"]] == ["a.sv:2.1-2.2"]


def test_formal_check_is_wired_into_the_agent():
    assert "formal_check" in policy.AGENT_EDA_TOOLS
    assert "formal_check" in loop.SIM_TOOLS
    tools_yaml = (Path(__file__).resolve().parents[2] / "tools.yaml").read_text()
    assert "formal_check: true" in tools_yaml
    prompt = (Path(formal_check.__file__).resolve().parents[1] / "agent" / "prompt.md").read_text()
    assert "formal_check" in prompt and ".sby" in prompt


# ---------------- real sby, under the jail ----------------

def _real(tmp_path, params):
    _, res = run_formal(tmp_path, params)
    assert (tmp_path / "build" / "formal").is_dir(), res.summary  # it ran
    assert not any((tmp_path / "build" / "formal").iterdir())  # and was cleaned up
    return res


@needs_sby
def test_real_bmc_finds_the_failing_step(tmp_path):
    _counter(tmp_path, "< 9")
    res = _real(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "bmc", "depth": 20})
    assert res.status == "failed" and res.metadata["result"] == "FAIL", res.summary
    d = res.diagnostics[0]
    assert (d.file, d.line, d.message) == ("rtl/counter.sv", 8, "Assertion fails at step 11.")


@needs_sby
@pytest.mark.parametrize("engine", ["smtbmc", "abc_pdr"])
def test_real_prove_passes(tmp_path, engine):
    _counter(tmp_path)
    res = _real(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "prove", "engine": engine})
    assert res.status == "passed", (res.summary, res.diagnostics)


@needs_sby
def test_real_pdr_failure_has_a_step(tmp_path):
    _counter(tmp_path, "< 9")
    res = _real(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "prove", "engine": "abc_pdr"})
    assert res.metadata["result"] == "FAIL" and res.metadata["failed_assertions"][0]["step"] == 11


@needs_sby
def test_real_induction_unknown(tmp_path):
    _write(tmp_path, "rtl/ind.sv", """
        module ind(input clk);
          reg [3:0] a = 0;
          always @(posedge clk) a <= (a == 9) ? 4'd0 : a + 4'd1;
          always @(posedge clk) assert(a != 12);
        endmodule
    """)
    res = _real(tmp_path, {"files": ["rtl/ind.sv"], "top": "ind", "mode": "prove", "depth": 2})
    assert res.metadata["result"] == "UNKNOWN" and res.diagnostics[0].severity == "warning"
    res = _real(tmp_path, {"files": ["rtl/ind.sv"], "top": "ind", "mode": "prove", "engine": "abc_pdr"})
    assert res.status == "passed", res.summary


@needs_sby
def test_real_cover_and_includes(tmp_path):
    _write(tmp_path, "inc/defs.vh", "`define SEVEN 4'd7\n")
    _write(tmp_path, "rtl/never.vh", "`define NEVER (r == 4'd3 && r != 4'd3)\n")
    _write(tmp_path, "rtl/lab.sv", """
        `include "inc/defs.vh"
        `include "never.vh"
        module lab(input clk, input [3:0] x);
          reg [3:0] r = 0;
          always @(posedge clk) r <= x;
          always @(posedge clk) begin
            c_seven: cover(r == `SEVEN);
            c_never: cover(`NEVER);
          end
        endmodule
    """)
    res = _real(tmp_path, {"files": ["rtl/lab.sv", "inc/defs.vh", "rtl/never.vh"],
                                "top": "lab", "mode": "cover", "depth": 5})
    assert res.metadata["result"] == "FAIL", res.summary
    assert [(d.severity, d.message.split(" ")[2]) for d in res.diagnostics] == [
        ("error", "(c_never)"), ("info", "(c_seven)")]


@needs_sby
@pytest.mark.skipif(shutil.which("bsc") is None and not os.environ.get("HWWB_REQUIRE_BSC"), reason="no bsc")
def test_real_bsc_library_modules_are_found(tmp_path):
    _write(tmp_path, "rtl/fifo.sv", """
        module fifo_top(input CLK, input RST, input [7:0] d, input enq, input deq, output [7:0] q);
          wire full_n, empty_n;
          FIFO2 #(.width(8), .guarded(1'b1)) f(.CLK(CLK), .RST(RST), .D_IN(d), .ENQ(enq && full_n),
            .DEQ(deq && empty_n), .CLR(1'b0), .D_OUT(q), .FULL_N(full_n), .EMPTY_N(empty_n));
          always @(posedge CLK) assert(full_n || empty_n);
        endmodule
    """)
    res = _real(tmp_path, {"files": ["rtl/fifo.sv"], "top": "fifo_top", "mode": "bmc", "depth": 6})
    assert res.metadata["result"] in ("PASS", "FAIL"), (res.summary, res.diagnostics)


@needs_sby
def test_real_yosys_cannot_read_host_or_workspace_files(tmp_path, monkeypatch):
    """With the write check switched off, the jail alone keeps yosys from reading a file
    that was not listed: elsewhere on the host, or in the workspace itself."""
    monkeypatch.setattr(formal_check, "check_hdl_source", lambda rel, text: None)
    secret = _write(tmp_path, "secret.vh", "`define S 1\n")
    for i, (what, line) in enumerate([
        ("include", f'`include "{secret}"'),
        ("include", '`include "/etc/hostname"'),
        ("readmem", f'reg [7:0] m [0:3]; initial $readmemh("{secret}", m);'),
        ("include", '`include "' + "../" * 6 + 'secret.vh"'),
        ("include", '`include "' + "../" * 7 + 'secret.vh"'),
    ]):
        _write(tmp_path, f"rtl/leak{i}.sv", f"module leak{i}(input clk);\n{line}\nendmodule\n")
        res = _real(tmp_path, {"files": [f"rtl/leak{i}.sv"], "top": f"leak{i}"})
        assert res.status == "failed" and res.metadata["result"] == "ERROR", (what, res.summary)
        assert any("open" in d.message.lower() for d in res.diagnostics), (what, res.diagnostics)


ROM = """
    module rom(input clk, input [1:0] a);
      reg [7:0] mem [0:3];
      initial $readmemh("rom.txt", mem);
      always @(posedge clk) assert (mem[a] < 8'd5);
    endmodule
"""


@needs_sby
@pytest.mark.parametrize(("data", "init"), [
    ("tb/rom.txt", "rom.txt"), ("rtl/rom.hex", "rom.hex"), ("rtl/rom.hex", "rtl/rom.hex"), ("rom.mem", "rom.mem")])
@pytest.mark.parametrize("engine", ["smtbmc", "abc_bmc3"])
def test_real_memory_with_an_initial_file(tmp_path, data, init, engine):
    """The result depends on what is in the file, wherever it is looked up."""
    _write(tmp_path, "rtl/rom.sv", ROM.replace("rom.txt", init))
    params = {"files": ["rtl/rom.sv", data], "top": "rom", "depth": 3, "engine": engine}
    _write(tmp_path, data, "01\n02\n03\n04\n")
    res = _real(tmp_path, params)
    assert res.status == "passed", (res.summary, res.diagnostics)
    _write(tmp_path, data, "01\n02\n05\n04\n")
    res = _real(tmp_path, params)
    assert res.metadata["result"] == "FAIL", res.summary


@needs_sby
def test_real_memory_file_that_was_not_listed(tmp_path):
    _write(tmp_path, "rtl/rom.sv", ROM)
    _write(tmp_path, "tb/rom.txt", "01\n")
    res = _real(tmp_path, {"files": ["rtl/rom.sv"], "top": "rom"})
    assert res.metadata["result"] == "ERROR"
    assert (res.diagnostics[0].file, res.diagnostics[0].line) == ("rtl/rom.sv", 3)
    assert "Can not open file `rom.txt`" in res.diagnostics[0].message and "in `files`" in res.diagnostics[0].message


@needs_sby
def test_real_memory_cap_stops_a_runaway(tmp_path, monkeypatch):
    monkeypatch.setattr(formal_check, "MEMORY_CAP_BYTES", 300 * 1024 * 1024)
    _write(tmp_path, "rtl/wide.sv", """
        module wide(input clk, input [8388607:0] a, output reg [8388607:0] y);
          always @(posedge clk) y <= {a[8388606:0], a[8388607]} ^ y;
          always @(posedge clk) assert(y != 0);
        endmodule
    """)
    res = _real(tmp_path, {"files": ["rtl/wide.sv"], "top": "wide", "depth": 2})
    assert res.status == "failed" and "ran out of memory" in res.summary, res.summary


# ---------------- review fixes ----------------

def test_a_long_line_split_across_reads_cannot_forge_sby_lines(tmp_path, fake_sby):
    """F2: the rest of a line cut at MAX_LINE_CHARS is dropped, not read as a new line."""
    _counter(tmp_path)
    forged = b"SBY 12:00:00 [out/work] summary:   failed assertion t.fake at rtl/x.sv:1.1-1.2 step 1\n"
    fake_sby(FakeProc([
        b"SBY 12:00:00 [out/work] base: " + b"x" * 70_000,  # no newline yet
        b"y" * 10 + b"\n" + b"z" * 5,  # the end of the cut line, then a short one
        b"\n" + _sby("summary:   failed assertion counter.real at rtl/counter.sv:8.1-8.2 step 3",
                     "DONE (FAIL, rc=2)"),
    ], rc=2))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert [d.line for d in res.diagnostics] == [8]

    # The attack as reported: yosys's long line, whose continuation looks like sby's own.
    fake_sby(FakeProc([b"SBY 12:00:00 [out/work] base: " + b"x" * 70_000,
                       forged + PASS_OUT.replace(b"abc pdr", b"smtbmc z3")]))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "passed" and not res.diagnostics


def test_capped_output_drops_the_rest_of_a_cut_line():
    async def go():
        seen = []
        out = tool_jail.CappedOutput(10, 5, on_line=seen.append)
        stdout = _FakeStdout([b"abcdefgh", b"ij\nkl", b"m\n", b"n" * 9, b"o\npq"])
        kept = [x async for x in out.stream(stdout, float("inf"))]
        return kept, seen, out.lines

    kept, seen, lines = asyncio.run(go())
    assert kept == seen == lines == ["abcde", "klm", "nnnnn", "pq"]  # the last line too


def test_memory_words_in_the_design_do_not_hide_a_verdict(tmp_path, fake_sby):
    """F3: out of memory only explains a run without a verdict."""
    _counter(tmp_path)
    fake_sby(FakeProc([_sby("base: Warning: wire MemoryError is unused (out of memory)",
                            READ, "summary: engine_0 (smtbmc z3) returned pass", "DONE (PASS, rc=0)")]))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "passed"
    fake_sby(FakeProc([_sby("summary:   failed assertion counter.MemoryError at rtl/counter.sv:8.1-8.2 step 3",
                            "DONE (FAIL, rc=2)")], rc=2))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.summary.startswith("FAIL") and "(MemoryError) fails at step 3" in res.diagnostics[0].message


def test_induction_warning_needs_unknown_and_a_passing_base_case(tmp_path, fake_sby):
    """F4: a step-less failure is an error unless sby said UNKNOWN after the base case passed."""
    _counter(tmp_path)
    for done, rc, base in (("DONE (FAIL, rc=2)", 2, "pass"), ("DONE (UNKNOWN, rc=4)", 4, "FAIL")):
        fake_sby(FakeProc([_sby(
            f"summary: engine_0 (smtbmc z3) returned {base} for basecase",
            "summary: engine_0 (smtbmc z3) returned FAIL for induction",
            "summary:   failed assertion c._witness_.check_a at rtl/counter.sv:4.25-4.40",
            done)], rc=rc))
        _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "prove"})
        assert res.diagnostics[0].severity == "error", done


def test_the_induction_message_does_not_claim_the_state_is_unreachable(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby(
        "summary: engine_0 (smtbmc z3) returned pass for basecase",
        "summary: engine_0 (smtbmc z3) returned FAIL for induction",
        "summary:   failed assertion c._witness_.check_a at rtl/counter.sv:4.25-4.40",
        "DONE (UNKNOWN, rc=4)")], rc=4))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "prove", "depth": 2})
    msg = res.diagnostics[0].message
    assert "the first 2 clock cycles" in msg and "fails later than that" in msg and "do not add an assume" in msg


def test_covers_past_the_log_cap_are_still_reported(tmp_path, fake_sby, monkeypatch):
    """F5: every line is parsed as it arrives, not only those kept for the log."""
    _counter(tmp_path)
    monkeypatch.setattr(formal_check, "MAX_LOG_LINES", 20)
    noise = b"".join(b"SBY 12:00:00 [out/work] base: line %d\n" % i for i in range(1000))
    covers = _sby("summary: unreached cover statements:",
                  *[f"summary:   t.c{i} at rtl/counter.sv:{i + 1}.1-{i + 1}.5" for i in range(400)],
                  "DONE (FAIL, rc=2)")
    fake_sby(FakeProc([noise, covers], rc=2))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "cover"})
    assert res.summary.startswith("FAIL: 400 cover statement(s)")
    assert len(res.metadata["unreached_covers"]) == formal_check.SbyParser.MAX_ITEMS
    assert res.diagnostics[0].message.startswith("Cover statement (c0) not reached")


def test_a_fail_with_nothing_parsed_still_explains_itself(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby("engine_0: some new format", "DONE (FAIL, rc=2)")], rc=2))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "failed" and "Last output" in res.diagnostics[0].message


def test_an_smtbmc_proof_gets_the_two_solver_cap(tmp_path, fake_sby):
    """F1: base case and induction run at once."""
    _counter(tmp_path)
    for mode, engine, cap in (("prove", "smtbmc", formal_check.MEMORY_CAP_TWO_SOLVERS),
                              ("prove", "abc_pdr", formal_check.MEMORY_CAP_BYTES),
                              ("bmc", "smtbmc", formal_check.MEMORY_CAP_BYTES)):
        seen = fake_sby(FakeProc([PASS_OUT]))
        run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": mode, "engine": engine})
        assert f"--as={cap}" in seen["cmd"], (mode, engine)
    assert 2 * formal_check.MEMORY_CAP_TWO_SOLVERS + 400 * 2**20 < 1500 * 2**20


def test_simulations_share_the_heavy_tool_slot():
    import inspect

    from app.adapters import bsc_compile, verilator_sim

    assert "heavy_tool_slot" in inspect.getsource(verilator_sim.VerilatorSimAdapter.run)
    assert bsc_compile._compile_slots is tool_jail.heavy_tool_slot


def test_a_waiting_check_reads_nothing_until_it_has_the_slot(tmp_path, fake_sby, monkeypatch):
    """F7: inputs are read inside the slot (and off the event loop)."""
    _counter(tmp_path)
    fake_sby(FakeProc([PASS_OUT]))
    reads = []
    real = FormalCheckAdapter._read_sources
    monkeypatch.setattr(FormalCheckAdapter, "_read_sources", lambda self, r, f: reads.append(f) or real(self, r, f))

    async def go():
        await tool_jail.heavy_tool_slot.acquire()
        task = asyncio.create_task(run_formal_async(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"}))
        await asyncio.sleep(0.2)
        before = list(reads)
        tool_jail.heavy_tool_slot.release()
        res = await task
        return before, res

    before, res = asyncio.run(go())
    assert before == [] and reads and res.status == "passed"


async def run_formal_async(ws: Path, params: dict) -> ToolRunResult:
    out = [x async for x in FormalCheckAdapter().run("r1", str(ws), params)]
    return [x for x in out if isinstance(x, ToolRunResult)][-1]


def test_run_dir_removal_never_follows_a_link(tmp_path):
    """F6: what a run made unreadable is unlocked through fds; a link is removed, not followed."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    os.chmod(outside, 0o500)
    run = tmp_path / "run"
    (run / "out" / "locked").mkdir(parents=True)
    (run / "out" / "link").symlink_to(outside, target_is_directory=True)
    os.chmod(run / "out" / "locked", 0)
    os.chmod(run / "out", 0o500)
    try:
        tool_jail.remove_tree(run)
        assert not run.exists()
        assert (outside / "keep").exists() and (outside.stat().st_mode & 0o777) == 0o500
    finally:
        os.chmod(outside, 0o700)


def _run_dirs(ws, build_dir="build/formal"):
    return sorted(p.name for p in (ws / build_dir).iterdir())


@pytest.mark.parametrize("cancels", [1, 3])
def test_a_run_cancelled_while_its_directory_is_made_leaves_none(tmp_path, monkeypatch, cancels):
    real, entered, made = tool_jail.new_run_dir, [], []

    def slow(*args):
        time.sleep(0.2)
        made.append(real(*args))
        return made[0]

    async def scenario():
        async def run():
            async with tool_jail.run_directory(tmp_path, "build/formal", "r1", ("src",)):
                entered.append(1)

        task = asyncio.create_task(run())
        for _ in range(cancels):
            await asyncio.sleep(0.03)
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert made and _run_dirs(tmp_path) == []  # at the end of the run, not some time later

    monkeypatch.setattr(tool_jail, "new_run_dir", slow)
    asyncio.run(scenario())
    assert not entered


def test_what_a_killed_server_left_is_removed_by_a_later_run(tmp_path):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    build = ws / "build/formal"
    old = time.time() - tool_jail.LEFTOVER_AGE_S - 60
    outside.mkdir()
    for name in ("r1-0123abcd", "r2-0123abcd", "notes", "r3-new"):
        (build / name / "out").mkdir(parents=True)
        (build / name / "out/f").write_text("x")
    os.chmod(build / "r1-0123abcd/out", 0)
    (outside / "keep").write_text("x")
    (build / "r4-0123abcd").symlink_to(outside)
    for name in ("r1-0123abcd", "notes", "r3-new"):
        os.utime(build / name, (old, old))
    os.utime(outside, (old, old))

    async def run():
        async with tool_jail.run_directory(ws, "build/formal", "r5", ("src",)) as made:
            return made.name, _run_dirs(ws)

    name, during = asyncio.run(run())
    left = ["notes", "r2-0123abcd", "r3-new", "r4-0123abcd"]  # r2 may be the run of another server
    assert during == sorted([*left, name]) and _run_dirs(ws) == left
    assert (outside / "keep").exists()

    # A link in place of build/formal: nothing behind it is touched, and there is no run.
    (outside / "r1-0123abcd").mkdir()
    os.utime(outside / "r1-0123abcd", (old, old))
    (ws / "build/bsc").symlink_to(outside)

    async def refused():
        async with tool_jail.run_directory(ws, "build/bsc", "r6", ("src",)):
            pass

    with pytest.raises(tool_jail.NoRunDirectory, match="must not be a symbolic link"):
        asyncio.run(refused())
    assert (outside / "r1-0123abcd").is_dir()


@pytest.mark.parametrize(("broken", "error"), [
    ("remove_leftovers", OSError("no")), ("_empty", OSError("no"))])
def test_a_directory_that_cannot_be_removed_stops_no_run(tmp_path, monkeypatch, caplog, broken, error):
    """Neither one that an earlier run left nor the run's own, whose result counts."""
    left = tmp_path / "build/formal/r1-0123abcd"
    left.mkdir(parents=True)
    os.utime(left, (1, 1))

    def fail(*_args, **_kw):
        raise error

    async def run():
        async with tool_jail.run_directory(tmp_path, "build/formal", "r2", ("src",)) as made:
            return made.is_dir()

    with monkeypatch.context() as m:
        m.setattr(f"app.services.tool_jail.{broken}", fail)
        assert asyncio.run(run())
    assert ("could not remove" in caplog.text) == (broken == "_empty")


def test_a_run_directory_of_any_depth_is_removed(tmp_path, monkeypatch):
    """A simulation can make directories deeper than Python's functions can call themselves, in a
    path that is longer than the kernel takes, and with no rights for anybody."""
    run, inner, outer = (tmp_path / name for name in ("run", "inner", "outer"))
    inner.mkdir()
    for i in range(1500):  # from the inside out: AppArmor refuses to make one with a long path
        outer.mkdir()
        if i % 100 == 0:
            (outer / "file").write_text("x")
        inner.rename(outer / "directory")
        (outer / "directory").chmod(0)
        outer.rename(inner)
    run.mkdir()
    inner.rename(run / "sub")

    used = []  # the full paths of what is opened, moved and removed: AppArmor looks at those

    def noted(call):
        def noting(*names, **kw):
            for name, key in zip(names, ("src_dir_fd", "dst_dir_fd") if len(kw) == 2 else ("dir_fd",), strict=False):
                if key in kw:
                    used.append(f"{os.readlink(f'/proc/self/fd/{kw[key]}')}/{name}")
            return call(*names, **kw)
        return noting

    before = _open_fds()
    with monkeypatch.context() as m:
        for name in ("open", "unlink", "rename", "rmdir"):
            m.setattr(os, name, noted(getattr(os, name)))
        tool_jail.remove_tree(run)
    assert not run.exists() and _open_fds() == before
    assert len(used) > 4500 and max(map(len, used)) < len(str(run)) + 100


def test_a_run_directory_with_many_files_is_removed_a_part_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_jail, "_LISTED", 7)
    run = tmp_path / "run"
    for i in range(20):
        (run / f"a/b{i}/c").mkdir(parents=True)
        for j in range(20):
            (run / f"a/b{i}/{j}").write_text("x")
            (run / f"{i}-{j}").symlink_to("/etc")
    before = _open_fds()
    tool_jail.remove_tree(run)
    assert not run.exists() and os.path.isdir("/etc") and _open_fds() == before


def test_a_run_directory_that_cannot_be_emptied_is_left_and_told_of(tmp_path, monkeypatch, caplog):
    run = tmp_path / "run"
    (run / "a/b").mkdir(parents=True)
    for name in ("stays", "a/stays", "a/b/stays", "goes", "a/b/goes"):
        (run / name).write_text("x")
    unlink = os.unlink

    def refuse(path, **kw):
        if path == "stays":
            raise PermissionError(path)
        unlink(path, **kw)

    monkeypatch.setattr(os, "unlink", refuse)
    tool_jail.remove_tree(run)  # which ends
    assert [p.name for p in run.rglob("*") if p.is_file()] == ["stays"] * 3
    assert "could not remove run directory" in caplog.text


def test_new_run_dir_refuses_a_link_anywhere_on_the_path(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    ws = tmp_path / "ws"
    (ws / "build").mkdir(parents=True)
    (ws / "build" / "formal").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        tool_jail.new_run_dir(ws, "build/formal", "r1", ("src",))
    assert not any(elsewhere.iterdir())
    run = tool_jail.new_run_dir(ws, "build/bsc", "r/../1", ("src", "out/tmp"))
    assert run.parent == ws / "build" / "bsc" and run.name.startswith("r____1-")
    assert (run / "out" / "tmp").is_dir() and (run.stat().st_mode & 0o777) == 0o700


def test_a_closed_simulation_is_killed_before_it_gives_up_the_slot(tmp_path, monkeypatch):
    """Verify N1: run() holds heavy_tool_slot until the sim's process group is gone."""
    from app.adapters import verilator_sim

    (tmp_path / "tb").mkdir()
    (tmp_path / "tb" / "Makefile").write_text("all:\n")

    async def no_problems(*a, **k):
        return []

    proc = FakeProc([b"compiling\n", None], hang=True)
    seen = {}

    async def spawn(self, stage, cmd, build, lib, cached):
        return proc

    async def killed(p, grace=0):
        seen["slot_held_at_kill"] = tool_jail.heavy_tool_slot.locked()
        p.returncode = -9

    monkeypatch.setattr(verilator_sim, "check_design", no_problems)
    monkeypatch.setattr(verilator_sim.VerilatorSimAdapter, "_spawn_process", spawn)
    monkeypatch.setattr(verilator_sim, "kill_process_group", killed)

    async def go():
        agen = verilator_sim.VerilatorSimAdapter().run("r1", str(tmp_path), {"tb_dir": "tb"})
        async for item in agen:
            if item == "compiling":
                break
        await agen.aclose()
        return tool_jail.heavy_tool_slot.locked()

    assert not asyncio.run(go())
    assert seen == {"slot_held_at_kill": True}


def _open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_run_dir_helpers_do_not_leak_fds(tmp_path):
    """Verify N2: a failing mkdir closes its fd; a deep tree is unlocked one fd per level."""
    ws = tmp_path / "ws"
    (ws / "build").mkdir(parents=True)
    os.chmod(ws / "build", 0o500)
    before = _open_fds()
    try:
        for _ in range(20):
            with pytest.raises(PermissionError):
                tool_jail.new_run_dir(ws, "build/formal", "r1", ("src",))
    finally:
        os.chmod(ws / "build", 0o700)
    assert _open_fds() == before

    run = tmp_path / "run"
    deep = run / Path(*["d"] * 120)
    deep.mkdir(parents=True)
    os.chmod(deep, 0)
    tool_jail.remove_tree(run)
    assert not run.exists() and _open_fds() == before


# ---------------- counterexamples (PR 5) ----------------

def vcd(top: str, signals: dict[str, tuple[int, list]], steps: int, scope_extra: str = "") -> str:
    """A trace laid out as yosys-smtbmc writes it: smt_step changes at 10*step, the clock
    falls at 10*step+5. signals: {name: (width, [value per step])}."""
    ids = {name: f"n{i}" for i, name in enumerate(signals)}
    head = ["$version Generated by Yosys-SMTBMC $end", "$timescale 1ns $end",
            "$var integer 32 t smt_step $end", "$var event 1 ! smt_clock $end",
            f"$scope module {top} $end", "$var wire 1 c clk $end"]
    head += [f"$var wire {w} {ids[n]} {n} $end" for n, (w, _) in signals.items()]
    head += [scope_extra, "$upscope $end", "$enddefinitions $end"] if scope_extra else ["$upscope $end", "$enddefinitions $end"]
    body = []
    for s in range(steps):
        body += [f"#{10 * s}", "1!", f"b{s:032b} t", "b1 c"]
        body += [f"b{vals[s]:0{w}b} {ids[n]}" for n, (w, vals) in signals.items()]
        body += [f"#{10 * s + 5}", "b0 c"]
    return "\n".join(head + body) + "\n"


CEX_VCD = vcd("counter", {"cnt": (4, list(range(12))), "rst": (1, [1] + [0] * 11)}, 12)
TRACE = "out/work/engine_0/trace.vcd"
FAIL_WITH_TRACE = _sby(
    "summary: engine_0 (smtbmc z3) returned FAIL",
    "summary: counterexample trace: out/work/engine_0/trace.vcd",
    "summary:   failed assertion counter.lim at rtl/counter.sv:8.16-8.34 step 10",
    "DONE (FAIL, rc=2)")


def test_a_fail_shows_the_counterexample_from_a_jailed_slicer(tmp_path, fake_sby):
    _counter(tmp_path)
    seen = fake_sby(FakeProc([FAIL_WITH_TRACE], rc=2), {TRACE: CEX_VCD})
    out, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "trace_signals": ["rst"]})
    cex = res.metadata["counterexample"]
    assert cex["trace"] == "engine_0/trace.vcd" and cex["induction"] is False, cex
    rows = cex["table"].splitlines()
    assert rows[0].split("|") == ["      ", " step ", " rst ", " cnt"]  # asked-for first, clk left out
    assert [r.replace(" ", "") for r in rows if r.lstrip().startswith("fails")] == ["fails|10|0|10"]
    assert rows[-1].replace(" ", "") == "|11|0|11"
    assert "[sby] Counterexample, from reset; the assertion fails at step 10:" in out
    assert out.index(rows[0]) < out.index(f"[sby] {res.summary}")
    cmd = seen["slicer_cmd"]
    jail, inner = cmd[:cmd.index("--")], cmd[cmd.index("--") + 1:]
    ro = [jail[i + 1] for i, a in enumerate(jail) if a == "--ro"]
    rw = [jail[i + 1] for i, a in enumerate(jail) if a == "--rw"]
    trace = str(seen["run_dir"] / TRACE)
    assert set(ro) <= {"/usr", formal_check.sys.prefix, str(Path(waveform_slicer.__file__).resolve()),
                       trace, "/etc/ld.so.cache"} and trace in ro
    assert rw == [os.devnull]
    assert inner[:3] == ["/usr/bin/prlimit", f"--as={trace_table.MEMORY_CAP_BYTES}", "--"]
    assert inner[-5:] == ["formal", trace, "counter", "10", "rst"]
    assert cmd in seen["no_network"]
    assert not {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"} & set(seen["slicer_env"])
    assert not seen["run_dir"].exists()


def test_an_induction_failure_shows_its_trace_unmarked(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby(
        "summary: engine_0 (smtbmc z3) returned pass for basecase",
        "summary: engine_0 (smtbmc z3) returned FAIL for induction",
        "summary: counterexample trace [induction]: out/work/engine_0/trace_induct.vcd",
        "summary:   failed assertion counter.lim at rtl/counter.sv:8.16-8.34",
        "DONE (UNKNOWN, rc=4)")], rc=4), {"out/work/engine_0/trace_induct.vcd": CEX_VCD})
    out, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "prove"})
    cex = res.metadata["counterexample"]
    assert cex["induction"] is True and "fails" not in cex["table"]
    assert cex["table"].splitlines()[0].split("|")[0].strip() == "step"
    assert any(line.startswith("[sby] Induction counterexample") for line in out)


@pytest.mark.parametrize("line", [
    "summary: counterexample trace: out/work/../../../../etc/passwd",
    "summary: counterexample trace: /etc/engine_0/trace.vcd",
    "summary: counterexample trace: out/work/engine_0/trace.vcd.x",
    "engine_0: summary: counterexample trace: out/work/engine_0/trace.vcd",
])
def test_only_sby_own_trace_line_with_a_plain_path_counts(tmp_path, fake_sby, line):
    _counter(tmp_path)
    seen = fake_sby(FakeProc([_sby(
        "summary: engine_0 (smtbmc z3) returned FAIL", line,
        "summary:   failed assertion counter.lim at rtl/counter.sv:8.16-8.34 step 10",
        "DONE (FAIL, rc=2)")], rc=2),
        {TRACE: CEX_VCD})
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.metadata["result"] == "FAIL" and res.metadata["counterexample"] is None
    assert "slicer_cmd" not in seen


@pytest.mark.parametrize("planted", ["link", "fifo", "dir"])
def test_a_trace_that_is_not_a_regular_file_is_not_read(tmp_path, fake_sby, planted):
    _counter(tmp_path)
    secret = _write(tmp_path, "secret.vcd", CEX_VCD)
    writes: dict = {"out/work/engine_0/keep": ""}
    if planted == "link":
        writes[TRACE] = secret
    elif planted == "dir":
        writes[TRACE + "/x"] = ""
    seen = fake_sby(FakeProc([FAIL_WITH_TRACE], rc=2), writes)
    if planted == "fifo":
        real_spawn = formal_check.spawn_contained

        async def spawn(cmd, **kw):
            proc = await real_spawn(cmd, **kw)
            if "slicer_cmd" not in seen:
                os.mkfifo(Path(kw["cwd"]) / TRACE)
            return proc

        formal_check.spawn_contained = spawn
    try:
        out, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    finally:
        if planted == "fifo":
            formal_check.spawn_contained = real_spawn
    cex = res.metadata["counterexample"]
    assert "table" not in cex and "not a regular file" in cex["error"], cex
    assert "slicer_cmd" not in seen
    assert any(line.startswith("[sby] Could not show the counterexample") for line in out)


def test_a_huge_trace_is_not_read(tmp_path, fake_sby, monkeypatch):
    _counter(tmp_path)
    monkeypatch.setattr(formal_check, "MAX_TRACE_BYTES", 100)
    seen = fake_sby(FakeProc([FAIL_WITH_TRACE], rc=2), {TRACE: CEX_VCD})
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert "larger than" in res.metadata["counterexample"]["error"] and "slicer_cmd" not in seen


def test_an_unreadable_trace_is_reported_not_fatal(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([FAIL_WITH_TRACE], rc=2), {TRACE: "not a waveform\n"})
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.summary.startswith("FAIL:") and res.diagnostics[0].message == "Assertion (lim) fails at step 10."
    assert res.metadata["counterexample"]["error"].startswith("Cannot read the trace")


def test_a_slow_slicer_is_killed(tmp_path, fake_sby, monkeypatch):
    _counter(tmp_path)
    monkeypatch.setattr(trace_table, "TIMEOUT_S", 0.3)
    seen = fake_sby(FakeProc([FAIL_WITH_TRACE], rc=2), {TRACE: CEX_VCD})
    slow = FakeProc([None], hang=True)

    async def spawn(cmd, **kw):
        assert str(Path(waveform_slicer.__file__).resolve()) in cmd
        return slow

    monkeypatch.setattr(trace_table, "spawn_contained", spawn)
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert "longer than" in res.metadata["counterexample"]["error"] and seen.get("killed")


@pytest.mark.parametrize("status", ["PASS", "cover"])
def test_no_counterexample_without_a_failing_assertion(tmp_path, fake_sby, status):
    _counter(tmp_path)
    if status == "PASS":
        proc = FakeProc([_sby(READ, "summary: counterexample trace: out/work/engine_0/trace.vcd", "DONE (PASS, rc=0)")])
        params = {"files": ["rtl/counter.sv"], "top": "counter"}
    else:
        proc = FakeProc([_sby("summary: counterexample trace: out/work/engine_0/trace.vcd",
                              "summary: unreached cover statements:", "summary:   counter.c at rtl/counter.sv:9.1-9.2",
                              "DONE (FAIL, rc=2)")], rc=2)
        params = {"files": ["rtl/counter.sv"], "top": "counter", "mode": "cover"}
    seen = fake_sby(proc, {TRACE: CEX_VCD})
    _, res = run_formal(tmp_path, params)
    assert res.metadata["counterexample"] is None and "slicer_cmd" not in seen


@pytest.mark.parametrize("bad", [["a;b"], ["-x"], ["a b"], ["a..b"], ["x"] * 17, ["a" * 201]])
def test_trace_signals_are_plain_names(bad):
    with pytest.raises(ValidationError):
        FormalCheckParams(files=["a.sv"], top="t", trace_signals=bad)


def test_slicer_picks_signals_and_formats_values(tmp_path):
    many = {f"s{i:02d}": (1, [i % 2] * 30) for i in range(20)}
    text = vcd("top", {"wide": (32, [0xDEADBEEF] * 30), "u.deep": (3, [5] * 30), **many}, 30)
    path = tmp_path / "t.vcd"
    path.write_text(text)
    table = waveform_slicer.slice_formal_trace(path, "top", ["u.deep", "missing"], mark_step=29)
    lines = table.splitlines()
    assert lines[0] == "(10 earlier step(s) not shown)"
    header = [c.strip() for c in lines[1].split("|")]
    assert header[:5] == ["", "step", "u.deep", "wide", "s00"] and len(header) == 2 + 16 and "clk" not in header
    assert [c.strip() for c in lines[3].split("|")][:4] == ["", "10", "5", "0xdeadbeef"]
    assert lines[-3].split("|")[0].strip() == "fails"
    assert lines[-2:] == ["(not in the trace: missing)", "(6 more signal(s) not shown; name them in trace_signals)"]


def test_slicer_cli_reports_errors_on_stdout(tmp_path, capsys):
    bad = tmp_path / "bad.vcd"
    bad.write_text("garbage")
    assert waveform_slicer._main(["formal", str(bad), "top", "-"]) == 1
    assert capsys.readouterr().out.startswith("Cannot read the trace:")
    assert waveform_slicer._main(["nope"]) == 2


@needs_sby
def test_real_bmc_counterexample_table(tmp_path):
    _counter(tmp_path, "< 9")
    res = _real(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "depth": 20})
    rows = res.metadata["counterexample"]["table"].splitlines()
    assert [c.strip() for c in rows[0].split("|")] == ["", "step", "cnt", "init", "rst"], rows
    i = next(i for i, r in enumerate(rows) if r.lstrip().startswith("fails"))
    # A clocked assertion checks the values of the step before the one it fails at.
    assert [c.strip() for c in rows[i].split("|")][1] == "11", rows
    assert [c.strip() for c in rows[i - 1].split("|")][1:3] == ["10", "9"], rows


@needs_sby
def test_real_pdr_counterexample_and_induction_trace(tmp_path):
    _counter(tmp_path, "< 9")
    res = _real(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "prove", "engine": "abc_pdr"})
    rows = [[c.strip() for c in r.split("|")] for r in res.metadata["counterexample"]["table"].splitlines()]
    assert ["fails", "11"] in [r[:2] for r in rows], rows
    _write(tmp_path, "rtl/ind.sv", """
        module ind(input clk);
          reg [3:0] a = 0;
          always @(posedge clk) a <= (a == 9) ? 4'd0 : a + 4'd1;
          always @(posedge clk) assert(a != 12);
        endmodule
    """)
    res = _real(tmp_path, {"files": ["rtl/ind.sv"], "top": "ind", "mode": "prove", "depth": 2})
    cex = res.metadata["counterexample"]
    assert cex["induction"] is True and cex["trace"] == "engine_0/trace_induct.vcd", cex
    values = [int(r.split("|")[1]) for r in cex["table"].splitlines()[2:]]
    assert values and values[0] > 9, cex["table"]  # starts where reset never goes


# ---------------- review fixes (PR 5) ----------------

def nested_vcd(steps: int, with_step: bool = True) -> str:
    """top with its own signals, a submodule scope, Yosys-internal and witness names, and
    an x value; with_step=False drops smt_step (the fallback counts time // 10)."""
    lines = ["$timescale 1ns $end"]
    if with_step:
        lines.append("$var integer 32 t smt_step $end")
    lines += ["$scope module top $end", "$var wire 1 c clk $end", "$var wire 4 a q $end",
              "$var wire 1 d $auto$x $end", "$scope module u $end", "$var wire 2 b cnt $end",
              "$upscope $end", "$scope module _witness_ $end", "$var wire 1 w anyinit $end", "$upscope $end",
              "$var wire 200 v big $end", "$upscope $end", "$enddefinitions $end"]
    for s in range(steps):
        lines += [f"#{10 * s}"] + ([f"b{s:032b} t"] if with_step else [])
        lines += ["b1 c", f"b{s % 16:04b} a", "b1 d", "bx1 b" if s == 2 else f"b{s % 4:02b} b", "b0 w",
                  f"b{(1 << 199) | 0xABC:0200b} v", f"#{10 * s + 5}", "b0 c"]
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("with_step", [True, False])
def test_slicer_orders_by_depth_and_skips_internal_names(tmp_path, with_step):
    path = tmp_path / "n.vcd"
    path.write_text(nested_vcd(4, with_step))
    rows = [[c.strip() for c in r.split("|")] for r in
            waveform_slicer.slice_formal_trace(path, "top", mark_step=None).splitlines()]
    assert rows[0] == ["step", "q", "big", "u.cnt"], rows  # top level first; clk, $, _witness_ left out
    assert [r[0] for r in rows[2:]] == ["0", "1", "2", "3"]
    assert rows[2][2] == "0x80000000..00000abc" and len(rows[2][2]) <= 20  # 200 bits, capped
    assert rows[4][3] == "x1"


def test_formal_value_formats():
    f = waveform_slicer._formal_value
    assert (f(None, 4), f(5, None), f(255, 8), f(0xBEEF, 16)) == ("-", "5", "255", "0xbeef")
    assert f(1 << 16383, 16384) == "0x80000000..00000000"


def test_an_smtbmc_proof_fail_shows_the_base_case_trace(tmp_path, fake_sby):
    """F1: sby tags the base case's trace [basecase]; the induction one is not shown, and
    the step is the base case's, whichever order the summary lines come in."""
    _counter(tmp_path)
    induct = vcd("counter", {"cnt": (4, [7] * 4), "rst": (1, [0] * 4)}, 4)
    fake_sby(FakeProc([_sby(
        "summary: engine_0 (smtbmc z3) returned FAIL for induction",
        "summary: engine_0 (smtbmc z3) returned FAIL for basecase",
        "summary: counterexample trace [induction]: out/work/engine_0/trace_induct.vcd",
        "summary:   failed assertion counter.lim at rtl/counter.sv:8.16-8.34",
        "summary: counterexample trace [basecase]: out/work/engine_0/trace.vcd",
        "summary:   failed assertion counter.lim at rtl/counter.sv:8.16-8.34 step 10",
        "DONE (FAIL, rc=2)")], rc=2), {TRACE: CEX_VCD, "out/work/engine_0/trace_induct.vcd": induct})
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter", "mode": "prove"})
    cex = res.metadata["counterexample"]
    assert cex["trace"] == "engine_0/trace.vcd" and cex["induction"] is False, cex
    assert "fails" in cex["table"] and res.summary.endswith("rtl/counter.sv:8, step 10 (prove, smtbmc, depth 20).")


def test_sby_and_slicer_together_fit_in_the_time_of_a_run():
    assert formal_check.RUN_TIMEOUT_S + trace_table.TIMEOUT_S < formal_check.FormalCheckAdapter.time_limit_s - 10
    assert formal_check.SBY_TIMEOUT_S < formal_check.RUN_TIMEOUT_S


def test_the_process_group_is_swept_after_a_normal_exit(tmp_path, fake_sby):
    _counter(tmp_path)
    seen = fake_sby(FakeProc([PASS_OUT]))
    _, res = run_formal(tmp_path, {"files": ["rtl/counter.sv"], "top": "counter"})
    assert res.status == "passed" and seen["swept"] == [0]


def test_a_last_line_without_a_newline_is_yielded():
    async def go():
        out = tool_jail.CappedOutput(10, 100)
        return [x async for x in out.stream(_FakeStdout([b"one\ntwo"]), formal_check.time.monotonic() + 5)]

    assert asyncio.run(go()) == ["one", "two"]


@needs_sby
def test_real_smtbmc_proof_fail_has_a_marked_base_case_table(tmp_path):
    _write(tmp_path, "rtl/deep.sv", """
        module deep(input clk, input rst, output reg [5:0] a);
          always @(posedge clk) if (rst) a <= 0; else a <= a + 6'd1;
        `ifdef FORMAL
          reg init = 1;
          always @(posedge clk) init <= 0;
          always @(*) if (init) assume(rst);
          always @(*) if (!init) lim: assert(a != 6'd15);
        `endif
        endmodule
    """)
    res = _real(tmp_path, {"files": ["rtl/deep.sv"], "top": "deep", "mode": "prove", "depth": 20})
    cex = res.metadata["counterexample"]
    assert res.metadata["result"] == "FAIL" and cex["trace"] == "engine_0/trace.vcd", (res.summary, cex)
    rows = [[c.strip() for c in r.split("|")] for r in cex["table"].splitlines()]
    marked = [r for r in rows if r[0] == "fails"]
    assert marked and marked[0][1] == "16" and "step 16" in res.summary, cex["table"]


# ---------------- what a PASS needs besides sby's word ----------------

COUNTER_PARAMS = {"files": ["rtl/counter.sv"], "top": "counter"}
PDR = {"mode": "prove", "engine": "abc_pdr"}


@pytest.mark.parametrize("params,text", [
    ({"mode": "bmc", "depth": 6}, "PASS: No assertion fails in the first 6 clock cycles: 3 assertion(s), under 1 assumption(s) (c"),
    ({"mode": "prove"}, ("PASS: Proved: every assertion always holds: 3 assertion(s), under 1 assumption(s) "
                         "checked for a contradiction only in the first 20 step(s) (counter; ")),
    ({"mode": "cover"}, "PASS: Every cover statement was reached: 2 cover statement(s), under 1 assumption(s) (c"),
])
def test_a_pass_says_what_it_checked(tmp_path, fake_sby, params, text):
    _counter(tmp_path)
    # The fourth assertion's enable is the constant 0: it checks nothing and is not counted.
    props = module({**{f"a{i}": prop("assert") for i in range(3)}, "off": prop("assert", en="0"),
                    "c0": prop("cover"), "c1": prop("cover"), "m": prop("assume"), "l": prop("live")})
    fake_sby(FakeProc([PASS_OUT]), read_files(props))
    _, res = run_formal(tmp_path, {**COUNTER_PARAMS, **params})
    assert res.status == "passed" and res.summary.startswith(text), res.summary
    assert res.metadata["properties"] == {"assert": 3, "assume": 1, "cover": 2}
    assert res.metadata["clocks"] == ["posedge clk"]


@pytest.mark.parametrize("mode,cells,why", [
    ("bmc", {}, "no assertions found in counter"),
    ("prove", {"c": prop("cover")}, "It has 1 cover statement(s): those need mode cover."),
    ("prove", {"a": prop("assert", en="0")}, "no assertions found"),
    ("cover", {"a": prop("assert"), "m": prop("assume")}, "no cover statements found"),
])
def test_nothing_to_check_is_not_a_pass_and_stops_sby(tmp_path, fake_sby, mode, cells, why):
    _counter(tmp_path)
    seen = fake_sby(FakeProc([_sby(READ), None], hang=True), read_files(module(cells)))
    _, res = run_formal(tmp_path, {**COUNTER_PARAMS, "mode": mode})
    assert res.status == "failed" and why in res.summary, res.summary
    assert [d.severity for d in res.diagnostics] == ["error"] and why in res.diagnostics[0].message
    assert res.metadata["result"] == "ERROR"
    assert seen["killed"] and not seen["run_dir"].exists()  # at once, not after the proof


@pytest.mark.parametrize("content", [None, "", "{}", '{"modules": {"counter": {}}}'])
def test_no_pass_without_knowing_what_was_read(tmp_path, fake_sby, content):
    _counter(tmp_path)
    props = f"out/work/{formal_check.PROPS}"
    fake_sby(FakeProc([PASS_OUT]), {props: tmp_path / "missing" if content is None else content})
    _, res = run_formal(tmp_path, COUNTER_PARAMS)
    assert res.status == "failed" and "cannot be checked" in res.summary, res.summary


def test_the_design_is_judged_also_when_its_line_is_past_the_log_cap(tmp_path, fake_sby, monkeypatch):
    _counter(tmp_path)
    monkeypatch.setattr(formal_check, "MAX_LOG_LINES", 5)
    noise = b"".join(b"SBY 12:00:00 [out/work] base: line %d\n" % i for i in range(50))
    fake_sby(FakeProc([noise, PASS_OUT]), read_files(module({})))
    _, res = run_formal(tmp_path, COUNTER_PARAMS)
    assert res.status == "failed" and "no assertions found" in res.summary


def _cell(kind: str, connections: dict, **parameters: str) -> dict:
    return {"type": kind, "attributes": {}, "parameters": parameters, "connections": connections}


@pytest.mark.parametrize("cells,clocks", [
    # An alias and a clock deeper in the hierarchy are the same bit.
    ({"q": _cell("$dff", {"CLK": [2]}, CLK_POLARITY="1"), "r": _cell("$adff", {"CLK": [2], "ARST": [9]}, CLK_POLARITY="1")},
     ["posedge clk"]),
    ({"q": _cell("$dff", {"CLK": [3]}, CLK_POLARITY="1")}, ["posedge ck[0]", "posedge clk"]),
    ({"q": _cell("$dffe", {"CLK": [2]}, CLK_POLARITY="0")}, ["negedge clk", "posedge clk"]),
    ({"q": _cell("$dff", {"CLK": [3]}, CLK_POLARITY="1"), "r": _cell("$dff", {"CLK": [4]}, CLK_POLARITY="0")},
     ["negedge ck[1]", "posedge ck[0]", "posedge clk"]),
    ({"q": _cell("$ff", {})}, ["$global_clock", "posedge clk"]),
    ({"q": _cell("$dff", {"CLK": ["0"]}, CLK_POLARITY="1")}, ["posedge a constant (0)", "posedge clk"]),
    # A memory: port 0 is written on ck[0], port 1 on clk; the read port has no clock.
    ({"m": _cell("$mem_v2", {"WR_CLK": [3, 2], "RD_CLK": ["x"]}, WR_CLK_ENABLE="11", WR_CLK_POLARITY="11",
                 RD_CLK_ENABLE="0", RD_CLK_POLARITY="0")}, ["posedge ck[0]", "posedge clk"]),
    ({"m": _cell("$mem_v2", {"WR_CLK": [3, 2], "RD_CLK": ["x"]}, WR_CLK_ENABLE="10", WR_CLK_POLARITY="11",
                 RD_CLK_ENABLE="0", RD_CLK_POLARITY="0")}, ["posedge clk"]),
])
def test_more_than_one_clock_is_refused_by_name(tmp_path, fake_sby, cells, clocks):
    _counter(tmp_path)
    fake_sby(FakeProc([PASS_OUT]), read_files(module({"a": prop("assert"), **cells}, {"ck": [3, 4], "u.clk": [2]})))
    _, res = run_formal(tmp_path, COUNTER_PARAMS)
    assert res.metadata["clocks"] == clocks
    assert (res.status == "passed") == (len(clocks) == 1), res.summary
    if len(clocks) > 1:
        assert f"{len(clocks)} clock edges ({', '.join(clocks)})" in res.summary


# rtl/counter.sv: counter (lines 1-20) holds an assertion and instantiates dut (30-40), which
# instantiates leaf (50-60).
NAMES = {
    "counter": module({"a": prop("assert"), "u": _cell("dut", {})}, {"u.count": [7], "bus.data": [8, 9]}),
    "dut": module({"v": _cell("leaf", {})}, src="rtl/counter.sv:30.1-40.10"),
    "leaf": module({}, src="rtl/counter.sv:50.1-60.10"),
}
NAMES["counter"]["cells"]["u"]["attributes"]["src"] = "rtl/counter.sv:6.3-6.30"
NAMES["counter"]["netnames"]["u.count"]["attributes"]["src"] = "rtl/counter.sv:8.20-8.27"


@pytest.mark.parametrize("warning,line,why", [
    ("rtl/counter.sv:8: Warning: Identifier `\\u.count' is implicitly declared.", 8, "`u.count` is not a signal of"),
    ("rtl/counter.sv:9: Warning: Identifier `\\gone.x' is implicitly declared.", 9, "`gone.x` is not a signal of"),
    ("rtl/counter.sv:8: Warning: Identifier `\\levl' is implicitly declared.", 8, "`levl` is not declared"),
    ("inc/checks.vh:3: Warning: Identifier `\\levl' is implicitly declared.", 3, "`levl` is not declared"),
    ("Warning: Resizing cell port counter.u.y from 1 bits to 8 bits.", 6, "port counter.u.y has 1 bit(s), the port 8"),
    ("Warning: Resizing cell port other.u.y from 1 bits to 8 bits.", None, "port other.u.y has 1 bit(s), the port 8"),
    ("Warning: Resizing cell port counter.u.y from 1 bits t", 6, "has fewer bit(s)"),  # a cut line
    ("Warning: multiple conflicting drivers for counter.\\lev", None, "More than one driver on `counter.lev`"),  # cut
    ("Warning: multiple conflicting drivers for counter.\\level [3]:", None, "More than one driver on `counter.level`"),
    ("Warning: multiple conflicting drivers for counter.$rtl/counter.sv:9$add$2_Y:", 9, "More than one driver on the signal"),
    # Legal Verilog that Yosys reads as it is written:
    ("rtl/counter.sv:4: Warning: Identifier `\\bus.data' is implicitly declared.", None, None),  # an interface
    ("rtl/counter.sv:35: Warning: Identifier `\\net' is implicitly declared.", None, None),  # inside the design
    ("Warning: Resizing cell port dut.v.d from 4 bits to 8 bits.", None, None),  # also inside
    ("Warning: Resizing cell port counter.u.en from 32 bits to 1 bits.", None, None),  # .en(1)
])
def test_names_and_ports_that_yosys_guessed_at(tmp_path, fake_sby, warning, line, why):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby(f"base: {warning}"), PASS_OUT]), read_files(ONE_EACH, NAMES))
    _, res = run_formal(tmp_path, COUNTER_PARAMS)
    if why is None:
        assert res.status == "passed", res.summary
        return
    assert res.status == "failed" and why in res.summary, res.summary
    assert [d.line for d in res.diagnostics] == [line] and why in res.diagnostics[0].message
    assert line is None or f"{res.diagnostics[0].file}:{line}: " in res.summary


def test_more_guesses_than_are_kept_are_refused(tmp_path, fake_sby, monkeypatch):
    _counter(tmp_path)
    monkeypatch.setattr(formal_check.SbyParser, "MAX_GUESSES", 3)
    warnings = [f"base: rtl/counter.sv:35: Warning: Identifier `\\n{i}' is implicitly declared." for i in range(4)]
    for n, status in ((3, "passed"), (4, "failed")):
        fake_sby(FakeProc([_sby(*warnings[:n]), PASS_OUT]), read_files(ONE_EACH, NAMES))
        _, res = run_formal(tmp_path, COUNTER_PARAMS)
        assert res.status == status, res.summary


ASSUMING = module({"a": prop("assert"), "m": prop("assume", src="rtl/counter.sv:7.5-7.20")})
STEPS = [f"engine_0: ##   0:00:00  Checking assumptions in step {i}.." for i in range(4)]


@pytest.mark.parametrize("params", [PDR, {"mode": "bmc", "engine": "abc_bmc3"}])
@pytest.mark.parametrize("lines,rc,status,why", [
    ([*STEPS, "DONE (PASS, rc=0)"], 0, "passed", "under 1 assumption(s)"),
    ([*STEPS, "engine_0: ##   0:00:00  Assumptions are unsatisfiable!", "DONE (ERROR, rc=16)"], 16, "failed",
     "its 1 assumption(s) contradict each other (or the design) at step 3"),
    # A proof says how far it looked; a BMC of 5 cycles needs all 6.
    ([*STEPS, "DONE (TIMEOUT, rc=8)"], 8, {"prove": "passed", "bmc": "failed"},
     {"prove": "checked for a contradiction only in the first 3 step(s)", "bmc": "checked in only 3 of 6 steps"}),
    ([STEPS[0], "DONE (TIMEOUT, rc=8)"], 8, "failed", "checked in only 0 of 6 steps"),
    (["DONE (ERROR, rc=16)"], 16, "failed", "checked in only 0 of 6 steps"),
    # Only smtbmc's own lines count.
    ([f"base: {STEPS[3]}", "engine_0: Checking assumptions in step 3..", "DONE (ERROR, rc=16)"], 16, "failed",
     "checked in only 0 of 6 steps"),
])
def test_abc_passes_only_with_assumptions_that_can_hold(tmp_path, fake_sby, params, lines, rc, status, why):
    status, why = (x[params["mode"]] if isinstance(x, dict) else x for x in (status, why))
    _counter(tmp_path)
    seen = fake_sby(FakeProc([PASS_OUT]), read_files(ASSUMING), FakeProc([_sby(READ, *lines)], rc=rc))
    out, res = run_formal(tmp_path, {**COUNTER_PARAMS, **params, "depth": 5})
    assert res.status == status and why in res.summary, res.summary
    assert "[script]" in seen["assume_job"] and "chformal -assert -remove" in seen["assume_job"]
    # The same jail, limits and environment as the check itself.
    assert seen["assume_cmd"] == [a.replace("job.sby", "assume.sby") for a in seen["cmd"]]
    assert seen["assume_cmd"] in seen["no_network"] and seen["assume_env"] == seen["env"]
    assert seen["swept"] == [0, rc]
    if "contradict" in why and status == "failed":
        assert [(d.severity, d.line) for d in res.diagnostics] == [("error", 7)]
        assert res.metadata["result"] == "ERROR"
    assert not any(isinstance(x, str) and x.startswith("[sby] PASS") for x in out) or status == "passed"


def test_the_assumption_check_only_follows_an_abc_pass_and_fits_its_time(tmp_path, fake_sby):
    _counter(tmp_path)
    seen = fake_sby(FakeProc([PASS_OUT]), read_files(ASSUMING))
    _, res = run_formal(tmp_path, {**COUNTER_PARAMS, "mode": "prove"})  # smtbmc looks itself
    assert res.status == "passed" and "assume_cmd" not in seen
    fake_sby(FakeProc([_sby(READ, "DONE (FAIL, rc=2)")], rc=2), read_files(ASSUMING))
    _, res = run_formal(tmp_path, {**COUNTER_PARAMS, **PDR})
    assert res.metadata["result"] == "FAIL" and "assume_cmd" not in seen
    assert formal_check.ASSUME_TIMEOUT_S < formal_check.SBY_TIMEOUT_S


def test_no_assumption_check_is_started_without_time_for_it(tmp_path, fake_sby, monkeypatch):
    _counter(tmp_path)
    monkeypatch.setattr(formal_check, "RUN_TIMEOUT_S", 9)
    seen = fake_sby(FakeProc([PASS_OUT]), read_files(ASSUMING))
    _, res = run_formal(tmp_path, {**COUNTER_PARAMS, **PDR})
    assert "assume_cmd" not in seen and seen["env"]["YOSYS_MAX_THREADS"] == "1"
    assert res.status == "failed" and res.metadata["result"] == "UNKNOWN", res.summary


def test_smtbmc_contradiction_is_an_error_whatever_sby_says(tmp_path, fake_sby):
    _counter(tmp_path)
    fake_sby(FakeProc([_sby(READ, STEPS[0], "engine_0: ##   0:00:00  Assumptions are unsatisfiable!",
                            "DONE (TIMEOUT, rc=8)")], rc=8), read_files(ASSUMING))
    _, res = run_formal(tmp_path, COUNTER_PARAMS)
    assert res.status == "failed" and res.metadata["result"] == "ERROR", res


def test_many_guesses_in_a_large_design_are_judged_fast(tmp_path, fake_sby):
    """5000 narrow ports on 5000 instances: not 25 million comparisons."""
    _counter(tmp_path)
    n = formal_check.SbyParser.MAX_GUESSES
    names = {"counter": NAMES["counter"], "dut": module({f"g[{i}].v": _cell("leaf", {}) for i in range(n)},
                                                         src="rtl/counter.sv:30.1-40.10"), "leaf": NAMES["leaf"]}
    warnings = [f"base: Warning: Resizing cell port dut.g[{i}].v.d from 4 bits to 8 bits." for i in range(n)]
    fake_sby(FakeProc([_sby(*warnings), PASS_OUT]), read_files(ONE_EACH, names))
    start = time.monotonic()
    _, res = run_formal(tmp_path, COUNTER_PARAMS)
    assert res.status == "passed", res.summary
    assert time.monotonic() - start < 3


def test_smtbmc_contradiction_is_explained(tmp_path, fake_sby):
    _counter(tmp_path)
    lines = [ln.replace("engine_0:", "engine_0.basecase:") for ln in STEPS]
    fake_sby(FakeProc([_sby(READ, *lines, "engine_0.basecase: ##   0:00:00  Assumptions are unsatisfiable!",
                            "DONE (ERROR, rc=16)")], rc=16), read_files(ASSUMING))
    _, res = run_formal(tmp_path, {**COUNTER_PARAMS, "mode": "prove"})
    assert res.status == "failed" and "contradict each other (or the design) at step 3" in res.summary
    assert [(d.file, d.line) for d in res.diagnostics] == [("rtl/counter.sv", 7)]


FIFO = """
    module fifo(input clk, output reg [3:0] count = 0);
      always @(posedge clk) count <= count + 1;
    endmodule
"""


def _real_text(tmp_path, top, text, **params):
    _write(tmp_path, f"rtl/{top}.sv", text)
    return _real(tmp_path, {"files": [f"rtl/{top}.sv"], "top": top, "depth": 8, **params})


@needs_sby
@pytest.mark.parametrize("params", [{"mode": "bmc"}, PDR, {"mode": "cover"}])
def test_real_nothing_to_check(tmp_path, params):
    res = _real_text(tmp_path, "none", """
        module none(input clk, input a, output reg q);
          always @(posedge clk) q <= a;
        `ifdef FORMAL_CHECKS
          always @(posedge clk) assert (q == 0);
        `endif
          checks c(.clk(clk), .on(1'b0), .q(q));
        endmodule
        module checks(input clk, input on, input q);
          parameter P = 0;
          generate if (P) begin always @(posedge clk) begin assert (q == 0); cover (q); end end endgenerate
          always @(posedge clk) if (on && q) assert (0);
        endmodule
    """, **params)
    assert res.status == "failed" and "found in none or below it" in res.summary, res.summary


@needs_sby
def test_real_assumptions_that_contradict_each_other(tmp_path):
    res = _real_text(tmp_path, "contra", """
        module contra(input clk, input [3:0] a);
          reg [3:0] q = 0;
          always @(posedge clk) q <= a;
          always @(*) assume (a > 5);
          always @(*) assume (a < 3);
          always @(posedge clk) assert (q == 9);
        endmodule
    """, **PDR)
    assert res.status == "failed" and "at step 0" in res.summary, res.summary
    assert [d.line for d in res.diagnostics] == [4, 5]


@needs_sby
@pytest.mark.parametrize("params", [{"mode": "bmc"}, {"mode": "prove"}, PDR, {"mode": "bmc", "engine": "abc_bmc3"}])
def test_real_assumption_that_becomes_impossible(tmp_path, params):
    res = _real_text(tmp_path, "late", """
        module late(input clk);
          reg [3:0] n = 0;
          always @(posedge clk) n <= n + 1;
          always @(*) assume (n < 3);
          always @(posedge clk) assert (n != 9);
        endmodule
    """, **params)
    assert res.status == "failed" and "at step 3" in res.summary, res.summary


@needs_sby
def test_real_large_design_fits_in_the_memory_cap(tmp_path):
    """4000 32-bit registers, each a module of its own. With a thread per core Yosys aborts."""
    res = _real_text(tmp_path, "large", """
        module reg32(input clk, input [31:0] d, output reg [31:0] q);
          initial q = 0;
          always @(posedge clk) q <= ~d;
        endmodule
        module large(input clk, input [31:0] d);
          wire [32*4001-1:0] w;
          assign w[31:0] = d;
          genvar g, h;
          generate for (h = 0; h < 2; h = h + 1) begin : m for (g = 0; g < 2000; g = g + 1) begin : l
            reg32 r(.clk(clk), .d(w[32*(h*2000+g) +: 32]), .q(w[32*(h*2000+g+1) +: 32]));
          end end endgenerate
          always @(posedge clk) assert (w[32*4000 +: 32] == 0);
        endmodule
    """, engine="abc_bmc3", depth=1)
    assert res.status == "passed", res.summary


@needs_sby
@pytest.mark.parametrize("sources", ["x, y", "x + 4'd1, y + 4'd2"])
def test_real_two_drivers(tmp_path, sources):
    """Yosys joins the two sources of z into one signal, so they would be "proved" equal."""
    x, y = sources.split(", ")
    res = _real_text(tmp_path, "drv", f"""
        module drv(input clk, input [3:0] x, input [3:0] y);
          wire [3:0] z;
          assign z = {x};
          assign z = {y};
          always @(posedge clk) assert (({x}) == ({y}));
        endmodule
    """, **PDR)
    assert res.status == "failed" and "More than one driver" in res.summary, res.summary


@needs_sby
@pytest.mark.parametrize("params", [{"mode": "bmc"}, PDR])
def test_real_two_clocks(tmp_path, params):
    res = _real_text(tmp_path, "two", """
        module two(input clk_a, input clk_b);
          reg [3:0] a = 0, b = 0;
          always @(posedge clk_a) a <= a + 1;
          always @(posedge clk_b) b <= b + 1;
          always @(posedge clk_a) assert (a == b);
        endmodule
    """, **params)
    assert res.status == "failed" and "posedge clk_a, posedge clk_b" in res.summary, res.summary


@needs_sby
@pytest.mark.parametrize("top,text,line,name", [
    ("hier", FIFO + """
    module hier(input clk);
      fifo u_fifo(.clk(clk), .count());
      always @(posedge clk) assert (u_fifo.count <= 8);
    endmodule
    """, 7, "u_fifo.count"),
    ("typo", """
    module typo(input clk);
      reg [3:0] level = 0;
      always @(posedge clk) level <= level + 1;
      always @(posedge clk) assert (levl <= 8);
    endmodule
    """, 4, "levl"),
    ("miter", """
    module add2(input [7:0] x, output [7:0] y); assign y = x + 2; endmodule
    module add4(input [7:0] x, output [7:0] y); assign y = x + 4; endmodule
    module miter(input [7:0] x);
      wire ya, yb;
      add2 a(.x(x), .y(ya));
      add4 b(.x(x), .y(yb));
      always @(*) assert (ya == yb);
    endmodule
    """, 5, "miter.a.y"),
    # The assertion is in a checker below the module with the narrow wire, itself parameterized.
    ("wrap", FIFO + """
    module lim #(parameter W = 1)(input clk, input [W-1:0] v); always @(posedge clk) assert (v <= 8); endmodule
    module wrap(input clk);
      wire v;
      fifo f(.clk(clk), .count(v));
      lim #(.W(4)) c(.clk(clk), .v(v));
    endmodule
    """, 8, "wrap.f.count"),
], ids=["hier", "typo", "miter", "wrap"])
def test_real_names_and_ports_yosys_guesses_at(tmp_path, top, text, line, name):
    res = _real_text(tmp_path, top, text, **PDR)
    assert res.status == "failed" and res.metadata["result"] == "ERROR", res.summary
    assert any(d.line == line and name in d.message for d in res.diagnostics), res.diagnostics


CORRECT = {
    "nets": ("""
    module inv(input a, output y); assign y = ~a; endmodule
    module r8(input clk, input en, input [7:0] d, output reg [7:0] q = 0); always @(posedge clk) if (en) q <= d; endmodule
    module dut(input clk, input a, input [3:0] n, output y, output [3:0] q);
      inv i0(.a(a), .y(mid));  // an implicit net, and signals narrower than their ports
      inv i1(.a(mid), .y(y));
      r8 r(.clk(clk), .en(1), .d(n), .q(q));
    endmodule
    module nets(input clk, input a, input [3:0] n);
      wire y;
      wire [3:0] q;
      wire [7:0] p;
      dut d(.clk(clk), .a(a), .n(n), .y(y), .q(q));
      r8 r(.clk(clk), .en(1), .d(n + 1), .q(p));
      reg init = 1;
      always @(posedge clk) begin
        init <= 0;
        if (!init) assert (q == $past(n) && p == $past(n) + 1);
      end
      always @(*) assert (y == a);
    endmodule
    """, 2, 0),
    "iface": ("""
    interface bus_if; logic [7:0] data; logic valid; modport m(output data, output valid); modport s(input data, input valid); endinterface
    module prod(input clk, bus_if.m b); initial b.valid = 0; always @(posedge clk) begin b.data <= 5; b.valid <= 1; end endmodule
    module cons(input clk, bus_if.s b); always @(posedge clk) if (b.valid) assert (b.data == 5); endmodule
    module iface(input clk);
      bus_if i();
      prod p(.clk(clk), .b(i));
      cons c(.clk(clk), .b(i));
      always @(posedge clk) if (i.valid) assert (i.data == 5);
    endmodule
    """, 2, 0),
    "gen": ("""
    module rom(input ck, input [2:0] a, output reg [7:0] q = 0);
      reg [7:0] m [0:7];
      integer i;
      initial for (i = 0; i < 8; i = i + 1) m[i] = i;
      always @(posedge ck) q <= m[a];
    endmodule
    module below(input ck, input [7:0] q); always @(posedge ck) assert (q < 8); endmodule
    module gen(input clk, input [2:0] a);
      wire k = clk;
      genvar g;
      generate for (g = 0; g < 3; g = g + 1) begin: b
        wire [7:0] q;
        rom r(.ck(k), .a(a), .q(q));
        below c(.ck(clk), .q(q));
      end endgenerate
      always @(posedge clk) if (!$initstate) assert (b[1].q == $past(a));
      always @(posedge clk) $display("%d", b[0].q);
    endmodule
    """, 4, 0),
    "areset": ("""
    module areset(input clk, input rst_n, input other_clk, input [3:0] d, output reg [3:0] o);
      reg [3:0] q;
      always @(posedge clk or negedge rst_n) if (!rst_n) q <= 0; else if (q < 9) q <= q + 1;
      always @(posedge other_clk) o <= d;  // no assertion depends on it
      initial assume (!rst_n);
      always @(posedge clk) assert (q <= 9);
      cover property (q == 9);
    endmodule
    """, 1, 1),
    "consts": ("""
    module consts #(parameter W = 8)(input a);
      initial assert (W > 0);
      always @(*) assert (a || !a);
    endmodule
    """, 2, 0),
}


@needs_sby
@pytest.mark.parametrize("top,params", [*((top, PDR) for top in CORRECT), ("areset", {"mode": "bmc"})])
def test_real_correct_designs_still_pass(tmp_path, params, top):
    text, asserts, assumes = CORRECT[top]
    res = _real_text(tmp_path, top, text, **params)
    assert res.status == "passed", (res.summary, res.diagnostics)
    assert (res.metadata["properties"]["assert"], res.metadata["properties"]["assume"]) == (asserts, assumes)
    assert f"{asserts} assertion(s)" in res.summary
    if assumes:
        assert ("contradiction only in the first 8 step(s)" in res.summary) == (params is PDR), res.summary
