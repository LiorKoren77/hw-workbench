from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.api import controller
from app.main import app as main_app
from app.main import mount_frontend
from app.models import ToolCapability, ToolRunResult
from app.services.run_service import RunService


def test_health_endpoint():
    with TestClient(main_app) as client:
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}


def test_mount_frontend_serves_assets_spa_fallback_and_preserves_api(tmp_path):
    (tmp_path / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log('ok');", encoding="utf-8")

    test_app = FastAPI()

    @test_app.get("/api/health")
    def health():
        return {"status": "ok"}

    assert mount_frontend(test_app, tmp_path) is True

    with TestClient(test_app) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/docs").status_code == 200
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/").text == "<html>SPA</html>"
        assert client.get("/assets/app.js").text == "console.log('ok');"
        assert client.get("/some/client/route").text == "<html>SPA</html>"
        assert client.get("/api/nonexistent").status_code == 404
        assert client.get("/ws/nonexistent").status_code == 404


def test_a_new_build_is_seen_at_the_next_visit(tmp_path):
    (tmp_path / "assets").mkdir()
    for name in ("index.html", "favicon.svg", "assets/app-1a2b.js"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    test_app = FastAPI()
    mount_frontend(test_app, tmp_path)

    with TestClient(test_app) as client:
        for path in ("/", "/index.html", "/some/client/route", "/favicon.svg"):
            assert client.get(path).headers["cache-control"] == "no-cache", path
        assert "immutable" in client.get("/assets/app-1a2b.js").headers["cache-control"]
        # A script of the build before: the page must not come in its place, with status 200.
        for path in ("/assets/app-0000.js", "//assets/app-0000.js", "//api/nonexistent", "/%00", "/assets/%00.js"):
            assert client.get(f"http://testserver{path}").status_code == 404, path


def test_no_answer_can_be_shown_in_a_frame_of_another_site():
    with TestClient(main_app) as client:
        for path in ("/api/health", "/docs", "/api/nonexistent"):
            headers = client.get(path).headers
            assert headers["content-security-policy"] == "frame-ancestors 'none'", path
            assert headers["x-frame-options"] == "DENY", path


def test_mount_frontend_skips_missing_dir(tmp_path):
    test_app = FastAPI()
    assert mount_frontend(test_app, None) is False
    assert mount_frontend(test_app, tmp_path / "does-not-exist") is False


class _EmptyParams(BaseModel):
    pass


class _QuickAdapter:
    tool_id = "quick"
    capability = ToolCapability.SIMULATOR
    params_model = _EmptyParams
    time_limit_s, time_limit_hint = 295.0, ""

    async def run(self, run_id, workspace, params):
        yield ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="passed",
            summary="ok",
        )


class _QuickRegistry:
    def get(self, tool_id):
        return _QuickAdapter() if tool_id == "quick" else None

    def list_tools(self):
        return []


def test_same_origin_post_and_ws_allowed_direct_and_behind_https_proxy(monkeypatch):
    svc = RunService(_QuickRegistry(), workspace_dir=".")
    monkeypatch.setattr(controller, "run_service", svc)
    test_app = FastAPI()
    test_app.include_router(controller.router)

    with TestClient(test_app) as client:
        # Direct same-origin HTTP (TestClient host is "testserver")
        r = client.post(
            "/api/runs",
            json={"tool_id": "quick"},
            headers={"Origin": "http://testserver"},
        )
        assert r.status_code == 200, r.text
        run_id = r.json()["run_id"]

        with client.websocket_connect(
            f"/ws/runs/{run_id}",
            headers={"Origin": "http://testserver"},
        ) as ws:
            msg = ws.receive_json()
            assert msg["type"] == "result"

        # Behind HTTPS reverse proxy (e.g. Caddy forwarding Host + X-Forwarded-Proto)
        proxy_headers = {
            "Host": "demo.example.com",
            "X-Forwarded-Proto": "https",
            "Origin": "https://demo.example.com",
        }
        r = client.post("/api/runs", json={"tool_id": "quick"}, headers=proxy_headers)
        assert r.status_code == 200, r.text
        run_id_2 = r.json()["run_id"]

        with client.websocket_connect(
            f"/ws/runs/{run_id_2}",
            headers=proxy_headers,
        ) as ws:
            msg = ws.receive_json()
            assert msg["type"] == "result"

        # Scheme mismatch against HTTPS proxy still rejected
        bad_scheme = {
            "Host": "demo.example.com",
            "X-Forwarded-Proto": "https",
            "Origin": "http://demo.example.com",
        }
        r = client.post("/api/runs", json={"tool_id": "quick"}, headers=bad_scheme)
        assert r.status_code == 403
