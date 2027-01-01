import asyncio
import os
import re
import shlex
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from app.adapters import verilator_sim
from app.adapters.base import DiagnosticList
from app.adapters.verilator_sim import VerilatorSimAdapter, _test_selection, unambiguous
from app.agent import tools
from app.models import Diagnostic
from app.registry import registry
from app.services import testbench, verilator_reports
from app.services.bsc_sources import record
from app.services.run_service import RunService
from app.services.tool_jail import MAX_LINE_BYTES
from app.services.verilator_reports import (
    parse_cocotb_results,
    parse_coverage,
    percent,
    read_coverage,
)


def _xml(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "results.xml"
    path.write_text(f'<testsuites><testsuite name="s">{body}</testsuite></testsuites>')
    return path


def test_parse_missing_file(tmp_path):
    assert parse_cocotb_results(tmp_path / "results.xml") is None


def test_parse_empty_testsuite(tmp_path):
    res = parse_cocotb_results(_xml(tmp_path, ""))
    assert res["total"] == 0 and res["failed"] == 0 and res["skipped"] == 0


def test_parse_failure_error_skipped(tmp_path):
    body = (
        '<testcase name="ok"/>'
        '<testcase name="bad"><failure message="boom"/></testcase>'
        '<testcase name="exc"><error message="kaput"/></testcase>'
        '<testcase name="skip"><skipped/></testcase>'
    )
    res = parse_cocotb_results(_xml(tmp_path, body))
    assert res["total"] == 3
    assert res["passed"] == 1
    assert res["failed"] == 2
    assert res["skipped"] == 1
    assert {f["test"]: f["message"] for f in res["failures"]} == {
        "bad": "boom",
        "exc": "kaput",
    }


def _build(tests, rc=0, diags=()):
    found = DiagnosticList()
    for d in diags:
        found.add(d)
    return VerilatorSimAdapter()._build_result("r", rc, found, {}, "", tests, None)


def _tests(tmp_path, body):
    return parse_cocotb_results(_xml(tmp_path, body))


def test_build_all_pass(tmp_path):
    res = _build(_tests(tmp_path, '<testcase name="a"/>'))
    assert res.status == "passed"


def test_build_missing_results(tmp_path):
    res = _build(parse_cocotb_results(tmp_path / "results.xml"))
    assert res.status == "failed"
    assert "no tests ran" in res.summary


def test_build_zero_tests(tmp_path):
    res = _build(_tests(tmp_path, ""))
    assert res.status == "failed"
    assert "no tests ran" in res.summary


def test_a_run_of_one_test_says_so(tmp_path):
    def summary(body, testcase):
        cov = {"lines_found": 10, "line_pct": 90.0, "branches_found": 0, "branch_pct": 0.0,
               "toggle": {"found": 0, "pct": 0.0}}
        res = VerilatorSimAdapter()._build_result(
            "r", 0, DiagnosticList(), {}, "", _tests(tmp_path, body), cov, testcase)
        assert res.metadata["testcase"] == testcase
        return res.summary

    one = '<testcase name="test_ok"/>'
    assert summary(one, "test_ok") == (
        "Simulation passed (ONLY test_ok was run, 1/1 tests passed, 90.0% line coverage by it).")
    assert summary(one, None) == "Simulation passed (1/1 tests passed, 90.0% line coverage)."
    none = summary("", "ok")
    assert "no tests ran (no test function is called 'ok')" in none and "ONLY" not in none and "by it" not in none


def test_the_summary_names_all_three_coverages(tmp_path):
    cov = {"lines_found": 10, "line_pct": 90.0, "branches_found": 4, "branch_pct": 75.0,
           "toggle": {"found": 8, "pct": 62.5}}
    res = VerilatorSimAdapter()._build_result(
        "r", 0, DiagnosticList(), {}, "", _tests(tmp_path, '<testcase name="test_ok"/>'), cov, None)
    assert "90.0% line coverage, 75.0% branch coverage, 62.5% toggle coverage" in res.summary


def test_which_tests_cocotb_is_told_to_run():
    """The filter as cocotb uses it, on the full names it gives the tests."""
    names = ["tb.test_ok", "tb.test_other_ok", "tb.test_ok_2", "sub.tb.test_ok", "tb.test_ok/n=1", "tb.x/v=test_ok",
             "tb.x/v=a.test_ok"]
    *off, only = _test_selection("test_ok")
    assert off == ["TESTCASE=", "COCOTB_TESTCASE="] and "$" not in only
    (pattern,) = shlex.split(only.removeprefix("COCOTB_TEST_FILTER="))
    assert [n for n in names if re.search(pattern, n)] == ["tb.test_ok", "sub.tb.test_ok", "tb.test_ok/n=1"]
    assert _test_selection(None) == [*off, "COCOTB_TEST_FILTER="]


def test_build_failure(tmp_path):
    res = _build(_tests(tmp_path, '<testcase name="a"/><testcase name="b"><failure message="x"/></testcase>'))
    assert res.status == "failed"
    assert "1/2 tests failed" in res.summary


def test_build_error_element(tmp_path):
    res = _build(_tests(tmp_path, '<testcase name="a"><error message="x"/></testcase>'))
    assert res.status == "failed"


def test_build_all_skipped_fails(tmp_path):
    res = _build(_tests(tmp_path, '<testcase name="a"><skipped/></testcase>'))
    assert res.status == "failed"


def test_build_nonzero_rc(tmp_path):
    assert _build(_tests(tmp_path, '<testcase name="a"/>'), rc=2).status == "failed"


def test_build_error_diagnostic(tmp_path):
    diag = Diagnostic(severity="error", message="x")
    res = _build(_tests(tmp_path, '<testcase name="a"/>'), diags=[diag, diag])
    assert res.status == "failed"
    assert res.summary == "Simulation failed: 2 error(s) in the output, the first: x (1/1 tests passed) (exit code 0)."
    at = Diagnostic(severity="error", file="rtl/a.sv", line=3, message="y" * 1000)
    summary = _build(_tests(tmp_path, '<testcase name="a"/>'), diags=[at]).summary
    assert "the first: rtl/a.sv:3: yyy" in summary and len(summary) < 450


def test_what_an_earlier_run_left_is_removed(tmp_path):
    tb = tmp_path / "tb"
    for d in ("sub", ".hidden", "sim_build"):
        (tb / d).mkdir(parents=True)
    stale = [tb / "results.xml", tb / "coverage.info", tb / "coverage.dat", tb / "dump.vcd", tb / "sub/dump.fst",
             tb / "sub/dump.fst.hier"]
    keep = [tb / "Makefile", tb / "test_soc.py", tb / "top.sv", tb / ".hidden/keep.fst", tmp_path / "outside.fst",
            tb / "sim_build/Vtop"]  # of a run by hand
    for f in stale + keep:
        f.write_text("x")
    (tb / "link.fst").symlink_to(tmp_path / "outside.fst")
    testbench.clear_outputs(tmp_path, "tb")
    assert not any(f.exists() for f in stale) and not (tb / "link.fst").is_symlink()
    assert all(f.exists() for f in keep)


async def _no_problems(*args):
    return []


def _run_with_fake_make(ws: Path, monkeypatch, make, prints="", **params):
    """Run the adapter with make(copy of tb/) in place of the simulation, whose output is what the
    Python expression `prints` gives, after a build that works. Returns the result; its log is in
    .metadata["log"]."""
    (ws / "rtl").mkdir(exist_ok=True)
    (ws / "rtl/top.sv").write_text("")
    (ws / "tb").mkdir(exist_ok=True)
    (ws / "tb/Makefile").write_text("")

    async def spawn(self, stage, cmd, build, lib, cached):
        if build:
            (stage.build / "Vtop").write_text("")
            cmd = ["true"]
        else:
            make(stage.tb)
            cmd = [sys.executable, "-c", f"print({prints}, end='')"] if prints else ["true"]
        return await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE)

    monkeypatch.setattr(verilator_sim, "check_design", _no_problems)
    monkeypatch.setattr(VerilatorSimAdapter, "_spawn_process", spawn)

    async def go():
        return [x async for x in VerilatorSimAdapter().run("r", str(ws), {"coverage": False, **params})]

    *log, res = asyncio.run(go())
    res.metadata["log"] = log
    return res


def _passing_build(tb: Path) -> None:
    _xml(tb, '<testcase name="a"/>')


@pytest.mark.parametrize("end", ["\\n%Error: rtl/top.sv:3: real\\nlast", ""])
def test_a_very_long_line_is_cut_and_the_run_keeps_its_result(tmp_path, monkeypatch, end):
    """A memory printed on one line, for example. What is cut off never looks like a line."""
    res = _run_with_fake_make(
        tmp_path, monkeypatch, _passing_build,
        prints=f"'first\\n' + 'x' * 200_000 + '%Error: rtl/top.sv:1: not a line of its own{end}'")
    log = res.metadata["log"]
    after = log[log.index("first") + 1:]
    assert after == ["x" * MAX_LINE_BYTES, *(["%Error: rtl/top.sv:3: real", "last"] if end else [])]
    assert res.metadata["tests"]["passed"] == 1
    assert [(d.line, d.message) for d in res.diagnostics] == ([(3, "real")] if end else [])
    assert res.status == ("failed" if end else "passed")


def test_a_long_line_does_not_stop_the_server():
    """Matching is on the event loop, and a design can print any line."""
    start = time.monotonic()
    for line in ("%Error: " + " " * MAX_LINE_BYTES + "x", "%Error: a:" + "1" * MAX_LINE_BYTES,
                 "[" + " " * MAX_LINE_BYTES + "] %Error: a", "[" + "] %Error: " * 6000, "[" + "] %Warning: " * 5000):
        assert VerilatorSimAdapter()._parse_diagnostic(line, {}).file is None
    for line in ("%Warning: " + " " * MAX_LINE_BYTES + "x", "%Warning-" + "A" * MAX_LINE_BYTES,
                 "make: [" + "/" * MAX_LINE_BYTES + "results.xml] x", "1ns INFO cocotb.regression " + "x passed: " * 10_000):
        assert VerilatorSimAdapter()._parse_diagnostic(line, {}) is None
    assert time.monotonic() - start < 1  # it was 10 s


@pytest.mark.parametrize(("program", "code", "why"), [
    ("Vtop", 0, None), (None, 0, "the build failed"), ("Vtop", 2, "the build failed"),
    ("link", 0, "the build failed"), ("directory", 0, "the build failed")])
def test_only_what_this_run_built_is_simulated(tmp_path, monkeypatch, program, code, why):
    """A Makefile can build elsewhere (`override SIM_BUILD`), where an older build may be."""
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/top.sv").write_text("")
    (tmp_path / "tb/sim_build").mkdir(parents=True)
    (tmp_path / "tb/sim_build/Vtop").write_text("an old one")
    (tmp_path / "tb/Makefile").write_text("")
    _xml(tmp_path / "tb", '<testcase name="of_the_last_run"/>')
    steps = []

    async def spawn(self, stage, cmd, build, lib, cached):
        steps.append(build)
        if build:
            assert list(stage.build.iterdir()) == [] and not (stage.tb / "sim_build").exists()
            vtop = stage.build / "Vtop"
            if program == "Vtop":
                vtop.write_text("")
            elif program == "link":
                vtop.symlink_to("/bin/true")
            elif program == "directory":
                vtop.mkdir()
        else:
            assert (stage.build / "Vtop").stat().st_mode & 0o777 == 0o700
            _xml(stage.tb, '<testcase name="a"/>')
        return await asyncio.create_subprocess_exec("sh", "-c", f"exit {code}", stdout=asyncio.subprocess.PIPE)

    monkeypatch.setattr(verilator_sim, "check_design", _no_problems)
    monkeypatch.setattr(VerilatorSimAdapter, "_spawn_process", spawn)

    async def go():
        return [x async for x in VerilatorSimAdapter().run("r", str(tmp_path), {"coverage": False})][-1]

    res = asyncio.run(go())
    assert steps == ([True] if why else [True, False])
    assert res.status == ("failed" if why else "passed"), res.summary
    assert (res.metadata["tests"] is None and why in res.summary) if why else "1/1 tests passed" in res.summary
    assert list((tmp_path / "build/sim").iterdir()) == []  # nothing is left of the run


def test_a_makefile_without_the_rule_says_what_to_change():
    diag = VerilatorSimAdapter._no_target("make: *** No rule to make target '/w/build/sim/r-1/sim_build/Vtop'.  Stop.")
    assert diag.severity == "error" and "Remove SIM_BUILD" in diag.message
    assert VerilatorSimAdapter._no_target("make: *** No rule to make target 'gen.v', needed by 'x'.  Stop.") is None


def test_a_testbench_that_cannot_be_prepared_fails_the_run(tmp_path, monkeypatch):
    def refuse(root, rel):
        raise PermissionError(13, "Permission denied", f"{rel}/results.xml")

    monkeypatch.setattr(verilator_sim, "clear_outputs", refuse)
    started = []
    res = _run_with_fake_make(tmp_path, monkeypatch, started.append)
    assert res.status == "failed" and "Permission denied" in res.summary and "nothing was run" in res.summary
    assert started == []


@pytest.mark.parametrize("cancels", [1, 3])
def test_a_cancelled_run_ends_its_cleanup_before_it_gives_up_the_slot(tmp_path, monkeypatch, cancels):
    """The thread goes on after a cancel: it must not delete files of the next run."""
    begun, done = threading.Event(), threading.Event()

    def slow(root, rel):
        begun.set()
        time.sleep(0.2)
        done.set()

    monkeypatch.setattr(verilator_sim, "check_design", _no_problems)
    monkeypatch.setattr(verilator_sim, "clear_outputs", slow)
    (tmp_path / "tb").mkdir()
    (tmp_path / "tb/Makefile").write_text("")

    async def collect():
        return [x async for x in VerilatorSimAdapter().run("r", str(tmp_path), {})]

    async def go():
        run = asyncio.create_task(collect())
        await asyncio.to_thread(begun.wait, 5)
        for _ in range(cancels):
            run.cancel()
            await asyncio.sleep(0.01)
        with pytest.raises(asyncio.CancelledError):
            await run
        return done.is_set()

    assert asyncio.run(go())


@pytest.mark.parametrize("name", ["rom.hex", "a:b.txt", "a b.txt"])
def test_a_memory_file_that_is_missing_fails_the_run(tmp_path, monkeypatch, name):
    """Verilator only warns, and the tests go on with an empty memory."""
    res = _run_with_fake_make(tmp_path, monkeypatch, _passing_build,
                              prints=f"'%Warning: {name}:0: $readmem file not found\\n'")
    assert res.metadata["tests"]["passed"] == 1 and res.status == "failed"
    [d] = res.diagnostics
    assert (d.severity, d.file) == ("error", name) and "relative to the testbench's directory" in d.message


def test_failed_assertion_is_a_diagnostic():
    """The line a failed RTL assertion prints while the simulation runs."""
    by_name = {"ram.sv": Path("/ws/rtl/ram.sv")}

    def parse(line):
        d = VerilatorSimAdapter()._parse_diagnostic(line, by_name)
        return d and (d.severity, d.file, d.line, d.message)

    assert parse("[144000] %Error: ram.sv:37: Assertion failed in soc_top.u_ram_0.sva: 'assert' failed.") == (
        "error", "/ws/rtl/ram.sv", 37, "Assertion failed in soc_top.u_ram_0.sva: 'assert' failed.")
    # $timeformat's units; $fatal; a message with colons
    assert parse("[35.00 ns] %Fatal: ram.sv:4: Assertion failed in top: a is 3: bad") == (
        "error", "/ws/rtl/ram.sv", 4, "Assertion failed in top: a is 3: bad")
    # $warning, and $error in a final block
    assert parse("[20000] %Warning: ram.sv:5: top: getting 2") == ("warning", "/ws/rtl/ram.sv", 5, "top: getting 2")
    assert parse("[40000] %Warning: ram.sv:7: top") == ("warning", "/ws/rtl/ram.sv", 7, "top")
    assert parse("[30000] -Info: ram.sv:6: top: info 3") is None
    assert parse("%Error: No top level module found") == ("error", None, None, "No top level module found")
    assert parse("%Error: Exiting due to 1 error(s)") is None
    # The line names the file without its directory: left alone unless it is known.
    assert parse("[1] %Error: two.v:4: Assertion failed in two: x")[1] == "two.v"
    assert parse("[1] %Error: inc.svh:4: Assertion failed in top: x")[1] == "inc.svh"
    # Compile messages are unchanged, and so is a line that only quotes one.
    assert parse("%Error: /ws/rtl/ram.sv:37: Verilog $stop") == ("error", "/ws/rtl/ram.sv", 37, "Verilog $stop")
    assert parse("  12.00ns INFO  test  [1] %Error: ram.sv:4: Assertion failed in top: x") is None
    # A forged line number too long for int() is not a diagnostic, and does not raise.
    assert parse(f"[1] %Error: ram.sv:{'9' * 5000}: Assertion failed in top: x")[:3] == ("error", None, None)
    # $timeformat and `line can hold anything.
    assert parse("[        10] ] %Error: ram.sv:4: Assertion failed in top: x") == (
        "error", "/ws/rtl/ram.sv", 4, "Assertion failed in top: x")
    assert parse("[1] %Error:  a.sv:4: Assertion failed in top: x")[:3] == ("error", None, None)
    assert parse("[0] %Error: a:b.sv:1: top: ] %Warning: x.sv:1: y")[0] == "error"
    assert parse("[0] %Warning: x.sv:1: ] %Error: ram.sv:4: y") == ("error", "/ws/rtl/ram.sv", 4, "y")
    assert parse(f"%Error: ram.sv:{'9' * 5000}: x")[:3] == ("error", None, None)


COCOTB_LINE = "    20.00ns INFO     cocotb.regression                  "
A_PASSED = COCOTB_LINE + "test_top.a passed\n"
MAKE_LINE = "make: [/x/cocotb_tools/makefiles/simulators/Makefile.verilator:73: results.xml] {} (ignored)"


@pytest.mark.parametrize("how", ["Aborted (core dumped)", "Segmentation fault", "Error 1", "Killed"])
def test_a_simulator_that_crashes_after_the_tests_fails_the_run(tmp_path, monkeypatch, how):
    """cocotb's rule ignores its exit code, so results.xml and make's own code are those of a pass."""
    res = _run_with_fake_make(tmp_path, monkeypatch, _passing_build, repr(A_PASSED + MAKE_LINE.format(how)))
    assert res.metadata["return_code"] == 0 and res.status == "failed"
    assert f"the first: The simulator did not end normally: {how} (" in res.summary
    assert ("more memory than this server has" in res.summary) is (how == "Killed")
    res = _run_with_fake_make(tmp_path, monkeypatch, _passing_build, repr("make: [Makefile:3: clean] Error 1 (ignored)"))
    assert res.status == "passed"


@pytest.mark.parametrize("line, killed", [
    ("g++: fatal error: Killed signal terminated program cc1plus", True),
    ("collect2: fatal error: ld terminated with signal 9 [Killed]", True),
    ("collect2: fatal error: ld terminated with signal 11 [Segmentation fault], core dumped", False),
    ("top.cpp:1: fatal error: x.h: No such file or directory", False),
    ('    3 | // g++: fatal error: Killed signal terminated program cc1plus', False)])  # a line of the design
def test_a_build_whose_compiler_was_ended_says_so(tmp_path, monkeypatch, line, killed):
    """By memory_guard or the kernel. Real lines of g++ 12."""
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/top.sv").write_text("")
    (tmp_path / "tb").mkdir()
    (tmp_path / "tb/Makefile").write_text("")

    async def spawn(self, stage, cmd, build, lib, cached):
        return await asyncio.create_subprocess_exec("sh", "-c", 'echo "$1"; exit 2', "sh", line, stdout=asyncio.subprocess.PIPE)

    monkeypatch.setattr(verilator_sim, "check_design", _no_problems)
    monkeypatch.setattr(VerilatorSimAdapter, "_spawn_process", spawn)

    async def go():
        return [x async for x in VerilatorSimAdapter().run("r", str(tmp_path), {"coverage": False})][-1]

    res = asyncio.run(go())
    assert res.status == "failed" and "the build failed, so no tests ran" in res.summary
    assert ("more memory than this server has" in res.summary) is killed


def test_tests_that_fail_as_expected_are_not_counted_as_passed(tmp_path, monkeypatch):
    """results.xml has them as passed."""
    lines = [COCOTB_LINE + "test_top.known_bug passed: failed as expected (result was AssertionError)",
             COCOTB_LINE + "test_top.known_error/n=1 passed: errored as expected (result was ValueError)",
             COCOTB_LINE + "test_top.good passed", "note: x passed: failed as expected (result was y)"]

    def build(tb):
        _passing_build(tb)
        _xml(tb, "".join(f'<testcase name="{n}"/>' for n in ("known_bug", "known_error/n=1", "good")))

    res = _run_with_fake_make(tmp_path, monkeypatch, build, repr("\n".join(lines)))
    assert res.summary == ("Simulation passed (1/3 tests passed, 2 FAILED AS EXPECTED: test_top.known_bug, "
                           "test_top.known_error/n=1).")
    tests = res.metadata["tests"]
    assert (tests["total"], tests["passed"], tests["expected_failures"]) == (3, 1, 2)
    # A design can print such a line too.
    res = _run_with_fake_make(tmp_path, monkeypatch, _passing_build, repr("\n".join(lines[:2])))
    assert res.metadata["tests"]["passed"] == 0 and "0/1 tests passed, 1 FAILED AS EXPECTED: test_top.known_bug)" in res.summary


def test_a_pass_that_cocotb_s_log_does_not_name_is_told(tmp_path, monkeypatch):
    """A testbench can turn the log off, and with it the line of an expected failure."""
    res = _run_with_fake_make(tmp_path, monkeypatch, _passing_build)
    assert res.status == "passed" and "1/1 tests passed, 1 of them NOT NAMED IN COCOTB'S LOG" in res.summary
    res = _run_with_fake_make(tmp_path, monkeypatch, _passing_build, repr(A_PASSED))
    assert res.summary == "Simulation passed (1/1 tests passed)."


def test_a_build_that_fails_names_its_first_error(tmp_path):
    diags = [Diagnostic(severity="warning", file="a.sv", line=1, message="w"),
             Diagnostic(severity="error", file="rom.hex", message="not found")]
    summary = _build(None, rc=2, diags=diags).summary
    assert "no tests ran" in summary and "1 error(s) in the output, the first: rom.hex: not found" in summary


def test_a_run_without_the_coverage_that_was_asked_for_says_so(tmp_path, monkeypatch):
    assert "no coverage: see the log" in _run_with_fake_make(tmp_path, monkeypatch, _passing_build, coverage=True).summary


def test_the_coverage_and_the_waveforms_are_kept_where_the_testbench_puts_them(tmp_path, monkeypatch):
    def make(tb):
        _passing_build(tb)
        for name in ("sub", "new"):
            (tb / name).mkdir(exist_ok=True)
        point = "".join(_point("v_line", 5, "block", int("rtl" in file), "5-6", file=file) + "\n"
                        for file in (str(tmp_path / "rtl/a.sv"), str(tb / "own.svh"), "rel.svh"))
        for name in ("sub/coverage.dat", "sub/a.vcd", "sub/b.fst", "new/c.fst", "line\nend.fst", ".hidden.fst"):
            (tb / name).write_text(point)

    (tmp_path / "tb/sub").mkdir(parents=True)
    res = _run_with_fake_make(tmp_path, monkeypatch, make, repr(A_PASSED), coverage=True)
    assert "33.3% line coverage" in res.summary, res
    assert res.metadata["coverage"]["uncovered"] == ["tb/own.svh:5", "tb/own.svh:6", "tb/rel.svh:5", "tb/rel.svh:6"]
    kept = sorted(p.relative_to(tmp_path / "tb").as_posix() for p in (tmp_path / "tb").rglob("*") if p.is_file())
    assert kept == ["Makefile", "c.fst", "results.xml", "sub/a.vcd", "sub/b.fst", "sub/coverage.dat"]
    assert res.artifacts["fst"] == "tb/c.fst" and "2 more waveform(s)" in "\n".join(res.metadata["log"])
    assert "Failed to slice waveform" in "\n".join(res.metadata["log"])  # it is no waveform


def test_only_file_names_used_once_are_resolved(tmp_path):
    for name in ("rtl/ram.sv", "rtl/two.v", "rtl_gen/two.v", "rtl/inc.sv", "tb/sub/inc.sv"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    sources = [tmp_path / n for n in ("rtl/ram.sv", "rtl/two.v", "rtl/inc.sv", "rtl_gen/two.v")]
    for copy in ("build/formal/r1/src/rtl/ram.sv", ".git/ram.sv"):  # what runs and git keep does not count
        (tmp_path / copy).parent.mkdir(parents=True)
        (tmp_path / copy).write_text("")
    assert unambiguous(tmp_path, sources) == {"ram.sv": tmp_path / "rtl/ram.sv"}


def _point(kind: str, line: int, name: str, hits: int, lines: str = "", file="/ws/rtl/a.sv", col=5, mod="a") -> str:
    """A record of coverage.dat as Verilator 5.036 writes it."""
    fields = [("f", file), ("l", line), ("n", col), ("page", f"{kind}/{mod}"), ("o", name)]
    fields += [("S", lines)] if lines else []
    return "C '" + "".join(f"\x01{k}\x02{v}" for k, v in [*fields, ("h", "top.u_a")]) + f"' {hits}"


def _coverage(*records: str) -> dict:
    return parse_coverage("\n".join(["# SystemC::Coverage-3", *records, ""]), Path("/ws/tb"), Path("/ws"))


def test_coverage_counts_lines_and_branches_by_what_they_are():
    """Verilator's LCOV export has one "line" per declared signal and one "branch" per bit."""
    ports = [_point("v_toggle", 3, f"data[{i}]", 7) for i in range(20)]
    cov = _coverage(
        *ports,
        _point("v_toggle", 4, "resp[0]", 0), _point("v_toggle", 4, "resp[1]", 7),
        _point("v_line", 10, "block", 50, "10,14"),
        _point("v_line", 11, "elsif", 9, "11"),  # if (rst) ...
        _point("v_line", 12, "elsif", 0, "12"),  # else if (a && b) ...: never
        _point("v_expr", 12, "(a==0) => 0", 41, col=20),  # its condition was evaluated
        _point("v_expr", 12, "(a==1 && b==1) => 1", 0, col=20),
        _point("v_branch", 13, "if", 41, "13"), _point("v_branch", 13, "else", 0, col=6),
        _point("v_line", 21, "case", 0, "21-22"),
        _point("v_user", 30, "c_full", 0, "30"),
    )
    assert (cov["lines_hit"], cov["lines_found"], cov["line_pct"]) == (4, 7, 57.1)
    assert cov["uncovered"] == ["rtl/a.sv:12", "rtl/a.sv:21", "rtl/a.sv:22"]
    assert (cov["branches_hit"], cov["branches_found"]) == (2, 5)
    assert cov["uncovered_branches"] == ["rtl/a.sv:12 (if)", "rtl/a.sv:13 (else)", "rtl/a.sv:21 (case arm)"]
    assert (cov["toggle"]["hit"], cov["toggle"]["found"]) == (21, 22)
    assert cov["toggle"]["missed"] == ["rtl/a.sv:4 resp (1/2 bits)"]
    assert cov["expression"]["missed"] == ["rtl/a.sv:12 (a==1 && b==1) => 1"]
    assert cov["cover_statements"]["missed"] == ["rtl/a.sv:30 c_full"]


def test_a_line_is_covered_only_if_all_its_code_ran():
    # always @(posedge clk) if (en) q <= d;
    block, arm = _point("v_line", 5, "block", 50, "5"), ("v_branch", 5, "if", 0, "5")
    assert _coverage(block, _point(*arm, col=20))["uncovered"] == ["rtl/a.sv:5"]
    # The same arm in a variant of the module with another parameter: once in the source.
    cov = _coverage(block, _point(*arm, col=20), _point("v_branch", 5, "if", 3, "5", col=20, mod="a__W8"))
    assert cov["uncovered"] == [] and (cov["branches_hit"], cov["branches_found"]) == (1, 1)
    # Code that only a variant that never ran has.
    cov = _coverage(_point("v_branch", 5, "if", 3, "5-6"), _point("v_branch", 5, "if", 0, "5,7", mod="a__W8"))
    assert cov["uncovered"] == ["rtl/a.sv:7"]


def test_signals_with_one_name_on_one_line_are_not_one_signal():
    cov = _coverage(_point("v_toggle", 1, "q", 3, col=40), _point("v_toggle", 1, "q", 0, col=90, mod="b"))
    assert cov["toggle"]["missed"] == ["rtl/a.sv:1 q (1/1 bits)"]


def test_coverage_names_files_from_the_workspace():
    cov = _coverage(*(_point("v_line", 9, "block", 0, "9", file=f)
                      for f in ("/ws/rtl/a.sv", "/ws/rtl/sub/a.sv", "../rtl/b.sv", "/opt/bsc/lib/Verilog/FIFO2.v")))
    assert cov["uncovered"] == ["/opt/bsc/lib/Verilog/FIFO2.v:9", "rtl/a.sv:9", "rtl/b.sv:9", "rtl/sub/a.sv:9"]
    # A run works on a copy of the testbench, which is gone afterwards.
    report = "\n".join(_point("v_line", 9, "block", 0, "9", file=f)
                       for f in ("/ws/build/sim/r1/tb/a.svh", "b.svh", "/ws/build/sim/r1/design/x.sv", "/ws/tb/c.svh"))
    cov = parse_coverage(report, Path("/ws/tb"), Path("/ws"), Path("/ws/build/sim/r1/tb"))
    assert cov["uncovered"] == ["build/sim/r1/design/x.sv:9", "tb/a.svh:9", "tb/b.svh:9", "tb/c.svh:9"]
    # One header, included by two paths.
    cov = _coverage(_point("v_line", 9, "block", 0, "9", file="defs.svh"),
                    _point("v_line", 9, "block", 4, "9", file="/ws/tb/defs.svh"))
    assert (cov["lines_hit"], cov["lines_found"]) == (1, 1)


def test_records_that_are_not_understood_are_counted_not_raised():
    cov = _coverage(_point("v_line", 1, "block", 1, "1"), "C 'x' 1", "junk", _point("v_line", 1, "block", 1, "a-b"),
                    _point("v_line", 1, "block", 1, "1-" + "9" * 30),
                    _point("v_line", "x", "block", 1), _point("v_new", 1, "thing", 1),
                    _point("v_line", 1, "block", 1, "1")[:-2])
    assert cov["skipped_records"] == 7 and cov["lines_found"] == 1


@pytest.mark.parametrize("hit, found, pct", [(2499, 2500, 99.9), (19999, 20000, 99.9), (7, 7, 100.0), (0, 0, 0.0),
                                             (999, 1000, 99.9), (1, 3, 33.3)])
def test_only_everything_is_100_percent(hit, found, pct):
    assert percent(hit, found) == pct


def test_read_coverage(tmp_path, monkeypatch):
    tb = tmp_path / "tb"
    tb.mkdir()
    cov, logs = read_coverage(None, tb, tmp_path)
    assert cov is None and "wrote no coverage.dat" in logs[-1]

    dat = tb / "coverage.dat"
    dat.write_text(_point("v_line", 5, "block", 1, "5-6", file=str(tmp_path / "rtl/a.sv"))
                   + "\n" + _point("v_line", 8, "case", 0, "8", file=str(tmp_path / "rtl/a.sv")) + "\n")
    cov, logs = read_coverage(dat, tb, tmp_path)
    assert "[coverage] Line coverage: 66.6% (2/3 lines of code run)" in logs, logs
    assert "[coverage]   missed: rtl/a.sv:8" in logs and not any("Toggle" in line for line in logs)
    res = VerilatorSimAdapter()._build_result("r", 0, DiagnosticList(), {}, "", None, cov)
    assert "66.6% line coverage, 0.0% branch coverage)" in res.summary

    dat.write_text("# SystemC::Coverage-3\n")
    cov, logs = read_coverage(dat, tb, tmp_path)
    assert cov is None and "no point" in logs[-1]
    # The simulation writes the file, so it can hold anything.
    dat.write_text(_point("v_line", 1, "block", 1, "1-999999999"))
    assert read_coverage(dat, tb, tmp_path)[0] is None
    monkeypatch.setattr(verilator_reports, "MAX_COVERAGE_BYTES", 10)
    cov, logs = read_coverage(dat, tb, tmp_path)
    assert cov is None and "larger than" in logs[-1]
    dat.unlink()
    dat.symlink_to("/etc/passwd")
    assert read_coverage(dat, tb, tmp_path)[0] is None


def test_a_simulation_of_out_of_date_verilog_is_refused_unless_the_user_forces_it(tmp_path, monkeypatch):
    def make(tb):
        started.append(tb)
        _xml(tb, '<testcase name="a"/>')

    started: list[Path] = []
    (tmp_path / "bh").mkdir()
    (tmp_path / "rtl_gen").mkdir()
    (tmp_path / "bh/A.bs").write_text("package A where")
    (tmp_path / "rtl_gen/mkA.v").write_text("module mkA; endmodule")
    res = _run_with_fake_make(tmp_path, monkeypatch, make)
    assert res.status == "passed" and "not compared with a .bs source: rtl_gen/mkA.v" in res.summary

    record(tmp_path, "bh/A.bs", tmp_path / "bh", {"A"}, ["mkA"])
    res = _run_with_fake_make(tmp_path, monkeypatch, make, repr(A_PASSED))
    assert res.status == "passed" and res.summary == "Simulation passed (1/1 tests passed)."

    (tmp_path / "bh/A.bs").write_text("package A where -- a bug")
    started.clear()
    res = _run_with_fake_make(tmp_path, monkeypatch, make)
    assert res.status == "failed" and started == []
    assert "rtl_gen/mkA.v is out of date (bh/A.bs has changed)" in res.summary and "bsc_compile" in res.summary
    assert [(d.severity, d.file) for d in res.diagnostics] == [("error", "rtl_gen/mkA.v")]

    res = _run_with_fake_make(tmp_path, monkeypatch, make, allow_outdated=True)
    assert res.status == "passed" and res.summary.startswith("ON OUT-OF-DATE VERILOG (rtl_gen/mkA.v")
    assert [(d.severity, d.file) for d in res.diagnostics] == [("warning", "rtl_gen/mkA.v")]
    assert res.metadata["outdated"] == ["rtl_gen/mkA.v"]


def test_only_the_user_can_force_a_run_on_out_of_date_verilog(tmp_path):
    async def call(args):
        return await tools.dispatch_tool("verilator_sim", args, allowed=frozenset({"verilator_sim"}),
                                         run_service=RunService(registry, workspace_dir=str(tmp_path)),
                                         workspace_service=None)

    answer = asyncio.run(call({"allow_outdated": True}))
    assert answer["ok"] is False and "only the user can set allow_outdated" in answer["error"]
    assert "run_id" not in answer


@pytest.mark.skipif(shutil.which("cocotb-config") is None and not os.environ.get("HWWB_REQUIRE_BSC"),
                    reason="cocotb not installed")
def test_the_named_test_runs_and_the_failing_one_is_shown(tmp_path):
    """With the real tools: which tests run, and which part of the waveform the result has."""
    # The design is all of rtl/, with its headers: the one next to the testbench does not build.
    (tmp_path / "rtl/ip").mkdir(parents=True)
    (tmp_path / "rtl/cfg.svh").write_text("`define STEP 16'h1\n")
    (tmp_path / "rtl/ip/plus.sv").write_text(
        '`include "rtl/cfg.svh"\nmodule plus (input logic [15:0] i, output logic [15:0] o);\n'
        "  assign o = i + `STEP;\nendmodule\n")
    (tmp_path / "rtl/cnt.sv").write_text(
        '`include "cfg.svh"\nmodule cnt (input logic clk, output logic [15:0] q);\n  logic [15:0] next;\n'
        "  plus u_plus (.i(q), .o(next));\n"
        "  initial q = `STEP - 16'h1;\n  always_ff @(posedge clk) q <= next;\nendmodule\n")
    tb = tmp_path / "tb"
    tb.mkdir()
    (tb / "cfg.svh").write_text("`define STEP nonsense\n")
    makefile = (Path(__file__).parents[2] / "workspace/tb/Makefile").read_text()
    # A name left in the Makefile must not make a run of all tests a partial one.
    (tb / "Makefile").write_text("TESTCASE = test_ok\n" + makefile.replace("= soc_top", "= cnt").replace("= test_soc", "= test_cnt"))
    (tb / "test_cnt.py").write_text("""
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer

async def go(dut, ns):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    await Timer(ns, unit="ns")

@cocotb.test()
async def test_ok(dut):
    await go(dut, 20)

@cocotb.test()
async def test_bad(dut):
    await go(dut, 35)
    assert False, "wrong"

@cocotb.test()
@cocotb.parametrize(ns=[100, 200])
async def test_also_ok(dut, ns):
    await go(dut, ns)

@cocotb.test(expect_fail=True)
async def test_known_bug(dut):
    assert False
""")

    def run(**params):
        async def go():
            return [x async for x in VerilatorSimAdapter().run("r", str(tmp_path), {"coverage": False, **params})]
        *log, result = asyncio.run(go())
        return result, "\n".join(map(str, log))[-3000:]

    result, log = run()
    assert "1/5 tests failed" in result.summary and "1 FAILED AS EXPECTED: test_cnt.test_known_bug" in result.summary and "ONLY" not in result.summary, (result, log)
    (failure,) = result.metadata["tests"]["failures"]
    table = result.metadata["waveform_slice"].splitlines()
    assert table[0] == f"The last time steps of test_bad, which failed at {failure['ended_at_ns']} ns:", table
    assert table[1].split("|")[0].strip() == "time (1ps)"
    last = [int(line.split("|")[0]) for line in table[3:] if "|" in line][-1]
    assert 50_000 <= last <= float(failure["ended_at_ns"]) * 1000 < 60_000

    result, log = run(testcase="test_ok")
    assert result.summary == "Simulation passed (ONLY test_ok was run, 1/1 tests passed).", (result, log)
    result, log = run(testcase="test_also_ok")
    assert "ONLY test_also_ok was run, 2/2 tests passed" in result.summary, (result, log)
    result, log = run(testcase="ok")
    assert result.status == "failed" and "no test function is called 'ok'" in result.summary, (result, log)
