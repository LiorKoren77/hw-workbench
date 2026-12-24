"""Provider sessions against fake clients: no network calls."""

import asyncio
import sys
from types import SimpleNamespace as NS

import pytest

from app.agent import agent_controller, loop
from app.agent.providers import DEFAULT_MODELS, ProviderError, create_llm_session
from app.agent.providers.anthropic_session import AnthropicSession
from app.agent.providers.base import LLMSession
from app.agent.providers.gemini_session import GeminiSession
from app.agent.providers.openai_session import OpenAISession
from app.agent.specs import ToolSpec


def _async_returning(value):
    async def call(**_):
        return value

    return call


def _gemini(resp):
    # Built without __init__, so without a key.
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


def _new_session(provider):
    return create_llm_session(
        provider=provider,
        model=None,
        system_prompt="system",
        messages=[{"role": "user", "content": "hi"}],
        tools=[ToolSpec("read_file", "Read a file.", {"type": "object", "properties": {"path": {"type": "string"}}})],
    )


@pytest.mark.parametrize("provider", DEFAULT_MODELS)
def test_every_provider_starts_with_the_installed_packages(monkeypatch, provider):
    monkeypatch.setenv(f"{provider.upper()}_API_KEY", "test-key")
    assert isinstance(_new_session(provider), LLMSession)


@pytest.mark.parametrize(("provider", "package"), [("gemini", "google"), ("anthropic", "anthropic"), ("openai", "openai")])
def test_missing_package_is_a_clear_error(monkeypatch, provider, package):
    monkeypatch.setitem(sys.modules, package, None)  # what Python does for a package it cannot find
    with pytest.raises(ProviderError, match=rf"{provider} provider cannot start: .*{package}.*uv sync"):
        _new_session(provider)


def test_an_import_error_from_inside_a_package_keeps_its_own_text(monkeypatch):
    """httpx, for one, raises an ImportError for a SOCKS proxy without socksio."""
    import openai

    def refuse(**_):
        raise ImportError("Using SOCKS proxy, but the 'socksio' package is not installed.")

    monkeypatch.setattr(openai, "AsyncOpenAI", refuse)
    with pytest.raises(ProviderError, match="openai provider cannot start: Using SOCKS proxy, but the 'socksio' package is not installed\\. If"):
        _new_session("openai")


def test_gemini_tool_results_carry_the_ids_of_their_calls(monkeypatch):
    """With the SDK's own types. Gemini refuses results whose ids do not match its calls; a
    model that sends no ids gets none back."""
    from google.genai import types

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    session = _new_session("gemini")
    assert session._config.temperature is None
    declared = session._config.tools[0].function_declarations
    assert [d.name for d in declared] == ["read_file"]

    def reply(*ids):
        parts = [types.Part(function_call=types.FunctionCall(id=i, name="read_file", args={"path": "a"})) for i in ids]
        parts.insert(0, types.Part(text="thinking", thought=True))
        return types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(role="model", parts=parts))]
        )

    for ids in (("c1", "c2"), (None, None)):
        session._client = NS(aio=NS(models=NS(generate_content=_async_returning(reply(*ids)))))
        calls = asyncio.run(session.step()).tool_calls
        assert [c.args for c in calls] == [{"path": "a"}] * 2 and len({c.call_id for c in calls}) == 2
        session.add_tool_results([(c, {"ok": True, "n": n}) for n, c in enumerate(calls)])
        sent = [p.function_response for p in session._contents[-1].parts]
        assert [(r.id, r.name, r.response["n"]) for r in sent] == [(ids[0], "read_file", 0), (ids[1], "read_file", 1)]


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
