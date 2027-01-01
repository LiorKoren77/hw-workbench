"""Ends a tool before the container runs out of memory.

The kernel does that too, but late: with little left it first drops the program code that it can
read from the disk again, the server's as well, and then reads it again and again. On the small VM
(compose.yml: mem_limit) one proof that was too large kept the whole site waiting for a minute.

So this ends the largest tool process while there is still room for that code. The tool then reports
it like one that the kernel has ended. Memory can also fill up between two looks, so the server's own
code is locked in memory: it goes on answering, and looks again. Without a limit (on a developer's
computer) nothing is watched.
"""

import asyncio
import ctypes
import logging
import os
import resource
import select
import signal
from pathlib import Path

logger = logging.getLogger(__name__)

CGROUP = Path("/sys/fs/cgroup")
PROC = Path("/proc")
# Kept free for program code: the server's, Python's and that of the tools.
HEADROOM_BYTES = 120 * 1024 * 1024
INTERVAL_S = 0.1  # a look takes 0.04 ms
# The largest tool has less than this: perhaps the memory of one that has just ended is not free yet.
SMALL_BYTES = 10 * 1024 * 1024
SMALL_LOOKS = 5  # so look again this often, before it is ended all the same: there can be many
END_S = 2.0  # how long a process that was ended may take to give its memory back


def limit() -> int | None:
    """The container's memory limit in bytes, or None."""
    try:
        return int((CGROUP / "memory.max").read_text())
    except (OSError, ValueError):  # no cgroup v2 here, or "max"
        return None


def in_use() -> int:
    """What the kernel cannot drop: the memory of processes, and files that are only in memory."""
    stat = dict(line.split() for line in (CGROUP / "memory.stat").read_text().splitlines())
    return int(stat["anon"]) + int(stat["shmem"])


def keep_own_code() -> None:
    """The kernel may not drop the code of this process any more: its program and libraries, read
    from the disk. OSError if it may not lock that much (compose.yml: memlock). Not mlockall: a
    locked stack could not grow with the limit below, and the server would crash. With it, the
    tools, which inherit it, can lock nothing."""
    libc = ctypes.CDLL(None, use_errno=True)
    for line in (PROC / "self/maps").read_text().splitlines():
        place, rights, _, _, inode, *_ = line.split()
        if inode != "0" and rights.startswith("r-"):  # from a file, and not written to
            start, end = (int(x, 16) for x in place.split("-"))
            if libc.mlock(ctypes.c_void_p(start), ctypes.c_size_t(end - start)) != 0:
                raise OSError(ctypes.get_errno(), "mlock: " + os.strerror(ctypes.get_errno()))
    resource.setrlimit(resource.RLIMIT_MEMLOCK, (0, 0))


def tool_size(pid: int) -> tuple[int, str] | None:
    """Bytes and name of a process of a tool: one that landlock_exec.end_first has marked, so never
    the server. None for any other, and for one that has ended."""
    try:
        if pid == os.getpid() or int((PROC / str(pid) / "oom_score_adj").read_text()) != 1000:
            return None
        status = dict(line.split(":", 1) for line in (PROC / str(pid) / "status").read_text().splitlines())
        return sum(int(status[kind].split()[0]) for kind in ("RssAnon", "RssShmem")) * 1024, status["Name"].strip()
    except (OSError, ValueError, KeyError):
        return None


def largest_tool() -> tuple[int, int, str] | None:
    """Process id, bytes and name of the largest process of a tool."""
    pids = [int(entry.name) for entry in PROC.iterdir() if entry.name.isdigit()]
    return max(((pid, *found) for pid in pids if (found := tool_size(pid))), key=lambda t: t[1], default=None)


async def end(pid: int, line: int) -> bool:
    """SIGKILL for this tool, and wait until its memory is free. False if it has ended by itself.
    The descriptor stands for the process, also when its number already belongs to another one."""
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return False
    try:
        if tool_size(pid) is None:
            return False
        signal.pidfd_send_signal(fd, signal.SIGKILL)
        ended = select.poll()
        ended.register(fd, select.POLLIN)
        for _ in range(int(END_S / 0.05)):
            if in_use() <= line or ended.poll(0):
                break
            await asyncio.sleep(0.05)
        return True
    except ProcessLookupError:
        return False
    finally:
        os.close(fd)


async def watch() -> None:
    """Runs as long as the server does."""
    most = limit()
    if most is None:
        return
    try:
        keep_own_code()
    except OSError:
        logger.exception("The server's code is not locked in memory: a tool that takes much can make the site slow")
    line = most - HEADROOM_BYTES
    small = 0
    while True:
        await asyncio.sleep(INTERVAL_S)
        try:
            if in_use() <= line or (tool := largest_tool()) is None:
                small = 0
                continue
            pid, size, name = tool
            if size < SMALL_BYTES and small < SMALL_LOOKS:
                small += 1
                continue
            if await end(pid, line):
                logger.warning("Ended %s: it took %d MB, and the server has %d MB for everything", name, size >> 20, most >> 20)
        except (OSError, ValueError, KeyError):
            logger.exception("The memory guard could not look")
            await asyncio.sleep(5)
