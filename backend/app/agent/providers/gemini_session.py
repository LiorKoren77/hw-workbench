"""Gemini (Google AI Studio) session. Credentials: GEMINI_API_KEY."""

import uuid
from typing import Any, Literal

from app.agent.providers.base import (
    LLMSession,
    ProviderError,
    StepResponse,
    ToolCall,
    ToolResults,
    llm_timeout_seconds,
)
from app.agent.specs import ToolSpec


class GeminiSession(LLMSession):
    def __init__(self, model: str, system_prompt: str, messages: list[dict], tools: list[ToolSpec]):
        from google import genai
        from google.genai import types

        self._types = types
        # google-genai takes the HTTP timeout in milliseconds.
        self._client = genai.Client(http_options=types.HttpOptions(timeout=int(llm_timeout_seconds() * 1000)))
        self._model = model
        # Only our function declarations: no built-in Google Search, URL context or code execution.
        # No temperature: Google advises against setting it from Gemini 3 on.
        self._config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=self._tool_config(tools),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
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
        content = _first_content(resp)
        finish_reason = resp.candidates[0].finish_reason
        ended_early = _ended_early(finish_reason)
        calls = [
            ToolCall(
                call_id=getattr(fc, "id", None) or uuid.uuid4().hex[:8],
                name=fc.name,
                args=dict(fc.args or {}),
                cut=ended_early is not None and fc is content.parts[-1].function_call,
            )
            for fc in (resp.function_calls or [])
        ]
        text = ""
        if not calls:
            if content is not None and _name(finish_reason) not in _NOT_USABLE:
                text = _with_stop_notice(finish_reason, resp.text or "")
            if not text.strip():
                return StepResponse("", [])
        # Preserve native Content verbatim (retains the thought signatures)
        self._contents.append(content)
        return StepResponse(text, calls, ended_early)

    def add_tool_results(self, results: ToolResults) -> None:
        # Gemini matches a result to its call by the id. An id made up in step() stays here.
        given = {part.function_call.id for part in self._contents[-1].parts if part.function_call}
        parts = [
            self._types.Part.from_function_response(
                name=tc.name, response=res, id=tc.call_id if tc.call_id in given else None
            )
            for tc, res in results
        ]
        self._contents.append(self._types.Content(role="user", parts=parts))

    def add_user_text(self, text: str) -> None:
        self._contents.append(self._content({"role": "user", "content": text}))


# Finish reasons of a reply whose tool call Gemini could not read itself. It is often right the
# next time.
_NOT_USABLE = ("MALFORMED_FUNCTION_CALL", "MALFORMED_RESPONSE", "UNEXPECTED_TOOL_CALL")


def _name(value: Any) -> str:
    """Enum or plain value as a readable name."""
    return str(getattr(value, "name", value))


def _finished(finish_reason: Any) -> bool:
    return finish_reason is None or _name(finish_reason) in ("STOP", "FINISH_REASON_UNSPECIFIED")


def _ended_early(finish_reason: Any) -> Literal["length", "stopped"] | None:
    if _finished(finish_reason):
        return None
    return "length" if _name(finish_reason) == "MAX_TOKENS" else "stopped"


def _with_stop_notice(finish_reason: Any, text: str) -> str:
    """Tell the user when Gemini stopped for a reason other than finishing normally."""
    ended_early = _ended_early(finish_reason)
    if ended_early == "length":
        return (text + "\n\n[Response cut off at the token limit.]").strip()
    if ended_early:
        return (text + f"\n\n[Gemini stopped before the end of this answer ({_name(finish_reason)}).]").strip()
    return text


def _first_content(resp: Any) -> Any:
    """The first candidate's content, None if it is empty and asking again can help; a clear
    ProviderError when Gemini will not answer (e.g. a safety block)."""
    candidates = resp.candidates or []
    if not candidates:
        feedback = getattr(resp, "prompt_feedback", None)
        block = getattr(feedback, "block_reason", None) if feedback else None
        reason = f" (blocked: {_name(block)})" if block else ""
        raise ProviderError(f"Gemini returned no response candidates{reason}.")
    candidate = candidates[0]
    content = candidate.content
    if content is None or not content.parts:
        finish = candidate.finish_reason
        if _finished(finish) or _name(finish) in _NOT_USABLE:
            return None
        raise ProviderError(f"Gemini returned an empty response (finish reason: {_name(finish)}).")
    return content
