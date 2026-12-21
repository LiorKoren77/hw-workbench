"""Provider sessions against fake clients: no network calls."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from app.agent import agent_controller, loop
from app.agent.providers import ProviderError
from app.agent.providers.anthropic_session import AnthropicSession
from app.agent.providers.gemini_session import GeminiSession
from app.agent.providers.openai_session import OpenAISession


def _async_returning(value):
    async def call(**_):
        return value

    return call


def _gemini(resp):
    # Built without __init__ so the google-genai SDK is not needed.
    session = object.__new__(GeminiSession)
    session._client = NS(aio=NS(models=NS(generate_content=_async_returning(resp))))
    session._model = "gemini-test"
    session._config = None
    session._contents = []
    return session


def _openai(resp):
    session = object.__new__(OpenAISession)
    session._client = NS(chat=NS(completions=NS(create=_async_returning(resp))))
    session._model = "gpt-test"
    session._tools = []
    session._messages = []
    return session


class FakeOpenAIMessage:
    def __init__(self, content=None, tool_calls=None, refusal=None):
        self.content = content
        self.tool_calls = tool_calls
        self.refusal = refusal

    def model_dump(self, exclude_none=False):
        return {"role": "assistant", "content": self.content}


def test_gemini_no_candidates_raises_clear_error():
    resp = NS(candidates=[], prompt_feedback=NS(block_reason=NS(name="SAFETY")), function_calls=None, text=None)
    session = _gemini(resp)
    with pytest.raises(ProviderError, match=r"no response candidates \(blocked: SAFETY\)"):
        asyncio.run(session.step())
    assert session._contents == []


def test_gemini_none_candidates_raises_clear_error():
    resp = NS(candidates=None, prompt_feedback=None, function_calls=None, text=None)
    with pytest.raises(ProviderError, match="no response candidates"):
        asyncio.run(_gemini(resp).step())


def test_gemini_none_content_raises_clear_error():
    resp = NS(candidates=[NS(content=None, finish_reason="SAFETY")], function_calls=None, text=None)
    session = _gemini(resp)
    with pytest.raises(ProviderError, match=r"empty response \(finish reason: SAFETY\)"):
        asyncio.run(session.step())
    assert session._contents == []


def test_gemini_normal_text_answer():
    content = NS(parts=[NS(text="hello")])
    resp = NS(candidates=[NS(content=content, finish_reason="STOP")], function_calls=None, text="hello")
    session = _gemini(resp)
    step = asyncio.run(session.step())
    assert step.text == "hello" and step.tool_calls == []
    assert session._contents == [content]


def test_openai_empty_choices_raises_clear_error():
    with pytest.raises(ProviderError, match="no choices"):
        asyncio.run(_openai(NS(choices=[])).step())


def test_openai_content_filter_gives_notice():
    choice = NS(message=FakeOpenAIMessage(content=None), finish_reason="content_filter")
    step = asyncio.run(_openai(NS(choices=[choice])).step())
    assert "content filter" in step.text and step.tool_calls == []


def test_openai_refusal_text_is_shown():
    choice = NS(message=FakeOpenAIMessage(refusal="I can't help with that."), finish_reason="stop")
    step = asyncio.run(_openai(NS(choices=[choice])).step())
    assert step.text == "I can't help with that."


def test_provider_error_becomes_error_event(monkeypatch, tmp_path):
    session = _openai(NS(choices=[]))
    monkeypatch.setattr(loop, "create_llm_session", lambda **_: session)
    monkeypatch.setattr(loop, "build_tool_specs", lambda registry: [])
    monkeypatch.setattr(loop, "load_system_prompt", lambda app_dir: "system")
    monkeypatch.setattr(agent_controller, "APP_DIR", tmp_path)

    async def scenario():
        req = agent_controller.ChatRequest(messages=[{"role": "user", "content": "hi"}])
        return [chunk async for chunk in agent_controller._agent_events(req)]

    chunks = asyncio.run(scenario())
    assert len(chunks) == 1
    assert '"type": "error"' in chunks[0] and "no choices" in chunks[0]


def test_anthropic_client_gets_timeout(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("AGENT_LLM_TIMEOUT", "42")
    session = AnthropicSession("claude-test", "system", [], [])
    assert session._client.timeout == 42.0
