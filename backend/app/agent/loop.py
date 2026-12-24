import asyncio
import os
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from typing import Any

from app.agent.output_check import flag_foreign_links
from app.agent.providers import (
    LLMSession,
    ProviderError,
    StepResponse,
    ToolCall,
    create_llm_session,
    llm_timeout_seconds,
)
from app.agent.skills import skills_index
from app.agent.tools import allowed_tool_names, build_tool_specs, dispatch_tool
from app.registry import ToolRegistry
from app.services.run_service import RunService
from app.services.workspace_service import WorkspaceService

DEFAULT_MAX_STEPS = 40
# One model step may ask for several tools at once, so the step limit alone does not bound
# the work of a request (red team 2026-12: one request ran 21 simulations). These do.
DEFAULT_MAX_TOOL_CALLS = 60
DEFAULT_MAX_SIM_RUNS = 12
SIM_TOOLS = frozenset({"bsc_compile", "formal_check", "verilator_sim"})
# A call whose run never started, because the server was busy, is a tool call but no simulation.
# Each can wait for minutes, so only this many.
MAX_NOT_STARTED = 3

# The calls made in a request: by the tool's name, or (name, "not started"). Not one string for
# that: the model chooses the names, so it could be the name of a call too.
type ToolCounts = Counter[str | tuple[str, str]]


def _not_started(name: str) -> tuple[str, str]:
    return name, "not started"


def _env_positive_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _resolve_max_steps(max_steps: int | None) -> int:
    """Explicit argument, else AGENT_MAX_STEPS, else DEFAULT_MAX_STEPS."""
    if max_steps is not None:
        return max_steps
    return _env_positive_int("AGENT_MAX_STEPS", DEFAULT_MAX_STEPS)


def _call_over_budget(name: str, tools_used: ToolCounts) -> str | None:
    """Why this tool call is over the per-request budget, or None. tools_used counts calls
    already made in this request, this one excluded."""
    max_calls = _env_positive_int("AGENT_MAX_TOOL_CALLS", DEFAULT_MAX_TOOL_CALLS)
    if sum(tools_used.values()) >= max_calls:
        return f"at most {max_calls} tool calls per request"
    max_sims = _env_positive_int("AGENT_MAX_SIM_RUNS", DEFAULT_MAX_SIM_RUNS)
    if name in SIM_TOOLS and sum(tools_used[t] for t in SIM_TOOLS) >= max_sims:
        return f"at most {max_sims} simulations, bsc compiles and formal checks per request"
    if name in SIM_TOOLS and sum(tools_used[_not_started(t)] for t in SIM_TOOLS) >= MAX_NOT_STARTED:
        return f"the server was too busy to start a run {MAX_NOT_STARTED} times"
    return None


def _step_limit_message(max_steps: int, tools_used: ToolCounts) -> str:
    """Explain why the turn stopped and what had been done, so the user can decide how to continue."""
    return (
        f"Stopped after reaching the {max_steps}-step safety limit before finishing.\n"
        f"Tool calls made: {_calls_made(tools_used)}.\n"
        "Files already edited stay changed. Tool results from this turn are not kept, so ask me to "
        "continue with a short note of where to resume (or raise AGENT_MAX_STEPS)."
    )


def _context_full_message(tools_used: ToolCounts) -> str:
    return (
        "Stopped before finishing: this chat has become too long for the model.\n"
        f"Tool calls made: {_calls_made(tools_used)}.\n"
        "Files already edited stay changed. Start a new chat with a short note of where to resume."
    )


def _no_reply_message(tools_used: ToolCounts) -> str:
    return (
        "Stopped before finishing: the model sent no usable reply, also after it was asked again.\n"
        f"Tool calls made: {_calls_made(tools_used)}.\n"
        "Files already edited stay changed. Ask me to continue, with a short note of where to resume."
    )


def _calls_made(tools_used: ToolCounts) -> str:
    return ", ".join(
        f"{call if isinstance(call, str) else f'{call[0]} ({call[1]})'} x{count}"
        for call, count in tools_used.most_common() if count
    ) or "none"


def _run_started_callback(queue: asyncio.Queue[dict[str, Any]], step: int):
    """Build a callback that reports a started run to the event queue for this step."""

    async def _on_run_started(run_id: str, tool_id: str) -> None:
        await queue.put({
            "type": "run_started",
            "step": step,
            "tool": tool_id,
            "run_id": run_id,
        })

    return _on_run_started


def load_system_prompt(app_dir: Path) -> str:
    prompt_path = app_dir / "agent" / "prompt.md"
    prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else (
        "You are an RTL Hardware Design & Verification Agent. "
        "Inspect workspace files first, then run soc_generator, verilator_lint, and verilator_sim (bsc_compile first for a .bs design; formal_check for assertions)."
    )
    # Only skill names + descriptions go in the prompt; the model fetches a skill with load_skill.
    index = skills_index(app_dir / "skills")
    return f"{prompt}\n\n{index}" if index else prompt


async def _stream_tool_call(
    tc: ToolCall,
    step: int,
    *,
    allowed: frozenset[str],
    run_service: RunService,
    workspace_service: WorkspaceService,
) -> AsyncGenerator[dict[str, Any], None]:
    """Run one tool call, yielding run_started as soon as an EDA run begins, then tool_end."""
    run_events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    task = asyncio.create_task(
        dispatch_tool(
            tc.name,
            tc.args,
            allowed=allowed,
            run_service=run_service,
            workspace_service=workspace_service,
            on_run_started=_run_started_callback(run_events, step),
        )
    )
    try:
        # Poll so the UI can attach its live log viewer while the tool is still running.
        while not task.done():
            await asyncio.wait([task], timeout=0.05)
            while not run_events.empty():
                yield run_events.get_nowait()
        result = task.result()
    finally:
        # Cancelled or closed early (the chat client went away): stop the tool too. Cancelling the
        # dispatch task makes _run_eda_tool cancel its run, which kills the simulator.
        await _cancel_and_wait(task)

    yield {"type": "tool_end", "step": step, "tool": tc.name, "result": result}


async def _cancel_and_wait(task: asyncio.Task[Any]) -> None:
    """Cancel task if still running and wait for it, without swallowing our own cancellation."""
    if task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise  # we are being cancelled ourselves, not just seeing the task's cancellation
    except Exception:  # noqa: BLE001, S110 - the result is unwanted; the tool reports its own failures
        pass


# Why a call whose arguments may be incomplete was not run (ToolCall.cut), by how the reply ended.
CUT_CALL = {
    "length": "your reply reached its length limit inside this call, so its arguments may be incomplete. "
    "This call changed nothing. Send it again with less in one reply. Create a long file in parts, one in "
    "each reply: write_file with the first whole modules or functions, then edit_file to add the next ones.",
    "context": "this chat no longer fits the model, so the call's arguments may be incomplete. This call "
    "changed nothing.",
    "stopped": "the provider stopped your reply inside this call (a refusal or a filter), so its arguments "
    "may be incomplete. This call changed nothing. Do not send the same again: go on without it, or tell "
    "the user what you could not do.",
}


# Sent to the model, once, after a reply without text and tool calls. Claude sends one now and then,
# mostly after tool results; Gemini also when it could not read its own tool call.
CONTINUE = (
    "Please continue: your last reply was empty, or its tool call could not be read. "
    "If you are done, give your answer now."
)


async def _step_with_deadline(session: LLMSession, timeout_s: float) -> StepResponse:
    """One model step, bounded so a stalled provider cannot hang the chat."""
    try:
        async with asyncio.timeout(timeout_s):
            return await session.step()
    except TimeoutError as exc:
        raise ProviderError(
            f"The model did not answer within {timeout_s:g} s; try again (or raise AGENT_LLM_TIMEOUT)."
        ) from exc


async def run_agent_turn(
    messages: list[dict[str, str]],
    *,
    registry: ToolRegistry,
    run_service: RunService,
    workspace_service: WorkspaceService,
    app_dir: Path,
    provider: str | None = None,
    model: str | None = None,
    max_steps: int | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Run the model until it answers without calling tools, or the step limit is reached."""
    max_steps = _resolve_max_steps(max_steps)
    tools_used: ToolCounts = Counter()
    tool_specs = build_tool_specs(registry)
    allowed = allowed_tool_names(tool_specs)

    session = create_llm_session(
        provider=provider,
        model=model,
        system_prompt=load_system_prompt(app_dir),
        messages=messages,
        tools=tool_specs,
    )

    step_timeout = llm_timeout_seconds()
    asked_again = False
    for step_idx in range(1, max_steps + 1):
        step_resp = await _step_with_deadline(session, step_timeout)

        text = flag_foreign_links(step_resp.text, messages)

        if not step_resp.tool_calls:
            if step_resp.ended_early == "context":
                text = f"{text}\n\n{_context_full_message(tools_used)}".strip()
            if not text.strip():
                if not asked_again:
                    asked_again = True
                    session.add_user_text(CONTINUE)
                    continue
                text = _no_reply_message(tools_used)
            yield {"type": "message", "text": text}
            return
        asked_again = False

        # Optional intermediate reasoning text (common with Claude / OpenAI)
        if text.strip():
            yield {"type": "thinking", "step": step_idx, "text": text}

        completed_calls: list[tuple[ToolCall, dict[str, Any]]] = []
        for tc in step_resp.tool_calls:
            yield {"type": "tool_start", "step": step_idx, "tool": tc.name, "args": tc.args}
            not_run = None
            if over := _call_over_budget(tc.name, tools_used):
                not_run = (f"this request has reached its limit ({over}). Stop calling "
                           "tools, report what you have so far, and tell the user they can ask you to continue.")
            elif tc.cut:
                not_run = CUT_CALL[step_resp.ended_early or "length"]
            if not_run:
                result = {"ok": False, "error": f"Not run: {not_run}"}
                yield {"type": "tool_end", "step": step_idx, "tool": tc.name, "result": result}
                completed_calls.append((tc, result))
                continue
            tools_used[tc.name] += 1
            # aclosing: if this generator is closed mid-tool, close the inner one now (its finally
            # cancels the tool) instead of leaving it to garbage collection.
            async with aclosing(
                _stream_tool_call(
                    tc, step_idx, allowed=allowed, run_service=run_service, workspace_service=workspace_service
                )
            ) as tool_events:
                async for event in tool_events:
                    yield event
                    if event["type"] == "tool_end":
                        completed_calls.append((tc, event["result"]))
                        if event["result"].get("not_started"):
                            tools_used[tc.name] -= 1
                            tools_used[_not_started(tc.name)] += 1

        if step_resp.ended_early == "context":  # the next request would be larger still
            yield {"type": "message", "text": _context_full_message(tools_used)}
            return
        session.add_tool_results(completed_calls)

    yield {"type": "message", "text": _step_limit_message(max_steps, tools_used)}
