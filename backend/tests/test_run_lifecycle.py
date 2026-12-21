"""Run lifetime and containment: timeouts kill the whole process tree, tools get no secrets."""

import asyncio
import os
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from app.adapters.base import EmptyParams
from app.agent import tools
from app.models import ToolCapability, ToolRunResult
from app.services import sandbox
from app.services.run_service import RunService

# Prints the pids of two background sleeps, then waits for them. Ignores SIGTERM when asked,
# to check the SIGKILL escalation.
TREE_SCRIPT = "{trap} sleep 30 & echo $!; sleep 30 & echo $!; echo ready; wait"


def _alive(pid: int) -> bool:
    """True if pid is a running (non-zombie) process."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    state = stat.rsplit(")", 1)[1].split()[0]
    return state not in ("Z", "X")


def _wait_dead(pids: list[int], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(_alive(p) for p in pids):
            return True
        time.sleep(0.05)
    return False


def _tree_cmd(ignore_term: bool = False) -> list[str]:
    return ["sh", "-c", TREE_SCRIPT.format(trap="trap '' TERM;" if ignore_term else "")]


async def _read_tree_pids(proc: asyncio.subprocess.Process) -> list[int]:
    assert proc.stdout is not None
    pids = [proc.pid]
    while True:
        line = (await proc.stdout.readline()).decode().strip()
        if line == "ready":
            return pids
        assert line, "process tree exited early"
        pids.append(int(line))


def _unshare_available() -> bool:
    if not shutil.which("unshare"):
        return False
    return subprocess.run(["unshare", "--net", "--map-root-user", "true"], check=False, capture_output=True).returncode == 0


# ---------------- environment ----------------

def test_tool_env_drops_secrets_keeps_basics():
    base = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/u",
        "LANG": "C.UTF-8",
        "LC_ALL": "C",
        "VERILATOR_ROOT": "/usr/share/verilator",
        "COCOTB_LOG_LEVEL": "INFO",
        "ANTHROPIC_API_KEY": "sk-ant-x",
        "OPENAI_API_KEY": "sk-x",
        "GEMINI_API_KEY": "g",
        "GOOGLE_API_KEY": "g",
        "GITHUB_TOKEN": "t",
        "AWS_SECRET_ACCESS_KEY": "s",
        "DB_PASSWORD": "p",
        "GOOGLE_APPLICATION_CREDENTIALS": "/c.json",
        "COCOTB_SECRET_TOKEN": "allowlisted prefix but secret-looking",
        "RANDOM_UNRELATED": "x",
    }
    env = sandbox.tool_env(base)
    for kept in ("HOME", "LANG", "LC_ALL", "VERILATOR_ROOT", "COCOTB_LOG_LEVEL"):
        assert env[kept] == base[kept]
    assert env["PATH"].startswith("/usr/bin:/bin")
    for name in env:
        upper = name.upper()
        assert not any(s in upper for s in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")), name
    assert "RANDOM_UNRELATED" not in env


def test_tool_env_puts_backend_venv_on_path():
    if sys.prefix == sys.base_prefix:
        pytest.skip("not running in a virtualenv")
    env = sandbox.tool_env({"PATH": "/usr/bin"})
    assert str(Path(sys.executable).parent) in env["PATH"].split(os.pathsep)


def test_spawned_process_does_not_see_secrets(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-leak")

    async def main() -> str:
        proc = await sandbox.spawn_contained(["env"], stdout=asyncio.subprocess.PIPE)
        out, _ = await proc.communicate()
        return out.decode()

    out = asyncio.run(main())
    assert "PATH=" in out
    assert "sk-ant-leak" not in out and "ANTHROPIC_API_KEY" not in out


# ---------------- process groups ----------------

@pytest.mark.parametrize("ignore_term", [False, True], ids=["sigterm", "sigkill-escalation"])
def test_cancelled_scope_kills_process_tree(ignore_term, monkeypatch):
    monkeypatch.setattr(sandbox, "KILL_GRACE_SEC", 0.5)
    pids: list[int] = []

    async def worker() -> None:
        async with sandbox.process_scope():
            proc = await sandbox.spawn_contained(_tree_cmd(ignore_term), stdout=asyncio.subprocess.PIPE)
            pids.extend(await _read_tree_pids(proc))
            await proc.wait()

    async def main() -> float:
        task = asyncio.create_task(worker())
        while len(pids) < 3:
            await asyncio.sleep(0.02)
        assert all(_alive(p) for p in pids)
        start = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - start

    elapsed = asyncio.run(main())
    assert _wait_dead(pids, timeout=3.0), f"still alive: {[p for p in pids if _alive(p)]}"
    assert elapsed < 3.0


@pytest.mark.skipif(not _unshare_available(), reason="`unshare --net --map-root-user` not usable here")
def test_cancel_kills_tree_inside_unshare():
    pids: list[int] = []

    async def worker() -> None:
        async with sandbox.process_scope():
            proc = await sandbox.spawn_contained(
                sandbox.without_network(_tree_cmd()), stdout=asyncio.subprocess.PIPE
            )
            pids.extend(await _read_tree_pids(proc))
            await proc.wait()

    async def main() -> None:
        task = asyncio.create_task(worker())
        while len(pids) < 3:
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    # The background sleeps were started inside the user namespace; they must die too.
    assert _wait_dead(pids, timeout=3.0), f"still alive: {[p for p in pids if _alive(p)]}"


# ---------------- run service + agent tool timeout ----------------

class _HangingAdapter:
    """Spawns a process tree that never finishes, like a cocotb test stuck on RisingEdge."""

    tool_id = "hang"
    capability = ToolCapability.SIMULATOR

    def __init__(self) -> None:
        self.pids: list[int] = []

    params_model = EmptyParams

    async def run(self, run_id: str, workspace_dir: str, params: dict) -> AsyncIterator[str | ToolRunResult]:
        proc = await sandbox.spawn_contained(_tree_cmd(), stdout=asyncio.subprocess.PIPE)
        self.pids.extend(await _read_tree_pids(proc))
        yield "started"
        await proc.wait()
        yield ToolRunResult(run_id=run_id, tool_id=self.tool_id, capability=self.capability,
                            status="passed", summary="unreachable")


class _Registry:
    def __init__(self, adapter) -> None:
        self._adapter = adapter

    def get(self, tool_id: str):
        return self._adapter if tool_id == self._adapter.tool_id else None


def test_agent_timeout_cancels_run_and_kills_processes(monkeypatch, tmp_path):
    monkeypatch.setattr(tools, "EDA_TIMEOUT_SEC", 0.5)
    monkeypatch.setattr(sandbox, "KILL_GRACE_SEC", 0.5)
    adapter = _HangingAdapter()
    service = RunService(_Registry(adapter), workspace_dir=tmp_path)

    async def main():
        out = await tools._run_eda_tool("hang", {}, service, None)
        run = service.get_run(out["run_id"])
        return out, run

    out, run = asyncio.run(main())
    assert out["ok"] is False and out["status"] == "failed"
    assert "killed" in out["error"]
    assert "started" in out["log_tail"]
    assert run.task is not None and run.task.done() and run.task.cancelled()
    assert len(adapter.pids) == 3
    assert _wait_dead(adapter.pids, timeout=3.0)


def test_cancelled_agent_cancels_run(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "KILL_GRACE_SEC", 0.5)
    adapter = _HangingAdapter()
    service = RunService(_Registry(adapter), workspace_dir=tmp_path)

    async def main():
        agent = asyncio.create_task(tools._run_eda_tool("hang", {}, service, None))
        while len(adapter.pids) < 3:
            await asyncio.sleep(0.02)
        agent.cancel()
        with pytest.raises(asyncio.CancelledError):
            await agent
        (run,) = service._runs.values()
        await asyncio.wait({run.task}, timeout=5)
        return run

    run = asyncio.run(main())
    assert run.task.cancelled()
    assert _wait_dead(adapter.pids, timeout=3.0)


def test_cancel_run_unknown_or_finished(tmp_path):
    service = RunService(_Registry(_HangingAdapter()), workspace_dir=tmp_path)
    assert service.cancel_run("nope") is None
