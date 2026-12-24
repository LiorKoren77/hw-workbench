"""Request bodies: how much the server reads, and what a chat request costs to check."""

import asyncio
import tracemalloc

import pytest
from fastapi.testclient import TestClient

from app.agent import agent_controller
from app.agent.usage_cap import DailyCap
from app.main import MAX_BODY_BYTES, app

KB = 1000
CHAT = "/api/agent/chat"


def _scope(path: str, *headers: tuple[bytes, bytes]) -> dict:
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"localhost"), (b"content-type", b"application/json"), *headers],
        "client": ("127.0.0.1", 1), "server": ("localhost", 8000),
    }


def _post_in_parts(path: str, parts: int, with_length: bool) -> tuple[int, int]:
    """POST `parts` parts of 100 KB without the client library, which would send them all.

    Returns (status, parts the app asked for).
    """
    taken, sent = 0, []

    async def receive():
        nonlocal taken
        taken += 1
        return {"type": "http.request", "body": b" " * (100 * KB), "more_body": taken < parts}

    async def send(message):
        sent.append(message)

    length = [(b"content-length", str(parts * 100 * KB).encode())] if with_length else []
    asyncio.run(app(_scope(path, *length), receive, send))
    return sent[0]["status"], taken


@pytest.mark.parametrize(("path", "limit"), [("/api/runs", MAX_BODY_BYTES), (CHAT, agent_controller.MAX_CHAT_BODY_BYTES)])
def test_a_body_over_the_limit_is_refused_without_reading_it_all(path, limit):
    parts = limit // (100 * KB) + 20
    assert _post_in_parts(path, parts, with_length=True) == (413, 0)
    status, taken = _post_in_parts(path, parts, with_length=False)
    assert status == 413 and taken == limit // (100 * KB) + 1


@pytest.fixture
def seen_by_the_agent(monkeypatch):
    """The messages of every agent turn; the turn itself is a fake."""
    seen = []

    async def turn(messages, **_):
        seen.append(messages)
        yield {"type": "message", "text": "ok"}

    monkeypatch.setattr(agent_controller, "run_agent_turn", turn)
    monkeypatch.setattr(agent_controller, "daily_cap", DailyCap())
    return seen


def test_a_long_chat_fits(seen_by_the_agent):
    turns = [{"role": r, "content": "é" * 4000} for _ in range(99) for r in ("user", "assistant")]  # 1.6 MB
    res = TestClient(app).post(CHAT, json={"messages": [*turns, {"role": "user", "content": "last one"}]})
    assert res.status_code == 200 and '"text": "ok"' in res.text
    assert seen_by_the_agent[0][-1] == {"role": "user", "content": "last one"}


@pytest.mark.parametrize(
    ("body", "where"),
    [
        ('{"messages": []}', ["messages"]),
        ('{"messages": [{"role": "system", "content": "x"}]}', ["messages", 0, "role"]),
        ('{"messages": [{"role": "user", "content": "x"}], "provider": "other"}', ["provider"]),
        ('{"messages": [', []),
        ("", []),
    ],
)
def test_a_wrong_chat_request_is_answered_with_the_reason(seen_by_the_agent, body, where):
    res = TestClient(app).post(CHAT, content=body, headers={"content-type": "application/json"})
    assert res.status_code == 422
    assert [(e["loc"], bool(e["msg"])) for e in res.json()["detail"]] == [(where, True)]
    assert seen_by_the_agent == []


@pytest.mark.parametrize(
    "body",
    [
        b'{"messages": [{"role": "user", "content": [' + b"[]," * 167_000 + b"[]]}]}",
        b'{"messages": [' + b"{}," * 167_000 + b"{}]}",
    ],
    ids=["one message", "many messages"],
)
def test_wrong_chat_requests_at_the_same_time_do_not_add_up(seen_by_the_agent, body):
    """Half a megabyte of empty lists is 167,000 Python objects, about 11 MB, for as long as they live."""
    status, answered = [], []

    async def post():
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                status.append(message["status"])
            else:
                answered.append(len(message.get("body", b"")))

        await app(_scope(CHAT), receive, send)

    async def post_many():
        await asyncio.gather(*[post() for _ in range(12)])

    tracemalloc.start()
    try:
        asyncio.run(post_many())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert status == [422] * 12 and max(answered) < 1000
    assert peak < 40_000_000, f"{peak // 1_000_000} MB for 12 requests of 0.5 MB"


def test_a_client_that_leaves_during_the_upload_is_no_server_error(seen_by_the_agent):
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(app(_scope(CHAT), receive, send))
    assert sent[0]["status"] == 400 and seen_by_the_agent == []
