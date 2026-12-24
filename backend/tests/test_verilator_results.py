import asyncio
import os
import threading
import time
from pathlib import Path

import pytest

from app.adapters import verilator_sim
from app.adapters.base import DiagnosticList
from app.adapters.verilator_sim import VerilatorSimAdapter, unambiguous
from app.models import Diagnostic
from app.services.verilator_reports import parse_cocotb_results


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
    assert _build(_tests(tmp_path, '<testcase name="a"/>'), diags=[diag]).status == "failed"


def test_clear_stale_outputs(tmp_path):
    tb = tmp_path / "tb"
    (tb / "sim_build").mkdir(parents=True)
    (tb / ".hidden").mkdir()
    stale = [
        tb / "results.xml",
        tb / "coverage.info",
        tb / "sim_build" / "coverage.dat",
        tb / "sim_build" / "dump.fst",
        tb / "sim_build" / "dump.fst.hier",
        tb / "sim_build" / "Vtop.mk",
        tb / "dump.vcd",
    ]
    keep = [
        tb / "Makefile",
        tb / "test_soc.py",
        tb / "top.sv",
        tb / ".hidden" / "keep.fst",
        tmp_path / "outside.fst",
    ]
    for f in stale + keep:
        f.write_text("x")
    VerilatorSimAdapter()._clear_stale_outputs(tb)
    assert not any(f.exists() for f in stale)
    assert all(f.exists() for f in keep)
    assert not (tb / "sim_build").exists()


def test_the_old_build_is_removed_without_following_links(tmp_path):
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "keep.cpp").write_text("x")
    (outside / "sub/keep.o").write_text("x")
    kept = sorted(outside.rglob("*"))
    tb = tmp_path / "ws/tb"
    build = tb / "sim_build"
    clear = VerilatorSimAdapter()._clear_stale_outputs

    build.mkdir(parents=True)
    (build / "sub").symlink_to(outside / "sub")
    (build / "verilated.o").symlink_to(outside / "keep.cpp")
    (build / "locked").mkdir(mode=0)  # what a testbench made unreadable goes too
    clear(tb)
    assert not os.path.lexists(build)
    build.symlink_to(outside)
    clear(tb)
    assert not os.path.lexists(build)
    build.symlink_to("nowhere")
    clear(tb)
    assert not os.path.lexists(build)
    build.write_text("a file")
    clear(tb)
    assert not os.path.lexists(build)
    assert sorted(outside.rglob("*")) == kept


async def _no_problems(*args):
    return []


def _run_with_fake_make(ws: Path, monkeypatch, make):
    """Run the adapter with make(tb_dir) in place of the real process."""
    (ws / "rtl").mkdir(exist_ok=True)
    (ws / "rtl/top.sv").write_text("")
    (ws / "tb").mkdir(exist_ok=True)
    (ws / "tb/Makefile").write_text("")

    async def spawn(self, cmd):
        make(ws / "tb")
        return await asyncio.create_subprocess_exec("true", stdout=asyncio.subprocess.PIPE)

    monkeypatch.setattr(verilator_sim, "check_design", _no_problems)
    monkeypatch.setattr(VerilatorSimAdapter, "_spawn_process", spawn)

    async def go():
        return [x async for x in VerilatorSimAdapter().run("r", str(ws), {"coverage": False})]

    return asyncio.run(go())[-1]


@pytest.mark.parametrize(("build_dir", "status"), [("sim_build", "passed"), ("other", "failed")])
def test_a_pass_needs_a_build_in_the_emptied_directory(tmp_path, monkeypatch, build_dir, status):
    """A Makefile can still build elsewhere (`override SIM_BUILD`), where an older build may be."""
    def make(tb):
        assert not (tb / "sim_build").exists()
        (tb / build_dir).mkdir(exist_ok=True)
        (tb / build_dir / "Vtop.mk").write_text("")
        _xml(tb, '<testcase name="a"/>')

    (tmp_path / "tb/sim_build").mkdir(parents=True)
    (tmp_path / "tb/sim_build/Vtop.mk").write_text("")
    res = _run_with_fake_make(tmp_path, monkeypatch, make)
    assert res.status == status
    assert ("SIM_BUILD" in res.summary) == (status == "failed")


def test_a_build_that_cannot_be_removed_fails_the_run(tmp_path, monkeypatch):
    def refuse(self, tb_dir):
        raise PermissionError(13, "Permission denied", str(tb_dir / "sim_build"))

    monkeypatch.setattr(VerilatorSimAdapter, "_clear_stale_outputs", refuse)
    started = []
    res = _run_with_fake_make(tmp_path, monkeypatch, started.append)
    assert res.status == "failed" and "Permission denied" in res.summary and "sim_build" in res.summary
    assert started == []


@pytest.mark.parametrize("cancels", [1, 3])
def test_a_cancelled_run_ends_its_cleanup_before_it_gives_up_the_slot(tmp_path, monkeypatch, cancels):
    """The thread goes on after a cancel: it must not delete files of the next run."""
    begun, done = threading.Event(), threading.Event()

    def slow(self, tb_dir):
        begun.set()
        time.sleep(0.2)
        done.set()

    monkeypatch.setattr(verilator_sim, "check_design", _no_problems)
    monkeypatch.setattr(VerilatorSimAdapter, "_clear_stale_outputs", slow)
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
    # The line names the file without its directory: left alone unless it is known.
    assert parse("[1] %Error: two.v:4: Assertion failed in two: x")[1] == "two.v"
    assert parse("[1] %Error: inc.svh:4: Assertion failed in top: x")[1] == "inc.svh"
    # Compile messages are unchanged, and so is a line that only quotes one.
    assert parse("%Error: /ws/rtl/ram.sv:37: Verilog $stop") == ("error", "/ws/rtl/ram.sv", 37, "Verilog $stop")
    assert parse("  12.00ns INFO  test  [1] %Error: ram.sv:4: Assertion failed in top: x") is None
    # A forged line number too long for int() is not a diagnostic, and does not raise.
    assert parse(f"[1] %Error: ram.sv:{'9' * 5000}: Assertion failed in top: x") is None
    assert parse(f"%Error: ram.sv:{'9' * 5000}: x") is None


def test_only_file_names_used_once_are_resolved(tmp_path):
    for name in ("rtl/ram.sv", "rtl/two.v", "rtl_gen/two.v", "rtl/inc.sv", "tb/sub/inc.sv"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    sources = [tmp_path / n for n in ("rtl/ram.sv", "rtl/two.v", "rtl/inc.sv", "rtl_gen/two.v")]
    assert unambiguous(tmp_path, sources) == {"ram.sv": tmp_path / "rtl/ram.sv"}
