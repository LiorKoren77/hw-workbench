"""Compile a Bluespec Haskell (.bs) design to Verilog with bsc.

bsc runs a .bs design as a program while it elaborates it, so a compile is contained like
a simulation, and more:
- bsc never reads the workspace. Each ``.bs`` package in the top file's directory is read
  here (a regular file, not a link, size-capped), passes ``check_bh_source``, and those
  exact bytes are copied into a new run directory, ``build/bsc/<run id>-XXXX/src``. bsc
  compiles that copy: a file changed after the check, a ``.bsv``/``.bo`` beside it, or the
  rest of the workspace never reach it.
- Its package path is its own library first, then the copy: a ``Prelude.bs`` cannot
  replace the library's. Every path on its command line is one this module builds.
- It runs without network, in its own PID namespace (``sandbox.without_network``), and
  under Landlock (``landlock_exec``): it may read the toolchain and the copy, and create
  only directories and regular files in ``<run>/out``. It cannot make links, FIFOs or
  devices, and no other file, ``/proc`` included, is readable.
- Its heap is capped (``GHCRTS``), the run has a timeout, the output kept here is capped,
  and one compile runs at a time.
- Its Verilog reaches ``rtl_gen/`` only if bsc succeeded and every file it wrote is a
  regular, size-capped ``<module>.v`` that passes ``check_hdl_source``: all files or none.
"""

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path

from pydantic import BaseModel, Field

from app.adapters.base import ToolAdapter
from app.agent.policy import PolicyError, check_bh_source, check_hdl_source
from app.models import Diagnostic, Ident, ToolCapability, ToolRunResult
from app.services import landlock_exec
from app.services.hdl_guard import bsc_home
from app.services.sandbox import (
    SandboxError,
    kill_process_group,
    resolve_in_workspace,
    spawn_contained,
    tool_env,
    without_network,
)

logger = logging.getLogger(__name__)

BUILD_DIR = "build/bsc"
OUT_DIR = "rtl_gen"
# bsc raises any -M below its own suggested heap (-H256m) to 256 MB. 512 MB leaves room in
# the app container's 1500 MB for uvicorn and one simulation.
HEAP_CAP = "512m"
COMPILE_TIMEOUT_S = 120.0
MAX_DIAGNOSTICS = 50
MAX_SOURCE_BYTES = 1024 * 1024        # per .bs file
MAX_SOURCES = 200                     # .bs files in the design's directory
MAX_VERILOG_BYTES = 8 * 1024 * 1024   # per generated .v file
MAX_VERILOG_FILES = 64
MAX_VERILOG_TOTAL = 32 * 1024 * 1024  # all generated .v files of one run
MAX_LOG_LINES = 2000                  # bsc output kept and streamed; the rest is counted
MAX_LINE_CHARS = 2000
_READ_CHUNK = 64 * 1024

_PACKAGE_FILE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.bs")
_MODULE_FILE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.v")
_LOC_RE = re.compile(r'^(Error|Warning): "([^"]+)", line (\d+), column (\d+): \((\w+)\)\s*$')
_BARE_RE = re.compile(r"^(Error|Warning): (.*)$")

# One compile at a time: each bsc may use HEAP_CAP of the container's memory.
_compile_slots = asyncio.Semaphore(1)


class BscCompileParams(BaseModel):
    file: str = Field(
        description="The top .bs file, relative to the workspace (e.g. bh/GCD.bs). Packages it "
        "imports must be .bs files in the same directory.",
    )
    top: Ident | None = Field(
        default=None,
        description="Module to generate Verilog for (e.g. mkGCD). Omit to generate every "
        "module marked {-# verilog mkX #-}.",
    )


# ---------------- bsc's output ----------------

def parse_bsc_output(lines: list[str], src_prefix: str = "", shown_dir: str = "") -> list[Diagnostic]:
    """bsc's errors and warnings: a header line, then the message indented on later lines.
    A path under src_prefix (the staged copy) is shown as the workspace path under shown_dir.
    Errors are kept ahead of warnings when the list is capped."""
    diags: list[Diagnostic] = []
    current: dict | None = None
    for line in lines:
        if current is not None and (line.startswith(" ") or not line.strip()):
            if line.strip():
                current["message"].append(line.strip())
            continue
        if current is not None:
            diags.append(_diag(current))
            current = None
        if m := _LOC_RE.match(line):
            level, file, ln, _col, code = m.groups()
            current = {"level": level, "file": _shown(file, src_prefix, shown_dir), "line": int(ln),
                       "message": [f"({code})"]}
        elif m := _BARE_RE.match(line):
            current = {"level": m.group(1), "file": None, "line": None, "message": [m.group(2)]}
    if current is not None:
        diags.append(_diag(current))
    errors = [d for d in diags if d.severity == "error"]
    return (errors + [d for d in diags if d.severity != "error"])[:MAX_DIAGNOSTICS]


def _shown(file: str, src_prefix: str, shown_dir: str) -> str:
    if src_prefix and file.startswith(src_prefix + "/"):
        name = file[len(src_prefix) + 1:]
        return f"{shown_dir}/{name}" if shown_dir and shown_dir != "." else name
    return file


def _diag(d: dict) -> Diagnostic:
    return Diagnostic(
        severity="error" if d["level"] == "Error" else "warning",
        file=d["file"],
        line=d["line"],
        message=" ".join(d["message"]),
    )


# ---------------- command ----------------

def bsc_command(bsc: str, run: str, file_name: str, top: str | None) -> list[str]:
    """bsc's flags. run is the run directory relative to the workspace root (the working
    directory): every path here starts with it, so none can look like a flag."""
    cmd = [
        bsc, "-u", "-verilog",
        "-p", f"%/Libraries:{run}/src",
        "-bdir", f"{run}/out/bo", "-info-dir", f"{run}/out/bo", "-vdir", f"{run}/out/v",
    ]
    if top:
        cmd += ["-g", top]
    return [*cmd, f"{run}/src/{file_name}"]


def jailed(cmd: list[str], ro: list[Path], rw: list[Path]) -> list[str]:
    """cmd under landlock_exec: it can read ro, write rw, and reach nothing else."""
    args = [sys.executable, "-I", landlock_exec.__file__]
    for flag, paths in (("--ro", ro), ("--rw", rw)):
        for p in paths:
            args += [flag, str(p)]
    return [*args, "--", *cmd]


# ---------------- files ----------------

def _no_symlink_between(root: Path, rel: str) -> bool:
    p = root
    for part in Path(rel).parts:
        p = p / part
        if p.is_symlink():
            return False
    return True


def _read_regular(name: str, limit: int, dir_fd: int | None = None) -> bytes:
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


def _remove_tree(path: Path) -> None:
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
        logger.warning("could not remove bsc run directory %s", path)


class BscCompileAdapter(ToolAdapter):
    tool_id = "bsc_compile"
    display_name = "Bluespec compiler"
    capability = ToolCapability.GENERATOR
    params_model = BscCompileParams
    description = (
        "Compile a Bluespec Haskell (.bs) design to Verilog with bsc. The Verilog goes to "
        "rtl_gen/<module>.v; bsc's errors come back as diagnostics with file and line."
    )

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        cfg = BscCompileParams.model_validate(params)
        root = Path(workspace_dir).resolve()
        try:
            top_file, sources = self._read_sources(root, cfg.file)
        except (SandboxError, ValueError, OSError) as exc:
            yield f"[bsc] ERROR: {exc}"
            yield self._failed(run_id, str(exc))
            return

        shown_dir = top_file.parent.relative_to(root).as_posix() or "."
        problems = []
        for name, text in sources.items():
            try:
                check_bh_source(_join(shown_dir, name), text)
            except PolicyError as exc:
                problems.append(str(exc))
        if problems:
            for p in problems:
                yield f"[bsc] REFUSED: {p}"
            yield self._failed(run_id, "Refused to compile: " + "; ".join(problems[:8]))
            return

        home = bsc_home()
        if home is None:
            msg = "Executable not found: bsc"
            yield f"[bsc] ERROR: {msg}"
            yield self._failed(run_id, msg)
            return

        async with _compile_slots:
            try:
                run_dir = self._new_run_dir(root, run_id)
            except (OSError, ValueError) as exc:
                yield f"[bsc] ERROR: {exc}"
                yield self._failed(run_id, str(exc))
                return
            try:
                for name, text in sources.items():
                    (run_dir / "src" / name).write_text(text, encoding="utf-8")
                # aclosing: if this generator is closed early, _compile's finally (which
                # kills bsc) runs before the run directory is removed and the slot is freed.
                async with contextlib.aclosing(
                    self._compile(run_id, root, run_dir, home, cfg, top_file.name, shown_dir)
                ) as items:
                    async for item in items:
                        yield item
            finally:
                await asyncio.shield(asyncio.to_thread(_remove_tree, run_dir))

    def _read_sources(self, root: Path, rel: str) -> tuple[Path, dict[str, str]]:
        """(top file, {package file name: text}) for every .bs in its directory."""
        top = resolve_in_workspace(root, rel)
        if not _PACKAGE_FILE.fullmatch(top.name):
            raise ValueError(f"file must be a .bs file named like its package (e.g. bh/GCD.bs): {rel}")
        rel_top = top.relative_to(root).as_posix()
        for d in ("build", OUT_DIR):
            if rel_top.startswith(d + "/"):
                raise ValueError(f"The design may not be under {d}/: {rel}")
        if not top.is_file():
            raise ValueError(f"File not found in workspace: {rel}")
        names = sorted(e.name for e in os.scandir(top.parent) if _PACKAGE_FILE.fullmatch(e.name))
        if len(names) > MAX_SOURCES:
            raise ValueError(f"More than {MAX_SOURCES} .bs files beside {rel}")
        sources: dict[str, str] = {}
        dfd = os.open(top.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for name in names:
                sources[name] = _read_regular(name, MAX_SOURCE_BYTES, dir_fd=dfd).decode("utf-8", errors="replace")
        finally:
            os.close(dfd)
        if top.name not in sources:
            raise ValueError(f"File not found in workspace: {rel}")
        return top, sources

    def _new_run_dir(self, root: Path, run_id: str) -> Path:
        if not _no_symlink_between(root, BUILD_DIR):
            raise ValueError(f"{BUILD_DIR} must not be a symbolic link")
        parent = root / BUILD_DIR
        parent.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", run_id)[:32] or "run"
        run_dir = Path(tempfile.mkdtemp(prefix=f"{safe}-", dir=parent))
        for sub in ("src", "out/bo", "out/v", "out/tmp"):
            (run_dir / sub).mkdir(parents=True)
        return run_dir

    async def _compile(
        self, run_id: str, root: Path, run_dir: Path, home: Path, cfg: BscCompileParams,
        file_name: str, shown_dir: str,
    ) -> AsyncIterator[str | ToolRunResult]:
        rel_run = run_dir.relative_to(root).as_posix()
        rel_file = _join(shown_dir, file_name)
        cmd = bsc_command(str(home / "bin" / "bsc"), rel_run, file_name, cfg.top)
        yield f"[bsc] Compiling {rel_file}" + (f" (top {cfg.top})" if cfg.top else "")
        ro = [Path("/usr"), home, run_dir / "src"]
        ro += [p for p in (Path("/etc/ld.so.cache"),) if p.exists()]
        env = tool_env()
        env["GHCRTS"] = f"-M{HEAP_CAP}"
        env["TMPDIR"] = str(run_dir / "out" / "tmp")
        try:
            proc = await spawn_contained(
                without_network(jailed(cmd, ro, [run_dir / "out", Path(os.devnull)])),
                cwd=str(root),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (FileNotFoundError, SandboxError) as exc:
            msg = f"Executable not found: {exc}" if isinstance(exc, FileNotFoundError) else str(exc)
            yield f"[bsc] ERROR: {msg}"
            yield self._failed(run_id, msg)
            return

        lines: list[str] = []
        dropped = 0
        timed_out = False
        deadline = time.monotonic() + COMPILE_TIMEOUT_S
        try:
            assert proc.stdout is not None
            pending = b""
            while True:
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(_READ_CHUNK), max(0.0, deadline - time.monotonic()))
                except TimeoutError:
                    timed_out = True
                    break
                if not chunk:
                    break
                *complete, pending = (pending + chunk).split(b"\n")
                if len(pending) > MAX_LINE_CHARS:  # a line with no end yet: cut it here
                    complete.append(pending)
                    pending = b""
                for raw in complete:
                    if len(lines) >= MAX_LOG_LINES:
                        dropped += 1
                        continue
                    line = raw[:MAX_LINE_CHARS].decode("utf-8", errors="replace").rstrip()
                    lines.append(line)
                    yield line
            if pending and len(lines) < MAX_LOG_LINES:
                lines.append(pending[:MAX_LINE_CHARS].decode("utf-8", errors="replace").rstrip())
            if not timed_out:
                try:
                    await asyncio.wait_for(proc.wait(), max(0.0, deadline - time.monotonic()))
                except TimeoutError:
                    timed_out = True
        finally:
            if proc.returncode is None:
                await asyncio.shield(kill_process_group(proc))
        if dropped:
            yield f"[bsc] ({dropped} more output line(s) not shown)"
        if timed_out:
            msg = f"bsc did not finish within {COMPILE_TIMEOUT_S:.0f}s and was stopped."
            yield f"[bsc] ERROR: {msg}"
            yield self._failed(run_id, msg)
            return
        rc = proc.returncode

        diagnostics = parse_bsc_output(lines, f"{rel_run}/src", shown_dir)
        if rc == landlock_exec.LANDLOCK_UNAVAILABLE:
            diagnostics.insert(0, Diagnostic(severity="error", message=(
                "bsc was not run: this kernel has no Landlock, which keeps bsc from reading or "
                "writing host files.")))
        elif any("Heap exhausted" in ln for ln in lines):
            diagnostics.insert(0, Diagnostic(severity="error", message=(
                f"bsc ran out of memory (heap capped at {HEAP_CAP}B). The design elaborates "
                "too much: look for a large or unbounded list, loop or recursion.")))
        elif any("Stack space overflow" in ln for ln in lines):
            diagnostics.insert(0, Diagnostic(severity="error", message=(
                "bsc's stack overflowed: look for deep or unbounded recursion during elaboration.")))
        elif rc != 0 and not any(d.severity == "error" for d in diagnostics):
            tail = " | ".join(ln for ln in lines[-8:] if ln.strip()) or "no output"
            diagnostics.insert(0, Diagnostic(severity="error", message=f"bsc failed (exit code {rc}): {tail}"))

        errors = [d for d in diagnostics if d.severity == "error"]
        generated: list[str] = []
        if rc == 0 and not errors:
            try:
                generated, refused = await asyncio.to_thread(self._publish, root, run_dir / "out" / "v")
            except OSError as exc:
                generated, refused = [], [f"Could not publish bsc's Verilog: {exc}"]
            for why in refused:
                yield f"[bsc] REFUSED: {why}"
                diagnostics.insert(0, Diagnostic(severity="error", message=why))
            errors = [d for d in diagnostics if d.severity == "error"]
        passed = rc == 0 and not errors and bool(generated)
        if passed:
            summary = f"Compiled {rel_file}: {', '.join(generated)}."
        elif rc == 0 and not errors:
            summary = (f"bsc compiled {rel_file} but generated no Verilog: pass top, or mark a "
                       "module with {-# verilog mkX #-}.")
        else:
            summary = f"bsc failed on {rel_file} with {len(errors)} error(s) (exit code {rc})."
        yield ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="passed" if passed else "failed",
            summary=summary,
            diagnostics=diagnostics[:MAX_DIAGNOSTICS],
            artifacts={Path(g).stem: g for g in generated},
            metadata={"return_code": rc, "file": rel_file, "top": cfg.top},
        )

    def _publish(self, root: Path, vdir: Path) -> tuple[list[str], list[str]]:
        """Check every file bsc wrote to vdir; if all pass, put them in rtl_gen/, each by an
        atomic rename, never through a link. Returns (published, problems); with any
        problem nothing is published. One file is in memory at a time: a first pass checks
        each and keeps its hash, a second copies it only if the hash still matches (bsc and
        everything it started are gone by now, so the files should not change)."""
        names = sorted(os.listdir(vdir))
        if len(names) > MAX_VERILOG_FILES:
            return [], [f"bsc wrote {len(names)} files, more than {MAX_VERILOG_FILES}"]
        digests: dict[str, str] = {}
        refused: list[str] = []
        total = 0
        for name in names:
            if not _MODULE_FILE.fullmatch(name):
                refused.append(f"bsc wrote an unexpected file: {name!r}")
                continue
            try:
                data = _read_regular(str(vdir / name), MAX_VERILOG_BYTES)
                total += len(data)
                if total > MAX_VERILOG_TOTAL:
                    refused.append(f"bsc's Verilog is larger than {MAX_VERILOG_TOTAL // 2**20} MiB in all")
                    break
                check_hdl_source(f"{OUT_DIR}/{name}", data.decode("utf-8", errors="replace"))
            except ValueError as exc:
                refused.append(f"{OUT_DIR}/{exc}")
                continue
            except PolicyError as exc:
                refused.append(str(exc))
                continue
            digests[name] = hashlib.sha256(data).hexdigest()
            del data
        if refused or not digests:
            return [], refused
        if not _no_symlink_between(root, OUT_DIR):
            return [], [f"{OUT_DIR} must not be a symbolic link"]
        (root / OUT_DIR).mkdir(exist_ok=True)
        dfd = os.open(root / OUT_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        temps: dict[str, str] = {}
        try:
            for name, digest in digests.items():
                data = _read_regular(str(vdir / name), MAX_VERILOG_BYTES)
                if hashlib.sha256(data).hexdigest() != digest:
                    return [], [f"{OUT_DIR}/{name} changed while it was checked"]
                tmp = f".{name}.{secrets.token_hex(6)}.tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o644, dir_fd=dfd)
                temps[name] = tmp
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
            for name, tmp in list(temps.items()):
                os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
                del temps[name]
        except ValueError as exc:
            return [], [f"{OUT_DIR}/{exc}"]
        finally:
            for tmp in temps.values():
                with contextlib.suppress(OSError):
                    os.unlink(tmp, dir_fd=dfd)
            os.close(dfd)
        return [f"{OUT_DIR}/{n}" for n in digests], []

    def _failed(self, run_id: str, msg: str) -> ToolRunResult:
        return ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="failed",
            summary=msg,
            diagnostics=[Diagnostic(severity="error", message=msg)],
        )


def _join(shown_dir: str, name: str) -> str:
    return name if shown_dir == "." else f"{shown_dir}/{name}"
