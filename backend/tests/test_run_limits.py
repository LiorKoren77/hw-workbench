"""How many runs may be open at once, and how much of what a run prints is kept."""

import asyncio
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters import bsc_compile, formal_check, verilator_sim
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
    RunState,
    TooManyRuns,
)
from app.services.sandbox import KILL_GRACE_SEC, to_the_end


class _Adapter:
    capability = ToolCapability.LINTER
    params_model = EmptyParams
    time_limit_s, time_limit_hint = 295.0, "Look for a loop."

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
    assert result["ok"] is False and "Nothing was started" in result["error"] and result["not_started"]


def test_a_run_that_does_not_end_is_stopped_for_the_user_too(monkeypatch):
    """Nobody waits for a run from the page: it would keep the slot for ever."""
    async def scenario():
        sim = _SlotAdapter(asyncio.Semaphore(1))
        sim.time_limit_s = 1.0
        service = RunService(_Registry(sim), workspace_dir=".")
        first, second = service.start_run("sim"), service.start_run("sim")
        await asyncio.wait_for(first.ended.wait(), 5)
        await asyncio.sleep(0.1)  # the wait for the slot does not count for the second one
        assert second.started.is_set() and not second.ended.is_set()
        sim.go.set()
        await asyncio.wait_for(second.ended.wait(), 5)
        agent = asyncio.create_task(_call(service, "sim"))
        sim.go.clear()
        return first, second, await asyncio.wait_for(agent, 5)

    first, second, told = asyncio.run(scenario())
    assert (first.result.status, first.result.summary) == (
        "failed", "Stopped: it did not finish within 1 s. Look for a loop.")
    assert first.logs == ["compiling"] and second.result.status == "passed"
    assert told["ok"] is False and told["summary"] == first.result.summary and told["log_tail"] == "compiling"
    assert "note" not in told


def test_every_tool_has_a_time_limit_and_the_agent_waits_for_it():
    adapters = (VerilatorSimAdapter, BscCompileAdapter, FormalCheckAdapter, VerilatorLintAdapter)
    longest = max(a.time_limit_s for a in adapters)
    assert all(0 < a.time_limit_s for a in adapters)
    assert longest + 2 * KILL_GRACE_SEC < tools.EDA_TIMEOUT_SEC
    assert BscCompileAdapter.time_limit_s > bsc_compile.COMPILE_TIMEOUT_S + 10


def test_the_user_can_stop_a_run_that_waits_or_goes_on(monkeypatch):
    app = FastAPI()
    app.include_router(controller.router)
    monkeypatch.setattr(controller, "run_service", None)

    def stop(client, run_id, **kwargs):
        return client.post(f"/api/runs/{run_id}/stop", **({"json": {}} | kwargs))

    def wait_for(client, run_id, what):
        for _ in range(250):
            if got := client.get(f"/api/runs/{run_id}").json()[what]:
                return got
            time.sleep(0.02)
        raise AssertionError(f"no {what}")

    def ended(client, run_id):
        return wait_for(client, run_id, "result")

    def logs(client, run_id):
        return wait_for(client, run_id, "logs")

    with TestClient(app) as client:
        sim = _SlotAdapter(asyncio.Semaphore(1))
        monkeypatch.setattr(controller, "run_service", RunService(_Registry(sim), workspace_dir="."))
        going, waiting = (client.post("/api/runs", json={"tool_id": "sim"}).json()["run_id"] for _ in range(2))
        assert logs(client, going) == ["compiling"] and logs(client, waiting)[0].startswith("Waiting: 1 other")
        for run_id in (waiting, going):
            assert stop(client, run_id).json() == {"run_id": run_id, "stopped": True}
            result = ended(client, run_id)
            assert result["status"] == "failed" and result["summary"].startswith("Stopped by the user")
            assert stop(client, run_id).json() == {"run_id": run_id, "stopped": False}
        assert stop(client, "00000000").status_code == 404
        assert stop(client, going, headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.post(f"/api/runs/{going}/stop", content="").status_code == 415


def test_the_agent_is_told_that_the_user_stopped_its_run():
    async def scenario():
        service = RunService(_Registry(_Adapter("sim", heavy=True, lines=["compiling"])), workspace_dir=".")
        call = asyncio.create_task(_call(service, "sim"))
        while not service._runs or not (run := next(iter(service._runs.values()))).started.is_set():
            await asyncio.sleep(0.01)
        assert service.stop_run(run.run_id)
        return await asyncio.wait_for(call, 5)

    told = asyncio.run(scenario())
    assert told["ok"] is False and told["summary"].startswith("Stopped by the user")
    assert "Do not start it again" in told["note"]


def test_a_run_that_has_its_result_is_no_longer_stopped():
    """It only cleans up: "stopped by the user" would contradict its result."""
    class Slow(_Adapter):
        async def run(self, run_id, workspace_dir, params):
            async for item in super().run(run_id, workspace_dir, params):
                yield item
            await asyncio.sleep(0.2)

    async def scenario():
        sim = Slow("sim")
        sim.go.set()
        service = RunService(_Registry(sim), workspace_dir=".")
        run = service.start_run("sim")
        while run.result is None:
            await asyncio.sleep(0.01)
        assert not run.ended.is_set() and service.stop_run(run.run_id) is False
        await asyncio.wait_for(run.ended.wait(), 5)
        return tools._format_run_output(run)

    told = asyncio.run(scenario())
    assert told["ok"] is True and "note" not in told


@pytest.mark.parametrize("by_user", [True, False])
def test_the_agent_is_told_when_a_stopped_run_has_not_ended_yet(monkeypatch, by_user):
    monkeypatch.setattr(tools, "EDA_TIMEOUT_SEC", 0.3)
    monkeypatch.setattr(tools, "STOP_WAIT_SEC", 0.1)
    free = asyncio.Event()

    class Slow(_Adapter):
        async def run(self, run_id, workspace_dir, params):
            try:
                async for item in super().run(run_id, workspace_dir, params):
                    yield item
            finally:
                await to_the_end(free.wait())

    async def scenario():
        service = RunService(_Registry(Slow("sim", lines=["compiling"])), workspace_dir=".")
        call = asyncio.create_task(_call(service, "sim"))
        while not service._runs or not (run := next(iter(service._runs.values()))).logs:
            await asyncio.sleep(0.01)
        if by_user:
            assert service.stop_run(run.run_id)
        told = await asyncio.wait_for(call, 5)
        assert not run.ended.is_set()
        free.set()
        await asyncio.wait_for(run.ended.wait(), 5)
        return told

    told = asyncio.run(scenario())
    why = "Stopped by the user" if by_user else "Stopped: it did not finish within 0.3 s. Look for a loop."
    assert told["ok"] is False and told["error"].startswith(why) and "have not ended yet" in told["error"]
    assert ("note" in told) is by_user and told["log_tail"] == "compiling"


def test_a_run_that_ends_as_its_time_is_up_keeps_its_result(monkeypatch):
    monkeypatch.setattr(tools, "EDA_TIMEOUT_SEC", 0.0)  # its time is up at once

    async def scenario():
        sim = _Adapter("sim")
        sim.go.set()
        service = RunService(_Registry(sim), workspace_dir=".")
        run = service.start_run("sim")
        while not run.task.done():
            await asyncio.sleep(0)
        assert not run.ended.is_set()  # that comes one step later
        await tools._stop_run(service, run, "too slow")
        return run.ended.is_set(), tools._format_run_output(run)

    ended, told = asyncio.run(scenario())
    assert ended and told["ok"] is True


def _call(service, tool_id):
    return tools.dispatch_tool(tool_id, {}, allowed=frozenset({tool_id}), run_service=service, workspace_service=None)


class _SlotAdapter(_Adapter):
    """Works on a run when it has the slot, as the heavy tools do."""

    def __init__(self, slot, lines=("compiling",)):
        super().__init__("sim", heavy=True, lines=lines)
        self.slot = slot

    async def run(self, run_id, workspace_dir, params):
        async with self.slot:
            async for item in super().run(run_id, workspace_dir, params):
                yield item


def test_waiting_for_another_run_is_not_a_test_that_hangs(monkeypatch):
    monkeypatch.setattr(tools, "EDA_QUEUE_SEC", 0.2)
    monkeypatch.setattr(tools, "EDA_TIMEOUT_SEC", 0.2)

    async def scenario():
        sim = _SlotAdapter(asyncio.Semaphore(1))
        service = RunService(_Registry(sim), workspace_dir=".")
        other = service.start_run("sim")  # another user's
        await asyncio.sleep(0)
        waited = await _call(service, "sim")
        assert other.logs == ["compiling"] and not other.ended.is_set()  # it goes on
        service.cancel_run(other.run_id)
        hung = await _call(service, "sim")
        assert sim.running == 2  # the one that waited did not run later
        return waited, service.get_run(waited["run_id"]), hung

    waited, run, hung = asyncio.run(scenario())
    assert waited["ok"] is False and waited["not_started"] and "says nothing about your files" in waited["error"]
    assert "did not finish" not in str(waited)
    assert run.ended.is_set() and "Waiting: 1 other simulation(s)" in run.logs[0]
    assert "not_started" not in hung and hung["log_tail"].endswith("compiling")
    assert hung["summary"] == "Stopped: it did not finish within 0.2 s. Look for a loop."


def test_a_run_waits_only_for_those_before_it():
    async def scenario():
        service = RunService(_Registry(_SlotAdapter(asyncio.Semaphore(1))), workspace_dir=".")
        runs = [service.start_run("sim") for _ in range(3)]  # all three before the first one's first step
        await asyncio.sleep(0.05)
        for run in runs:
            service.cancel_run(run.run_id)
        return [run.logs[0] for run in runs]

    first, second, third = asyncio.run(scenario())
    assert first == "compiling" and second.startswith("Waiting: 1 other") and third.startswith("Waiting: 2 other")


def test_the_time_limit_starts_when_the_run_has_the_slot(monkeypatch):
    monkeypatch.setattr(tools, "EDA_TIMEOUT_SEC", 0.5)

    async def scenario():
        sim = _SlotAdapter(asyncio.Semaphore(1))
        service = RunService(_Registry(sim), workspace_dir=".")
        call = asyncio.create_task(_call(service, "sim"))
        async with sim.slot:  # held before the call takes its first step
            await asyncio.sleep(0.8)
            assert not call.done()
        sim.go.set()
        return await call

    assert asyncio.run(scenario())["ok"] is True


@pytest.mark.parametrize("adapter", [VerilatorSimAdapter, BscCompileAdapter, FormalCheckAdapter])
def test_a_heavy_tool_prints_nothing_before_it_has_the_slot(monkeypatch, tmp_path, adapter):
    """Its first line is what says that a run has started."""
    slot = asyncio.Semaphore(1)
    for module, name in ((verilator_sim, "heavy_tool_slot"), (bsc_compile, "_compile_slots"),
                         (formal_check, "heavy_tool_slot")):
        monkeypatch.setattr(module, name, slot)
    params = {"verilator_sim": {}, "bsc_compile": {"file": "bh/A.bs"},
              "formal_check": {"files": ["rtl/a.sv"], "top": "a"}}[adapter.tool_id]

    async def scenario():
        service = RunService(_Registry(adapter()), workspace_dir=tmp_path)
        async with slot:
            run = service.start_run(adapter.tool_id, params)
            await asyncio.sleep(0.1)
            assert not run.started.is_set() and run.logs == []
        await asyncio.wait_for(run.ended.wait(), 5)
        return run

    run = asyncio.run(scenario())
    assert run.started.is_set() and run.logs and run.result.status == "failed"  # an empty workspace


def test_a_cut_log_says_so(monkeypatch):
    lines = [f"check {i}: 1{i} mismatches" for i in range(300)]

    async def scenario():
        adapter = _Adapter("lint", lines=lines)
        adapter.go.set()
        service = RunService(_Registry(adapter), workspace_dir=".")
        monkeypatch.setattr(tools, "MAX_LOG_CHARS", 1000)
        cut = await _call(service, "lint")
        monkeypatch.setattr(tools, "MAX_LOG_CHARS", len("\n".join(lines)))
        return cut["log_tail"], (await _call(service, "lint"))["log_tail"]

    cut, whole = asyncio.run(scenario())
    assert whole == "\n".join(lines)
    first, rest = cut.split("\n", 1)
    assert first == f"[... {len(whole) - 1000} earlier characters of the log are not shown ...]" and rest == whole[-1000:]


def test_a_cut_log_also_says_which_lines_the_run_dropped(monkeypatch):
    monkeypatch.setattr(run_service, "MAX_LOG_LINES", 100)
    monkeypatch.setattr(run_service, "_LOG_SLACK", 10)
    run = RunState(run_id="r", tool_id="t")
    for i in range(300):
        RunService._append_log(run, f"line {i:03}")
    dropped, kept = run.logs[0], "\n".join(run.logs[1:])
    assert run.dropped_logs and str(run.dropped_logs) in dropped
    assert tools._log_tail(run) == f"{dropped}\n{kept}"
    monkeypatch.setattr(tools, "MAX_LOG_CHARS", 50)
    assert tools._log_tail(run) == (
        f"{dropped}\n[... {len(kept) - 50} earlier characters of the log are not shown ...]\n{kept[-50:]}")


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
        {"test": "assert", "message": "a < b", "ended_at_ns": None},
        {"test": "crash", "message": "Traceback", "ended_at_ns": None},
        {"test": "unknown", "message": "text", "ended_at_ns": None}]}


@pytest.mark.parametrize(("unit", "stop", "ended"), [
    ("ns", "35.001", "35.001"), ("ns", "0.0", "0.0"), ("ns", "1e999999", None), ("ns", "-1", None), ("ns", "nan", None),
    ("ns", "9" * 16, None), ("step", "35", None), (None, "35", None), ("ns", None, None)])
def test_when_a_failed_test_ended(unit, stop, ended):
    props = "".join(f'<property name="{n}" value="{v}"/>' for n, v in
                    (("sim_time_unit", unit), ("sim_time_stop", stop), ("sim_time_start", "1")) if v is not None)
    got = _parsed(f'<r><testcase name="ok"/><testcase name="a"><properties>{props}</properties><failure/></testcase></r>')
    assert [f["ended_at_ns"] for f in got["failures"]] == [ended]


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
