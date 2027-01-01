"""The memory guard ends the largest tool, and nothing else, before the container is full."""

import asyncio
import contextlib
import os
import resource
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import memory_guard, sandbox

MB = 2**20
# A process like a tool's (landlock_exec.end_first), or like any other, that takes some memory.
TAKE = """
import mmap, sys, time
if sys.argv[1] != "other":
    open("/proc/self/oom_score_adj", "w").write("1000")
size = int(sys.argv[2]) << 20
if sys.argv[1] == "shared":
    x = mmap.mmap(-1, size)
    x.write(b"1" * size)
else:
    x = b"1" * size
print("ready", flush=True)
time.sleep(60)
"""


@pytest.fixture
def take():
    started = []

    def start(kind: str, mb: int) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", TAKE, kind, str(mb)], stdout=subprocess.PIPE)
        started.append(p)
        assert p.stdout.readline() == b"ready\n"
        return p

    yield start
    for p in started:
        p.kill()
        p.wait()
        p.stdout.close()


@pytest.fixture
def cgroup(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_guard, "CGROUP", tmp_path)
    monkeypatch.setattr(memory_guard, "INTERVAL_S", 0.02)
    monkeypatch.setattr(memory_guard, "keep_own_code", lambda: None)  # not for pytest

    def write(limit: str, anon: int, shmem: int = 0) -> None:
        (tmp_path / "memory.max").write_text(f"{limit}\n")
        (tmp_path / "memory.stat").write_text(f"anon {anon * MB}\nfile {900 * MB}\nshmem {shmem * MB}\n")

    return write


def watch_for(seconds: float) -> None:
    async def go():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(memory_guard.watch(), seconds)

    asyncio.run(go())


def test_it_ends_the_largest_tool_only(cgroup, take, caplog, monkeypatch):
    small, large, other = take("tool", 20), take("tool", 60), take("other", 90)
    cgroup(str(600 * MB), 481)
    found = memory_guard.largest_tool()
    assert found[0] == large.pid and 60 * MB <= found[1] < 90 * MB
    monkeypatch.setattr(memory_guard, "INTERVAL_S", 0.2)
    watch_for(0.3)  # one look
    assert large.wait(5) == -9
    assert small.poll() is None and other.poll() is None
    assert "took 6" in caplog.text and "600 MB for everything" in caplog.text


@pytest.mark.parametrize("limit, anon, shmem, ends", [
    (str(600 * MB), 479, 0, False),  # files that the kernel can drop (900 MB of them) do not count
    (str(600 * MB), 400, 81, True),  # files that are only in memory do
    ("max", 5000, 0, False)])
def test_when_it_ends_a_tool(cgroup, take, limit, anon, shmem, ends):
    tool = take("tool", 20)
    cgroup(limit, anon, shmem)
    watch_for(0.3)
    time.sleep(0.05)
    assert (tool.poll() == -9) is ends


def test_it_ends_small_tools_only_if_the_memory_stays_full(cgroup, take, monkeypatch):
    """Not make, for example, while the memory of its simulator, which has just ended, is not free yet.
    But many small ones can fill the memory too."""
    tools = [take("tool", 20), take("tool", 20)]
    monkeypatch.setattr(memory_guard, "SMALL_BYTES", 100 * MB)
    monkeypatch.setattr(memory_guard, "INTERVAL_S", 0.1)
    cgroup(str(600 * MB), 500)
    watch_for(0.35)
    assert [t.poll() for t in tools] == [None, None]
    watch_for(1.2)
    assert [t.wait(5) for t in tools] == [-9, -9]


def test_it_does_not_wait_for_a_tool_that_is_a_zombie(cgroup, take):
    """Its memory is free, also if its parent has not asked for its exit code yet."""
    first, second = take("tool", 60), take("tool", 40)
    cgroup(str(600 * MB), 500)
    watch_for(0.5)  # END_S is 2 s
    assert first.wait(5) == -9 and second.wait(5) == -9


def test_a_tool_that_ends_by_itself_does_not_stop_the_guard(cgroup, take, monkeypatch, caplog):
    """Between the look at the processes and the signal. Its number can have a new owner by then."""
    gone, other, tool = take("tool", 60), take("other", 60), take("tool", 20)
    cgroup(str(600 * MB), 500)
    gone.kill()
    gone.wait()
    real, first = memory_guard.largest_tool, [(gone.pid, 60 * MB, "gone"), (other.pid, 60 * MB, "new")]
    monkeypatch.setattr(memory_guard, "largest_tool", lambda: first.pop(0) if first else real())
    watch_for(0.5)
    assert tool.wait(5) == -9 and other.poll() is None
    assert caplog.text.count("Ended") == 1 and "could not look" not in caplog.text


def test_shared_memory_counts_and_the_server_never_does(take, monkeypatch):
    shared = take("shared", 60)
    size, _ = memory_guard.tool_size(shared.pid)
    assert 60 * MB <= size < 90 * MB
    monkeypatch.setattr(memory_guard.os, "getpid", lambda: shared.pid)
    assert memory_guard.tool_size(shared.pid) is None


LOCKED = """
import ast, resource, subprocess, sys
from app.services import memory_guard
memory_guard.keep_own_code()
later = bytearray(300 << 20)  # memory and stack can still grow
later.extend(bytes(100 << 20))
try:
    ast.parse("X = " + "-" * 200_000 + "1")
except MemoryError:
    pass
print(next(line.split()[1] for line in open("/proc/self/status") if line.startswith("VmLck")))
print(subprocess.check_output([sys.executable, "-c", "import resource; print(resource.getrlimit(resource.RLIMIT_MEMLOCK))"], text=True))
"""


@pytest.mark.skipif(resource.getrlimit(resource.RLIMIT_MEMLOCK)[1] != resource.RLIM_INFINITY, reason="may not lock memory here")
def test_the_server_s_code_is_locked_and_the_tools_can_lock_nothing():
    locked, tools = subprocess.check_output([sys.executable, "-c", LOCKED], text=True, cwd=Path(__file__).parents[1]).split("\n")[:2]
    assert 5_000 < int(locked) < 100_000 and tools == "(0, 0)"


def test_it_goes_on_if_it_may_not_lock_its_code(cgroup, take, monkeypatch, caplog):
    def refused():
        raise OSError(12, "mlock: Cannot allocate memory")

    tool = take("tool", 20)
    cgroup(str(600 * MB), 500)
    monkeypatch.setattr(memory_guard, "keep_own_code", refused)
    watch_for(0.3)
    assert tool.wait(5) == -9 and "not locked in memory" in caplog.text


def test_without_a_limit_it_does_not_stay(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_guard, "CGROUP", tmp_path / "none")
    assert memory_guard.limit() is None
    asyncio.run(asyncio.wait_for(memory_guard.watch(), 1))


def test_it_goes_on_after_an_error(cgroup, take, monkeypatch, tmp_path):
    tool, real = take("tool", 20), asyncio.sleep
    cgroup(str(600 * MB), 500)
    (tmp_path / "memory.stat").rename(tmp_path / "gone")

    async def sleep(seconds: float) -> None:
        if seconds == 5:  # after the error
            (tmp_path / "gone").rename(tmp_path / "memory.stat")
        await real(0.01)

    monkeypatch.setattr(memory_guard.asyncio, "sleep", sleep)
    watch_for(0.3)
    assert tool.wait(5) == -9


def test_the_server_starts_and_stops_it(monkeypatch):
    seen = []

    async def watch():
        seen.append("on")
        try:
            await asyncio.sleep(60)
        finally:
            seen.append("off")

    monkeypatch.setattr(memory_guard, "watch", watch)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert seen == ["on"]
    assert seen == ["on", "off"]


@pytest.mark.parametrize("command, killed", [("sleep 30", True), ("echo x; exit 1", False), ("exit 0", False)])
def test_how_the_sandbox_shows_that_its_command_was_killed(command, killed):
    """The unshare that is installed here, so a newer one that says it otherwise is noticed."""
    try:
        cmd = sandbox.without_network(["sh", "-c", f"echo ready; {command}"])
    except sandbox.SandboxError:
        pytest.skip("no network sandbox here")
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as p:
        assert p.stdout.readline() == "ready\n"
        if killed:  # from outside, as the guard does: in its own PID namespace it is safe from itself
            inner = Path(f"/proc/{p.pid}/task/{p.pid}/children").read_text().split()
            os.kill(int(inner[0]), signal.SIGKILL)
        last = (p.stdout.read().splitlines() or [""])[-1]
        assert sandbox.was_killed(p.wait(20), last) is killed
