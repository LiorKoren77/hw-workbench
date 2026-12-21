import asyncio

import pytest

from app.agent import agent_controller, loop
from app.agent.providers import StepResponse, ToolCall


class ToolCallingSession:
    """Fake LLM session: asks for one tool call, then answers."""

    def __init__(self):
        self.steps = 0

    async def step(self):
        self.steps += 1
        if self.steps == 1:
            return StepResponse(text="", tool_calls=[ToolCall(call_id="c1", name="slow_tool", args={})])
        return StepResponse(text="done", tool_calls=[])

    def add_tool_results(self, results):
        pass


class HangingSession:
    async def step(self):
        await asyncio.Event().wait()

    def add_tool_results(self, results):
        pass


class SlowTool:
    """A dispatch_tool stand-in that reports a started run, then waits forever."""

    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = False

    async def __call__(self, name, args, *, allowed, run_service, workspace_service, on_run_started):
        await on_run_started("run-1", name)
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
def patch_loop(monkeypatch, tmp_path):
    def apply(session, tool=None):
        monkeypatch.setattr(loop, "create_llm_session", lambda **_: session)
        monkeypatch.setattr(loop, "build_tool_specs", lambda registry: [])
        monkeypatch.setattr(loop, "allowed_tool_names", lambda specs: frozenset({"slow_tool"}))
        monkeypatch.setattr(loop, "load_system_prompt", lambda app_dir: "system")
        if tool is not None:
            monkeypatch.setattr(loop, "dispatch_tool", tool)

    return apply


def _turn(tmp_path):
    return loop.run_agent_turn(
        [{"role": "user", "content": "hi"}],
        registry=None,
        run_service=None,
        workspace_service=None,
        app_dir=tmp_path,
    )


def test_closing_turn_mid_tool_cancels_the_tool(patch_loop, tmp_path):
    async def scenario():
        tool = SlowTool()
        patch_loop(ToolCallingSession(), tool)
        turn = _turn(tmp_path)
        assert (await anext(turn))["type"] == "tool_start"
        assert (await anext(turn))["type"] == "run_started"  # the tool is now running
        await turn.aclose()
        return tool

    tool = asyncio.run(scenario())
    assert tool.cancelled


def test_cancelling_consumer_mid_tool_cancels_the_tool_and_propagates(patch_loop, tmp_path):
    async def scenario():
        tool = SlowTool()
        patch_loop(ToolCallingSession(), tool)
        turn = _turn(tmp_path)

        async def consume():
            async for _ in turn:
                pass

        consumer = asyncio.create_task(consume())
        await asyncio.wait_for(tool.started.wait(), 5)
        await asyncio.sleep(0.1)  # consumer is now waiting on the tool, not paused at a yield
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        return tool, consumer

    tool, consumer = asyncio.run(scenario())
    assert tool.cancelled
    assert consumer.cancelled()


def test_closing_sse_stream_mid_tool_cancels_the_tool(patch_loop, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_controller, "APP_DIR", tmp_path)

    async def scenario():
        tool = SlowTool()
        patch_loop(ToolCallingSession(), tool)
        stream = agent_controller._agent_events(
            agent_controller.ChatRequest(messages=[{"role": "user", "content": "hi"}])
        )
        assert '"tool_start"' in await anext(stream)
        assert '"run_started"' in await anext(stream)
        await stream.aclose()
        return tool

    assert asyncio.run(scenario()).cancelled


def test_response_closes_stream_when_send_fails_mid_tool(patch_loop, tmp_path, monkeypatch):
    """The client is gone while the stream is paused at a yield: the response itself closes it."""
    monkeypatch.setattr(agent_controller, "APP_DIR", tmp_path)

    async def scenario():
        tool = SlowTool()
        patch_loop(ToolCallingSession(), tool)
        req = agent_controller.ChatRequest(messages=[{"role": "user", "content": "hi"}])
        response = agent_controller._ClosingStreamingResponse(agent_controller._agent_events(req))
        sent = []

        async def send(message):
            if '"run_started"' in message.get("body", b"").decode():
                raise OSError("client disconnected")
            sent.append(message)

        with pytest.raises(OSError):
            await response.stream_response(send)
        return tool

    assert asyncio.run(scenario()).cancelled


def test_tool_result_still_reported_when_tool_finishes(patch_loop, tmp_path):
    async def quick_tool(name, args, **_):
        return {"ok": True}

    async def scenario():
        patch_loop(ToolCallingSession(), quick_tool)
        return [event async for event in _turn(tmp_path)]

    events = asyncio.run(scenario())
    assert [e["type"] for e in events] == ["tool_start", "tool_end", "message"]
    assert events[1]["result"] == {"ok": True}


def test_hanging_provider_step_times_out_with_error_event(patch_loop, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_LLM_TIMEOUT", "0.05")
    monkeypatch.setattr(agent_controller, "APP_DIR", tmp_path)
    patch_loop(HangingSession())

    async def scenario():
        req = agent_controller.ChatRequest(messages=[{"role": "user", "content": "hi"}])
        return [chunk async for chunk in agent_controller._agent_events(req)]

    chunks = asyncio.run(asyncio.wait_for(scenario(), 5))
    assert len(chunks) == 1
    assert '"type": "error"' in chunks[0]
    assert "did not answer within 0.05 s" in chunks[0]


def test_llm_timeout_env(monkeypatch):
    from app.agent.providers import llm_timeout_seconds

    monkeypatch.delenv("AGENT_LLM_TIMEOUT", raising=False)
    assert llm_timeout_seconds() == 300.0
    monkeypatch.setenv("AGENT_LLM_TIMEOUT", "42")
    assert llm_timeout_seconds() == 42.0
    for bad in ("nope", "0", "-3"):
        monkeypatch.setenv("AGENT_LLM_TIMEOUT", bad)
        assert llm_timeout_seconds() == 300.0
