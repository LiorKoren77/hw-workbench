"""Shared pieces for tools that run on files the agent wrote: bsc and SymbiYosys.

Such a tool never reads the workspace. Its adapter reads the inputs itself (regular
files, no links, size-capped), checks them, and copies those exact bytes into a new run
directory under ``build/``; the tool runs on that copy under Landlock (``landlock_exec``),
with no network and its own PID namespace (``sandbox.without_network``). Its output is
read in chunks with line and count caps, and the run directory is removed afterwards.
"""

import asyncio
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path

from app.services import landlock_exec

logger = logging.getLogger(__name__)

# One heavy tool run at a time (a bsc compile or a formal check): each may use most of
# its memory cap, and the app container has 1500 MB, shared with uvicorn.
heavy_tool_slot = asyncio.Semaphore(1)

_READ_CHUNK = 64 * 1024


def jailed(cmd: list[str], ro: list[Path], rw: list[Path]) -> list[str]:
    """cmd under landlock_exec: it can read ro, write rw, and reach nothing else."""
    args = [sys.executable, "-I", landlock_exec.__file__]
    for flag, paths in (("--ro", ro), ("--rw", rw)):
        for p in paths:
            args += [flag, str(p)]
    return [*args, "--", *cmd]


def no_symlink_between(root: Path, rel: str) -> bool:
    p = root
    for part in Path(rel).parts:
        p = p / part
        if p.is_symlink():
            return False
    return True


def read_regular(name: str, limit: int, dir_fd: int | None = None) -> bytes:
    """The bytes of a regular file, not following a link at its last component and never
    blocking on a FIFO. Raises ValueError for anything else or a file over limit."""
    shown = os.path.basename(name)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError(f"{shown}: cannot be opened as a regular file ({exc.strerror})") from exc
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{shown}: not a regular file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{shown}: larger than {limit // 1024} KiB")
    return data


def read_beneath(root: Path, rel: str, limit: int) -> bytes:
    """read_regular for root/rel, opening every directory on the way without following a
    link, so no link (or one swapped in meanwhile) leads the read outside root."""
    parts = Path(rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts) or Path(rel).is_absolute():
        raise ValueError("not a plain relative path")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as exc:
                raise ValueError(f"{part} is not a directory ({exc.strerror})") from exc
            os.close(fd)
            fd = nxt
        return read_regular(parts[-1], limit, dir_fd=fd)
    finally:
        os.close(fd)


def new_run_dir(root: Path, build_dir: str, run_id: str, subdirs: tuple[str, ...]) -> Path:
    """A new, private directory under root/build_dir (which must not be a link)."""
    if not no_symlink_between(root, build_dir):
        raise ValueError(f"{build_dir} must not be a symbolic link")
    parent = root / build_dir
    parent.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", run_id)[:32] or "run"
    run_dir = Path(tempfile.mkdtemp(prefix=f"{safe}-", dir=parent))
    for sub in subdirs:
        (run_dir / sub).mkdir(parents=True)
    return run_dir


def remove_tree(path: Path) -> None:
    """Remove a run directory, also what the run made unreadable (chmod 000); links are
    removed, never followed. A failure is logged, not raised."""
    stack = [str(path)]
    while stack:
        d = stack.pop()
        if os.path.islink(d) or not os.path.isdir(d):
            continue
        try:
            os.chmod(d, 0o700)
            stack += [e.path for e in os.scandir(d) if e.is_dir(follow_symlinks=False)]
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)
    if os.path.lexists(path):
        logger.warning("could not remove run directory %s", path)


class CappedOutput:
    """A tool's output, read in chunks: lines past max_lines are counted, not kept, and
    each line (also one with no end yet) is cut at max_chars."""

    def __init__(self, max_lines: int, max_chars: int, tail_lines: int = 0):
        self.max_lines, self.max_chars = max_lines, max_chars
        self.lines: list[str] = []
        self.dropped = 0
        self.timed_out = False
        # The last tail_lines lines, also those past max_lines: a tool's final status line
        # is not lost when its output is long.
        self._tail: deque[tuple[int, str]] = deque(maxlen=tail_lines or None)
        self._seen = 0
        self._tail_lines = tail_lines

    def all_kept(self) -> list[str]:
        """The kept lines, then the tail lines that came after them."""
        return self.lines + [line for i, line in self._tail if i >= len(self.lines)]

    def _keep(self, raw: bytes) -> str | None:
        line = raw[:self.max_chars].decode("utf-8", errors="replace").rstrip()
        if self._tail_lines:
            self._tail.append((self._seen, line))
        self._seen += 1
        if len(self.lines) >= self.max_lines:
            self.dropped += 1
            return None
        self.lines.append(line)
        return line

    async def stream(self, stdout: asyncio.StreamReader, deadline: float) -> AsyncIterator[str]:
        """Yield each kept line until EOF; on the deadline (time.monotonic()), set timed_out."""
        pending = b""
        while True:
            try:
                chunk = await asyncio.wait_for(stdout.read(_READ_CHUNK), max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                self.timed_out = True
                return
            if not chunk:
                break
            *complete, pending = (pending + chunk).split(b"\n")
            if len(pending) > self.max_chars:  # a line with no end yet: cut it here
                complete.append(pending)
                pending = b""
            for raw in complete:
                line = self._keep(raw)
                if line is not None:
                    yield line
        if pending:
            self._keep(pending)
