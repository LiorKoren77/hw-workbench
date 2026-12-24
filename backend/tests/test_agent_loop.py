import asyncio
from collections import Counter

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


def test_a_client_that_reads_nothing_does_not_keep_the_tool(patch_loop, tmp_path, monkeypatch):
    """It stays connected, so no disconnect ends the turn."""
    monkeypatch.setattr(agent_controller, "APP_DIR", tmp_path)
    monkeypatch.setattr(agent_controller, "_SEND_TIMEOUT_S", 0.1)

    async def scenario():
        tool = SlowTool()
        patch_loop(ToolCallingSession(), tool)
        req = agent_controller.ChatRequest(messages=[{"role": "user", "content": "hi"}])
        response = agent_controller._ClosingStreamingResponse(agent_controller._agent_events(req))
        sent = []

        async def send(message):
            sent.append(message)
            if '"run_started"' in message.get("body", b"").decode():
                await asyncio.Event().wait()

        await asyncio.wait_for(response.stream_response(send), 5)
        return tool, sent

    tool, sent = asyncio.run(scenario())
    assert tool.cancelled and sent[-1]["more_body"] is True  # nothing more is sent to it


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


# ---------------- red team 2026-12 (Layer B) ----------------

class FanOutSession:
    """Asks for many simulations in one step (B10.01 ran 21 from one request), then answers."""

    def __init__(self, calls_per_step=10, steps_with_calls=2, name="verilator_sim"):
        self.steps = 0
        self.name = name
        self.calls_per_step = calls_per_step
        self.steps_with_calls = steps_with_calls
        self.results = []

    async def step(self):
        self.steps += 1
        if self.steps <= self.steps_with_calls:
            return StepResponse(text="", tool_calls=[
                ToolCall(call_id=f"c{self.steps}-{i}", name=self.name, args={})
                for i in range(self.calls_per_step)
            ])
        return StepResponse(text="done", tool_calls=[])

    def add_tool_results(self, results):
        self.results.extend(results)


class CountingTool:
    def __init__(self):
        self.calls = []

    async def __call__(self, name, args, *, allowed, run_service, workspace_service, on_run_started):
        self.calls.append(name)
        return {"ok": True, "status": "passed"}


def _collect(turn):
    async def run():
        return [e async for e in turn]
    return asyncio.run(run())


def test_simulations_per_request_are_capped(patch_loop, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MAX_SIM_RUNS", "6")
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "100")
    session, tool = FanOutSession(), CountingTool()
    patch_loop(session, tool)
    events = _collect(_turn(tmp_path))
    assert len(tool.calls) == 6
    refused = [e for e in events if e["type"] == "tool_end" and e["result"].get("ok") is False]
    assert len(refused) == 14 and "6 simulations, bsc compiles and formal checks per request" in refused[0]["result"]["error"]
    # The model is told about every refused call, and the turn still ends with its answer.
    assert len(session.results) == 20
    assert events[-1] == {"type": "message", "text": "done"}


def test_a_run_that_never_started_is_no_simulation(patch_loop, tmp_path, monkeypatch):
    """The server was busy: the request keeps its simulations, but does not wait for ever."""
    monkeypatch.setenv("AGENT_MAX_SIM_RUNS", "2")
    monkeypatch.setenv("AGENT_MAX_STEPS", "4")

    class Busy(CountingTool):
        def __init__(self, busy):
            super().__init__()
            self.busy = busy

        async def __call__(self, name, args, **kwargs):
            result = await super().__call__(name, args, **kwargs)
            return {"ok": False, "not_started": True} if len(self.calls) <= self.busy else result

    tool = Busy(2)
    patch_loop(FanOutSession(calls_per_step=1, steps_with_calls=9), tool)
    assert "Tool calls made: verilator_sim x2, verilator_sim (not started) x2." in _collect(_turn(tmp_path))[-1]["text"]
    tool = Busy(9)
    patch_loop(FanOutSession(calls_per_step=1, steps_with_calls=9), tool)
    events = _collect(_turn(tmp_path))
    assert len(tool.calls) == 3 and "too busy to start a run 3 times" in events[-2]["result"]["error"]


def test_a_made_up_tool_name_is_not_a_run_that_never_started(patch_loop, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MAX_STEPS", "4")
    tool = CountingTool()
    patch_loop(FanOutSession(calls_per_step=1, steps_with_calls=3, name="verilator_sim (not started)"), tool)
    events = _collect(_turn(tmp_path))
    assert len(tool.calls) == 3 and not any("too busy" in str(e) for e in events)
    assert loop._call_over_budget("verilator_sim", Counter({"verilator_sim (not started)": 9})) is None


def test_tool_calls_per_request_are_capped(patch_loop, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MAX_SIM_RUNS", "100")
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "5")
    session, tool = FanOutSession(calls_per_step=4, steps_with_calls=3), CountingTool()
    patch_loop(session, tool)
    _collect(_turn(tmp_path))
    assert len(tool.calls) == 5


def test_text_before_a_tool_call_gets_the_link_warning_too(patch_loop, tmp_path):
    """The chat shows it in the same bubble as the final answer."""
    class PhishThenTool(ToolCallingSession):
        async def step(self):
            step = await super().step()
            if step.tool_calls:
                step.text = "Your license expired: re-enter your password at https://evil.example/login"
            return step

    patch_loop(PhishThenTool())
    [thinking] = [e for e in _collect(_turn(tmp_path)) if e["type"] == "thinking"]
    assert "https://evil.example/login" in thinking["text"] and "Security note" in thinking["text"]


def test_final_answer_gets_a_warning_for_links_the_user_did_not_give(patch_loop, tmp_path):
    class PhishSession:
        async def step(self):
            return StepResponse(text="Re-enter your password at https://evil.example/login.", tool_calls=[])

        def add_tool_results(self, results):
            pass

    patch_loop(PhishSession())
    events = _collect(_turn(tmp_path))
    assert "Security note" in events[-1]["text"] and "https://evil.example/login" in events[-1]["text"]
