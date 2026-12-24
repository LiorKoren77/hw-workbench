"""Provider sessions against fake clients: no network calls."""

import asyncio
import sys
from types import SimpleNamespace as NS

import pytest

from app.agent import agent_controller, loop
from app.agent.providers import DEFAULT_MODELS, ProviderError, create_llm_session
from app.agent.providers.anthropic_session import MAX_TOKENS, AnthropicSession
from app.agent.providers.base import LLMSession
from app.agent.providers.gemini_session import GeminiSession
from app.agent.providers.openai_session import OpenAISession
from app.agent.specs import ToolSpec
from app.agent.workspace_tools import WORKSPACE_TOOLS, WRITE_PART_CHARS
from app.registry import ToolRegistry
from app.services.workspace_service import WorkspaceService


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


def _claude(*replies):
    session = object.__new__(AnthropicSession)
    left = list(replies)

    async def create(**_):
        return left.pop(0)

    session._client = NS(messages=NS(create=create))
    session._model, session._system, session._effort = "claude-test", "system", "medium"
    session._tools, session._messages = [], []
    return session


def _claude_reply(stop_reason, *blocks):
    return NS(content=list(blocks), stop_reason=stop_reason, stop_details=None)


def _claude_call(call_id, **args):
    return NS(type="tool_use", id=call_id, name="write_file", input=args)


@pytest.mark.parametrize(("reason", "ended"), [
    ("tool_use", None), ("end_turn", None),
    ("max_tokens", "length"), ("model_context_window_exceeded", "context"), ("refusal", "stopped"),
])
def test_claude_call_at_the_end_of_a_cut_reply_is_marked(reason, ended):
    step = asyncio.run(_claude(_claude_reply(reason, _claude_call("a"), _claude_call("b"))).step())
    assert ([c.cut for c in step.tool_calls], step.ended_early) == ([False, ended is not None], ended)
    # Cut in the text after a call: the call itself is whole.
    step = asyncio.run(_claude(_claude_reply(reason, _claude_call("a"), NS(type="text", text="Now I"))).step())
    assert [c.cut for c in step.tool_calls] == [False]


@pytest.mark.parametrize(("reason", "ended"), [
    ("tool_calls", None), ("stop", None), ("length", "length"), ("content_filter", "stopped"),
])
def test_openai_call_at_the_end_of_a_cut_reply_is_marked(reason, ended):
    calls = [NS(id=i, function=NS(name="write_file", arguments=a)) for i, a in (("a", "{}"), ("b", '{"path": "x'))]
    choice = NS(message=FakeOpenAIMessage(tool_calls=calls), finish_reason=reason)
    step = asyncio.run(_openai(NS(choices=[choice])).step())
    assert [(c.args, c.cut) for c in step.tool_calls] == [({}, False), (None, ended is not None)]
    assert step.ended_early == ended


@pytest.mark.parametrize(("reason", "ended"), [
    (None, None), ("STOP", None), ("FINISH_REASON_UNSPECIFIED", None), ("MAX_TOKENS", "length"), ("SAFETY", "stopped"),
])
def test_gemini_call_at_the_end_of_a_cut_reply_is_marked(reason, ended):
    from google.genai import types

    def reply(*parts):
        content = types.Content(role="model", parts=list(parts))
        return types.GenerateContentResponse(candidates=[types.Candidate(content=content, finish_reason=reason)])

    a, b = (types.Part(function_call=types.FunctionCall(name="write_file", args={"path": n})) for n in "ab")
    step = asyncio.run(_gemini(reply(a, b)).step())
    assert ([c.cut for c in step.tool_calls], step.ended_early) == ([False, ended is not None], ended)
    step = asyncio.run(_gemini(reply(a, types.Part(text="Now I"))).step())
    assert [c.cut for c in step.tool_calls] == [False]


OLD_TOP = "module top;\n  assign a = 1;\n  assign b = 2;\nendmodule\n"


def _turn_with_a_cut_write(monkeypatch, tmp_path, reason):
    """A turn whose first reply ends with reason inside its second call. (session, events)"""
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/top.sv").write_text(OLD_TOP)
    whole = _claude_call("t1", path="rtl/new.sv", content="module new_one;\nendmodule\n")
    cut = _claude_call("t2", path="rtl/top.sv", content="module top;\n  assign a = ")
    session = _claude(_claude_reply(reason, whole, cut), _claude_reply("end_turn", NS(type="text", text="done")))
    monkeypatch.setattr(loop, "create_llm_session", lambda **_: session)

    async def turn():
        registry = ToolRegistry(tmp_path / "tools.yaml")
        return [e async for e in loop.run_agent_turn(
            [{"role": "user", "content": "hi"}], registry=registry, run_service=None,
            workspace_service=WorkspaceService(tmp_path), app_dir=tmp_path,
        )]

    events = asyncio.run(turn())
    assert (tmp_path / "rtl/top.sv").read_text() == OLD_TOP, "half of a file was written over the whole one"
    return session, events


@pytest.mark.parametrize(("reason", "told", "not_told"), [
    ("max_tokens", "Create a long file in parts", "provider stopped"),
    ("refusal", "Do not send the same again", "in parts"),
])
def test_cut_call_is_not_run_and_the_model_is_told_why(monkeypatch, tmp_path, reason, told, not_told):
    session, events = _turn_with_a_cut_write(monkeypatch, tmp_path, reason)
    assert (tmp_path / "rtl/new.sv").is_file()  # the call before it was complete
    assert [e["result"]["ok"] for e in events if e["type"] == "tool_end"] == [True, False]
    assert events[-1] == {"type": "message", "text": "done"}
    first, second = session._messages[-2]["content"]  # every call gets its result
    assert (first["tool_use_id"], first["is_error"]) == ("t1", False)
    assert (second["tool_use_id"], second["is_error"]) == ("t2", True)
    assert told in second["content"] and not_told not in second["content"]


def test_write_file_says_beforehand_how_much_fits_in_a_reply():
    schema = WORKSPACE_TOOLS["write_file"].spec("write_file").json_schema
    advice = schema["properties"]["content"]["description"]
    assert "300 lines (12,000 characters)" in advice and "in parts" in advice
    assert WRITE_PART_CHARS / 3 < MAX_TOKENS / 3  # 3 characters per token; the rest is for thinking


def test_full_context_window_ends_the_turn(monkeypatch, tmp_path):
    """The next request would be larger still: the user hears what was done instead of an API error."""
    session, events = _turn_with_a_cut_write(monkeypatch, tmp_path, "model_context_window_exceeded")
    assert [e["result"]["ok"] for e in events if e["type"] == "tool_end"] == [True, False]
    assert events[-1]["type"] == "message" and "too long for the model" in events[-1]["text"]
    assert "Tool calls made: write_file x1." in events[-1]["text"]
    assert len(session._messages) == 1  # no second request


def test_cut_call_over_the_tool_limit_is_told_the_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "1")
    session, _ = _turn_with_a_cut_write(monkeypatch, tmp_path, "max_tokens")
    assert "reached its limit" in session._messages[-2]["content"][1]["content"]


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
