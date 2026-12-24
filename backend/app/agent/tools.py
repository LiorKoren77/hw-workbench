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

from app.adapters.base import user_only_params
from app.agent.policy import AGENT_EDA_TOOLS, PolicyError
from app.agent.specs import ToolSpec, clean_schema
from app.agent.workspace_tools import WORKSPACE_TOOLS
from app.models import ToolRunResult
from app.registry import ToolRegistry
from app.services.run_service import RunService, RunState, TooManyRuns
from app.services.sandbox import SandboxError
from app.services.workspace_service import WorkspaceService

# From when the tool starts to work on the run. Its own limit (ToolAdapter.time_limit_s) comes
# first; this one is for a run that does not end when it is stopped.
EDA_TIMEOUT_SEC = 310.0
EDA_QUEUE_SEC = 300.0  # before that: how long a run may wait for the others on this server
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
        schema = clean_schema(adapter.params_schema())
        hidden = user_only_params(adapter.params_model)
        schema["properties"] = {k: v for k, v in schema["properties"].items() if k not in hidden}
        specs.append(ToolSpec(tool_id, desc, schema))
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
        cut: dict[str, int] = {}
        shorter = {k: _shorten(v, k, items, chars, cut) for k, v in result.items()}
        notes = [f"{path}: " + (f"the first {items} of {n}" if n else f"cut to {chars} characters")
                 for path, n in cut.items()]
        if len(notes) > 20:
            notes[20:] = [f"and {len(notes) - 20} more"]
        shorter["shortened"] = "This result was too long. " + "; ".join(notes)
        if len(json.dumps(shorter)) <= MAX_RESULT_CHARS:
            return shorter
    # Too many levels or names for that: what the model needs to know in any case.
    kept = {k: str(result[k])[:400] for k in ("run_id", "status", "summary", "error", "path") if k in result}
    return {"ok": result.get("ok") is True, **kept,
            "shortened": "This result was too long; only these fields are left of it."}


def _shorten(value: Any, path: str, items: int, chars: int, cut: dict[str, int]) -> Any:
    """value with every list, dict and text in it cut. cut gets the path of each cut one, with
    the length of the (longest) list or dict there, or 0 for a text."""
    if isinstance(value, str) and len(value) > chars:
        cut.setdefault(path, 0)
        return "[...] " + value[-chars:] if path == "log_tail" else value[:chars] + " [...]"
    if isinstance(value, dict | list | tuple) and len(value) > items:
        cut[path] = max(cut.get(path, 0), len(value))
    if isinstance(value, dict):
        return {k: _shorten(v, f"{path}.{k}", items, chars, cut) for k, v in list(value.items())[:items]}
    if isinstance(value, list | tuple):
        return [_shorten(v, f"{path}[]", items, chars, cut) for v in value[:items]]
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
    except TooManyRuns as exc:
        return {"ok": False, "not_started": True, "error": str(exc)}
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
    if refused := sorted(run_service.user_only_params(name) & args.keys()):
        return {"ok": False, "error": f"Refused: only the user can set {', '.join(refused)} (in the Tools "
                "pane, under Params). Fix the cause instead, or tell the user what they can do."}
    run = run_service.start_run(name, args)
    try:
        if on_run_started:
            await on_run_started(run.run_id, name)
        if not await _set_within(run.started, EDA_QUEUE_SEC):
            await _stop_run(run_service, run, "Not started: the server was busy.")
            return {
                "ok": False,
                "not_started": True,
                "run_id": run.run_id,
                "status": "failed",
                "error": f"'{name}' was not started: other simulations, compiles or formal checks kept this "
                f"server busy for {EDA_QUEUE_SEC:g}s. This says nothing about your files: do not change "
                "them for it. Try once more, or tell the user that the server is busy.",
            }
        finished = await _set_within(run.ended, EDA_TIMEOUT_SEC)
    except asyncio.CancelledError:
        # The agent itself was cancelled (e.g. the client went away): do not leave the run behind.
        run_service.cancel_run(run.run_id)
        raise
    if not finished:
        why = run_service.too_slow(run, EDA_TIMEOUT_SEC)
        await _stop_run(run_service, run, why)
        if not run.ended.is_set():
            return {
                "ok": False,
                "run_id": run.run_id,
                "status": "failed",
                "error": f"{run.stopped or why} Its processes have not ended yet, so it still keeps the server busy.",
                "log_tail": _log_tail(run),
            } | _stopped_note(run)
    return _format_run_output(run)


def _stopped_note(run: RunState) -> dict[str, str]:
    if not run.stopped_by_user:
        return {}
    return {"note": "The user stopped this run. Do not start it again unless they ask for it."}


async def _set_within(event: asyncio.Event, seconds: float) -> bool:
    try:
        async with asyncio.timeout(seconds):
            await event.wait()
    except TimeoutError:
        pass
    return event.is_set()


def _log_tail(run: RunState) -> str:
    # The run's own line about the lines it dropped stays the first one.
    left_out = run.logs[:1] if run.dropped_logs else []
    log = "\n".join(run.logs[len(left_out):])
    if (more := len(log) - MAX_LOG_CHARS) > 0:
        left_out = [*left_out, f"[... {more} earlier characters of the log are not shown ...]"]
    return "\n".join([*left_out, log[-MAX_LOG_CHARS:]])


async def _stop_run(run_service: RunService, run: RunState, why: str) -> None:
    """Cancel the run and wait (bounded) until its process groups are dead."""
    run_service.cancel_run(run.run_id, why)
    # Also if it is done: a run that ends just now has its result a moment later.
    await _set_within(run.ended, STOP_WAIT_SEC)


def _format_run_output(run: RunState) -> dict[str, Any]:
    log_tail = _log_tail(run)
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
        "metadata": result.model_dump(mode="json")["metadata"],  # it can hold any type
    }
    if (result.status != "passed" or not diagnostics) and run.logs:
        payload["log_tail"] = log_tail
    return payload | _stopped_note(run)
