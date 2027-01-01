import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from pathlib import Path

from pydantic import Field

from app.adapters.base import DiagnosticList, ToolAdapter, ToolParams
from app.adapters.verilator_sim import (
    BSC_WARNINGS_OFF,
    VERILATOR_DIAG_RE,
    error_without_place,
)
from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services import bsc_sources
from app.services.hdl_guard import NO_MEMORY_RE, bsc_verilog_lib, than, verilator_jail
from app.services.rtl_files import include_dirs, project_of, verilog_files
from app.services.sandbox import (
    SandboxError,
    resolve_in_workspace,
    spawn_contained,
    without_network,
)
from app.services.tool_jail import MAX_LINE_BYTES, read_lines

# Address space of each Verilator process. Several lints can run at once, next to a heavy tool. A
# design of 1 MB takes less than 400 MB.
MEMORY_CAP_BYTES = 512 * 1024 * 1024


class VerilatorLintParams(ToolParams):
    rtl_dir: str = Field(
        default="rtl",
        description="Subdirectory under workspace to lint",
    )
    files: list[str] = Field(
        default_factory=list,
        description="Optional comma-separated relative .sv/.v files (overrides rtl_dir)",
    )

class VerilatorLintAdapter(ToolAdapter):
    tool_id = "verilator_lint"
    display_name = "Verilator Lint"
    capability = ToolCapability.LINTER
    params_model = VerilatorLintParams
    time_limit_s = 120.0

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        cfg = VerilatorLintParams.model_validate(params)
        root = Path(workspace_dir).resolve()
        try:
            sources, missing = self._resolve_sources(root, cfg)
        except SandboxError as exc:
            yield f"[verilator-lint] ERROR: {exc}"
            yield self._failed_result(run_id, str(exc))
            return

        if missing:
            msg = f"Listed file(s) not found in workspace: {', '.join(missing)}"
            yield f"[verilator-lint] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        if not sources:
            msg = f"No .sv or .v files found (rtl_dir='{cfg.rtl_dir}', files={cfg.files})"
            yield f"[verilator-lint] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        rel_sources = [_rel(root, p) for p in sources]
        # Module search path: rtl_gen/, so hand-written RTL that instantiates a bsc module
        # (mkGCD) finds it, and bsc's library, so rtl_gen/*.v (which instantiates FIFO2,
        # RegN, ...) lints like any other Verilog. Lint runs nothing.
        # Not through a link: -y is also an `include path, so a planted rtl_gen -> /etc
        # would let `include "passwd" print a host file in the errors.
        gen = root / "rtl_gen"
        libs = ["-y", "rtl_gen"] if not gen.is_symlink() and gen.is_dir() else []
        lib = bsc_verilog_lib()
        if lib is not None:
            libs += ["-y", str(lib)]
        # --timing, as the simulation has it: bsc writes `#0;` before every $display, and
        # without the flag Verilator stops at the first delay. Its output and library get no
        # warnings: nobody can fix them there.
        named = [os.path.dirname(f.strip()) for f in cfg.files if f.strip()] or [cfg.rtl_dir]
        incdirs = [f"+incdir+{_rel(root, d)}" for d in include_dirs(root, project_of(root, named))]
        cmd = ["verilator", "--lint-only", "-Wall", "--sv", "--timing", *incdirs, *libs, str(BSC_WARNINGS_OFF), *rel_sources]
        yield f"[verilator-lint] Running: {' '.join(cmd)}"

        try:
            proc = await spawn_contained(
                without_network(verilator_jail(cmd, [root, BSC_WARNINGS_OFF.parent, *([lib] if lib is not None else [])], []),
                                MEMORY_CAP_BYTES),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(root),
            )
        except (FileNotFoundError, SandboxError) as exc:
            msg = f"Executable not found: {exc}" if isinstance(exc, FileNotFoundError) else str(exc)
            yield f"[verilator-lint] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        diagnostics = DiagnosticList()
        no_memory = ""
        assert proc.stdout is not None

        async with contextlib.aclosing(read_lines(proc.stdout, MAX_LINE_BYTES)) as lines:
            async for line in lines:
                yield line
                if match := VERILATOR_DIAG_RE.match(line):
                    level, file_path, line_no, text = match.groups()
                    diagnostics.add(
                        Diagnostic(
                            severity="error" if level == "Error" else "warning",
                            file=_rel(root, file_path),
                            line=int(line_no),
                            message=text,
                        )
                    )
                elif NO_MEMORY_RE.match(line):
                    no_memory = (f"Lint did not finish: the design needs more {than(line, MEMORY_CAP_BYTES)}. "
                                 "Look for a generate loop, an array or a parameter that is larger than you want.")
                    diagnostics.add(Diagnostic(severity="error", message=no_memory))
                elif error := error_without_place(line):
                    diagnostics.add(error)

        rc = await proc.wait()
        passed = rc == 0 and not diagnostics.total
        summary = (
            f"Lint passed cleanly ({len(rel_sources)} file(s))."
            if passed
            else no_memory or f"Lint finished with {diagnostics.total} diagnostic(s) (exit code {rc}).{diagnostics.note()}"
        )
        # Out-of-date Verilog is only a warning here: lint does not say what a design does. All
        # of rtl_gen/, because it finds the modules it needs there by itself.
        searched = sorted(f"rtl_gen/{p.name}" for p in gen.glob("*.v")) if "rtl_gen" in libs else []
        fresh = await asyncio.to_thread(bsc_sources.check, root, [*rel_sources, *searched])
        for note in fresh.notes():
            yield f"[verilator-lint] {note}"
            summary = f"{summary} {note}"

        yield ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="passed" if passed else "failed",
            summary=summary,
            diagnostics=diagnostics.listed + fresh.warnings(),
            metadata={"return_code": rc, "files": rel_sources},
        )


    def _failed_result(self, run_id: str, msg: str) -> ToolRunResult:
        return ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="failed",
            summary=msg,
            diagnostics=[Diagnostic(severity="error", message=msg)],
        )

    def _resolve_sources(
        self, root: Path, cfg: VerilatorLintParams
    ) -> tuple[list[Path], list[str]]:
        """(sources, missing). Raises SandboxError for paths outside root."""
        if cfg.files:
            names = [f.strip() for f in cfg.files if f.strip()]
            resolved = [(n, resolve_in_workspace(root, n)) for n in names]
            missing = [n for n, p in resolved if not p.is_file()]
            return [p for _, p in resolved if p.is_file()], missing
        rtl_dir = resolve_in_workspace(root, cfg.rtl_dir)
        if not rtl_dir.is_dir():
            return [], []
        # Links resolved, as for `files`: the name decides which warnings are bsc's.
        found = (p.relative_to(root) for p in verilog_files(rtl_dir))
        return list(dict.fromkeys(resolve_in_workspace(root, str(p)) for p in found)), []


def _rel(root: Path, path: str | Path) -> str:
    """Workspace-relative POSIX path; unchanged if not under root."""
    p = Path(path)
    if p.is_absolute():
        try:
            return p.relative_to(root).as_posix()
        except ValueError:
            return p.as_posix()
    return p.as_posix()
