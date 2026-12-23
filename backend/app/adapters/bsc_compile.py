"""Compile a Bluespec Haskell (.bs) design to Verilog with bsc.

bsc runs a .bs design as a program while it elaborates it, so a compile is contained like
a simulation, and more:
- Every .bs file bsc can import (the top file's directory) passes ``check_bh_source``
  first, whoever wrote it.
- bsc's package path is its own library first, then that one directory: a workspace
  ``Prelude.bs`` cannot replace the library's, and no other workspace directory is read.
- Each run gets a new, empty build directory (``build/bsc/<run id>``, removed afterwards),
  so every ``.bo`` it loads was compiled from a checked ``.bs`` in this run; none can be
  planted, and two runs at once do not share one.
- It runs without network, in its own PID namespace (``sandbox.without_network``), and
  under Landlock (``landlock_exec``): it can read the toolchain and the source directory
  and write only its build directory. No other host file, ``/proc`` included, is readable.
- Its heap is capped (``GHCRTS``); the run has a timeout.
- The Verilog it writes reaches ``rtl_gen/`` only after ``check_hdl_source`` passes.
"""

import asyncio
import os
import re
import shutil
import sys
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

BUILD_DIR = "build/bsc"
OUT_DIR = "rtl_gen"
# bsc raises any -M below its own suggested heap (-H256m) to 256 MB. 512 MB leaves room in
# the app container's 1500 MB for uvicorn and one simulation.
HEAP_CAP = "512m"
COMPILE_TIMEOUT_S = 120.0
MAX_DIAGNOSTICS = 50

_LOC_RE = re.compile(r'^(Error|Warning): "([^"]+)", line (\d+), column (\d+): \((\w+)\)\s*$')
_BARE_RE = re.compile(r"^(Error|Warning): (.*)$")


class BscCompileParams(BaseModel):
    file: str = Field(
        description="The top .bs file, relative to the workspace (e.g. bh/GCD.bs). Packages it "
        "imports must be in the same directory.",
    )
    top: Ident | None = Field(
        default=None,
        description="Module to generate Verilog for (e.g. mkGCD). Omit to generate every "
        "module marked {-# verilog mkX #-}.",
    )


def parse_bsc_output(lines: list[str], root: Path) -> list[Diagnostic]:
    """bsc's errors and warnings: a header line, then the message indented on later lines."""
    diags: list[Diagnostic] = []
    current: dict | None = None
    for line in lines:
        if current is not None and line.startswith(" ") and line.strip():
            current["message"].append(line.strip())
            continue
        if current is not None:
            diags.append(_diag(current))
            current = None
        if m := _LOC_RE.match(line):
            level, file, ln, _col, code = m.groups()
            current = {"level": level, "file": _rel(root, file), "line": int(ln), "message": [f"({code})"]}
        elif m := _BARE_RE.match(line):
            current = {"level": m.group(1), "file": None, "line": None, "message": [m.group(2)]}
    if current is not None:
        diags.append(_diag(current))
    return diags[:MAX_DIAGNOSTICS]


def _diag(d: dict) -> Diagnostic:
    return Diagnostic(
        severity="error" if d["level"] == "Error" else "warning",
        file=d["file"],
        line=d["line"],
        message=" ".join(d["message"]),
    )


def _rel(root: Path, path: str) -> str:
    p = Path(path)
    if p.is_absolute():
        try:
            return p.relative_to(root).as_posix()
        except ValueError:
            return p.as_posix()
    return p.as_posix()


def bsc_command(src_dir: str, build: str, file: str, top: str | None) -> list[str]:
    """bsc's flags; every path is relative to the workspace root, the working directory."""
    cmd = [
        "bsc", "-u", "-verilog",
        "-p", f"%/Libraries:{src_dir}",
        "-bdir", f"{build}/bo", "-info-dir", f"{build}/bo", "-vdir", f"{build}/v",
    ]
    if top:
        cmd += ["-g", top]
    return [*cmd, file]


def jailed(cmd: list[str], ro: list[Path], rw: list[Path]) -> list[str]:
    """cmd under landlock_exec: it can read ro, read and write rw, and reach nothing else."""
    args = [sys.executable, "-I", landlock_exec.__file__]
    for flag, paths in (("--ro", ro), ("--rw", rw)):
        for p in paths:
            args += [flag, str(p)]
    return [*args, "--", *cmd]


def _no_symlink_between(root: Path, rel: str) -> bool:
    p = root
    for part in Path(rel).parts:
        p = p / part
        if p.is_symlink():
            return False
    return True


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
            top_file, src_dir, sources = self._resolve(root, cfg.file)
        except (SandboxError, ValueError) as exc:
            yield f"[bsc] ERROR: {exc}"
            yield self._failed(run_id, str(exc))
            return

        # Whoever wrote them, the files bsc can import must pass the write check.
        problems = []
        for path in sources:
            try:
                check_bh_source(path.relative_to(root).as_posix(), path.read_text(encoding="utf-8", errors="replace"))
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

        build = root / BUILD_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", run_id)[:64] or "run")
        shutil.rmtree(build, ignore_errors=True)
        try:
            for sub in ("bo", "v", "tmp"):
                (build / sub).mkdir(parents=True)
            async for item in self._compile(run_id, root, build, home, cfg, top_file, src_dir):
                yield item
        finally:
            shutil.rmtree(build, ignore_errors=True)

    async def _compile(
        self, run_id: str, root: Path, build: Path, home: Path, cfg: BscCompileParams,
        top_file: Path, src_dir: Path,
    ) -> AsyncIterator[str | ToolRunResult]:
        rel_src = src_dir.relative_to(root).as_posix() or "."
        rel_file = top_file.relative_to(root).as_posix()
        cmd = bsc_command(rel_src, build.relative_to(root).as_posix(), rel_file, cfg.top)
        yield f"[bsc] Running: {' '.join(cmd)}"
        ro = [Path("/usr"), home, src_dir]
        ro += [p for p in (Path("/etc/ld.so.cache"),) if p.exists()]
        env = tool_env()
        env["GHCRTS"] = f"-M{HEAP_CAP}"
        env["TMPDIR"] = str(build / "tmp")
        try:
            proc = await spawn_contained(
                without_network(jailed(cmd, ro, [build, Path(os.devnull)])),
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
        assert proc.stdout is not None
        deadline = time.monotonic() + COMPILE_TIMEOUT_S
        timed_out = False
        while True:
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                timed_out = True
                break
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip()
            lines.append(line)
            yield line
        if timed_out:
            await kill_process_group(proc)
            msg = f"bsc did not finish within {COMPILE_TIMEOUT_S:.0f}s and was stopped."
            yield f"[bsc] ERROR: {msg}"
            yield self._failed(run_id, msg)
            return
        rc = await proc.wait()

        diagnostics = parse_bsc_output(lines, root)
        if rc == landlock_exec.LANDLOCK_UNAVAILABLE:
            diagnostics.append(Diagnostic(severity="error", message=(
                "bsc was not run: this kernel has no Landlock, which keeps bsc from reading or "
                "writing host files.")))
        elif any("Heap exhausted" in ln for ln in lines):
            diagnostics.append(Diagnostic(severity="error", message=(
                f"bsc ran out of memory (heap capped at {HEAP_CAP}B). The design elaborates "
                "too much: look for a large or unbounded list, loop or recursion.")))
        elif any("Stack space overflow" in ln for ln in lines):
            diagnostics.append(Diagnostic(severity="error", message=(
                "bsc's stack overflowed: look for deep or unbounded recursion during elaboration.")))

        generated, refused = self._publish(root, build / "v") if rc == 0 else ([], [])
        for why in refused:
            yield f"[bsc] REFUSED: {why}"
            diagnostics.append(Diagnostic(severity="error", message=why))
        errors = [d for d in diagnostics if d.severity == "error"]
        passed = rc == 0 and not errors and bool(generated)
        if passed:
            summary = f"Compiled {rel_file}: {', '.join(generated)}."
        elif rc == 0 and not generated and not errors:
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
            diagnostics=diagnostics,
            artifacts={Path(g).stem: g for g in generated},
            metadata={"return_code": rc, "file": rel_file, "top": cfg.top},
        )

    def _resolve(self, root: Path, rel: str) -> tuple[Path, Path, list[Path]]:
        """(top file, its directory, every .bs bsc may import). Raises for bad paths."""
        if not rel.endswith(".bs"):
            raise ValueError(f"file must be a .bs file: {rel}")
        top = resolve_in_workspace(root, rel)
        rel_top = top.relative_to(root).as_posix()
        for d in (BUILD_DIR.split("/")[0], OUT_DIR):
            if rel_top == d or rel_top.startswith(d + "/"):
                raise ValueError(f"The design may not be under {d}/: {rel}")
        for d in (BUILD_DIR, OUT_DIR):
            if not _no_symlink_between(root, d):
                raise ValueError(f"{d} must not be a symbolic link")
        if not top.is_file():
            raise ValueError(f"File not found in workspace: {rel}")
        src_dir = top.parent
        if ":" in str(src_dir) or "%" in str(src_dir):
            raise ValueError(f"The design's directory name may not contain ':' or '%': {rel}")
        if any(src_dir.glob("*.bo")) or any(src_dir.glob("*.ba")):
            raise ValueError(f"{src_dir.relative_to(root).as_posix() or '.'}/ holds compiled bsc files "
                             "(.bo/.ba): remove them, bsc would load them instead of the sources")
        return top, src_dir, sorted(src_dir.glob("*.bs"))

    def _publish(self, root: Path, vdir: Path) -> tuple[list[str], list[str]]:
        """Copy each generated .v that passes check_hdl_source to rtl_gen/."""
        out = root / OUT_DIR
        generated: list[str] = []
        refused: list[str] = []
        for path in sorted(vdir.glob("*.v")):
            rel = f"{OUT_DIR}/{path.name}"
            text = path.read_text(encoding="utf-8", errors="replace")
            try:
                check_hdl_source(rel, text)
            except PolicyError as exc:
                refused.append(str(exc))
                continue
            out.mkdir(exist_ok=True)
            target = out / path.name
            target.unlink(missing_ok=True)  # never write through a link someone left there
            target.write_text(text, encoding="utf-8")
            generated.append(rel)
        return generated, refused

    def _failed(self, run_id: str, msg: str) -> ToolRunResult:
        return ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="failed",
            summary=msg,
            diagnostics=[Diagnostic(severity="error", message=msg)],
        )
