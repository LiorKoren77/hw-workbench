import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect
from pydantic import BaseModel

from app.api import controller
from app.models import ToolCapability, ToolRunResult
from app.services import run_service as run_service_module
from app.services.run_service import RunService

GOOD = "http://localhost:5173"


class Params(BaseModel):
    n: int = 0


class FakeAdapter:
    capability = ToolCapability.SIMULATOR
    params_model = Params
    time_limit_s, time_limit_hint = 295.0, ""

    def __init__(self, tool_id, mode):
        self.tool_id = tool_id
        self.mode = mode

    async def run(self, run_id, workspace, params):
        yield "line 1"
        await asyncio.sleep(0.05)
        yield "line 2"
        if self.mode == "raise":
            raise RuntimeError("boom")
        if self.mode == "noresult":
            return
        if self.mode == "hang":
            await asyncio.sleep(60)
        yield ToolRunResult(run_id=run_id, tool_id=self.tool_id, capability=self.capability,
                            status="passed", summary="ok")


class FakeRegistry:
    def __init__(self):
        self.adapters = {m: FakeAdapter(m, m) for m in ("ok", "raise", "noresult", "hang")}

    def get(self, tool_id):
        return self.adapters.get(tool_id)

    def list_tools(self):
        return []


@pytest.fixture
def client(monkeypatch):
    svc = RunService(FakeRegistry(), workspace_dir=".")
    monkeypatch.setattr(controller, "run_service", svc)
    app = FastAPI()
    app.include_router(controller.router)
    with TestClient(app) as c:
        c.svc = svc
        yield c


def start(client, tool):
    r = client.post("/api/runs", json={"tool_id": tool, "params": {}}, headers={"Origin": GOOD})
    assert r.status_code == 200, r.text
    return r.json()["run_id"]


def collect(client, run_id):
    events = []
    with client.websocket_connect(f"/ws/runs/{run_id}", headers={"Origin": GOOD}) as ws:
        while True:
            try:
                events.append(ws.receive_json())
            except WebSocketDisconnect:
                break
            if events[-1]["type"] == "result":
                break
    return events


def wait_done(client, run_id, timeout=5):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if client.get(f"/api/runs/{run_id}").json()["result"] is not None:
            return
        time.sleep(0.02)
    raise AssertionError("run never produced a result")


def lines(events):
    return [e["line"] for e in events if e["type"] == "log"]


def test_normal_run_live_stream_exactly_once(client):
    rid = start(client, "ok")
    ev = collect(client, rid)
    assert lines(ev) == ["line 1", "line 2"]
    assert ev[-1]["type"] == "result" and ev[-1]["data"]["status"] == "passed"
    assert sum(e["type"] == "result" for e in ev) == 1


def test_late_subscriber_after_finish(client):
    rid = start(client, "ok")
    wait_done(client, rid)
    ev = collect(client, rid)
    assert lines(ev) == ["line 1", "line 2"]
    assert ev[-1]["data"]["status"] == "passed"


def test_adapter_raises_gives_failed_result_live_and_late(client):
    rid = start(client, "raise")
    live = collect(client, rid)
    assert live[-1]["type"] == "result"
    assert live[-1]["data"]["status"] == "failed"
    assert any("boom" in line for line in lines(live))
    wait_done(client, rid)
    late = collect(client, rid)
    assert late[-1]["data"]["status"] == "failed"
    assert lines(late) == lines(live)
    run = client.svc.get_run(rid)
    assert run.result.capability == ToolCapability.SIMULATOR


def test_adapter_ends_without_result(client):
    rid = start(client, "noresult")
    wait_done(client, rid)
    ev = collect(client, rid)
    assert ev[-1]["data"]["status"] == "failed"
    assert "without" in ev[-1]["data"]["summary"]
    assert lines(ev) == ["line 1", "line 2"]


def test_cancelled_run_gets_failed_result(client):
    rid = start(client, "hang")
    run = client.svc.get_run(rid)
    # cancel from inside the app's loop, through the public API
    async def cancel():
        assert client.svc.cancel_run(rid) is not None
    client.portal.call(cancel)
    wait_done(client, rid)
    assert run.result.status == "failed" and "cancel" in run.result.summary.lower()
    ev = collect(client, rid)
    assert ev[-1]["data"]["status"] == "failed"


def test_ws_disallowed_origin_rejected(client):
    rid = start(client, "ok")
    with pytest.raises(WebSocketDisconnect) as ei, client.websocket_connect(
        f"/ws/runs/{rid}", headers={"Origin": "http://evil.example"}
    ):
        pass
    assert ei.value.code == 1008


def test_post_runs_rejects_text_plain_and_foreign_origin(client):
    r = client.post("/api/runs", content='{"tool_id":"ok","params":{}}', headers={"Content-Type": "text/plain"})
    assert r.status_code == 415
    r = client.post("/api/runs", json={"tool_id": "ok"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/runs", json={"tool_id": "ok"}, headers={"Origin": GOOD})
    assert r.status_code == 200


def test_post_runs_invalid_params_is_422(client):
    r = client.post("/api/runs", json={"tool_id": "ok", "params": {"n": "abc"}}, headers={"Origin": GOOD})
    assert r.status_code == 422
    r = client.post("/api/runs", json={"tool_id": "nope"}, headers={"Origin": GOOD})
    assert r.status_code == 404


def test_a_run_can_be_loaded_a_part_at_a_time(client, monkeypatch):
    """For a page without a live connection. It gets each line once, as over the WebSocket."""
    rid = start(client, "ok")
    wait_done(client, rid)

    def since(n):
        body = client.get(f"/api/runs/{rid}?since={n}").json()
        return body["logs"], body["seen"]

    assert asyncio.iscoroutinefunction(controller.get_run)  # in a thread, the log could change meanwhile
    assert client.get(f"/api/runs/{rid}").json()["logs"] == ["line 1", "line 2"]
    assert since(0) == (["line 1", "line 2"], 2)
    assert since(1) == (["line 2"], 2)
    assert since(2) == ([], 2)
    assert since(99) == ([], 99)
    assert client.get(f"/api/runs/{rid}?since=-1").status_code == 422

    # Lines that were dropped before the page had them are one marker line.
    monkeypatch.setattr(run_service_module, "MAX_LOG_LINES", 3)
    monkeypatch.setattr(run_service_module, "_LOG_SLACK", 0)
    run = client.svc.get_run(rid)
    for n in range(3, 9):
        client.svc._append_log(run, f"line {n}")
    assert since(2) == (["[... 3 earlier lines dropped ...]", "line 6", "line 7", "line 8"], 8)
    assert since(6) == (["line 7", "line 8"], 8)
    assert since(0) == (run.logs, 8)
