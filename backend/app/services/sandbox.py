"""Containment helpers for EDA tool runs.

- ``resolve_in_workspace`` keeps every path a tool touches inside workspace/.
- ``without_network`` runs a subprocess in its own empty network namespace, so a
  simulation (cocotb Python, Verilator ``$system``) cannot upload or download data, and
  in its own PID namespace, so it cannot signal the server, and nothing it starts
  outlives it (even a process that left the group with setsid). Each file it writes is
  capped at MAX_FILE_BYTES.
- ``tool_env`` is the minimal environment a tool gets: no API keys or other secrets.
- ``spawn_contained`` starts a tool in its own process group; inside a
  ``process_scope`` every such group is killed when the scope exits or is cancelled.
"""

import asyncio
import contextlib
import contextvars
import fnmatch
import functools
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from pathlib import Path

# Escape hatch for machines without unprivileged user namespaces. Off by default: fail closed.
ALLOW_NETWORK_ENV = "HW_SANDBOX_ALLOW_NETWORK"


class SandboxError(RuntimeError):
    """A tool run was refused because it could not be contained."""


def resolve_in_workspace(root: Path, rel_path: str) -> Path:
    """Resolve rel_path under root, refusing absolute paths and anything that escapes root."""
    root = root.resolve()
    target = (root / rel_path).resolve()
    if not target.is_relative_to(root):
        raise SandboxError(f"Path escapes workspace: {rel_path}")
    return target


# --fork makes the tool PID 1 of the new namespace; when it exits (or --kill-child: when
# unshare is killed) the kernel kills every process left in the namespace, and with --ipc it
# removes the System V shared memory, queues and semaphores that the tool made.
UNSHARE_ARGS = ("--net", "--ipc", "--pid", "--fork", "--kill-child", "--map-root-user")
# Largest file a tool may write (waveforms included); stops one run filling the disk with a
# single file. prlimit is skipped where it is not installed.
MAX_FILE_BYTES = 1024**3


def _with_limits(cmd: list[str], memory_cap: int | None = None) -> list[str]:
    if shutil.which("prlimit"):
        cap = [f"--as={memory_cap}"] if memory_cap else []
        return ["prlimit", f"--fsize={MAX_FILE_BYTES}", *cap, "--core=0", "--", *cmd]
    return cmd


@functools.cache
def _unshare_works() -> bool:
    unshare = shutil.which("unshare")
    if not unshare:
        return False
    probe = subprocess.run(
        [unshare, *UNSHARE_ARGS, "true"],
        capture_output=True,
        check=False,
        timeout=10,
    )
    return probe.returncode == 0


def was_killed(returncode: int, last_line: str) -> bool:
    """Did SIGKILL end the command of without_network? With its output joined (stderr=STDOUT). The
    unshare of the image wants to end by the same signal, cannot, and exits with 1 and this line."""
    return returncode in (-9, 137) or (returncode == 1 and last_line.startswith("unshare: sigprocmask"))


def without_network(cmd: list[str], memory_cap: int | None = None) -> list[str]:
    """Wrap cmd so it runs with no network access (loopback only, and it is down), in its
    own PID and IPC namespaces, with a per-file size limit, and with memory_cap bytes of address
    space for each of its processes."""
    if _unshare_works():
        return ["unshare", *UNSHARE_ARGS, "--", *_with_limits(cmd, memory_cap)]
    if os.getenv(ALLOW_NETWORK_ENV) == "1":
        return _with_limits(cmd, memory_cap)
    raise SandboxError(
        f"Cannot isolate the tool from the network: `unshare {' '.join(UNSHARE_ARGS)}` is not "
        f"available. Enable unprivileged user namespaces, or set {ALLOW_NETWORK_ENV}=1 to run "
        "tools with network access."
    )


# ---------------- environment ----------------

# Variables a tool run may inherit. Everything else (API keys, cloud credentials, ...) is dropped.
_ENV_ALLOW_EXACT = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TMPDIR", "TZ",
    "VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "LD_LIBRARY_PATH",
    "VERILATOR_ROOT", "SIM", "TOPLEVEL", "TOPLEVEL_LANG", "MODULE", "TESTCASE", "RANDOM_SEED",
    "WAVES", "CC", "CXX", "CFLAGS", "CXXFLAGS", "LDFLAGS", "CPPFLAGS",
})
_ENV_ALLOW_PREFIXES = ("LC_", "COCOTB_", "PYGPI_", "GPI_", "VERILATOR_")
# Never passed, even if allowlisted above.
_ENV_DENY_PATTERNS = ("*KEY*", "*TOKEN*", "*SECRET*", "*PASSWORD*", "*PASSWD*", "*CREDENTIAL*", "*AUTH*")


def _env_name_allowed(name: str) -> bool:
    upper = name.upper()
    if any(fnmatch.fnmatchcase(upper, pat) for pat in _ENV_DENY_PATTERNS):
        return False
    return upper in _ENV_ALLOW_EXACT or upper.startswith(_ENV_ALLOW_PREFIXES)


def tool_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """A minimal environment for a tool subprocess, built from base (default: os.environ)."""
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if _env_name_allowed(k)}
    # The Makefile calls cocotb-config: make sure the backend's own venv is reachable even
    # when the server was started as .venv/bin/python without activating the venv.
    if sys.prefix != sys.base_prefix:
        venv_bin = str(Path(sys.executable).parent)
        path = env.get("PATH", os.defpath)
        if venv_bin not in path.split(os.pathsep):
            env["PATH"] = f"{path}{os.pathsep}{venv_bin}" if path else venv_bin
    env.setdefault("PATH", os.defpath)
    return env


# ---------------- process lifetime ----------------

KILL_GRACE_SEC = 2.0

_scope: contextvars.ContextVar[set[asyncio.subprocess.Process] | None] = contextvars.ContextVar(
    "sandbox_process_scope", default=None
)


async def spawn_contained(cmd: list[str], **kwargs) -> asyncio.subprocess.Process:
    """create_subprocess_exec in a new session with tool_env(), registered with the current scope.

    The child (``unshare``) is a process-group leader, and the tool it forks (make,
    verilator, the sim binary, cocotb's Python) inherits that group.
    """
    kwargs.setdefault("env", tool_env())
    proc = await asyncio.create_subprocess_exec(*cmd, start_new_session=True, **kwargs)
    procs = _scope.get()
    if procs is not None:
        procs.add(proc)
    return proc


def _signal_group(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


async def to_the_end(work: Coroutine, on_cancel: Callable[[], None] | None = None):
    """Await work, but pass a cancel (or several) on only once it is done, unlike asyncio.shield:
    the caller does not go on, or give up what work still uses, before that. on_cancel can tell
    work to stop early."""
    task = asyncio.ensure_future(work)
    cancelled = None
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError as exc:
            cancelled = exc
            if on_cancel is not None:
                on_cancel()
    error = task.exception()
    if cancelled or error:
        raise cancelled or error
    return task.result()


async def kill_process_group(proc: asyncio.subprocess.Process, grace: float = KILL_GRACE_SEC) -> None:
    """SIGTERM the process group of proc, wait up to grace seconds, then SIGKILL it.

    Also sweeps up children left behind by a leader that already exited.
    """
    pgid = proc.pid  # start_new_session=True: pgid == pid
    try:
        if proc.returncode is None and _signal_group(pgid, signal.SIGTERM):
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), grace)
    finally:
        _signal_group(pgid, signal.SIGKILL)
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(proc.wait()), grace)


@contextlib.asynccontextmanager
async def process_scope() -> AsyncIterator[set[asyncio.subprocess.Process]]:
    """Kill every process group spawn_contained starts in this task, on exit or cancellation."""
    procs: set[asyncio.subprocess.Process] = set()
    token = _scope.set(procs)
    try:
        yield procs
    finally:
        _scope.reset(token)
        if procs:
            await to_the_end(_kill_all(procs))


async def _kill_all(procs: set[asyncio.subprocess.Process]) -> None:
    await asyncio.gather(*(kill_process_group(p) for p in procs), return_exceptions=True)
