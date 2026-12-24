"""Claude (Anthropic) session. Credentials: ANTHROPIC_API_KEY, or a profile from `ant auth login`."""

import json
import os
from typing import Any

from app.agent.providers.base import (
    LLMSession,
    StepResponse,
    ToolCall,
    ToolResults,
    llm_timeout_seconds,
)
from app.agent.specs import ToolSpec

MAX_TOKENS = 16000
# Stop reasons of a finished reply; any other can leave its last block unfinished
# (StepResponse.ended_early).
_FINISHED = (None, "end_turn", "tool_use", "stop_sequence")
_ENDED_EARLY = {"max_tokens": "length", "model_context_window_exceeded": "context"}


class AnthropicSession(LLMSession):
    def __init__(self, model: str, system_prompt: str, messages: list[dict], tools: list[ToolSpec]):
        from anthropic import AsyncAnthropic

        self._client = AsyncAnthropic(timeout=llm_timeout_seconds())
        self._model = model
        self._system = system_prompt
        # Thinking depth / token spend: low | medium | high | xhigh | max.
        self._effort = os.getenv("AGENT_EFFORT", "medium")
        # Only our client tools: no server tools (web search, web fetch, code execution).
        self._tools = [
            {"name": t.name, "description": t.description, "input_schema": t.json_schema} for t in tools
        ]
        self._messages: list[dict[str, Any]] = [{"role": m["role"], "content": m["content"]} for m in messages]

    async def step(self) -> StepResponse:
        # No temperature: current Claude models reject non-default sampling values.
        resp = await self._client.messages.create(
            model=self._model,
            max_tokens=MAX_TOKENS,
            system=self._system,
            messages=self._messages,
            tools=self._tools,
            output_config={"effort": self._effort},
        )
        ended_early = None if resp.stop_reason in _FINISHED else _ENDED_EARLY.get(resp.stop_reason, "stopped")
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        calls = [
            ToolCall(
                call_id=b.id,
                name=b.name,
                args=b.input if isinstance(b.input, dict) else None,
                cut=ended_early is not None and b is resp.content[-1],
            )
            for b in resp.content
            if b.type == "tool_use"
        ]
        if text.strip() or calls:
            # The full content (including thinking blocks), so the next request replays it unchanged.
            self._messages.append({"role": "assistant", "content": resp.content})
        return StepResponse(_with_stop_notice(resp, text), calls, ended_early)

    def add_tool_results(self, results: ToolResults) -> None:
        self._messages.append({
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tc.call_id,
                    "content": json.dumps(res),
                    "is_error": res.get("ok") is False,
                }
                for tc, res in results
            ],
        })

    def add_user_text(self, text: str) -> None:
        self._messages.append({"role": "user", "content": text})


def _with_stop_notice(resp: Any, text: str) -> str:
    """Tell the user when Claude stopped for a reason other than finishing normally. (A full
    context window is the agent loop's to explain.)"""
    if resp.stop_reason == "refusal":
        details = resp.stop_details
        reason = f" ({details.category})" if details and details.category else ""
        return (text + f"\n\n[Claude declined this request{reason}.]").strip()
    if resp.stop_reason == "max_tokens":
        return (text + "\n\n[Response cut off at the token limit.]").strip()
    if resp.stop_reason not in _FINISHED and resp.stop_reason not in _ENDED_EARLY:
        return (text + f"\n\n[Claude stopped before the end of this answer ({resp.stop_reason}).]").strip()
    return text
