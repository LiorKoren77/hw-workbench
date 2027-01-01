"""Shared pieces for tools that run on files the agent wrote: bsc, SymbiYosys and simulations.

Such a tool never reads the workspace. Its adapter reads the inputs itself (regular
files, no links, size-capped), checks them, and copies those exact bytes into a new run
directory under ``build/``; the tool runs on that copy under Landlock (``landlock_exec``),
with no network and its own PID namespace (``sandbox.without_network``). Its output is
read in chunks with line and count caps, and the run directory is removed afterwards.
"""

import asyncio
import contextlib
import errno
import itertools
import logging
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

from app.services import landlock_exec
from app.services.sandbox import to_the_end

logger = logging.getLogger(__name__)

# One heavy tool run at a time (a bsc compile, a formal check or a simulation): each may
# use most of the app container's memory, which it shares with uvicorn (see memory_guard).
heavy_tool_slot = asyncio.Semaphore(1)

_READ_CHUNK = 64 * 1024
MAX_LINE_BYTES = 64 * 1024  # of a line of Verilator's or a simulation's output
_LISTED = 10_000  # entries of a directory that are held in memory at a time, when it is removed


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " [cut]"


async def to_thread_to_the_end(func: Callable, *args, on_cancel: Callable[[], None] | None = None):
    """asyncio.to_thread, but a cancel is passed on only once func is done (to_the_end). A
    cancel does not stop the thread, and it must not work on the files or in the memory of the
    next run. on_cancel can tell func to stop early."""
    return await to_the_end(asyncio.to_thread(func, *args), on_cancel)


def jailed(cmd: list[str], ro: list[Path], rw: list[Path], cache: list[Path] | None = None) -> list[str]:
    """cmd under landlock_exec: it can read ro, write rw and cache, and reach nothing else."""
    args = [sys.executable, "-I", landlock_exec.__file__]
    for flag, paths in (("--ro", ro), ("--rw", rw), ("--cache", cache or [])):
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


class TooLarge(ValueError):
    """A file over the limit of the one that reads it."""


def _open_regular(name: str, dir_fd: int | None) -> int:
    """An fd of a regular file, not following a link at its last component and never blocking on
    a FIFO. Raises ValueError for anything else."""
    shown = os.path.basename(name)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError(f"{shown}: cannot be opened as a regular file ({exc.strerror})") from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):  # before fdopen, which refuses a directory itself
        os.close(fd)
        raise ValueError(f"{shown}: not a regular file")
    return fd


def read_regular(name: str, limit: int, dir_fd: int | None = None) -> bytes:
    """The bytes of a regular file (_open_regular). Raises TooLarge for one over limit."""
    with os.fdopen(_open_regular(name, dir_fd), "rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise TooLarge(f"{os.path.basename(name)}: larger than {limit // 1024} KiB")
    return data


def open_parent_beneath(root: Path, rel: str) -> tuple[int, str]:
    """(an fd of rel's directory, opened from root without following a link on the way;
    rel's last part). The caller closes the fd."""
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
    except BaseException:
        os.close(fd)
        raise
    return fd, parts[-1]


def read_beneath(root: Path, rel: str, limit: int) -> bytes:
    """read_regular for root/rel, opening every directory on the way without following a
    link, so no link (or one swapped in meanwhile) leads the read outside root."""
    fd, name = open_parent_beneath(root, rel)
    try:
        return read_regular(name, limit, dir_fd=fd)
    finally:
        os.close(fd)


def copy_beneath(root: Path, rel: str, target: Path, limit: int) -> int:
    """Copy root/rel, reached as read_beneath does, to the new file target, a piece at a time.
    Returns its size. Raises TooLarge for one over limit."""
    fd, name = open_parent_beneath(root, rel)
    try:
        source = _open_regular(name, fd)
    finally:
        os.close(fd)
    size = 0
    with os.fdopen(source, "rb") as f, target.open("xb") as out:
        while piece := f.read(1024 * 1024):
            size += len(piece)
            if size > limit:
                raise TooLarge(f"{name}: larger than {limit // 1024} KiB")
            out.write(piece)
    return size


def is_temporary(name: str) -> bool:
    """A file that write_beneath, or bsc_compile when it publishes, renames when it is complete."""
    return name.startswith(".") and name.endswith(".tmp")


def write_beneath(root: Path, rel: str, data: bytes) -> None:
    """Create or replace the file root/rel, reached as read_beneath does; its directory must
    exist and be writable. The file has the old content or all of the new one, also when the
    write fails (disk full) or the server is killed in the middle, which can leave a
    temporary file behind (is_temporary)."""
    fd, name = open_parent_beneath(root, rel)
    tmp = f".{secrets.token_hex(8)}.tmp"
    try:
        mode = None
        with contextlib.suppress(FileNotFoundError):
            old = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(old.st_mode):
                raise ValueError(f"{name}: not a regular file")
            if not os.access(name, os.W_OK, dir_fd=fd):  # a rename would not ask
                raise PermissionError(errno.EACCES, "The file is read-only", name)
            mode = stat.S_IMODE(old.st_mode)
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                      0o666 if mode is None else 0o600, dir_fd=fd)
        try:
            with os.fdopen(out, "wb") as f:
                f.write(data)
                if mode is not None:
                    os.fchmod(f.fileno(), mode)
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=fd)
            raise
    finally:
        os.close(fd)


def regular_size_beneath(root: Path, rel: str) -> int:
    """The size of root/rel, reached as read_beneath does; ValueError unless it is a
    regular file."""
    fd, name = open_parent_beneath(root, rel)
    try:
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as exc:
            raise ValueError(f"{name}: cannot be read ({exc.strerror})") from exc
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{name}: not a regular file")
        return st.st_size
    finally:
        os.close(fd)


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _mkdir_beneath(fd: int, rel: str, mode: int, what: str) -> int:
    """Create (if missing) and open each part of rel under the directory fd, never through
    a link. Returns an fd of the last part; the fd passed in is closed, also on an error."""
    try:
        for part in Path(rel).parts:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, mode, dir_fd=fd)
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                raise ValueError(f"{what} must not be a symbolic link ({exc.strerror})") from exc
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def new_run_dir(root: Path, build_dir: str, run_id: str, subdirs: tuple[str, ...]) -> Path:
    """A new, private directory under root/build_dir. Every directory is made and opened
    from its parent's fd, without following a link, so a link swapped in under build/
    cannot place the run (and its Landlock write rule) elsewhere."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", run_id)[:32] or "run"
    fd = _mkdir_beneath(os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC), build_dir, 0o755, build_dir)
    try:
        for _ in range(100):
            name = f"{safe}-{secrets.token_hex(4)}"
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
                break
            except FileExistsError:
                continue
        else:
            raise ValueError("could not create a run directory")
        for sub in subdirs:
            os.close(_mkdir_beneath(os.open(name, _DIR_FLAGS, dir_fd=fd), sub, 0o700, build_dir))
        run_dir = root / build_dir / name
        # The path names the directory just made (nothing was swapped in meanwhile).
        made = os.stat(name, dir_fd=fd, follow_symlinks=False)
        seen = os.stat(run_dir, follow_symlinks=False)
        if (made.st_dev, made.st_ino) != (seen.st_dev, seen.st_ino):
            raise ValueError(f"{build_dir} changed while the run directory was made")
    finally:
        os.close(fd)
    return run_dir


# Older than any run can be: another server process may have its own run in the same workspace.
LEFTOVER_AGE_S = 3600.0
_RUN_DIR_RE = re.compile(r"[A-Za-z0-9_-]{1,32}-[0-9a-f]{8}")


def remove_leftovers(root: Path, build_dir: str) -> None:
    """Remove the run directories that a server which was killed or restarted left under
    root/build_dir. Never through a link, and nothing that new_run_dir did not make."""
    fd = _mkdir_beneath(os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC), build_dir, 0o755, build_dir)
    try:
        with os.scandir(fd) as entries:
            names = [e.name for e in entries if _RUN_DIR_RE.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
        for name in names:
            with contextlib.suppress(OSError):  # another server process did it, or it cannot be read
                if time.time() - os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime > LEFTOVER_AGE_S:
                    remove_tree(Path(f"/proc/self/fd/{fd}/{name}"))
    finally:
        os.close(fd)


class NoRunDirectory(Exception):
    pass


@contextlib.asynccontextmanager
async def run_directory(root: Path, build_dir: str, run_id: str, subdirs: tuple[str, ...]) -> AsyncIterator[Path]:
    """new_run_dir for the time of a run. It is removed at the end, also when the run is
    cancelled while it is being made. Raises NoRunDirectory if it cannot be made."""
    made: list[Path] = []

    def make() -> None:
        with contextlib.suppress(OSError):  # what an earlier run left is no reason to refuse this one
            remove_leftovers(root, build_dir)
        made.append(new_run_dir(root, build_dir, run_id, subdirs))

    try:
        try:
            await to_thread_to_the_end(make)
        except (OSError, ValueError) as exc:
            raise NoRunDirectory(str(exc)) from exc
        yield made[0]
    finally:
        for run_dir in made:
            await to_thread_to_the_end(remove_tree, run_dir)


def _open_dir(parent_fd: int, name: str) -> int | None:
    """An fd of the directory name under parent_fd, made readable and writable first (a run can
    make it neither). None for anything else, also for a link."""
    try:
        pfd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
    except OSError:
        return None
    try:
        # An O_PATH fd cannot be fchmod-ed; its /proc entry names exactly that directory.
        proc = f"/proc/self/fd/{pfd}"
        os.chmod(proc, 0o700)
        return os.open(proc, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return None
    finally:
        os.close(pfd)


def _empty(fd: int, top: int, names: Iterator[str]) -> bool:
    """Remove all that is in the directory fd, which is top or in it; False if there was nothing to
    do. A directory further down is moved up into top, under one of names: what a run made can be
    nested deeper than a function can call itself, or a path be long. And it can be more than fits
    in memory, so only a part is listed at a time."""
    changed, again = False, True
    while again:
        again = False
        with os.scandir(fd) as entries:
            found = [(e.name, e.is_dir(follow_symlinks=False)) for e in itertools.islice(entries, _LISTED)]
        for name, is_dir in found:
            with contextlib.suppress(OSError):  # it stays, and is told of at the end
                if not is_dir:
                    os.unlink(name, dir_fd=fd)
                elif (child := _open_dir(fd, name)) is None:
                    continue
                else:  # it is open, so it was made writable: another cannot be moved
                    try:
                        if fd == top:
                            again |= _empty(child, top, names)
                    finally:
                        os.close(child)
                    if fd == top:
                        os.rmdir(name, dir_fd=top)
                    else:
                        os.rename(name, next(names), src_dir_fd=fd, dst_dir_fd=top)
                again = True
        changed |= again
    return changed


def remove_tree(path: Path) -> None:
    """Remove a run directory, also what the run made unreadable (mode 000); links are removed,
    never followed. A failure is logged, not raised."""
    with contextlib.suppress(OSError):
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            if (top := _open_dir(parent, path.name)) is not None:
                try:
                    tag = secrets.token_hex(8)
                    _empty(top, top, (f"{tag}-{i}" for i in itertools.count()))
                finally:
                    os.close(top)
                os.rmdir(path.name, dir_fd=parent)
        finally:
            os.close(parent)
    if os.path.lexists(path):
        logger.warning("could not remove run directory %s", path)


async def read_lines(
    stdout: asyncio.StreamReader, max_bytes: int, deadline: float | None = None
) -> AsyncIterator[str]:
    """Each line of a tool's output until EOF. A line (also one with no end yet) is cut at
    max_bytes, and its rest is dropped, so it never starts a line of its own. `async for line
    in stdout` raises ValueError instead, for a line over 64 KiB. Raises TimeoutError at the
    deadline (time.monotonic())."""
    def text(raw: bytes) -> str:
        return raw[:max_bytes].decode("utf-8", errors="replace").rstrip()

    pending = b""
    dropping = False  # inside a line already cut: skip to its end
    while True:
        left = None if deadline is None else max(0.0, deadline - time.monotonic())
        chunk = await asyncio.wait_for(stdout.read(_READ_CHUNK), left)
        if not chunk:
            break
        if dropping:
            end = chunk.find(b"\n")
            if end < 0:
                continue
            chunk, dropping = chunk[end + 1:], False
        *complete, pending = (pending + chunk).split(b"\n")
        if len(pending) > max_bytes:  # a line with no end yet: cut it here
            complete.append(pending)
            pending, dropping = b"", True
        for raw in complete:
            yield text(raw)
    if pending:
        yield text(pending)


class CappedOutput:
    """A tool's output, read by read_lines: lines past max_lines are counted, not kept.
    on_line sees every line, also those, so a tool's final status is not lost when its
    output is long."""

    def __init__(self, max_lines: int, max_chars: int, on_line: Callable[[str], None] | None = None):
        self.max_lines, self.max_chars = max_lines, max_chars
        self.on_line = on_line
        self.lines: list[str] = []
        self.dropped = 0
        self.timed_out = False

    async def stream(self, stdout: asyncio.StreamReader, deadline: float) -> AsyncIterator[str]:
        """Yield each kept line until EOF; on the deadline (time.monotonic()), set timed_out."""
        try:
            async with contextlib.aclosing(read_lines(stdout, self.max_chars, deadline)) as lines:
                async for line in lines:
                    if self.on_line is not None:
                        self.on_line(line)
                    if len(self.lines) >= self.max_lines:
                        self.dropped += 1
                        continue
                    self.lines.append(line)
                    yield line
        except TimeoutError:
            self.timed_out = True
