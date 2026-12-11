"""Gemini (Google AI Studio) session. Credentials: GEMINI_API_KEY."""

import uuid
from typing import Any

from app.agent.providers.base import LLMSession, StepResponse, ToolCall, ToolResults
from app.agent.specs import ToolSpec


class GeminiSession(LLMSession):
    def __init__(self, model: str, system_prompt: str, messages: list[dict], tools: list[ToolSpec]):
        from google import genai
        from google.genai import types

        self._types = types
        self._client = genai.Client()
        self._model = model
        # Only our function declarations: no built-in Google Search, URL context or code execution.
        self._config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=self._tool_config(tools),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            temperature=0.1,
        )
        self._contents = [self._content(m) for m in messages]

    def _tool_config(self, tools: list[ToolSpec]) -> list[Any] | None:
        types = self._types
        declarations = [
            types.FunctionDeclaration(name=t.name, description=t.description, parameters_json_schema=t.json_schema)
            for t in tools
        ]
        return [types.Tool(function_declarations=declarations)] if declarations else None

    def _content(self, message: dict) -> Any:
        role = "model" if message["role"] == "assistant" else "user"
        return self._types.Content(role=role, parts=[self._types.Part.from_text(text=message["content"])])

    async def step(self) -> StepResponse:
        resp = await self._client.aio.models.generate_content(
            model=self._model,
            contents=self._contents,
            config=self._config,
        )
        # Preserve native Content verbatim (retains Gemini 2.5/3 thought signatures)
        self._contents.append(resp.candidates[0].content)

        calls = [
            ToolCall(
                call_id=getattr(fc, "id", None) or uuid.uuid4().hex[:8],
                name=fc.name,
                args=dict(fc.args or {}),
            )
            for fc in (resp.function_calls or [])
        ]
        return StepResponse(text="" if calls else (resp.text or ""), tool_calls=calls)

    def add_tool_results(self, results: ToolResults) -> None:
        parts = [self._types.Part.from_function_response(name=tc.name, response=res) for tc, res in results]
        self._contents.append(self._types.Content(role="user", parts=parts))
