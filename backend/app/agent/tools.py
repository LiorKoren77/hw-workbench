"""The agent's tool list and the dispatcher that runs its tool calls.

The agent can call exactly the tools in ``allowed_tool_names``: the workspace tools in
``workspace_tools`` plus the EDA adapters in ``policy.AGENT_EDA_TOOLS`` that are enabled
in tools.yaml. Any other name is refused before anything runs.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import ValidationError

from app.agent.policy import AGENT_EDA_TOOLS, PolicyError
from app.agent.specs import ToolSpec, clean_schema
from app.agent.workspace_tools import WORKSPACE_TOOLS
from app.models import ToolRunResult
from app.registry import ToolRegistry
from app.services.run_service import RunService, RunState
from app.services.sandbox import SandboxError
from app.services.workspace_service import WorkspaceService

EDA_TIMEOUT_SEC = 300.0
STOP_WAIT_SEC = 10.0  # how long to wait for a timed-out run to be killed
MAX_LOG_CHARS = 12000

RunStarted = Callable[[str, str], Awaitable[None]]


# ---------------- tool list ----------------

def _eda_tool_specs(registry: ToolRegistry) -> list[ToolSpec]:
    specs: list[ToolSpec] = []
    for meta in registry.list_tools():
        tool_id = meta["tool_id"]
        adapter = registry.get(tool_id)
        if tool_id not in AGENT_EDA_TOOLS or adapter is None:
            continue
        desc = meta.get("description") or getattr(adapter, "description", None) or f"Run {tool_id} hardware tool."
        specs.append(ToolSpec(tool_id, desc, clean_schema(adapter.params_schema())))
    return specs


def build_tool_specs(registry: ToolRegistry) -> list[ToolSpec]:
    """Every tool offered to the LLM: allowed EDA adapters, then workspace tools."""
    return _eda_tool_specs(registry) + [tool.spec(name) for name, tool in WORKSPACE_TOOLS.items()]


def allowed_tool_names(specs: list[ToolSpec]) -> frozenset[str]:
    return frozenset(spec.name for spec in specs)


# ---------------- dispatch ----------------

async def dispatch_tool(
    name: str,
    args: dict[str, Any],
    *,
    allowed: frozenset[str],
    run_service: RunService,
    workspace_service: WorkspaceService,
    on_run_started: RunStarted | None = None,
) -> dict[str, Any]:
    """Run one tool call from the model. Errors come back as {"ok": False, ...} so it can self-correct."""
    if name not in allowed:
        return {"ok": False, "error": f"Tool '{name}' is not available. Available tools: {', '.join(sorted(allowed))}"}
    if not isinstance(args, dict):
        return {"ok": False, "error": "Tool arguments must be a JSON object."}
    try:
        if name in WORKSPACE_TOOLS:
            return WORKSPACE_TOOLS[name].call(args, workspace_service)
        return await _run_eda_tool(name, args, run_service, on_run_started)
    except ValidationError as exc:
        return {"ok": False, "error": "Validation failed", "details": exc.errors(include_url=False, include_context=False)}
    except (PolicyError, SandboxError) as exc:
        return {"ok": False, "error": f"Refused: {exc}"}
    except TimeoutError:
        return {"ok": False, "error": f"Tool '{name}' timed out after {EDA_TIMEOUT_SEC}s"}
    except Exception as exc:  # noqa: BLE001 - errors go back to the model as a tool result so it can self-correct
        return {"ok": False, "error": str(exc)}


async def _run_eda_tool(
    name: str,
    args: dict[str, Any],
    run_service: RunService,
    on_run_started: RunStarted | None,
) -> dict[str, Any]:
    """Start an EDA adapter run and wait for it to finish."""
    run = run_service.start_run(name, args)
    # Subscribe before yielding to the event loop so the end-of-run marker cannot be missed.
    queue: asyncio.Queue = asyncio.Queue()
    run.subscribers.add(queue)
    try:
        if on_run_started:
            await on_run_started(run.run_id, name)
        await _wait_for_run_end(queue)
    except TimeoutError:
        await _stop_run(run_service, run)
        return {
            "ok": False,
            "run_id": run.run_id,
            "status": "failed",
            "error": f"Tool '{name}' did not finish within {EDA_TIMEOUT_SEC:g}s; the run and its "
            "processes were killed. Check for a test that never ends (e.g. a loop with no exit "
            "condition) or a missing timeout in the testbench.",
            "log_tail": "\n".join(run.logs)[-MAX_LOG_CHARS:],
        }
    except asyncio.CancelledError:
        # The agent itself was cancelled (e.g. the client went away): do not leave the run behind.
        run_service.cancel_run(run.run_id)
        raise
    finally:
        run.subscribers.discard(queue)
    return _format_run_output(run)


async def _stop_run(run_service: RunService, run: RunState) -> None:
    """Cancel the run and wait (bounded) until its process groups are dead."""
    task = run_service.cancel_run(run.run_id)
    if task is not None:
        await asyncio.wait({task}, timeout=STOP_WAIT_SEC)


async def _wait_for_run_end(queue: asyncio.Queue) -> None:
    async with asyncio.timeout(EDA_TIMEOUT_SEC):
        while await queue.get() is not None:
            pass


def _format_run_output(run: RunState) -> dict[str, Any]:
    log_tail = "\n".join(run.logs)[-MAX_LOG_CHARS:]
    result: ToolRunResult | None = run.result
    if result is None:
        return {
            "ok": False,
            "run_id": run.run_id,
            "status": "failed",
            "error": "Tool exited without producing a ToolRunResult.",
            "log_tail": log_tail,
        }

    diagnostics = [d.model_dump() if hasattr(d, "model_dump") else d for d in result.diagnostics]
    payload: dict[str, Any] = {
        "ok": result.status == "passed",
        "run_id": result.run_id,
        "tool_id": result.tool_id,
        "capability": str(result.capability),
        "status": result.status,
        "summary": result.summary,
        "diagnostics": diagnostics,
        "artifacts": result.artifacts,
        "metadata": result.metadata,
    }
    if (result.status != "passed" or not diagnostics) and run.logs:
        payload["log_tail"] = log_tail
    return payload
