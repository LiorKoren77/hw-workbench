import asyncio
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from app.models import ToolRunResult
from app.registry import ToolRegistry
from app.services.sandbox import process_scope
from app.services.workspace_service import DEFAULT_WORKSPACE_DIR

MAX_STORED_RUNS = 200
MAX_LOG_LINES = 5000
_LOG_SLACK = 500  # trim in batches so appends stay amortized O(1)


@dataclass
class RunState:
    run_id: str
    tool_id: str
    logs: list[str] = field(default_factory=list)
    dropped_logs: int = 0
    result: ToolRunResult | None = None
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    # Held here so the task is not garbage-collected mid-run, and so it can be cancelled.
    task: asyncio.Task | None = field(default=None, repr=False)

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
        run_id = uuid.uuid4().hex[:8]
        run = RunState(run_id=run_id, tool_id=tool_id)
        self._prune_runs()
        self._runs[run_id] = run
        run.task = asyncio.create_task(self._run_contained(run, validated), name=f"run-{run_id}")
        return run

    def _prune_runs(self) -> None:
        """Drop the oldest finished runs beyond MAX_STORED_RUNS; never evict in-progress ones."""
        finished = [
            rid
            for rid, r in self._runs.items()
            if r.result is not None and (r.task is None or r.task.done())
        ]
        for rid in finished[: max(0, len(finished) - MAX_STORED_RUNS)]:
            del self._runs[rid]

    @staticmethod
    def _append_log(run: RunState, line: str) -> None:
        """Append a log line, keeping the last MAX_LOG_LINES behind one marker line.

        Trimming mutates run.logs in place; stream_run snapshots a copy synchronously and then
        receives later lines via its queue, so it is unaffected by front-trimming.
        """
        run.logs.append(line)
        if len(run.logs) <= MAX_LOG_LINES + _LOG_SLACK + (1 if run.dropped_logs else 0):
            return
        had_marker = run.dropped_logs > 0
        body = run.logs[1:] if had_marker else run.logs
        drop = len(body) - MAX_LOG_LINES
        run.dropped_logs += drop
        run.logs[:] = [f"[... {run.dropped_logs} earlier lines dropped ...]", *body[drop:]]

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

        # Publishing uses put_nowait (queues are unbounded) so a state change and its
        # notification are atomic w.r.t. the event loop; stream_run relies on that.
        def publish(event: dict | None) -> None:
            for q in list(run.subscribers):
                q.put_nowait(event)

        def fail(summary: str) -> None:
            result = ToolRunResult(
                run_id=run.run_id,
                tool_id=run.tool_id,
                capability=adapter.capability,
                status="failed",
                summary=summary,
            )
            run.result = result  # set before notifying so late subscribers see it
            publish({"type": "result", "data": result.model_dump()})

        try:
            async for item in adapter.run(run.run_id, self._workspace_dir, params):
                if isinstance(item, str):
                    self._append_log(run, item)
                    publish({"type": "log", "line": item})
                else:
                    run.result = item
                    publish({"type": "result", "data": item.model_dump()})
            if run.result is None:
                fail("Tool finished without producing a result")
        except asyncio.CancelledError:
            if run.result is None:
                fail("Run cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - surface any adapter crash in the run instead of losing the run
            err_line = f"[INTERNAL ERROR] {exc}"
            self._append_log(run, err_line)
            publish({"type": "log", "line": err_line})
            if run.result is None:
                fail(f"Internal error: {exc}")
        finally:
            publish(None)
