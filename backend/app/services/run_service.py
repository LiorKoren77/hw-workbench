import asyncio
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from app.models import ToolRunResult
from app.registry import ToolRegistry
from app.services.workspace_service import DEFAULT_WORKSPACE_DIR


@dataclass
class RunState:
    run_id: str
    tool_id: str
    logs: list[str] = field(default_factory=list)
    result: ToolRunResult | None = None
    subscribers: set[asyncio.Queue] = field(default_factory=set)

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
        self._runs[run_id] = run
        asyncio.create_task(self._execute_run(run, validated))
        return run

    async def _execute_run(self, run: RunState, params: dict) -> None:
        adapter = self._registry.get(run.tool_id)
        assert adapter is not None
        try:
            async for item in adapter.run(run.run_id, self._workspace_dir, params):
                if isinstance(item, str):
                    run.logs.append(item)
                    event = {"type": "log", "line": item}
                else:
                    run.result = item
                    event = {"type": "result", "data": item.model_dump()}

                for q in list(run.subscribers):
                    await q.put(event)
        except Exception as exc:  # noqa: BLE001 - surface any adapter crash in the run log instead of losing the run
            err_line = f"[INTERNAL ERROR] {exc}"
            run.logs.append(err_line)
            for q in list(run.subscribers):
                await q.put({"type": "log", "line": err_line})
        finally:
            for q in list(run.subscribers):
                await q.put(None)
