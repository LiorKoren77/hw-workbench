"""How many runs may be open at once, and how much of what a run prints is kept."""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.base import (
    MAX_DIAGNOSTICS,
    MAX_MESSAGE_CHARS,
    DiagnosticList,
    EmptyParams,
)
from app.adapters.bsc_compile import BscCompileAdapter
from app.adapters.formal_check import FormalCheckAdapter
from app.adapters.verilator_lint import VerilatorLintAdapter
from app.adapters.verilator_sim import VerilatorSimAdapter
from app.agent import tools
from app.api import controller
from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services import run_service, verilator_reports
from app.services.run_service import (
    MAX_HEAVY_RUNS,
    MAX_LIGHT_RUNS,
    RunService,
    TooManyRuns,
)


class _Adapter:
    capability = ToolCapability.LINTER
    params_model = EmptyParams

    def __init__(self, tool_id, heavy=False, lines=()):
        self.tool_id, self.heavy, self.lines = tool_id, heavy, lines
        self.go = asyncio.Event()
        self.running = 0

    async def run(self, run_id, workspace_dir, params):
        self.running += 1
        for line in self.lines:
            yield line
        await self.go.wait()
        yield ToolRunResult(run_id=run_id, tool_id=self.tool_id, capability=self.capability,
                            status="passed", summary="ok")


class _Registry:
    def __init__(self, *adapters):
        self._adapters = {a.tool_id: a for a in adapters}

    def get(self, tool_id):
        return self._adapters.get(tool_id)


# ---------------- open runs ----------------

def test_open_runs_are_limited_and_a_full_queue_leaves_the_light_tools():
    async def scenario():
        heavy, light = _Adapter("sim", heavy=True), _Adapter("lint")
        service = RunService(_Registry(heavy, light), workspace_dir=".")
        waiting = [service.start_run("sim") for _ in range(MAX_HEAVY_RUNS)]
        with pytest.raises(TooManyRuns, match=f"{MAX_HEAVY_RUNS} simulations"):
            service.start_run("sim")
        linting = [service.start_run("lint") for _ in range(MAX_LIGHT_RUNS)]
        with pytest.raises(TooManyRuns, match=f"{MAX_LIGHT_RUNS} lint"):
            service.start_run("lint")
        service.cancel_run(waiting[0].run_id)  # before it took its first step
        await asyncio.wait([waiting[0].task])
        service.start_run("sim")  # a run that ended, here by a cancel, makes room for one
        with pytest.raises(TooManyRuns):
            service.start_run("sim")
        assert light.running == MAX_LIGHT_RUNS
        light.go.set()
        await asyncio.wait([r.task for r in linting])
        service.start_run("lint")
        heavy.go.set()

    asyncio.run(scenario())


def test_a_run_cancelled_before_its_first_step_ends_like_any_other(monkeypatch):
    async def scenario():
        service = RunService(_Registry(_Adapter("sim", heavy=True)), workspace_dir=".")
        monkeypatch.setattr(controller, "run_service", service)
        run = service.start_run("sim")
        sent = []
        viewer = _viewer(service, run.run_id, sent, asyncio.Semaphore(100))
        service.cancel_run(run.run_id)
        await asyncio.wait_for(run.ended.wait(), 5)
        await asyncio.wait_for(viewer, 5)
        for _ in range(2 * MAX_HEAVY_RUNS):  # none of them stays counted
            last = service.start_run("sim")
            service.cancel_run(last.run_id)
            await asyncio.wait([last.task])
        return run, sent

    run, sent = asyncio.run(scenario())
    assert (run.result.status, run.result.summary) == ("failed", "Run cancelled")
    assert [e["type"] for e in sent] == ["result"]


def test_the_tools_that_take_the_slot_count_as_heavy():
    assert all(a.heavy for a in (VerilatorSimAdapter, BscCompileAdapter, FormalCheckAdapter))
    assert not VerilatorLintAdapter.heavy


def test_a_run_too_many_is_a_429_that_says_why(monkeypatch):
    app = FastAPI()
    app.include_router(controller.router)
    with TestClient(app) as client:
        monkeypatch.setattr(controller, "run_service", RunService(_Registry(_Adapter("lint")), workspace_dir="."))
        answers = [client.post("/api/runs", json={"tool_id": "lint"}) for _ in range(12)]
    codes = [a.status_code for a in answers]
    assert codes == [200] * MAX_LIGHT_RUNS + [429] * (12 - MAX_LIGHT_RUNS)
    assert "Try again when one of them has ended" in answers[-1].json()["detail"]


def test_the_agent_is_told_that_the_server_is_busy():
    async def scenario():
        service = RunService(_Registry(_Adapter("lint")), workspace_dir=".")
        for _ in range(MAX_LIGHT_RUNS):
            service.start_run("lint")
        return await tools.dispatch_tool("lint", {}, allowed=frozenset({"lint"}), run_service=service,
                                         workspace_service=None)

    result = asyncio.run(scenario())
    assert result["ok"] is False and "Nothing was started" in result["error"]


# ---------------- logs ----------------

def _finished_run(service, tool_id):
    async def scenario():
        run = service.start_run(tool_id)
        await run.task
        return run

    return asyncio.run(scenario())


def _loud(lines):
    adapter = _Adapter("loud", lines=lines)
    adapter.go.set()
    return adapter


def test_long_lines_are_cut_and_say_so():
    run = _finished_run(RunService(_Registry(_loud(["x" * 60_000, "short"])), workspace_dir="."), "loud")
    assert len(run.logs[0]) < run_service.MAX_LINE_CHARS + 50
    assert run.logs[0].endswith("[... at least 58000 more characters]")
    assert run.logs[1] == "short"


def test_a_log_is_limited_in_memory(monkeypatch):
    monkeypatch.setattr(run_service, "MAX_LOG_BYTES", 400_000)
    # Characters outside Latin-1 and the BMP: four bytes each in memory.
    run = _finished_run(RunService(_Registry(_loud(f"{i} " + "\U0001f600" * 1000 for i in range(900))),
                                   workspace_dir="."), "loud")
    size = sum(map(sys.getsizeof, run.logs[1:]))
    assert 250_000 < size <= 400_000
    assert run.log_bytes == size
    assert run.logs[-1].startswith("899 ")
    first = int(run.logs[1].split()[0])
    assert run.logs[0] == f"[... {first} earlier lines dropped ...]" and run.dropped_logs == first


def test_the_logs_of_old_runs_make_room_for_new_ones(monkeypatch):
    monkeypatch.setattr(run_service, "MAX_STORED_BYTES", 250_000)
    service = RunService(_Registry(_loud(["x" * 1900] * 50)), workspace_dir=".")  # about 100 KB
    runs = [_finished_run(service, "loud").run_id for _ in range(5)]
    assert [r for r in runs if service.get_run(r)] == runs[-2:]


def test_the_results_of_old_runs_count_too(monkeypatch):
    class Reporting(_Adapter):
        async def run(self, run_id, workspace_dir, params):
            yield ToolRunResult(run_id=run_id, tool_id=self.tool_id, capability=self.capability,
                                status="failed", metadata={"tests": {"failures": ["x" * 1000] * 100}})

    monkeypatch.setattr(run_service, "MAX_STORED_BYTES", 250_000)
    service = RunService(_Registry(Reporting("sim")), workspace_dir=".")
    runs = [_finished_run(service, "sim").run_id for _ in range(5)]
    assert [r for r in runs if service.get_run(r)] == runs[-2:]


def test_a_long_run_is_not_dropped_the_moment_it_ends(monkeypatch):
    monkeypatch.setattr(run_service, "MAX_STORED_RUNS", 2)

    async def scenario():
        slow, fast = _Adapter("sim", heavy=True), _loud([])
        service = RunService(_Registry(slow, fast), workspace_dir=".")
        first = service.start_run("sim")
        for _ in range(4):
            await service.start_run("loud").task
        slow.go.set()
        await first.task
        return service.get_run(first.run_id), len(service._runs)

    kept, stored = asyncio.run(scenario())
    assert kept is not None and stored == 2


def _viewer(service, run_id, sent, gate):
    """stream_run with a client that takes the next message only when gate allows it."""
    class Socket:
        def __init__(self):
            self.headers = {}

        async def accept(self):
            pass

        async def send_json(self, event):
            await gate.acquire()
            sent.append(event)

    return asyncio.create_task(controller.stream_run(Socket(), run_id))


def test_a_viewer_that_reads_slowly_costs_no_memory_and_still_gets_the_result(monkeypatch):
    monkeypatch.setattr(run_service, "MAX_LOG_LINES", 100)
    monkeypatch.setattr(run_service, "_LOG_SLACK", 10)

    async def scenario():
        adapter = _Adapter("loud", lines=[f"line {i}" for i in range(5000)])
        service = RunService(_Registry(adapter), workspace_dir=".")
        monkeypatch.setattr(controller, "run_service", service)
        run = service.start_run("loud")
        sent, gate = [], asyncio.Semaphore(0)
        viewer = _viewer(service, run.run_id, sent, gate)
        await asyncio.sleep(0.05)  # the run has printed everything, the viewer read nothing
        assert len(run.logs) <= 111
        assert run.viewers and not any(isinstance(v, asyncio.Queue) for v in run.viewers)
        for _ in range(1000):
            gate.release()
        await asyncio.sleep(0.05)
        adapter.go.set()
        await asyncio.wait_for(viewer, 5)
        assert not run.viewers
        return sent, run

    sent, run = asyncio.run(scenario())
    assert sent[-1]["type"] == "result" and sent[-1]["data"]["status"] == "passed"
    lines = [e["line"] for e in sent[:-1]]
    marker = next(line for line in lines if line.startswith("[..."))
    assert lines[lines.index(marker) + 1:] == run.logs[1:]  # nothing kept is missing or doubled
    assert int(marker.split()[1]) + len(lines) - 1 == 5000


def test_a_viewer_that_takes_nothing_is_dropped(monkeypatch):
    monkeypatch.setattr(controller, "SEND_TIMEOUT_S", 0.05)

    async def scenario():
        service = RunService(_Registry(_Adapter("loud", lines=["a", "b"])), workspace_dir=".")
        monkeypatch.setattr(controller, "run_service", service)
        run = service.start_run("loud")
        stalled, waiting = [], []
        dropped = _viewer(service, run.run_id, stalled, asyncio.Semaphore(1))
        reading = _viewer(service, run.run_id, waiting, asyncio.Semaphore(100))
        await asyncio.wait_for(dropped, 5)
        await asyncio.sleep(0.1)  # no news for longer than the limit is no reason to drop one
        assert not reading.done() and len(run.viewers) == 1
        reading.cancel()
        return stalled, waiting

    stalled, waiting = asyncio.run(scenario())
    assert len(stalled) == 1 and len(waiting) == 2


# ---------------- diagnostics and test reports ----------------

def test_diagnostics_are_counted_but_not_all_listed():
    found = DiagnosticList()
    for i in range(500):
        found.add(Diagnostic(severity="warning", message=f"w{i}"))
    found.add(Diagnostic(severity="error", message="e" * 100_000))
    assert (found.total, found.counts["error"]) == (501, 1)
    assert [d.message for d in found.listed[:2]] == ["w0", "w1"]
    assert len(found.listed) == MAX_DIAGNOSTICS + 1
    assert found.listed[-1].severity == "error"  # not lost behind the warnings
    assert len(found.listed[-1].message) <= MAX_MESSAGE_CHARS + 10
    assert "500 warning(s) and 1 error(s)" in found.note()


def test_a_short_list_of_diagnostics_has_no_note():
    found = DiagnosticList()
    found.add(Diagnostic(severity="warning", message="w"))
    assert found.note() == ""


def test_an_error_past_the_list_still_fails_the_simulation():
    found = DiagnosticList()
    for i in range(MAX_DIAGNOSTICS + 1):
        found.add(Diagnostic(severity="error", message=f"e{i}"))
    tests = {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "failures": []}
    result = VerilatorSimAdapter()._build_result("r1", 0, found, {}, "", tests, None)
    assert result.status == "failed"
    assert f"{MAX_DIAGNOSTICS + 1} error(s)" in result.summary


def test_a_report_with_long_or_many_failures_stays_small(tmp_path):
    report = tmp_path / "results.xml"
    case = '<testcase name="t{0}"><failure message="{0}:{1}"/></testcase>'
    report.write_text("<testsuites>" + "".join(case.format(i, "m" * 9000) for i in range(300)) + "</testsuites>")
    got = verilator_reports.parse_cocotb_results(report)
    assert (got["total"], got["failed"], len(got["failures"])) == (300, 300, 100)
    assert all(len(f["message"]) < 2100 and f["message"].endswith("[cut]") for f in got["failures"])


def test_a_long_file_name_in_a_diagnostic_is_cut():
    found = DiagnosticList()
    found.add(Diagnostic(severity="error", message="m", file="f" * 60_000, line=3))
    found.add(Diagnostic(severity="error", message="m", file="rtl/a.sv", line=3))
    found.add(Diagnostic(severity="error", message="m"))
    assert len(found.listed[0].file) < 1010 and found.listed[0].file.endswith("[cut]")
    assert [(d.file, d.line) for d in found.listed[1:]] == [("rtl/a.sv", 3), (None, None)]


def test_what_a_report_can_hold():
    """Every form of a test's outcome that JUnit has."""
    got = _parsed("""<testsuites><testsuite>
      <testcase name="ok"><system-out>failure</system-out></testcase>
      <testcase name="assert"><failure message="a &lt; b"/><error message="later"/></testcase>
      <testcase name="crash"><error> Traceback <b/> not this </error></testcase>
      <testcase><failure message="">text</failure></testcase>
      <testcase name="skip"><skipped/><failure message="no"/></testcase>
      <failure message="of no test"/>
    </testsuite></testsuites>""")
    assert got == {"total": 4, "passed": 1, "failed": 3, "skipped": 1, "failures": [
        {"test": "assert", "message": "a < b"}, {"test": "crash", "message": "Traceback"},
        {"test": "unknown", "message": "text"}]}


def _parsed(text):
    with tempfile.TemporaryDirectory() as d:
        report = Path(d) / "results.xml"
        report.write_text(text)
        return verilator_reports.parse_cocotb_results(report)


def test_long_test_names_and_texts_in_a_report_are_cut():
    got = _parsed(f'<r><testcase name="{"n" * 70_000}"><error>{"t" * 900_000}</error></testcase></r>')
    (failure,) = got["failures"]
    assert len(failure["test"]) < 310 and len(failure["message"]) < 2010
    assert failure["test"].endswith("[cut]") and failure["message"].endswith("[cut]")


@pytest.mark.parametrize("report", [
    pytest.param("<testcase/>" * 300_000, id="many tests"),
    pytest.param('<a b=""/>' * 300_000, id="many elements"),
    pytest.param("<a>" * 300_000, id="deep"),
])
def test_a_report_never_becomes_a_tree_in_memory(tmp_path, report):
    path = tmp_path / "results.xml"
    path.write_text(f"<r>{report}</r>")
    code = (
        "import resource, sys; from pathlib import Path\n"
        "from app.services.verilator_reports import parse_cocotb_results as parse\n"
        "peak = lambda: resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
        "before = peak(); got = parse(Path(sys.argv[1])); print(peak() - before, got and got['total'])"
    )
    out = subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, text=True, check=True,
                         cwd=Path(verilator_reports.__file__).parents[2]).stdout.split()
    assert int(out[0]) < 20_000  # KiB; the tree took 90 MB for the deep one
    assert out[1] == {"<testcase/>": "300000", '<a b=""/>': "0", "<a>": "None"}[report[:report.index(">") + 1]]


def test_a_report_that_is_no_plain_file_or_defines_entities_is_not_read(tmp_path):
    good = '<testsuites><testcase name="a"/></testsuites>'
    assert _parsed(good)["passed"] == 1
    assert _parsed(good[:-5]) is None  # the simulation was killed while it wrote
    assert _parsed(f'<!DOCTYPE r [<!ENTITY e "x">]>{good}') is None
    (tmp_path / "elsewhere.xml").write_text(good)
    link, fifo = tmp_path / "link.xml", tmp_path / "fifo.xml"
    link.symlink_to("elsewhere.xml")
    os.mkfifo(fifo)
    for report in (link, fifo, tmp_path, tmp_path / "missing.xml"):
        assert verilator_reports.parse_cocotb_results(report) is None


def test_a_report_that_is_too_large_is_not_read(tmp_path, monkeypatch):
    monkeypatch.setattr(verilator_reports, "MAX_RESULTS_BYTES", 1000)
    report = tmp_path / "results.xml"
    report.write_text('<testsuites><testcase name="a"/></testsuites>')
    assert verilator_reports.parse_cocotb_results(report)["passed"] == 1
    report.write_text(f'<testsuites><testcase name="{"a" * 1000}"/></testsuites>')
    assert verilator_reports.parse_cocotb_results(report) is None
