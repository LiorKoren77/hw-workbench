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

TEMPERATURE = 0.1
# Models that take only the default temperature: the reasoning models. A model's name does not say
# it (on Azure it is the deployment's), so the first request finds out.
_DEFAULT_TEMPERATURE_ONLY: set[str] = set()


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
        resp = await self._complete()
        if not resp.choices or resp.choices[0].message is None:
            raise ProviderError("The OpenAI API returned no choices; nothing to show for this step.")
        choice = resp.choices[0]
        msg = choice.message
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
        if text.strip() or calls:
            self._messages.append(msg.model_dump(exclude_none=True))
        return StepResponse(_with_stop_notice(choice.finish_reason, text), calls, ended_early)

    async def _complete(self) -> Any:
        from openai import BadRequestError

        request = {"model": self._model, "messages": self._messages, "tools": self._tools or None}
        if self._model not in _DEFAULT_TEMPERATURE_ONLY:
            try:
                return await self._client.chat.completions.create(**request, temperature=TEMPERATURE)
            except BadRequestError as exc:
                if exc.param != "temperature" and "'temperature'" not in str(exc):
                    raise
                _DEFAULT_TEMPERATURE_ONLY.add(self._model)
        return await self._client.chat.completions.create(**request)

    def add_tool_results(self, results: ToolResults) -> None:
        for tc, res in results:
            self._messages.append({"role": "tool", "tool_call_id": tc.call_id, "content": json.dumps(res)})

    def add_user_text(self, text: str) -> None:
        self._messages.append({"role": "user", "content": text})


def _with_stop_notice(finish_reason: str | None, text: str) -> str:
    """Tell the user when the model stopped for a reason other than finishing normally."""
    if finish_reason == "content_filter":
        return (text + "\n\n[Response withheld by the provider's content filter.]").strip()
    if finish_reason == "length":
        return (text + "\n\n[Response cut off at the token limit.]").strip()
    return text
