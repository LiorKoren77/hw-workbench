"""OpenAI (or OpenAI-compatible) session. Credentials: OPENAI_API_KEY (and optional OPENAI_BASE_URL)."""

import json
from typing import Any

from app.agent.providers.base import (
    LLMSession,
    StepResponse,
    ToolCall,
    ToolResults,
    parse_json_args,
)
from app.agent.specs import ToolSpec


class OpenAISession(LLMSession):
    def __init__(self, model: str, system_prompt: str, messages: list[dict], tools: list[ToolSpec]):
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI()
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
        msg = resp.choices[0].message
        self._messages.append(msg.model_dump(exclude_none=True))

        calls = [
            ToolCall(call_id=tc.id, name=tc.function.name, args=parse_json_args(tc.function.arguments))
            for tc in (msg.tool_calls or [])
        ]
        return StepResponse(text=msg.content or "", tool_calls=calls)

    def add_tool_results(self, results: ToolResults) -> None:
        for tc, res in results:
            self._messages.append({"role": "tool", "tool_call_id": tc.call_id, "content": json.dumps(res)})
