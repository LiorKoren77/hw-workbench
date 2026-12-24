"""The agent's tool list and the dispatcher that runs its tool calls.

The agent can call exactly the tools in ``allowed_tool_names``: the workspace tools in
``workspace_tools`` plus the EDA adapters in ``policy.AGENT_EDA_TOOLS`` that are enabled
in tools.yaml. Any other name is refused before anything runs.
"""

import asyncio
import json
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
# Of one tool result, as JSON. The model gets it again in every later step of the request.
MAX_RESULT_CHARS = 30_000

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
    """Run one tool call from the model. Errors come back as {"ok": False, ...} so it can
    self-correct. A long result is shortened (fit_result)."""
    return fit_result(await _call_tool(name, args, allowed, run_service, workspace_service, on_run_started))


def fit_result(result: dict[str, Any]) -> dict[str, Any]:
    """result, shortened until it has at most MAX_RESULT_CHARS as JSON: lists to their first
    entries and texts to their first characters (of the log, the last). "shortened" says what."""
    if len(json.dumps(result)) <= MAX_RESULT_CHARS:
        return result
    for items, chars in ((500, 12000), (200, 8000), (100, 4000), (50, 2000), (20, 1000), (10, 300), (3, 100)):
        cut: dict[str, str] = {}
        shorter = {k: _shorten(v, k, items, chars, cut) for k, v in result.items()}
        shorter["shortened"] = "This result was too long. " + "; ".join(f"{k}: {v}" for k, v in list(cut.items())[:20])
        if len(json.dumps(shorter)) <= MAX_RESULT_CHARS:
            break
    return shorter


def _shorten(value: Any, name: str, items: int, chars: int, cut: dict[str, str]) -> Any:
    if isinstance(value, str) and len(value) > chars:
        cut[name] = f"cut to {chars} characters"
        return "[...] " + value[-chars:] if name == "log_tail" else value[:chars] + " [...]"
    if isinstance(value, dict):
        if len(value) > items:
            cut[name] = f"the first {items} of {len(value)}"
        return {k: _shorten(v, str(k), items, chars, cut) for k, v in list(value.items())[:items]}
    if isinstance(value, list | tuple):
        if len(value) > items:
            cut[name] = f"the first {items} of {len(value)}"
        return [_shorten(v, name, items, chars, cut) for v in value[:items]]
    return value


async def _call_tool(
    name: str,
    args: dict[str, Any],
    allowed: frozenset[str],
    run_service: RunService,
    workspace_service: WorkspaceService,
    on_run_started: RunStarted | None,
) -> dict[str, Any]:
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
    try:
        if on_run_started:
            await on_run_started(run.run_id, name)
        async with asyncio.timeout(EDA_TIMEOUT_SEC):
            await run.ended.wait()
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
    return _format_run_output(run)


async def _stop_run(run_service: RunService, run: RunState) -> None:
    """Cancel the run and wait (bounded) until its process groups are dead."""
    task = run_service.cancel_run(run.run_id)
    if task is not None:
        await asyncio.wait({task}, timeout=STOP_WAIT_SEC)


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

    # Errors first, so they are what is left when the result is too long.
    found = sorted(result.diagnostics, key=lambda d: d.severity != "error")
    diagnostics = [d.model_dump() for d in found]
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
