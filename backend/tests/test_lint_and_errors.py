import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters import verilator_lint
from app.adapters.verilator_lint import VerilatorLintAdapter
from app.api import workspace_controller
from app.models import ToolRunResult
from app.services.bsc_sources import record
from app.services.tool_jail import MAX_LINE_BYTES
from app.services.workspace_service import WorkspaceService


def run_lint(ws, params):
    async def go():
        return [x async for x in VerilatorLintAdapter().run("r1", str(ws), params)]

    out = asyncio.run(go())
    return out, [x for x in out if isinstance(x, ToolRunResult)][-1]


class FakeProc:
    def __init__(self, output=b"", rc=0):
        self.returncode = rc
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(output)
        self.stdout.feed_eof()

    async def wait(self):
        return self.returncode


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
    cmd = seen["cmd"][seen["cmd"].index("verilator"):]
    assert str(tmp_path) not in " ".join(cmd) and seen["cmd"][seen["cmd"].index("--ro"):].count("--rw") == 1


def test_lint_keeps_its_result_when_a_line_is_very_long(tmp_path, monkeypatch):
    """A long line, and a line number that Python refuses to read (over 4300 digits)."""
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/a.sv").write_text("module a; endmodule\n")
    output = (b"%Warning-WIDTH: rtl/a.sv:1:2: " + b"w" * 200_000 + b"\n%Error: rtl/a.sv:" + b"1" * 5000
              + b": x\n%Error: rtl/a.sv:7:1: real\n")

    async def fake_spawn(cmd, **kw):
        return FakeProc(output, rc=1)

    monkeypatch.setattr(verilator_lint, "spawn_contained", fake_spawn)
    out, res = run_lint(tmp_path, {})
    assert res.status == "failed" and res.metadata["return_code"] == 1
    assert [(d.severity, d.file, d.line) for d in res.diagnostics] == [
        ("warning", "rtl/a.sv", 1), ("error", None, None), ("error", "rtl/a.sv", 7)]
    assert max(len(x) for x in out if isinstance(x, str)) == MAX_LINE_BYTES


def test_an_error_that_has_no_file_is_in_the_result(tmp_path, monkeypatch):
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/a.sv").write_text("")

    async def fake_spawn(cmd, **kw):
        return FakeProc(b"%Error: No top level module found\n        ... See the manual\n"
                        b"%Error: Exiting due to 1 error(s)\n", rc=1)

    monkeypatch.setattr(verilator_lint, "spawn_contained", fake_spawn)
    _, res = run_lint(tmp_path, {})
    assert res.summary == "Lint finished with 1 diagnostic(s) (exit code 1)."
    assert [(d.severity, d.file, d.message) for d in res.diagnostics] == [("error", None, "No top level module found")]


def test_lint_only_warns_of_out_of_date_verilog(tmp_path, monkeypatch):
    """rtl/ may instantiate any module of rtl_gen/: Verilator finds them there by itself."""
    async def fake_spawn(cmd, **kw):
        return FakeProc()

    monkeypatch.setattr(verilator_lint, "spawn_contained", fake_spawn)
    for rel, text in (("rtl/a.sv", "module a; mkA u(); endmodule"), ("bh/A.bs", "package A where"),
                      ("rtl_gen/mkA.v", "module mkA; endmodule")):
        (tmp_path / rel).parent.mkdir()
        (tmp_path / rel).write_text(text)
    _, res = run_lint(tmp_path, {})
    assert res.status == "passed" and "not compared with a .bs source: rtl_gen/mkA.v" in res.summary
    record(tmp_path, "bh/A.bs", tmp_path / "bh", {"A"}, ["mkA"])
    _, res = run_lint(tmp_path, {})
    assert res.status == "passed" and res.summary == "Lint passed cleanly (1 file(s))." and not res.diagnostics

    (tmp_path / "bh/A.bs").write_text("package A where -- new")
    _, res = run_lint(tmp_path, {})
    assert res.status == "passed" and "WARNING: rtl_gen/mkA.v is out of date" in res.summary
    assert [(d.severity, d.file) for d in res.diagnostics] == [("warning", "rtl_gen/mkA.v")]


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


@pytest.mark.skipif(
    __import__("shutil").which("verilator") is None, reason="verilator not installed"
)
def test_real_lint_workspace():
    from pathlib import Path

    ws = Path(__file__).resolve().parents[2] / "workspace"
    _, res = run_lint(ws, {})
    assert res.status == "passed", res.summary
    assert all(not f.startswith("/") for f in res.metadata["files"])
