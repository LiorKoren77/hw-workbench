import asyncio
import shutil
import subprocess
import sys
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from app.adapters.soc_generator import SocGeneratorAdapter
from app.models import ProtocolSpec, SoCBlock, SoCSpec
from app.registry import DEFAULT_CONFIG_PATH, ToolRegistry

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


def test_two_masters_both_cdc_checked():
    d = _diags(
        [
            _block("m1", "master", "b", "clk_a"),
            _block("m2", "master", "b", "clk_b"),
            _block("s", "slave", "b", "clk_a", base_addr="0x0", size="4KB"),
        ]
    )
    msgs = [x.message for x in d if "CDC" in x.message]
    assert len(msgs) == 1 and "m2" in msgs[0]
    d = _diags(
        [
            _block("m1", "master", "b", "clk_b"),
            _block("m2", "master", "b", "clk_b"),
            _block("s", "slave", "b", "clk_a", base_addr="0x0", size="4KB"),
        ]
    )
    assert len([x for x in d if "CDC" in x.message]) == 2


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
