import asyncio
import re
from collections.abc import AsyncIterator
from pathlib import Path

from pydantic import BaseModel, Field

from app.adapters.base import ToolAdapter
from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services.sandbox import SandboxError, resolve_in_workspace, without_network

VERILATOR_DIAG_RE = re.compile(
    r"^%(Error|Warning)(?:-[A-Z0-9_]+)?:\s+([^:]+):(\d+)(?::\d+)?:\s+(.*)$"
)

class VerilatorLintParams(BaseModel):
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

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        cfg = VerilatorLintParams.model_validate(params)
        root = Path(workspace_dir).resolve()
        try:
            sources = self._resolve_sources(root, cfg)
        except SandboxError as exc:
            yield f"[verilator-lint] ERROR: {exc}"
            yield self._failed_result(run_id, str(exc))
            return

        if not sources:
            msg = f"No .sv or .v files found (rtl_dir='{cfg.rtl_dir}', files={cfg.files})"
            yield f"[verilator-lint] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        cmd = ["verilator", "--lint-only", "-Wall", "--sv", *sources]
        yield f"[verilator-lint] Running: {' '.join(cmd)}"

        try:
            proc = await asyncio.create_subprocess_exec(
                *without_network(cmd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (FileNotFoundError, SandboxError) as exc:
            msg = f"Executable not found: {exc}" if isinstance(exc, FileNotFoundError) else str(exc)
            yield f"[verilator-lint] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        diagnostics: list[Diagnostic] = []
        assert proc.stdout is not None

        async for raw_line in proc.stdout:
            line = raw_line.decode("utf-8", errors="replace").rstrip()
            yield line

            match = VERILATOR_DIAG_RE.match(line)
            if match:
                level, file_path, line_no, text = match.groups()
                diagnostics.append(
                    Diagnostic(
                        severity="error" if level == "Error" else "warning",
                        file=file_path,
                        line=int(line_no),
                        message=text,
                    )
                )

        rc = await proc.wait()
        passed = rc == 0 and not diagnostics
        summary = (
            f"Lint passed cleanly ({len(sources)} file(s))."
            if passed
            else f"Lint finished with {len(diagnostics)} diagnostic(s) (exit code {rc})."
        )

        yield ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="passed" if passed else "failed",
            summary=summary,
            diagnostics=diagnostics,
            metadata={"return_code": rc, "files": sources},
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

    def _resolve_sources(self, root: Path, cfg: VerilatorLintParams) -> list[str]:
        """Source files to lint, all inside root. Raises SandboxError for paths outside it."""
        if cfg.files:
            resolved = [resolve_in_workspace(root, f.strip()) for f in cfg.files if f.strip()]
            return [str(p) for p in resolved if p.is_file()]
        rtl_dir = resolve_in_workspace(root, cfg.rtl_dir)
        if not rtl_dir.is_dir():
            return []
        return sorted(str(p) for p in rtl_dir.rglob("*") if p.suffix in {".sv", ".v"})