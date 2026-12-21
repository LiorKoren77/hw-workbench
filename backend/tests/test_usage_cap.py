import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.agent import agent_controller, usage_cap
from app.agent.usage_cap import DailyCap
from app.main import app as main_app


class _Clock:
    def __init__(self, day: date) -> None:
        self.day = day

    def __call__(self) -> date:
        return self.day


def test_no_limit_by_default(monkeypatch):
    monkeypatch.delenv(usage_cap.LIMIT_ENV, raising=False)
    cap = DailyCap()
    assert all(cap.try_acquire() for _ in range(1000))


@pytest.mark.parametrize("value", ["", "0", "-5", "abc"])
def test_empty_zero_negative_or_invalid_means_no_limit(monkeypatch, value):
    monkeypatch.setenv(usage_cap.LIMIT_ENV, value)
    assert usage_cap.daily_limit() == 0
    cap = DailyCap()
    assert all(cap.try_acquire() for _ in range(50))


def test_limit_refuses_without_counting_and_resets_next_utc_day(monkeypatch):
    monkeypatch.setenv(usage_cap.LIMIT_ENV, "2")
    clock = _Clock(date(2026, 12, 21))
    cap = DailyCap(today=clock)
    assert cap.try_acquire() and cap.try_acquire()
    assert not cap.try_acquire()
    assert cap.used_today() == 2
    clock.day = date(2026, 12, 22)
    assert cap.used_today() == 0
    assert cap.try_acquire()


def _events(text: str) -> list[dict]:
    return [json.loads(line[len("data: "):]) for line in text.splitlines() if line.startswith("data: ")]


def test_chat_endpoint_answers_with_an_error_event_when_the_limit_is_reached(monkeypatch):
    monkeypatch.setenv(usage_cap.LIMIT_ENV, "1")
    monkeypatch.setattr(agent_controller, "daily_cap", DailyCap())
    calls = []

    async def fake_turn(messages, **_kwargs):
        calls.append(messages)
        yield {"type": "message", "text": "hello"}

    monkeypatch.setattr(agent_controller, "run_agent_turn", fake_turn)
    body = {"messages": [{"role": "user", "content": "hi"}]}

    with TestClient(main_app) as client:
        first = client.post("/api/agent/chat", json=body)
        second = client.post("/api/agent/chat", json=body)

    assert first.status_code == 200
    assert _events(first.text) == [{"type": "message", "text": "hello"}]
    assert second.status_code == 200
    [event] = _events(second.text)
    assert event["type"] == "error"
    assert "daily limit of 1" in event["error"]
    assert len(calls) == 1, "the agent must not run once the limit is reached"
