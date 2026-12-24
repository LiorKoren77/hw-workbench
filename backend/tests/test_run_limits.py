"""How many runs may be open at once, and how much of what a run prints is kept."""

import asyncio
import sys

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
        await asyncio.sleep(0)
        assert light.running == MAX_LIGHT_RUNS

        service.cancel_run(waiting[0].run_id)
        await asyncio.wait([waiting[0].task])
        service.start_run("sim")  # a run that ended, here by a cancel, makes room for one
        with pytest.raises(TooManyRuns):
            service.start_run("sim")
        light.go.set()
        await asyncio.wait([r.task for r in linting])
        service.start_run("lint")
        heavy.go.set()

    asyncio.run(scenario())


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
    assert run.logs[0].endswith("[... 58000 more characters]")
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
    monkeypatch.setattr(run_service, "MAX_STORED_LOG_BYTES", 250_000)
    service = RunService(_Registry(_loud(["x" * 1900] * 50)), workspace_dir=".")  # about 100 KB
    runs = [_finished_run(service, "loud").run_id for _ in range(5)]
    service._prune_runs()
    assert [r for r in runs if service.get_run(r)] == runs[-2:]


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


def test_a_report_that_is_too_large_is_not_read(tmp_path, monkeypatch):
    monkeypatch.setattr(verilator_reports, "MAX_RESULTS_BYTES", 1000)
    report = tmp_path / "results.xml"
    report.write_text('<testsuites><testcase name="a"/></testsuites>')
    assert verilator_reports.parse_cocotb_results(report)["passed"] == 1
    report.write_text(f'<testsuites><testcase name="{"a" * 1000}"/></testsuites>')
    assert verilator_reports.parse_cocotb_results(report) is None
