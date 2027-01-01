"""Compile a Bluespec Haskell (.bs) design to Verilog with bsc.

bsc runs a .bs design as a program while it elaborates it, so a compile is contained like
a simulation, and more:
- bsc never reads the workspace. Each ``.bs`` package in the top file's directory is read
  here (a regular file, not a link, size-capped), passes ``check_bh_source``, and those
  exact bytes are copied into a new run directory, ``build/bsc/<run id>-XXXX/src``. bsc
  compiles that copy: a file changed after the check, a ``.bsv``/``.bo`` beside it, or the
  rest of the workspace never reach it.
- Every path on its command line is one this module builds. A package of the design with the
  name of one of bsc's library takes its place for this run (bsc looks in ``-bdir`` before
  ``-p``); if library packages were compiled against that one, bsc refuses it.
- It runs without network, in its own PID namespace (``sandbox.without_network``), and
  under Landlock (``landlock_exec``): it may read the toolchain and the copy, and create
  only directories and regular files in ``<run>/out``. It cannot make links, FIFOs or
  devices, and no other file, ``/proc`` included, is readable.
- Its heap is capped (``GHCRTS``), the run has a timeout, the output kept here is capped,
  and one compile runs at a time.
- Its Verilog reaches ``rtl_gen/`` only if bsc succeeded and every file it wrote is a
  regular, size-capped ``<module>.v`` that passes ``check_hdl_source``: all files or none.
  What it was made from is written down with it (``bsc_sources``).
"""

import asyncio
import contextlib
import hashlib
import itertools
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import Field

from app.adapters.base import ToolAdapter, ToolParams
from app.agent.policy import PolicyError, check_bh_source, check_hdl_source
from app.models import Diagnostic, Ident, ToolCapability, ToolRunResult
from app.services import bsc_sources, landlock_exec
from app.services.hdl_guard import bsc_home
from app.services.sandbox import (
    SandboxError,
    kill_process_group,
    resolve_in_workspace,
    spawn_contained,
    to_the_end,
    tool_env,
    was_killed,
    without_network,
)
from app.services.tool_jail import (
    CappedOutput,
    NoRunDirectory,
    heavy_tool_slot,
    jailed,
    read_regular,
    run_directory,
    to_thread_to_the_end,
)
from app.services.tool_jail import no_symlink_between as _no_symlink_between

logger = logging.getLogger(__name__)

BUILD_DIR = "build/bsc"
OUT_DIR = "rtl_gen"
# bsc raises any -M below its own suggested heap (-H256m) to 256 MB. Where the container has less
# than this to spare (compose.yml: mem_limit), memory_guard ends bsc earlier.
HEAP_CAP = "512m"
COMPILE_TIMEOUT_S = 120.0
MAX_DIAGNOSTICS = 50
MAX_SOURCE_BYTES = 1024 * 1024        # per .bs file
MAX_SOURCES = 200                     # .bs files in the design's directory
MAX_VERILOG_BYTES = 4 * 1024 * 1024   # per generated .v file
MAX_VERILOG_FILES = 64
MAX_VERILOG_TOTAL = 8 * 1024 * 1024   # all generated .v files of one run
MAX_LOG_LINES = 2000                  # bsc output kept and streamed; the rest is counted
MAX_LINE_CHARS = 2000
NO_HEAP, NO_STACK = "Heap exhausted", "Stack space overflow"  # what bsc says when it stops for them

_PACKAGE_FILE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.bs")
_MODULE_FILE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.v")
# At the end of a file there is no column.
_LOC_RE = re.compile(r'^(Error|Warning): "([^"]+)", line (\d+)(?:, column \d+)?: \((\w+)\)\s*$')
_BARE_RE = re.compile(r"^(Error|Warning): (.*)$")
# A package that _about_library_names looks for, in bsc's messages.
_SHADOWED_RE = re.compile(r"/out/bo/(\w+)\.bo\b|`(\w+)(?:\.bo)?'")

# One heavy tool run at a time (bsc, sby, a simulation): each bsc may use HEAP_CAP of the
# container's memory.
_compile_slots = heavy_tool_slot
# Kept under these names for the tests.
_read_regular = read_regular


class BscCompileParams(ToolParams):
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

def parse_bsc_output(lines: list[str]) -> list[Diagnostic]:
    """bsc's errors and warnings: a header line, then the message indented on later lines.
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
            level, file, ln, code = m.groups()
            current = {"level": level, "file": file, "line": int(ln),
                       "message": [f"({code})"]}
        elif m := _BARE_RE.match(line):
            current = {"level": m.group(1), "file": None, "line": None, "message": [m.group(2)]}
    if current is not None:
        diags.append(_diag(current))
    errors = [d for d in diags if d.severity == "error"]
    return (errors + [d for d in diags if d.severity != "error"])[:MAX_DIAGNOSTICS]


def _diag(d: dict) -> Diagnostic:
    return Diagnostic(
        severity="error" if d["level"] == "Error" else "warning",
        file=d["file"],
        line=d["line"],
        message=" ".join(d["message"]),
    )


def _about_library_names(diagnostics: list[Diagnostic], src: Path, home: Path, shown_dir: str) -> list[Diagnostic]:
    """Of a compile that failed: the .bs files that bsc took in place of a package of its library.
    Its own messages name only the library's files, or a name that is missing."""
    library = {p.stem for p in (home / "lib" / "Libraries").glob("*.bo")}
    ours = library & {p.stem for p in src.glob("*.bs")}
    found: dict[str, str] = {}
    for d in diagnostics:
        code = d.message[:7]
        if code in ("(S0089)", "(S0027)") or "(S0082)" in d.message:
            for m in _SHADOWED_RE.finditer(d.message):
                if (name := m[1] or m[2]) in ours and found.get(name) != "error":
                    found[name] = "warning" if code == "(S0089)" else "error"
    return [Diagnostic(severity=severity, file=_join(shown_dir, f"{name}.bs"), message=(
        f"{_join(shown_dir, name)}.bs has the name of bsc's library package {name} and took its place"
        + (", but other library packages need that one: rename it." if severity == "error"
           else ": rename it if the design means to import the library's.")))
        for name, severity in found.items()]


def _about_characters(src: Path, lines: list[str], shown_dir: str) -> list[Diagnostic]:
    """Of a compile that ended with bsc's internal error: the strings that can be the reason.
    Only in the files it names as compiled: others of the directory are there too."""
    compiled = {line.rpartition("/")[2] for line in (ln.removeprefix("compiling ") for ln in lines if ln.startswith("compiling "))}
    found = ((p.name, line, char) for p in sorted(src.glob("*.bs")) if p.name in compiled
             for line, char in bsc_sources.strings_bsc_cannot_write(p.read_text(encoding="utf-8")))
    return [Diagnostic(severity="error", file=_join(shown_dir, name), line=line, message=(
        f"bsc cannot write the character {char!r} (U+{ord(char):04X}) of this text to Verilog: use plain "
        "ASCII, for example -> for an arrow."))
        for name, line, char in itertools.islice(found, 20)]


def _explained(diagnostics: list[Diagnostic], lines: list[str], src: Path, home: Path, shown_dir: str,
               ) -> list[Diagnostic]:
    """The diagnostics of a compile that failed, with what bsc does not say itself. src has the .bs files."""
    about = _about_library_names(diagnostics, src, home, shown_dir)
    if any("Internal Bluespec Compiler Error" in ln for ln in lines):
        about += _about_characters(src, lines, shown_dir)
    return sorted(about + diagnostics, key=lambda d: d.severity != "error")


@dataclass
class _Published:
    files: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)  # by bsc_sources.record, as is outdated
    outdated: list[str] = field(default_factory=list)
    not_recorded: str = ""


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


class BscCompileAdapter(ToolAdapter):
    tool_id = "bsc_compile"
    display_name = "Bluespec compiler"
    capability = ToolCapability.GENERATOR
    params_model = BscCompileParams
    heavy = True
    description = (
        "Compile a Bluespec Haskell (.bs) design to Verilog with bsc. The Verilog goes to "
        "rtl_gen/<module>.v; bsc's errors come back as diagnostics with file and line."
    )

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        cfg = BscCompileParams.model_validate(params)
        root = Path(workspace_dir).resolve()
        # In the slot: sources waiting for a running compile are not held in memory, and the
        # reading and the write check run off the event loop.
        async with _compile_slots:
            try:
                top_file, sources, problems = await to_thread_to_the_end(self._load, root, cfg.file)
            except (SandboxError, ValueError, OSError) as exc:
                yield f"[bsc] ERROR: {exc}"
                yield self._failed(run_id, str(exc))
                return
            if problems:
                for p in problems:
                    yield f"[bsc] REFUSED: {p}"
                yield self._failed(run_id, "Refused to compile: " + "; ".join(problems[:8]))
                return
            shown_dir = top_file.parent.relative_to(root).as_posix() or "."

            home = bsc_home()
            if home is None:
                msg = "Executable not found: bsc"
                yield f"[bsc] ERROR: {msg}"
                yield self._failed(run_id, msg)
                return

            try:
                async with run_directory(root, BUILD_DIR, run_id, ("src", "out/bo", "out/v", "out/tmp")) as run_dir:
                    await to_thread_to_the_end(self._stage, run_dir, sources)
                    del sources
                    # aclosing: if this generator is closed early, _compile's finally (which
                    # kills bsc) runs before the run directory is removed and the slot is freed.
                    async with contextlib.aclosing(
                        self._compile(run_id, root, run_dir, home, cfg, top_file.name, shown_dir)
                    ) as items:
                        async for item in items:
                            yield item
            except NoRunDirectory as exc:
                yield f"[bsc] ERROR: {exc}"
                yield self._failed(run_id, str(exc))

    def _load(self, root: Path, rel: str) -> tuple[Path, dict[str, str], list[str]]:
        """(top file, sources, why check_bh_source refuses any of them)."""
        top_file, sources = self._read_sources(root, rel)
        shown_dir = top_file.parent.relative_to(root).as_posix() or "."
        problems = []
        for name, text in sources.items():
            try:
                check_bh_source(_join(shown_dir, name), text)
            except PolicyError as exc:
                problems.append(str(exc))
        return top_file, sources, problems

    @staticmethod
    def _stage(run_dir: Path, sources: dict[str, str]) -> None:
        for name, text in sources.items():
            (run_dir / "src" / name).write_text(text, encoding="utf-8")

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

        staged = f"{rel_run}/src/"

        def shown(line: str) -> str:  # with the workspace's name of a file in place of the copy's
            return line.replace(staged, _join(shown_dir, ""))

        # How it ended stands in its last lines, which can be past MAX_LOG_LINES.
        said: set[str] = set()
        last = ""

        def on_line(line: str) -> None:
            nonlocal last
            last = line if line.strip() else last
            said.update(text for text in (NO_HEAP, NO_STACK) if text in line)

        out = CappedOutput(MAX_LOG_LINES, MAX_LINE_CHARS, on_line)
        deadline = time.monotonic() + COMPILE_TIMEOUT_S
        try:
            assert proc.stdout is not None
            async with contextlib.aclosing(out.stream(proc.stdout, deadline)) as stream:
                async for line in stream:
                    yield shown(line)
            if not out.timed_out:
                try:
                    await asyncio.wait_for(proc.wait(), max(0.0, deadline - time.monotonic()))
                except TimeoutError:
                    out.timed_out = True
        finally:
            # Also after a normal exit: without a PID namespace a child left behind could
            # still be writing in <run>/out while it is published.
            await to_the_end(kill_process_group(proc))
        lines, dropped, timed_out = [shown(ln) for ln in out.lines], out.dropped, out.timed_out
        if dropped:
            yield f"[bsc] ({dropped} more output line(s) not shown)"
        if timed_out:
            msg = f"bsc did not finish within {COMPILE_TIMEOUT_S:.0f}s and was stopped."
            yield f"[bsc] ERROR: {msg}"
            yield self._failed(run_id, msg)
            return
        rc = proc.returncode

        diagnostics = parse_bsc_output(lines)
        if rc == landlock_exec.LANDLOCK_UNAVAILABLE:
            diagnostics.insert(0, Diagnostic(severity="error", message=(
                "bsc was not run: this kernel has no Landlock, which keeps bsc from reading or "
                "writing host files.")))
        elif NO_HEAP in said:
            diagnostics.insert(0, Diagnostic(severity="error", message=(
                f"bsc ran out of memory (heap capped at {HEAP_CAP}B). The design elaborates "
                "too much: look for a large or unbounded list, loop or recursion.")))
        elif was_killed(rc, last):  # by memory_guard or the kernel
            diagnostics.insert(0, Diagnostic(severity="error", message=(
                "bsc ran out of memory (it took more than this server has). The design elaborates "
                "too much: look for a large or unbounded list, loop or recursion.")))
        elif NO_STACK in said:
            diagnostics.insert(0, Diagnostic(severity="error", message=(
                "bsc's stack overflowed: look for deep or unbounded recursion during elaboration.")))
        elif rc != 0 and not any(d.severity == "error" for d in diagnostics):
            tail = " | ".join(ln for ln in lines[-8:] if ln.strip()) or "no output"
            diagnostics.insert(0, Diagnostic(severity="error", message=f"bsc failed (exit code {rc}): {tail}"))
        if rc != 0:
            diagnostics = await to_thread_to_the_end(
                _explained, diagnostics, lines, run_dir / "src", home, shown_dir)

        errors = [d for d in diagnostics if d.severity == "error"]
        done = _Published()
        if rc == 0 and not errors:
            stop = threading.Event()
            done = await to_thread_to_the_end(
                self._publish_and_record, root, run_dir, rel_file, stop, on_cancel=stop.set)
            for why in done.refused:
                yield f"[bsc] REFUSED: {why}"
                diagnostics.insert(0, Diagnostic(severity="error", message=why))
            errors = [d for d in diagnostics if d.severity == "error"]
        generated = done.files
        about_others = ""
        if done.not_recorded:
            yield f"[bsc] WARNING: could not write down what the Verilog was compiled from: {done.not_recorded}"
        if done.removed:
            about_others += f" Removed {', '.join(done.removed)}: no longer in the source."
        if done.outdated:
            about_others += (f" Still out of date: {', '.join(done.outdated)}, not generated this time "
                             "(pass top, or compile the file that defines it now).")
        if about_others:
            yield f"[bsc]{about_others}"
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
            summary=summary + about_others,
            diagnostics=diagnostics[:MAX_DIAGNOSTICS],
            artifacts={Path(g).stem: g for g in generated},
            metadata={"return_code": rc, "file": rel_file, "top": cfg.top},
        )

    @staticmethod
    def _packages(run_dir: Path) -> set[str]:
        """The packages bsc compiled: the top file's and all it imports, but for its library's."""
        staged = {p.stem for p in (run_dir / "src").glob("*.bs")}
        return staged & {p.stem for p in (run_dir / "out" / "bo").glob("*.bo")}

    def _publish_and_record(self, root: Path, run_dir: Path, rel_file: str, stop: threading.Event) -> _Published:
        try:
            files, refused = self._publish(root, run_dir / "out" / "v", stop)
        except OSError as exc:
            return _Published(refused=[f"Could not publish bsc's Verilog: {exc}"])
        done = _Published(files, refused)
        if not refused:
            try:
                done.removed, done.outdated = bsc_sources.record(
                    root, rel_file, run_dir / "src", self._packages(run_dir), [Path(f).stem for f in files])
            except (OSError, ValueError) as exc:
                done.not_recorded = str(exc)
        return done

    def _publish(self, root: Path, vdir: Path, stop: threading.Event | None = None) -> tuple[list[str], list[str]]:
        """Check every file bsc wrote to vdir; if all pass, put them in rtl_gen/, each by an
        atomic rename, never through a link. Returns (published, problems); with any
        problem, or if stop is set before the first rename, nothing is published. One file is
        in memory at a time: a first pass checks each and keeps its hash, a second copies it
        only if the hash still matches (bsc and everything it started are gone by now, so the
        files should not change)."""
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
            for name in temps:  # before the first rename: it would fail in the middle
                with contextlib.suppress(FileNotFoundError):
                    if stat.S_ISDIR(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode):
                        return [], [f"{OUT_DIR}/{name} is a directory: remove it, or give it another name"]
            if stop is not None and stop.is_set():
                raise InterruptedError("cancelled")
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
