"""How much of a workspace file or a tool result is read, shown, and sent to the model; and
that the model is the server's choice."""

import asyncio
import json
import tracemalloc
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from app.adapters.soc_generator import SocGeneratorAdapter
from app.agent import agent_controller, tools
from app.agent.usage_cap import DailyCap
from app.agent.workspace_tools import (
    MAX_LINE_CHARS,
    MAX_READ_CHARS,
    WORKSPACE_TOOLS,
    ReadFileArgs,
    _read_file,
)
from app.api import workspace_controller
from app.main import app
from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services.run_service import RunState
from app.services.workspace_service import (
    MAX_READ_BYTES,
    MAX_WRITE_BYTES,
    WorkspaceService,
)

MB = 1024 * 1024


def _call(name, args, ws):
    return asyncio.run(tools.dispatch_tool(name, args, allowed=frozenset(WORKSPACE_TOOLS), run_service=None,
                                           workspace_service=ws))


# ---------------- files ----------------

@pytest.fixture
def browser(monkeypatch, tmp_path):
    monkeypatch.setattr(workspace_controller, "workspace_service", WorkspaceService(tmp_path))
    return TestClient(app)


def test_a_large_file_is_refused_without_reading_it(browser, tmp_path):
    (tmp_path / "dump.txt").write_bytes(b"0123456\n" * (3 * MB))  # 24 MB
    tracemalloc.start()
    try:
        answer = browser.get("/api/workspace/file", params={"path": "dump.txt"})
        result = _call("read_file", {"path": "dump.txt", "end_line": 5}, WorkspaceService(tmp_path))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert answer.status_code == 400 and "larger than 1024 KiB" in answer.json()["detail"]
    assert result["ok"] is False and "larger than 1024 KiB" in result["error"]
    assert peak < 8 * MB


def test_a_binary_file_is_refused(browser, tmp_path):
    (tmp_path / "dump.fst").write_bytes(b"\x00\x01FST" * 100)
    answer = browser.get("/api/workspace/file", params={"path": "dump.fst"})
    assert answer.status_code == 400 and "binary file" in answer.json()["detail"]
    assert "binary file" in _call("read_file", {"path": "dump.fst"}, WorkspaceService(tmp_path))["error"]


def test_a_file_at_the_limit_is_read_as_before(browser, tmp_path):
    text = "a\r\n" + "b" * (MAX_READ_BYTES - 5) + "\n\xe9"
    data = text.encode("latin-1")  # the last byte is not UTF-8
    assert len(data) == MAX_READ_BYTES
    (tmp_path / "a.txt").write_bytes(data)
    content = browser.get("/api/workspace/file", params={"path": "a.txt"}).json()["content"]
    assert content == "a\n" + "b" * (MAX_READ_BYTES - 5) + "\n\N{REPLACEMENT CHARACTER}"


def test_an_edit_reads_and_writes_within_the_limits(tmp_path):
    ws = WorkspaceService(tmp_path)
    (tmp_path / "big.txt").write_text("x" * (MAX_READ_BYTES + 1))
    assert "larger than" in _call("edit_file", {"path": "big.txt", "old_text": "x", "new_text": "y"}, ws)["error"]

    (tmp_path / "a.txt").write_text("mark\n" + "x" * (MAX_WRITE_BYTES - 10))
    grown = _call("edit_file", {"path": "a.txt", "old_text": "mark", "new_text": "m" * 100}, ws)
    assert grown["ok"] is False and "the limit" in grown["error"]
    assert (tmp_path / "a.txt").read_text().startswith("mark\n")  # not touched
    assert _call("edit_file", {"path": "a.txt", "old_text": "mark", "new_text": "m"}, ws)["ok"] is True

    assert "the limit" in _call("write_file", {"path": "b.txt", "content": "x" * (MAX_WRITE_BYTES + 1)}, ws)["error"]
    assert not (tmp_path / "b.txt").exists()

    (tmp_path / "latin.txt").write_bytes(b"caf\xe9\n")  # an edit would damage it
    assert _call("edit_file", {"path": "latin.txt", "old_text": "caf", "new_text": "x"}, ws)["ok"] is False
    assert (tmp_path / "latin.txt").read_bytes() == b"caf\xe9\n"


def test_a_spec_that_is_too_large_is_explained(browser, tmp_path):
    (tmp_path / "spec").mkdir()
    (tmp_path / "spec/soc_spec.json").write_text('{"name": "' + "x" * MAX_READ_BYTES + '"}')
    answer = browser.get("/api/workspace/schema")
    assert answer.status_code == 422 and "larger than" in answer.json()["detail"]

    async def generate():
        return [x async for x in SocGeneratorAdapter().run("r1", str(tmp_path), {})]

    result = asyncio.run(generate())[-1]
    assert isinstance(result, ToolRunResult)
    assert result.status == "failed" and "larger than" in result.summary


# ---------------- what goes to the model ----------------

def test_read_file_cuts_a_long_line_and_says_so(tmp_path):
    (tmp_path / "results.xml").write_text("<a>\n<failure message='" + "A" * 900_000 + "'/>\n</a>\n")
    result = _call("read_file", {"path": "results.xml"}, WorkspaceService(tmp_path))
    first, long, last = result["content"].split("\n")
    assert (first, last) == ("1: <a>", "3: </a>")
    assert len(long) < MAX_LINE_CHARS + 60 and long.endswith("more characters]")
    assert result["range"] == [1, 3]


@pytest.mark.parametrize("char", ["\u05d0", "\U0001f600", "\x01"])  # 6 or 12 characters each
def test_read_file_counts_characters_as_they_are_sent(tmp_path, char):
    (tmp_path / "a.txt").write_text(f"{char * 60}\n" * 1000, encoding="utf-8")
    result = _read_file(ReadFileArgs(path="a.txt"), WorkspaceService(tmp_path))
    assert len(json.dumps(result["content"])) <= 2 * MAX_READ_CHARS
    assert result["truncated"] is True and result["range"][1] < 1000
    assert f"start_line={result['range'][1] + 1}" in result["note"]


def test_a_short_result_is_not_changed():
    result = {"ok": True, "content": "x" * 12_000, "entries": [{"path": str(i)} for i in range(600)]}
    assert tools.fit_result(result) is result


def _result(**fields):
    return ToolRunResult(run_id="r1", tool_id="t", capability=ToolCapability.LINTER, status="failed", **fields)


def test_many_diagnostics_become_a_short_result():
    found = [Diagnostic(severity="warning", file="rtl/a.sv", line=i, message=f"Signal is not used: 's{i}'")
             for i in range(6000)]
    found.append(Diagnostic(severity="error", file="rtl/a.sv", line=7, message="the error"))
    run = RunState(run_id="r1", tool_id="t", result=_result(diagnostics=found), logs=["first", "x" * 11_000, "last"])
    sent = tools.fit_result(tools._format_run_output(run))
    assert len(json.dumps(sent)) <= tools.MAX_RESULT_CHARS
    assert sent["diagnostics"][0]["message"] == "the error"  # the errors come first
    assert len(sent["diagnostics"]) >= 50
    assert f"diagnostics: the first {len(sent['diagnostics'])} of 6001" in sent["shortened"]
    assert sent["log_tail"].endswith("last")  # of a log, the end is kept


def test_long_failure_messages_become_a_short_result():
    tests = {"failed": 300, "failures": [{"test": f"t{i}", "message": "\u2026" * 2000} for i in range(300)]}
    run = RunState(run_id="r1", tool_id="t", result=_result(summary="300 failed", metadata={"tests": tests}))
    sent = tools.fit_result(tools._format_run_output(run))
    assert len(json.dumps(sent)) <= tools.MAX_RESULT_CHARS
    assert sent["summary"] == "300 failed" and sent["metadata"]["tests"]["failed"] == 300
    assert "metadata.tests.failures: the first 10 of 300; metadata.tests.failures[].message: cut to 300" in sent["shortened"]


def test_what_was_cut_is_told_for_each_part():
    sent = tools.fit_result({"ok": False, "errors": ["x" * 5000] * 500, "lists": [["y"] * 900, ["y"] * 700],
                             "log_tail": "a" * 20_000 + "end"})
    said = sent["shortened"]
    assert f"errors: the first {len(sent['errors'])} of 500; errors[]: cut to" in said
    assert "lists[]: the first" in said and "of 900" in said and "log_tail: cut to" in said
    assert sent["log_tail"].endswith("end")
    many = tools.fit_result({"ok": True} | {f"k{i}": "x" * 5000 for i in range(30)})
    assert many["shortened"].endswith("; and 10 more")


def _nested(depth):
    return {"a": _nested(depth - 1), "b": _nested(depth - 1), "c": _nested(depth - 1)} if depth else "\U0001f600" * 100


@pytest.mark.parametrize("big", [
    pytest.param({"k" * 40_000: 1}, id="a long name"),
    pytest.param(_nested(6), id="many levels"),
    pytest.param([[["\U0001f600" * 100] * 3] * 3] * 3, id="characters of 12 each"),
])
def test_a_result_that_cannot_be_shortened_keeps_the_outcome(big):
    sent = tools.fit_result({"ok": False, "run_id": "r1", "status": "failed", "summary": "3 failed", "metadata": big})
    assert len(json.dumps(sent)) <= tools.MAX_RESULT_CHARS
    assert (sent["ok"], sent["run_id"], sent["status"], sent["summary"]) == (False, "r1", "failed", "3 failed")
    assert "only these fields" in sent["shortened"]


def test_metadata_of_any_type_reaches_the_model():
    run = RunState(run_id="r1", tool_id="t", result=_result(metadata={"file": Path("rtl/a.sv"), "seen": {1}}))
    assert json.loads(json.dumps(tools._format_run_output(run)))["metadata"] == {"file": "rtl/a.sv", "seen": [1]}


def test_a_large_file_list_is_shortened(tmp_path):
    (tmp_path / "rtl").mkdir()
    for i in range(1500):
        (tmp_path / f"rtl/a_long_module_name_{i:04}.sv").touch()
    sent = _call("list_files", {}, WorkspaceService(tmp_path))
    assert len(json.dumps(sent)) <= tools.MAX_RESULT_CHARS
    assert sent["count"] == 1501 and "of 1501" in sent["shortened"]


# ---------------- the model ----------------

@pytest.mark.parametrize("choice", [{"model": "gpt-5-pro"}, {"provider": "anthropic"}])
def test_a_request_cannot_choose_the_model(monkeypatch, choice):
    turns = []

    async def turn(messages, **kwargs):
        turns.append(NS(messages=messages, kwargs=kwargs))
        yield {"type": "message", "text": "hi"}

    cap = DailyCap()
    monkeypatch.setattr(agent_controller, "daily_cap", cap)
    monkeypatch.setattr(agent_controller, "run_agent_turn", turn)
    body = {"messages": [{"role": "user", "content": "hi"}]}
    client = TestClient(app)
    refused = client.post("/api/agent/chat", json=body | choice)
    assert refused.status_code == 422 and next(iter(choice)) in refused.text
    assert not turns and cap.used_today() == 0
    assert client.post("/api/agent/chat", json=body).status_code == 200
    assert not {"model", "provider"} & turns[0].kwargs.keys()  # so the server's settings hold
