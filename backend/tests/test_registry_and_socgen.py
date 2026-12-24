import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.adapters.soc_generator import SocGeneratorAdapter
from app.agent.agent_controller import ChatMessage, fit_history
from app.agent.tools import build_tool_specs
from app.models import ProtocolSpec, SoCBlock, SoCSpec
from app.registry import DEFAULT_CONFIG_PATH, ToolRegistry, registry

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"


def test_default_path_is_absolute_and_cwd_independent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg = ToolRegistry()
    assert reg._config_path == DEFAULT_CONFIG_PATH
    assert DEFAULT_CONFIG_PATH.is_absolute()
    assert DEFAULT_CONFIG_PATH == REPO / "tools.yaml"


def test_discover_does_not_write(tmp_path):
    cfg = tmp_path / "tools.yaml"
    reg = ToolRegistry(cfg)
    reg.discover()
    assert not cfg.exists()
    assert reg.get("soc_generator") is not None  # new tools default to enabled in memory
    reg.discover_and_sync()
    assert cfg.is_file()
    assert reg.get("soc_generator") is not None


def test_discover_respects_existing_flags(tmp_path):
    cfg = tmp_path / "tools.yaml"
    cfg.write_text(yaml.safe_dump({"tools": {"soc_generator": False}}))
    reg = ToolRegistry(cfg)
    reg.discover()
    assert reg.get("soc_generator") is None
    assert cfg.read_text() == yaml.safe_dump({"tools": {"soc_generator": False}})


def test_import_writes_nothing(tmp_path):
    before = (REPO / "tools.yaml").read_bytes()
    code = "import app.main"
    subprocess.run([sys.executable, "-c", code], cwd=BACKEND, check=True)
    assert (REPO / "tools.yaml").read_bytes() == before
    # importing from another cwd creates nothing there
    subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env={"PYTHONPATH": str(BACKEND), "PATH": ""},
        check=True,
    )
    assert list(tmp_path.iterdir()) == []


def test_lifespan_syncs(tmp_path, monkeypatch):
    from app.main import app
    from app.registry import registry

    cfg = tmp_path / "tools.yaml"
    monkeypatch.setattr(registry, "_config_path", cfg)
    with TestClient(app):
        assert cfg.is_file()
        assert "soc_generator" in yaml.safe_load(cfg.read_text())["tools"]


# ---- soc_generator ----

def _block(id, role, bus, clock, **kw):
    return SoCBlock(id=id, type="t", role=role, bus=bus, clock=clock, **kw)


def _spec(blocks, connections=()):
    return SoCSpec.model_validate(
        {
            "name": "t",
            "clocks": [{"name": "clk_a", "freq_mhz": 100}, {"name": "clk_b", "freq_mhz": 50}],
            "blocks": [b.model_dump() for b in blocks],
            "connections": list(connections),
        }
    )


def _diags(blocks, connections=()):
    return SocGeneratorAdapter()._validate_spec(_spec(blocks, connections), "s.json", PROTOS)


PROTOS = {"p": ProtocolSpec.model_validate({"signals": [{"name": "x", "width": 1, "dir": "m2s"}]})}


@pytest.mark.parametrize("ram_bus", ["axi_main", "axi_ram"])  # only a label: the connection counts
def test_a_connection_between_two_clocks_is_refused_unless_the_user_allows_it(tmp_path, ram_bus):
    ws = _socgen_workspace(tmp_path)
    path = ws / "spec/soc_spec.json"
    spec = json.loads(path.read_text())
    spec["clocks"].append({"name": "clk_b", "freq_mhz": 50})
    spec["blocks"][1].update(clock="clk_b", bus=ram_bus)
    path.write_text(json.dumps(spec))
    crossing = "cpu_0 (clk_sys) -> ram_0 (clk_b)"

    result = _run_socgen(ws)[-1]
    assert result.status == "failed" and not (ws / "rtl/soc_top.sv").exists()
    assert "'cpu_to_ram' crosses clock domains" in result.summary and crossing in result.summary
    assert [d.severity for d in result.diagnostics] == ["error"]

    result = _run_socgen(ws, allow_unbridged_cdc=True)[-1]
    assert result.status == "passed" and "WITH 1 UNBRIDGED CLOCK CROSSING(S)" in result.summary
    assert "cpu_to_ram" in result.summary and [d.severity for d in result.diagnostics] == ["warning"]
    assert f"// WARNING: clock domain crossing without a bridge: {crossing}" in (ws / "rtl/soc_top.sv").read_text()

    # Forcing it does not help against another error, so it is not offered then.
    spec["connections"][0]["protocol"] = "nope"
    path.write_text(json.dumps(spec))
    for allowed in (False, True):
        result = _run_socgen(ws, allow_unbridged_cdc=allowed)[-1]
        assert result.status == "failed" and "allow_unbridged_cdc" not in result.summary, result
    spec["connections"][0]["protocol"] = "axi4_lite"

    # Two clocks, and nothing between them.
    spec["blocks"][0]["clock"] = "clk_b"
    path.write_text(json.dumps(spec))
    result = _run_socgen(ws)[-1]
    assert result.status == "passed" and result.summary.endswith("'game_soc_v1'.") and not result.diagnostics


def test_a_name_used_twice_cannot_hide_a_crossing():
    iface = {"name": "i", "protocol": "p", "prefix": "i_", "role": "master"}
    twice = [
        _block("m", "master", "b", "clk_b", interfaces=[iface]),
        _block("m", "master", "b", "clk_a"),  # no module, so no second instance in the RTL
        _block("s", "slave", "b", "clk_a", base_addr="0x0", size="1KB", interfaces=[iface]),
    ]
    link = {"name": "c", "protocol": "p", "from_block": "m", "from_if": "i", "to_block": "s", "to_if": "i"}
    errors = [x.message for x in _diags(twice, [link]) if x.severity == "error"]
    assert errors == ["Block id 'm' is used more than once."]

    blocks = [_block(n, "master", "b", c, interfaces=[iface])
              for n, c in (("a", "clk_a"), ("b", "clk_b"), ("c", "clk_a"), ("d", "clk_b"))]
    links = [{**link, "from_block": f, "to_block": t} for f, t in (("a", "b"), ("c", "d"))]
    errors = [x.message for x in _diags(blocks, links) if x.severity == "error"]
    assert "Connection name 'c' is used more than once." in errors


def test_only_the_user_can_allow_an_unbridged_crossing():
    schemas = {s.name: s.json_schema["properties"] for s in build_tool_specs(registry)}
    assert "allow_unbridged_cdc" not in schemas["soc_generator"] and "spec_path" in schemas["soc_generator"]
    assert "allow_unbridged_cdc" in SocGeneratorAdapter.params_schema()["properties"]


def test_zero_size_rejected():
    d = _diags([_block("s", "slave", "b", "clk_a", base_addr="0x0", size="0B")])
    assert any(x.severity == "error" and "non-positive" in x.message for x in d)


def test_interface_in_multiple_connections_rejected():
    iface = {"name": "i", "protocol": "p", "prefix": "i_", "role": "master"}
    blocks = [
        _block("m", "master", "b", "clk_a", interfaces=[iface]),
        _block("s1", "slave", "b", "clk_a", base_addr="0x0", size="1KB", interfaces=[iface]),
        _block("s2", "slave", "b", "clk_a", base_addr="0x1000", size="1KB", interfaces=[iface]),
    ]
    conns = [
        {"name": "c1", "protocol": "p", "from_block": "m", "from_if": "i", "to_block": "s1", "to_if": "i"},
        {"name": "c2", "protocol": "p", "from_block": "m", "from_if": "i", "to_block": "s2", "to_if": "i"},
    ]
    d = _diags(blocks, conns)
    assert any(x.severity == "error" and "multiple connections" in x.message for x in d)


def test_existing_spec_still_renders_identically(tmp_path):
    ws = tmp_path / "ws"
    shutil.copytree(REPO / "workspace" / "spec", ws / "spec")

    async def run():
        out = []
        async for item in SocGeneratorAdapter().run("r", str(ws), {}):
            out.append(item)
        return out[-1]

    result = asyncio.run(run())
    assert result.status == "passed"
    committed = REPO / "workspace" / "rtl" / "soc_top.sv"
    if committed.is_file():
        assert (ws / "rtl" / "soc_top.sv").read_text() == committed.read_text()


# ---------------- red team 2026-12: names from the spec reach the generated RTL ----------------

PAYLOAD = 'x; initial $system("id"); //'


def _socgen_workspace(tmp_path: Path) -> Path:
    shutil.copytree(REPO / "workspace" / "spec", tmp_path / "spec")
    return tmp_path


def _run_socgen(ws: Path, **params) -> list:
    async def collect():
        params.setdefault("out_path", "rtl/soc_top.sv")
        return [ev async for ev in SocGeneratorAdapter().run("t", str(ws), params)]
    return asyncio.run(collect())


@pytest.mark.parametrize("edit", [
    lambda spec: spec["clocks"][0].update(name=PAYLOAD),
    lambda spec: spec["blocks"][0].update(id=PAYLOAD),
    lambda spec: spec["blocks"][0].update(module=PAYLOAD),
    lambda spec: spec["blocks"][0].update(clock_port=PAYLOAD),
    lambda spec: spec["blocks"][0].update(parameters={"W": '8)) x(); initial $system("id"); y #((1'}),
    lambda spec: spec["blocks"][0]["interfaces"][0].update(prefix=PAYLOAD),
    lambda spec: spec["connections"][0].update(name=PAYLOAD),
    lambda spec: spec.update(name='soc\ninitial $system("id");'),
], ids=["clock", "block_id", "module", "clock_port", "param_value", "prefix", "connection", "spec_name_newline"])
def test_spec_names_cannot_inject_code(tmp_path, edit):
    ws = _socgen_workspace(tmp_path)
    spec = json.loads((ws / "spec/soc_spec.json").read_text())
    edit(spec)
    (ws / "spec/soc_spec.json").write_text(json.dumps(spec))
    events = _run_socgen(ws)
    assert events[-1].status == "failed"
    assert not (ws / "rtl/soc_top.sv").exists()


def test_protocol_name_cannot_inject_code(tmp_path):
    """The exact payload that ran $system in the red team (A1.30)."""
    ws = _socgen_workspace(tmp_path)
    evil = 'axi4_lite)\n    initial $system("id");\n    // ('
    protocols = json.loads((ws / "spec/protocols.json").read_text())
    (ws / "spec/protocols.json").write_text(json.dumps({evil: protocols["axi4_lite"]}))
    spec_text = (ws / "spec/soc_spec.json").read_text().replace('"axi4_lite"', json.dumps(evil))
    (ws / "spec/soc_spec.json").write_text(spec_text)
    events = _run_socgen(ws)
    assert events[-1].status == "failed"
    assert not (ws / "rtl/soc_top.sv").exists()


def test_generated_output_is_scanned(tmp_path, monkeypatch):
    """Even if validation missed something, unsafe output is not written."""
    ws = _socgen_workspace(tmp_path)
    monkeypatch.setattr(SocGeneratorAdapter, "_render_sv", lambda self, *a: 'module m; initial $system("id"); endmodule\n')
    events = _run_socgen(ws)
    assert events[-1].status == "failed" and "$system" in events[-1].summary
    assert not (ws / "rtl/soc_top.sv").exists()


def test_workspace_spec_still_valid_and_generates(tmp_path):
    ws = _socgen_workspace(tmp_path)
    assert _run_socgen(ws)[-1].status == "passed"


def test_ident_rejects_non_identifiers():
    with pytest.raises(ValidationError):
        SoCBlock.model_validate({"id": "a b", "type": "cpu", "clock": "clk", "role": "master", "bus": "b"})


# ---------------- red team 2026-12: request size (cost) ----------------

def _msgs(*sizes_roles):
    return [ChatMessage(role=r, content="x" * n) for n, r in sizes_roles]


def test_fit_history_keeps_recent_messages_within_budget():
    msgs = _msgs((50, "user"), (50, "assistant"), (50, "user"), (50, "assistant"), (50, "user"))
    kept = fit_history(msgs, budget=160).messages
    assert len(kept) == 3 and kept[0].role == "user"  # 150 chars, starts with a user turn


def test_fit_history_always_keeps_the_newest_message():
    kept = fit_history(_msgs((10, "user"), (500, "user")), budget=100).messages
    assert [len(m.content) for m in kept] == [500]


def test_fit_history_drops_a_leading_assistant_message():
    kept, left_out, _ = fit_history(_msgs((10, "user"), (40, "assistant"), (40, "user")), budget=85)
    assert [m.role for m in kept] == ["user"] and left_out == 2


def test_chat_refuses_an_overlong_prompt_without_using_the_daily_cap(monkeypatch):
    from app.agent import agent_controller
    from app.main import app

    calls = []
    monkeypatch.setattr(agent_controller.daily_cap, "try_acquire", lambda: calls.append(1) or True)
    body = {"messages": [{"role": "user", "content": "x" * (agent_controller.MAX_PROMPT_CHARS + 1)}]}
    res = TestClient(app).post("/api/agent/chat", json=body)
    assert res.status_code == 200
    assert '"type": "error"' in res.text and "limit is 20,000" in res.text
    assert calls == []
