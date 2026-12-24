"""Known problems in the agent, the model providers and the runs, not fixed yet.

Each test describes the behaviour we want, so it fails today. It is skipped until its
problem is fixed: remove the skip mark together with the fix. No network and no EDA tool:
the providers get fake clients, the runs fake adapters.
"""

import asyncio
import json
import re
from enum import Enum
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from app.adapters import verilator_sim
from app.adapters.base import EmptyParams
from app.adapters.verilator_sim import VerilatorSimAdapter
from app.agent import agent_controller, loop, tools
from app.agent.providers import (
    DEFAULT_MODELS,
    ProviderError,
    StepResponse,
    ToolCall,
    create_llm_session,
)
from app.agent.providers.anthropic_session import AnthropicSession
from app.agent.providers.gemini_session import GeminiSession
from app.agent.providers.openai_session import OpenAISession
from app.agent.usage_cap import DailyCap
from app.agent.workspace_tools import WORKSPACE_TOOLS
from app.main import app as main_app
from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services.run_service import RunService
from app.services.workspace_service import WorkspaceService

# ---------------- helpers ----------------


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "rtl").mkdir()
    return WorkspaceService(tmp_path)


def _call(ws, name, **args):
    """One workspace tool call, the way the agent loop makes it."""
    return asyncio.run(
        tools.dispatch_tool(
            name, args, allowed=frozenset(WORKSPACE_TOOLS), run_service=None, workspace_service=ws
        )
    )


class _Registry:
    def __init__(self, *adapters):
        self._adapters = {a.tool_id: a for a in adapters}

    def get(self, tool_id):
        return self._adapters.get(tool_id)

    def list_tools(self):
        return []


class _FakeAdapter:
    """Prints lines, then ends with the given diagnostics."""

    tool_id = "verilator_lint"
    capability = ToolCapability.LINTER
    params_model = EmptyParams

    def __init__(self, lines=(), diagnostics=()):
        self.lines, self.diagnostics = lines, list(diagnostics)

    async def run(self, run_id, workspace_dir, params):
        for line in self.lines:
            yield line
        yield ToolRunResult(
            run_id=run_id, tool_id=self.tool_id, capability=self.capability, status="failed",
            summary=f"Lint finished with {len(self.diagnostics)} diagnostic(s) (exit code 1).",
            diagnostics=self.diagnostics,
        )


def _eda_call(adapter, tmp_path):
    service = RunService(_Registry(adapter), workspace_dir=tmp_path)
    return asyncio.run(tools._run_eda_tool(adapter.tool_id, {}, service, None))


def _turn_events(monkeypatch, tmp_path, session, workspace=None):
    """All events of one agent turn with a fake model session."""
    monkeypatch.setattr(loop, "create_llm_session", lambda **_: session)

    async def run():
        turn = loop.run_agent_turn(
            [{"role": "user", "content": "hi"}],
            registry=_Registry(),
            run_service=None,
            workspace_service=workspace or WorkspaceService(tmp_path),
            app_dir=tmp_path,
        )
        return [e async for e in turn]

    return asyncio.run(run())


@pytest.fixture
def chat(monkeypatch):
    """POST /api/agent/chat with a fake agent turn; .seen holds what each turn was given."""
    monkeypatch.delenv("AGENT_DAILY_LIMIT", raising=False)
    monkeypatch.setattr(agent_controller, "daily_cap", DailyCap())
    seen = []

    async def fake_turn(messages, **_kwargs):
        seen.append(messages)
        yield {"type": "message", "text": "ok"}

    monkeypatch.setattr(agent_controller, "run_agent_turn", fake_turn)

    def post(messages):
        return TestClient(main_app).post("/api/agent/chat", json={"messages": messages})

    post.seen = seen
    return post


def _user(text):
    return {"role": "user", "content": text}


def _assistant(text):
    return {"role": "assistant", "content": text}


# ---------------- A3-1: a refused write empties the file ----------------

@pytest.mark.skip(reason="A3-1: not fixed yet")
def test_a3_1_failed_write_keeps_the_old_file(ws):
    path = ws._root / "rtl/top.sv"
    before = "module top;\n// note\nendmodule\n"
    path.write_text(before)
    # Half of an emoji: valid in the JSON of a tool call, not encodable as UTF-8.
    args = json.loads(r'{"path": "rtl/top.sv", "old_text": "// note", "new_text": "// done \ud83d"}')
    result = _call(ws, "edit_file", **args)
    after = path.read_bytes().decode("utf-8")
    assert after == before or (result["ok"] and "// done" in after), (
        f"the edit failed ({result.get('error')}) and left {len(after)} bytes in the file"
    )


# ---------------- A3-2: Gemini cannot be used ----------------

@pytest.mark.skip(reason="A3-2: not fixed yet")
def test_a3_2_every_documented_provider_can_start(monkeypatch):
    for key in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, "test-key")
    for provider in DEFAULT_MODELS:
        try:
            create_llm_session(
                provider=provider, model=None, system_prompt="s", messages=[_user("hi")], tools=[]
            )
        except ProviderError:
            pass  # a message for the user that says what is missing is fine too
        except ImportError as exc:
            pytest.fail(f"provider {provider}: {exc}")


# ---------------- A3-3: tool results without a size limit ----------------

@pytest.mark.skip(reason="A3-3: not fixed yet")
def test_a3_3_many_diagnostics_stay_a_bounded_tool_result(tmp_path):
    diagnostics = [
        Diagnostic(severity="warning", file="rtl/legacy.sv", line=i, message=f"Signal is not used: 'sig_{i}'")
        for i in range(1, 6001)
    ]
    result = _eda_call(_FakeAdapter(diagnostics=diagnostics), tmp_path)
    size = len(json.dumps(result))
    assert size < 100_000, f"one lint result is {size} characters for the model"
    assert "6000" in json.dumps(result)  # how many there were is still said


# ---------------- A3-4: a long chat stops working ----------------

@pytest.mark.skip(reason="A3-4: not fixed yet")
def test_a3_4_long_chat_still_gets_answers(chat):
    # What the browser sends: the whole conversation, every time.
    long_chat = [_user(f"q{i}") if i % 2 == 0 else _assistant(f"a{i}") for i in range(201)]
    after_big_paste = [_user("x" * 100_001), _user("ok, a short question then")]
    status = {
        "201 short messages": chat(long_chat).status_code,
        "a short question after a refused paste": chat(after_big_paste).status_code,
    }
    assert status == dict.fromkeys(status, 200)
    assert len(chat.seen) == 2


# ---------------- A3-5: earlier messages dropped without a word ----------------

@pytest.mark.skip(reason="A3-5: not fixed yet")
def test_a3_5_dropped_history_is_said(chat):
    response = chat([
        _user("The FIFO must be 8 entries deep."),
        _assistant("y" * 45_000),
        _user("Now write it."),
    ])
    assert response.status_code == 200
    given = json.dumps(chat.seen[0])
    told = re.compile(r"earlier|older|previous|dropped|omitted|truncated|left out", re.IGNORECASE)
    assert "8 entries deep" in given or told.search(given) or told.search(response.text), (
        f"the model got only {given[:200]} and nobody was told"
    )


# ---------------- A3-6: an empty reply looks like a finished answer ----------------

class _EmptyAfterTool:
    """Calls a tool, then replies with nothing (documented for Claude after tool results)."""

    def __init__(self):
        self.steps = 0

    async def step(self):
        self.steps += 1
        if self.steps == 1:
            return StepResponse(text="", tool_calls=[ToolCall("c1", "list_files", {})])
        return StepResponse(text="", tool_calls=[])

    def add_tool_results(self, results):
        pass


@pytest.mark.skip(reason="A3-6: not fixed yet")
def test_a3_6_empty_reply_is_not_a_blank_answer(monkeypatch, tmp_path):
    try:
        events = _turn_events(monkeypatch, tmp_path, _EmptyAfterTool())
    except ProviderError:
        return  # shown to the user as an error
    last = events[-1]
    shown = last.get("text") or last.get("error") or ""
    assert shown.strip(), f"the turn ended with {last}: the user sees an empty answer"


# ---------------- A3-7: a cut or blocked answer looks complete ----------------

class _FinishReason(str, Enum):  # like google.genai.types.FinishReason
    MAX_TOKENS = "MAX_TOKENS"
    SAFETY = "SAFETY"


def _gemini_reply(text, finish):
    session = object.__new__(GeminiSession)  # without the google-genai SDK
    reply = NS(
        candidates=[NS(content=NS(parts=[NS(text=text)]), finish_reason=finish)],
        function_calls=None, text=text, prompt_feedback=None,
    )

    async def generate_content(**_):
        return reply

    session._client = NS(aio=NS(models=NS(generate_content=generate_content)))
    session._model, session._config, session._contents = "gemini-test", None, []
    return session


def _claude(monkeypatch, *replies):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    session = AnthropicSession("claude-test", "system", [_user("hi")], [])
    left = list(replies)

    async def create(**_):
        return left.pop(0)

    session._client = NS(messages=NS(create=create))
    return session


@pytest.mark.skip(reason="A3-7: not fixed yet")
def test_a3_7_cut_answers_say_so(monkeypatch):
    part = "The FIFO never overflows, except"
    full_window = NS(
        content=[NS(type="text", text=part)], stop_reason="model_context_window_exceeded", stop_details=None
    )
    sessions = {
        "Gemini, token limit": _gemini_reply(part, _FinishReason.MAX_TOKENS),
        "Gemini, safety stop": _gemini_reply(part, _FinishReason.SAFETY),
        "Claude, context window full": _claude(monkeypatch, full_window),
    }
    unmarked = []
    for case, session in sessions.items():
        try:
            step = asyncio.run(session.step())
        except ProviderError:
            continue  # also visible to the user
        if step.text.strip() == part:
            unmarked.append(case)
    assert unmarked == []


# ---------------- A3-8: a tool call cut at the token limit is run ----------------

@pytest.mark.skip(reason="A3-8: not fixed yet")
def test_a3_8_cut_tool_call_is_not_run(monkeypatch, tmp_path, ws):
    path = ws._root / "rtl/top.sv"
    path.write_text("module top;\n  assign a = 1;\n  assign b = 2;\nendmodule\n")
    before = path.read_text()
    cut = NS(
        content=[NS(type="tool_use", id="t1", name="write_file",
                    input={"path": "rtl/top.sv", "content": "module top;\n  assign a = "})],
        stop_reason="max_tokens", stop_details=None,
    )
    done = NS(content=[NS(type="text", text="done")], stop_reason="end_turn", stop_details=None)
    _turn_events(monkeypatch, tmp_path, _claude(monkeypatch, cut, done, done), ws)
    assert path.read_text() == before, "half of a file was written over the whole one"


# ---------------- A3-9: OpenAI reasoning models refuse the temperature ----------------

@pytest.mark.skip(reason="A3-9: not fixed yet")
def test_a3_9_openai_reasoning_model_can_answer(monkeypatch):
    import httpx2
    import openai

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    refused = httpx2.Response(400, request=httpx2.Request("POST", "http://test/v1/chat/completions"))
    session = OpenAISession("gpt-5-mini", "system", [_user("hi")], [])
    message = NS(content="hello", tool_calls=None, refusal=None,
                 model_dump=lambda **_: {"role": "assistant", "content": "hello"})

    async def create(**kwargs):
        if kwargs.get("temperature", 1) != 1:
            raise openai.BadRequestError(
                "Unsupported value: 'temperature' does not support 0.1 with this model. "
                "Only the default (1) value is supported.",
                response=refused,
                body={"param": "temperature", "code": "unsupported_value"},
            )
        return NS(choices=[NS(message=message, finish_reason="stop")])

    session._client = NS(chat=NS(completions=NS(create=create)))
    try:
        text = asyncio.run(session.step()).text
    except openai.BadRequestError as exc:
        pytest.fail(f"the chat ends with: {exc}")
    assert text == "hello"


# ---------------- A3-10: waiting for another run is reported as a hanging test ----------------

@pytest.mark.skip(reason="A3-10: not fixed yet")
def test_a3_10_waiting_for_another_run_is_not_a_hanging_test(monkeypatch, tmp_path):
    slot = asyncio.Semaphore(1)
    monkeypatch.setattr(verilator_sim, "heavy_tool_slot", slot)
    monkeypatch.setattr(tools, "EDA_TIMEOUT_SEC", 0.3)
    service = RunService(_Registry(VerilatorSimAdapter()), workspace_dir=tmp_path)

    async def scenario():
        async with slot:  # somebody else's simulation
            call = asyncio.create_task(tools._run_eda_tool("verilator_sim", {"tb_dir": "tb"}, service, None))
            await asyncio.sleep(0.8)
        return await asyncio.wait_for(call, 5)

    out = json.dumps(asyncio.run(scenario()))
    # Either the call waited and then ran (and found no Makefile), or it says why it did not run.
    assert "No Makefile" in out or re.search(r"wait|queue|busy|another|did not start", out), out
    assert "never ends" not in out


# ---------------- A3-11: a cut log does not say so ----------------

@pytest.mark.skip(reason="A3-11: not fixed yet")
def test_a3_11_cut_log_is_marked(tmp_path):
    result = _eda_call(_FakeAdapter(lines=[f"check {i}: mismatches 1{i}" for i in range(3000)]), tmp_path)
    log = result["log_tail"]
    assert len(log) < 20_000
    text = json.dumps(result)
    assert re.search(r"\b(cut|truncated|earlier|dropped|omitted|last \d+)\b", text), (
        f"the log starts with {log[:20]!r} and nothing says it is only the end"
    )


# ---------------- A3-12: a small edit rewrites every line ending ----------------

@pytest.mark.skip(reason="A3-12: not fixed yet")
def test_a3_12_edit_keeps_crlf_line_endings(ws):
    path = ws._root / "rtl/top.sv"
    path.write_bytes(b"module top;\r\n// note\r\nendmodule\r\n")
    result = _call(ws, "edit_file", path="rtl/top.sv", old_text="// note", new_text="// done")
    assert result["ok"], result
    assert path.read_bytes() == b"module top;\r\n// done\r\nendmodule\r\n"


# ---------------- A3-13: overlapping matches count as one ----------------

@pytest.mark.skip(reason="A3-13: not fixed yet")
def test_a3_13_overlapping_matches_are_not_unique(ws):
    path = ws._root / "rtl/top.sv"
    before = "a <= 0;\na <= 0;\na <= 0;\n"
    path.write_text(before)
    result = _call(ws, "edit_file", path="rtl/top.sv", old_text="a <= 0;\na <= 0;\n", new_text="a <= 1;\n")
    assert not result["ok"], f"old_text matches at lines 1 and 2; line 1 was changed: {path.read_text()!r}"
    assert path.read_text() == before


# ---------------- A3-14: line numbers differ from the tools' ----------------

@pytest.mark.skip(reason="A3-14: not fixed yet")
def test_a3_14_line_numbers_match_the_tools(ws):
    # A form feed (page break) is common in older sources; no EDA tool counts it as a line end.
    (ws._root / "rtl/top.sv").write_text("// header\n\f\nmodule top;\nendmodule\n")
    result = _call(ws, "read_file", path="rtl/top.sv")
    assert result["total_lines"] == 4
    assert "3: module top;" in result["content"].splitlines()
