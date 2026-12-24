import asyncio
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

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
MAX_STORED_LOG_BYTES = 40_000_000  # of all ended runs together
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
    ended: asyncio.Event = field(default_factory=asyncio.Event)  # after the result and the last line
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

    def get_run(self, run_id: str) -> RunState | None:
        return self._runs.get(run_id)

    def start_run(self, tool_id: str, params: dict | None = None) -> RunState:
        adapter = self._registry.get(tool_id)
        if not adapter:
            raise KeyError(f"Unknown tool: {tool_id}")

        validated = adapter.params_model.model_validate(params or {}).model_dump()
        heavy = getattr(adapter, "heavy", False)
        open_runs = sum(r.heavy == heavy and not self._has_ended(r) for r in self._runs.values())
        if open_runs >= (MAX_HEAVY_RUNS if heavy else MAX_LIGHT_RUNS):
            what = "simulations, compiles and formal checks" if heavy else "lint and generator runs"
            raise TooManyRuns(
                f"Nothing was started: {open_runs} {what} are already running or waiting on this "
                "server. Try again when one of them has ended."
            )
        run_id = uuid.uuid4().hex[:8]
        run = RunState(run_id=run_id, tool_id=tool_id, heavy=heavy)
        self._prune_runs()
        self._runs[run_id] = run
        run.task = asyncio.create_task(self._run_contained(run, validated), name=f"run-{run_id}")
        return run

    @staticmethod
    def _has_ended(run: RunState) -> bool:
        return run.result is not None and (run.task is None or run.task.done())

    def _prune_runs(self) -> None:
        """Drop the oldest finished runs beyond MAX_STORED_RUNS, or while the logs of all of
        them exceed MAX_STORED_LOG_BYTES; never evict in-progress ones."""
        finished = [rid for rid, r in self._runs.items() if self._has_ended(r)]
        stored = sum(self._runs[rid].log_bytes for rid in finished)
        for i, rid in enumerate(finished):
            if len(finished) - i <= MAX_STORED_RUNS and stored <= MAX_STORED_LOG_BYTES:
                break
            stored -= self._runs.pop(rid).log_bytes

    @staticmethod
    def _append_log(run: RunState, line: str) -> None:
        """Append a log line, cut at MAX_LINE_CHARS. Keeps the last MAX_LOG_LINES lines, or
        fewer if they exceed MAX_LOG_BYTES, behind one marker line."""
        if len(line) > MAX_LINE_CHARS:
            line = f"{line[:MAX_LINE_CHARS]} [... {len(line) - MAX_LINE_CHARS} more characters]"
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

    def cancel_run(self, run_id: str) -> asyncio.Task | None:
        """Cancel a run; its subprocess groups are killed as the task unwinds.

        Returns the task (await it to wait for the kill to finish), or None if the run is
        unknown or already finished.
        """
        run = self._runs.get(run_id)
        if run is None or run.task is None or run.task.done():
            return None
        run.task.cancel()
        return run.task

    async def _run_contained(self, run: RunState, params: dict) -> None:
        # Every process the adapter spawns via sandbox.spawn_contained during this task is
        # registered with the scope, and its process group is killed when the run ends or
        # is cancelled (timeout, client gone), so no simulation outlives its run.
        async with process_scope():
            await self._execute_run(run, params)

    async def _execute_run(self, run: RunState, params: dict) -> None:
        adapter = self._registry.get(run.tool_id)
        assert adapter is not None

        def fail(summary: str) -> None:
            run.result = ToolRunResult(
                run_id=run.run_id,
                tool_id=run.tool_id,
                capability=adapter.capability,
                status="failed",
                summary=summary,
            )
            run.notify()

        try:
            async for item in adapter.run(run.run_id, self._workspace_dir, params):
                if isinstance(item, str):
                    self._append_log(run, item)
                else:
                    run.result = item
                run.notify()
            if run.result is None:
                fail("Tool finished without producing a result")
        except asyncio.CancelledError:
            if run.result is None:
                fail("Run cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - surface any adapter crash in the run instead of losing the run
            self._append_log(run, f"[INTERNAL ERROR] {exc}")
            run.notify()
            if run.result is None:
                fail(f"Internal error: {exc}")
        finally:
            run.ended.set()
            run.notify()
