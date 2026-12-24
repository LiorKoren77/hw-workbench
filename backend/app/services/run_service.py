import asyncio
import itertools
import json
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from app.adapters.base import ToolAdapter, user_only_params
from app.models import ToolRunResult
from app.registry import ToolRegistry
from app.services.sandbox import process_scope
from app.services.workspace_service import DEFAULT_WORKSPACE_DIR

# Runs that have not ended, for all users together. Of the heavy tools one runs and the others
# wait for its slot; light tools (lint, SoC generator) all run at the same time.
MAX_HEAVY_RUNS = 6
MAX_LIGHT_RUNS = 4

MAX_STORED_RUNS = 200
# What a tool prints is up to the design and its testbench, so logs are limited in memory too.
MAX_LOG_LINES = 5000
MAX_LINE_CHARS = 2000
MAX_LOG_BYTES = 4_000_000  # of one run
MAX_STORED_BYTES = 40_000_000  # logs and results of all ended runs together
_LOG_SLACK = 500  # trim in batches so appends stay amortized O(1)


class TooManyRuns(RuntimeError):
    """The run was not started: too many others have not ended yet."""


@dataclass
class RunState:
    run_id: str
    tool_id: str
    heavy: bool = False
    logs: list[str] = field(default_factory=list)
    log_bytes: int = 0
    dropped_logs: int = 0
    result: ToolRunResult | None = None
    result_bytes: int = 0  # once it has ended
    # Set when the tool works on it: at once for a light tool, and with its first line for a heavy
    # one, which it prints when it has the slot. Also set when the run ends before that.
    started: asyncio.Event = field(default_factory=asyncio.Event)
    # Set when the task is over, however it ended: the result and the last line are there, and
    # its processes are gone.
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    # Why it was stopped before its end, if it was; and whether the user did it.
    stopped: str = ""
    stopped_by_user: bool = False
    # One per open viewer, set when there is a new line or the result. Viewers read the log
    # itself (next_line): nothing is stored for one that reads slowly.
    viewers: set[asyncio.Event] = field(default_factory=set)
    # Held here so the task is not garbage-collected mid-run, and so it can be cancelled.
    task: asyncio.Task | None = field(default=None, repr=False)

    def next_line(self, seen: int) -> tuple[str | None, int]:
        """The line after the first `seen` ones of this run, and the new `seen`; None if there
        is none yet. Lines that were dropped before they were read become one marker line."""
        if seen < self.dropped_logs:
            return _dropped_marker(self.dropped_logs - seen), self.dropped_logs
        index = seen - self.dropped_logs + (1 if self.dropped_logs else 0)
        return (self.logs[index], seen + 1) if index < len(self.logs) else (None, seen)

    def lines_since(self, seen: int) -> tuple[list[str], int]:
        """All lines after the first `seen` ones, as next_line gives them, and the new `seen`."""
        lines = []
        while (step := self.next_line(seen))[0] is not None:
            line, seen = step
            lines.append(line)
        return lines, seen

    def notify(self) -> None:
        for viewer in self.viewers:
            viewer.set()


def _dropped_marker(count: int) -> str:
    return f"[... {count} earlier lines dropped ...]"


class RunService:
    def __init__(self, registry: ToolRegistry, workspace_dir: str | Path = DEFAULT_WORKSPACE_DIR) -> None:
        self._registry = registry
        self._workspace_dir = workspace_dir
        self._runs: dict[str, RunState] = {}

    def list_tools(self) -> list[dict]:
        return self._registry.list_tools()

    def user_only_params(self, tool_id: str) -> set[str]:
        adapter = self._registry.get(tool_id)
        return user_only_params(adapter.params_model) if adapter else set()

    def get_run(self, run_id: str) -> RunState | None:
        return self._runs.get(run_id)

    def start_run(self, tool_id: str, params: dict | None = None) -> RunState:
        adapter = self._registry.get(tool_id)
        if not adapter:
            raise KeyError(f"Unknown tool: {tool_id}")

        validated = adapter.params_model.model_validate(params or {}).model_dump()
        heavy = getattr(adapter, "heavy", False)
        open_runs = sum(r.heavy == heavy and not r.ended.is_set() for r in self._runs.values())
        if open_runs >= (MAX_HEAVY_RUNS if heavy else MAX_LIGHT_RUNS):
            what = "simulations, compiles and formal checks" if heavy else "lint and generator runs"
            raise TooManyRuns(
                f"Nothing was started: {open_runs} {what} are already running or waiting on this "
                "server. Try again when one of them has ended."
            )
        run_id = uuid.uuid4().hex[:8]
        run = RunState(run_id=run_id, tool_id=tool_id, heavy=heavy)
        self._runs[run_id] = run
        run.task = asyncio.create_task(self._run_contained(run, validated), name=f"run-{run_id}")
        # Not at the end of the task's own code: a task cancelled before its first step never
        # runs any, and would count as open for ever.
        run.task.add_done_callback(lambda task: self._finish(run, task))
        return run

    def _finish(self, run: RunState, task: asyncio.Task) -> None:
        if run.result is None:
            run.result = self._failed(
                run, run.stopped or "Run cancelled" if task.cancelled() else "Tool finished without producing a result"
            )
        run.started.set()
        run.ended.set()
        run.notify()
        run.result_bytes = len(json.dumps(run.result.model_dump(), default=str))
        self._runs[run.run_id] = self._runs.pop(run.run_id)  # in the order they ended
        self._prune_runs()

    def _prune_runs(self) -> None:
        """Drop the runs that ended first, beyond MAX_STORED_RUNS or while all of them take
        more than MAX_STORED_BYTES; never one in progress."""
        finished = [r for r in self._runs.values() if r.ended.is_set()]
        stored = sum(r.log_bytes + r.result_bytes for r in finished)
        for i, run in enumerate(finished):
            if len(finished) - i <= MAX_STORED_RUNS and stored <= MAX_STORED_BYTES:
                break
            stored -= run.log_bytes + run.result_bytes
            del self._runs[run.run_id]

    @staticmethod
    def _append_log(run: RunState, line: str) -> None:
        """Append a log line, cut at MAX_LINE_CHARS (its tool may have cut it before). Keeps the
        last MAX_LOG_LINES lines, or fewer if they exceed MAX_LOG_BYTES, behind one marker line."""
        if len(line) > MAX_LINE_CHARS:
            line = f"{line[:MAX_LINE_CHARS]} [... at least {len(line) - MAX_LINE_CHARS} more characters]"
        run.logs.append(line)
        run.log_bytes += sys.getsizeof(line)
        marker = 1 if run.dropped_logs else 0
        if len(run.logs) - marker <= MAX_LOG_LINES + _LOG_SLACK and run.log_bytes <= MAX_LOG_BYTES:
            return
        body = run.logs[marker:]
        drop = max(0, len(body) - MAX_LOG_LINES)
        run.log_bytes -= sum(map(sys.getsizeof, body[:drop]))
        while run.log_bytes > MAX_LOG_BYTES * 3 // 4:  # again in a batch
            run.log_bytes -= sys.getsizeof(body[drop])
            drop += 1
        run.dropped_logs += drop
        run.logs[:] = [_dropped_marker(run.dropped_logs), *body[drop:]]

    def cancel_run(self, run_id: str, why: str = "Run cancelled", by_user: bool = False) -> asyncio.Task | None:
        """Cancel a run; its subprocess groups are killed as the task unwinds. why becomes the
        summary of its result.

        Returns the task (await it to wait for the kill to finish), or None if the run is
        unknown or already finished.
        """
        run = self._runs.get(run_id)
        if run is None or run.task is None or run.task.done():
            return None
        if not run.stopped:  # once: a second cancel would cut the first one's clean-up short
            run.stopped, run.stopped_by_user = why, by_user
            run.task.cancel()
        return run.task

    def stop_run(self, run_id: str) -> bool:
        """The user stops a run, their own or one of the agent. False if it had ended before."""
        run = self._runs.get(run_id)
        if run is None or run.result is not None:  # with a result, it only cleans up
            return False
        why = "Stopped by the user before it ended, so this says nothing about the design."
        return self.cancel_run(run_id, why, by_user=True) is not None

    async def _run_contained(self, run: RunState, params: dict) -> None:
        # Every process the adapter spawns via sandbox.spawn_contained during this task is
        # registered with the scope, and its process group is killed when the run ends or
        # is cancelled (timeout, client gone), so no simulation outlives its run.
        async with process_scope():
            await self._execute_run(run, params)

    def _failed(self, run: RunState, summary: str) -> ToolRunResult:
        adapter = self._registry.get(run.tool_id)
        assert adapter is not None
        return ToolRunResult(
            run_id=run.run_id,
            tool_id=run.tool_id,
            capability=adapter.capability,
            status="failed",
            summary=summary[:MAX_LINE_CHARS],
        )

    async def _execute_run(self, run: RunState, params: dict) -> None:
        """Run the tool to its end. _finish does the rest, also for a run that is cancelled."""
        adapter = self._registry.get(run.tool_id)
        assert adapter is not None
        if not run.heavy:
            run.started.set()
        elif before := sum(r.heavy and not r.ended.is_set()
                           for r in itertools.takewhile(lambda r: r is not run, self._runs.values())):
            self._append_log(run, f"Waiting: {before} other simulation(s), compile(s) or formal check(s) "
                             "are before this one on this server, and one runs at a time.")
            run.notify()
        limit = asyncio.create_task(self._limit_time(run, adapter))
        try:
            async for item in adapter.run(run.run_id, self._workspace_dir, params):
                run.started.set()
                if isinstance(item, str):
                    self._append_log(run, item)
                else:
                    run.result = item
                run.notify()
        except Exception as exc:  # noqa: BLE001 - surface any adapter crash in the run instead of losing the run
            self._append_log(run, f"[INTERNAL ERROR] {exc}")
            if run.result is None:
                run.result = self._failed(run, f"Internal error: {exc}")
            run.notify()
        finally:
            limit.cancel()

    async def _limit_time(self, run: RunState, adapter: ToolAdapter) -> None:
        await run.started.wait()  # the wait for the slot does not count
        await asyncio.sleep(adapter.time_limit_s)
        self.cancel_run(run.run_id, self.too_slow(run, adapter.time_limit_s))

    def too_slow(self, run: RunState, seconds: float) -> str:
        """The summary of a run that was stopped after this time."""
        adapter = self._registry.get(run.tool_id)
        hint = f" {adapter.time_limit_hint}" if adapter and adapter.time_limit_hint else ""
        return f"Stopped: it did not finish within {seconds:g} s.{hint}"
