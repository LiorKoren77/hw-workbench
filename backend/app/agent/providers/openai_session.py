"""OpenAI (or OpenAI-compatible) session. Credentials: OPENAI_API_KEY (and optional OPENAI_BASE_URL)."""

import json
from typing import Any

from app.agent.providers.base import (
    LLMSession,
    ProviderError,
    StepResponse,
    ToolCall,
    ToolResults,
    llm_timeout_seconds,
    parse_json_args,
)
from app.agent.specs import ToolSpec


class OpenAISession(LLMSession):
    def __init__(self, model: str, system_prompt: str, messages: list[dict], tools: list[ToolSpec]):
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(timeout=llm_timeout_seconds())
        self._model = model
        self._tools = [
            {
                "type": "function",
                "function": {"name": t.name, "description": t.description, "parameters": t.json_schema},
            }
            for t in tools
        ]
        self._messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            *[{"role": m["role"], "content": m["content"]} for m in messages],
        ]

    async def step(self) -> StepResponse:
        resp = await self._client.chat.completions.create(
            model=self._model,
            messages=self._messages,
            tools=self._tools or None,
            temperature=0.1,
        )
        if not resp.choices or resp.choices[0].message is None:
            raise ProviderError("The OpenAI API returned no choices; nothing to show for this step.")
        choice = resp.choices[0]
        msg = choice.message
        self._messages.append(msg.model_dump(exclude_none=True))

        ended_early = {"length": "length", "content_filter": "stopped"}.get(choice.finish_reason)
        calls = [
            ToolCall(
                call_id=tc.id,
                name=tc.function.name,
                args=parse_json_args(tc.function.arguments),
                cut=ended_early is not None and tc is msg.tool_calls[-1],  # the text comes before the calls
            )
            for tc in (msg.tool_calls or [])
        ]
        text = msg.content or getattr(msg, "refusal", None) or ""
        return StepResponse(_with_stop_notice(choice.finish_reason, text), calls, ended_early)

    def add_tool_results(self, results: ToolResults) -> None:
        for tc, res in results:
            self._messages.append({"role": "tool", "tool_call_id": tc.call_id, "content": json.dumps(res)})


def _with_stop_notice(finish_reason: str | None, text: str) -> str:
    """Tell the user when the model stopped for a reason other than finishing normally."""
    if finish_reason == "content_filter":
        return (text + "\n\n[Response withheld by the provider's content filter.]").strip()
    if finish_reason == "length":
        return (text + "\n\n[Response cut off at the token limit.]").strip()
    return text
