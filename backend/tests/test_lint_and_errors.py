import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters import verilator_lint
from app.adapters.verilator_lint import VerilatorLintAdapter
from app.api import workspace_controller
from app.models import ToolRunResult
from app.services.verilator_reports import _parse_lcov_info
from app.services.workspace_service import WorkspaceService


def run_lint(ws, params):
    async def go():
        return [x async for x in VerilatorLintAdapter().run("r1", str(ws), params)]

    out = asyncio.run(go())
    return out, [x for x in out if isinstance(x, ToolRunResult)][-1]


class _Out:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class FakeProc:
    returncode = 0
    stdout = _Out()

    async def wait(self):
        return 0


def test_missing_listed_file_fails_without_spawning(tmp_path, monkeypatch):
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "a.sv").write_text("module a; endmodule\n")
    called = []

    async def fake_spawn(cmd, **kw):
        called.append(cmd)
        return FakeProc()

    monkeypatch.setattr(verilator_lint, "spawn_contained", fake_spawn)
    _, res = run_lint(tmp_path, {"files": ["rtl/a.sv", "rtl/typo.sv"]})
    assert res.status == "failed"
    assert "rtl/typo.sv" in res.summary
    assert called == []


def test_lint_uses_workspace_cwd_and_relative_paths(tmp_path, monkeypatch):
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "a.sv").write_text("module a; endmodule\n")
    seen = {}

    async def fake_spawn(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return FakeProc()

    monkeypatch.setattr(verilator_lint, "spawn_contained", fake_spawn)
    _, res = run_lint(tmp_path, {})
    assert seen["kw"]["cwd"] == str(tmp_path.resolve())
    assert res.metadata["files"] == ["rtl/a.sv"]
    assert str(tmp_path) not in " ".join(seen["cmd"])


def make_client(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_controller, "workspace_service", WorkspaceService(tmp_path))
    app = FastAPI()
    app.include_router(workspace_controller.router)
    return TestClient(app)


def test_schema_errors_are_4xx(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    assert client.get("/api/workspace/schema").status_code == 404
    (tmp_path / "spec").mkdir()
    spec = tmp_path / "spec" / "soc_spec.json"
    spec.write_text("{not json")
    r = client.get("/api/workspace/schema")
    assert r.status_code == 422 and "not valid JSON" in r.json()["detail"]
    spec.write_text('{"clocks": 5}')
    r = client.get("/api/workspace/schema")
    assert r.status_code == 422 and "schema" in r.json()["detail"]


def test_file_nul_byte_is_400(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    assert client.get("/api/workspace/file", params={"path": "a\x00b"}).status_code == 400
    assert client.get("/api/workspace/file", params={"path": "nope.txt"}).status_code == 404


def test_parse_lcov_malformed_lines(tmp_path):
    info = tmp_path / "coverage.info"
    info.write_text(
        "SF:/x/a.sv\n"
        "DA:1,5\nDA:2,0\nDA:abc,1\nDA:3,xyz\nDA:4\nDA:\n"
        "BRDA:1,0,0,3\nBRDA:2,0,0,-\nBRDA:3,0,0,zz\nBRDA:q,0,0,1\nBRDA:5,0\n"
        "end_of_record\n"
    )
    s = _parse_lcov_info(info)
    assert (s["lines_found"], s["lines_hit"]) == (2, 1)
    assert s["uncovered"] == ["a.sv:2"]
    assert (s["branches_found"], s["branches_hit"]) == (2, 1)
    assert s["uncovered_branches"] == ["a.sv:2"]
    assert s["malformed_lines"] == 7


def test_parse_lcov_missing_file(tmp_path):
    assert _parse_lcov_info(tmp_path / "none.info")["lines_found"] == 0


@pytest.mark.skipif(
    __import__("shutil").which("verilator") is None, reason="verilator not installed"
)
def test_real_lint_workspace():
    from pathlib import Path

    ws = Path(__file__).resolve().parents[2] / "workspace"
    _, res = run_lint(ws, {})
    assert res.status == "passed", res.summary
    assert all(not f.startswith("/") for f in res.metadata["files"])
