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
    return subprocess.run(["unshare", *sandbox.UNSHARE_ARGS, "true"], check=False, capture_output=True).returncode == 0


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


def _host_pids_running(marker: str) -> list[int]:
    """Host PIDs of processes whose command line contains marker (PIDs printed inside a
    PID namespace are namespace-local, so the test looks from the host side)."""
    found = []
    for proc_dir in Path("/proc").iterdir():
        if not proc_dir.name.isdigit():
            continue
        try:
            cmdline = (proc_dir / "cmdline").read_bytes().replace(b"\0", b" ").decode()
        except OSError:
            continue
        if marker in cmdline and "sh -c" not in cmdline:
            found.append(int(proc_dir.name))
    return found


def _wait_gone(marker: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _host_pids_running(marker):
            return True
        time.sleep(0.05)
    return not _host_pids_running(marker)


@pytest.mark.skipif(not _unshare_available(), reason="`unshare` with user/net/pid namespaces not usable here")
def test_cancel_kills_tree_inside_unshare():
    marker = "31.4159"  # a sleep argument nothing else uses

    async def worker() -> None:
        async with sandbox.process_scope():
            proc = await sandbox.spawn_contained(
                sandbox.without_network(
                    ["sh", "-c", f"sleep {marker} & setsid sleep {marker} & echo ready; wait"]
                ),
                stdout=asyncio.subprocess.PIPE,
            )
            assert proc.stdout is not None
            assert (await proc.stdout.readline()).strip() == b"ready"
            await proc.wait()

    async def main() -> None:
        task = asyncio.create_task(worker())
        deadline = time.monotonic() + 5
        while len(_host_pids_running(marker)) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert len(_host_pids_running(marker)) == 2
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    # Both sleeps, including the one that left the process group with setsid, must die.
    assert _wait_gone(marker, timeout=3.0), f"still alive: {_host_pids_running(marker)}"


@pytest.mark.skipif(not _unshare_available(), reason="`unshare` with user/net/pid namespaces not usable here")
def test_detached_process_dies_when_tool_exits():
    """A process started with setsid used to outlive a finished simulation (red team A4)."""
    marker = "27.1828"

    async def main() -> int:
        proc = await sandbox.spawn_contained(
            sandbox.without_network(["sh", "-c", f"setsid sleep {marker} & sleep 0.3"]),
        )
        return await proc.wait()

    assert asyncio.run(main()) == 0
    assert _wait_gone(marker, timeout=3.0), f"still alive: {_host_pids_running(marker)}"


@pytest.mark.skipif(not _unshare_available(), reason="`unshare` with user/net/pid namespaces not usable here")
def test_tool_cannot_signal_processes_outside():
    """Inside, the number of the process outside may be one of the tool's own (1, when the tests are
    the first process of a container), so what counts is that the process outside goes on."""
    outside = subprocess.Popen(["sleep", "60"])

    async def main() -> bytes:
        proc = await sandbox.spawn_contained(
            sandbox.without_network(["sh", "-c", f"kill -KILL {outside.pid}; echo tried"]),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        return (await proc.communicate())[0]

    try:
        assert asyncio.run(main()).strip() == b"tried"
        with pytest.raises(subprocess.TimeoutExpired):
            outside.wait(timeout=0.5)
    finally:
        outside.kill()
        outside.wait()


@pytest.mark.skipif(not _unshare_available() or not Path("/proc/sysvipc/shm").exists(),
                    reason="`unshare` or System V shared memory not usable here")
def test_shared_memory_is_gone_with_the_tool():
    make = ("import ctypes; libc = ctypes.CDLL(None); i = libc.shmget(0, 4096, 0o1600); "
            "print(i, open('/proc/sysvipc/shm').read().count('\\n'))")

    async def main() -> bytes:
        proc = await sandbox.spawn_contained(
            sandbox.without_network([sys.executable, "-c", make]), stdout=asyncio.subprocess.PIPE)
        return (await proc.communicate())[0]

    before = Path("/proc/sysvipc/shm").read_text()
    made, lines = asyncio.run(main()).split()
    assert int(made) >= 0 and int(lines) == 2  # it could make one, and saw only that one
    assert Path("/proc/sysvipc/shm").read_text() == before


@pytest.mark.skipif(not shutil.which("prlimit"), reason="prlimit not installed")
def test_tool_file_size_is_capped(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "MAX_FILE_BYTES", 4096)
    target = tmp_path / "big.bin"

    async def main() -> None:
        proc = await sandbox.spawn_contained(
            sandbox._with_limits(["sh", "-c", f"head -c 100000 /dev/zero > {target}"]),
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()

    asyncio.run(main())
    assert target.stat().st_size <= 4096


# ---------------- run service + agent tool timeout ----------------

class _HangingAdapter:
    """Spawns a process tree that never finishes, like a cocotb test stuck on RisingEdge."""

    tool_id = "hang"
    capability = ToolCapability.SIMULATOR

    def __init__(self, ignore_term: bool = False) -> None:
        self.pids: list[int] = []
        self.ignore_term = ignore_term

    params_model = EmptyParams
    time_limit_s, time_limit_hint = 295.0, ""

    async def run(self, run_id: str, workspace_dir: str, params: dict) -> AsyncIterator[str | ToolRunResult]:
        proc = await sandbox.spawn_contained(_tree_cmd(self.ignore_term), stdout=asyncio.subprocess.PIPE)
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
    assert out["summary"] == "Stopped: it did not finish within 0.5 s."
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


@pytest.mark.parametrize("again", [
    lambda service, run: service.cancel_run(run.run_id, "Another reason"),
    lambda service, run: run.task.cancel(),
], ids=["cancel_run", "cancel of the task"])
def test_a_run_that_is_stopped_again_ends_when_all_its_processes_have(monkeypatch, tmp_path, again):
    """The later ones must not cut short how the first one waits for them."""
    monkeypatch.setattr(sandbox.kill_process_group, "__defaults__", (0.4,))
    adapter = _HangingAdapter(ignore_term=True)
    service = RunService(_Registry(adapter), workspace_dir=tmp_path)

    async def main():
        run = service.start_run("hang")
        while not run.logs:
            await asyncio.sleep(0.02)
        assert service.stop_run(run.run_id)
        asked = time.monotonic()
        for _ in range(3):
            await asyncio.sleep(0.05)
            again(service, run)
        assert not run.ended.is_set()
        await asyncio.wait_for(run.ended.wait(), 5)
        assert time.monotonic() - asked > 0.35  # they had their time to end by themselves
        assert not any(map(_alive, adapter.pids))  # when it says it has ended, they are gone
        return run

    run = asyncio.run(main())
    assert run.stopped_by_user and run.result.summary.startswith("Stopped by the user")


def test_what_a_run_does_last_is_done_before_it_ends(tmp_path):
    """Its directory is removed, and the slot is free, only when its processes are gone."""
    order = []

    async def work():
        await asyncio.sleep(0.1)
        order.append("done")
        return 7

    async def main():
        assert await sandbox.to_the_end(work()) == 7
        task = asyncio.create_task(sandbox.to_the_end(work(), lambda: order.append("asked")))
        for _ in range(2):
            await asyncio.sleep(0.02)
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        order.append("passed on")

    asyncio.run(main())
    assert order == ["done", "asked", "asked", "done", "passed on"]


def test_cancel_run_unknown_or_finished(tmp_path):
    service = RunService(_Registry(_HangingAdapter()), workspace_dir=tmp_path)
    assert service.cancel_run("nope") is None
