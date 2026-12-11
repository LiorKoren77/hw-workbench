import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from app.adapters.base import ToolAdapter
from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services.sandbox import SandboxError, resolve_in_workspace, without_network
from app.services.verilator_reports import (
    collect_verilator_coverage,
    parse_cocotb_results,
)
from app.services.waveform_slicer import slice_waveform_tail

VERILATOR_DIAG_RE = re.compile(
    r"^%(Error|Warning)(?:-[A-Z0-9_]+)?:\s+([^:]+):(\d+)(?::\d+)?:\s+(.*)$"
)


class VerilatorSimParams(BaseModel):
    tb_dir: str = Field(default="tb", description="Testbench directory under workspace")
    coverage: bool = Field(default=True, description="Enable Verilator code coverage")
    testcase: str | None = Field(
        default=None,
        description="Run only this cocotb test function (passed to make as COCOTB_TESTCASE=). Omit to run all tests.",
    )

@dataclass
class WaveformPreview:
    path: Path
    table: str = ""  # ASCII table of the last timestamps; empty if slicing failed
    error: str = ""  # set when slicing failed


class VerilatorSimAdapter(ToolAdapter):
    tool_id = "verilator_sim"
    display_name = "Verilator + cocotb"
    capability = ToolCapability.SIMULATOR
    params_model = VerilatorSimParams

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        cfg = VerilatorSimParams.model_validate(params)
        try:
            tb_dir = resolve_in_workspace(Path(workspace_dir), cfg.tb_dir)
        except SandboxError as exc:
            yield f"[verilator] ERROR: {exc}"
            yield self._failed_result(run_id, str(exc))
            return
        if not (tb_dir / "Makefile").is_file():
            msg = f"No Makefile found in {tb_dir}"
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return
        if cfg.testcase and not cfg.testcase.isidentifier():
            msg = f"Invalid testcase name: {cfg.testcase!r} (must be a Python identifier)"
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        cmd = [
            "make",
            "-C",
            str(tb_dir),
            "SIM=verilator",
            "WAVES=1",
            f"RTL_COVERAGE={1 if cfg.coverage else 0}",
        ]
        if cfg.testcase:
            cmd.append(f"COCOTB_TESTCASE={cfg.testcase}")  # TESTCASE is deprecated in cocotb 2.x
        yield f"[verilator] Running: {' '.join(cmd)}"

        self._clear_stale_outputs(tb_dir)
        try:
            proc = await self._spawn_process(cmd)
        except SandboxError as exc:
            yield f"[verilator] ERROR: {exc}"
            yield self._failed_result(run_id, str(exc))
            return
        except FileNotFoundError as exc:
            msg = f"Executable not found: {exc}"
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        diagnostics: list[Diagnostic] = []
        assert proc.stdout is not None
        async for raw_line in proc.stdout:
            line = raw_line.decode("utf-8", errors="replace").rstrip()
            yield line
            if diag := self._parse_diagnostic(line):
                diagnostics.append(diag)

        rc = await proc.wait()

        artifacts: dict[str, str] = {}
        waveform_table = ""
        preview = self._preview_waveform(tb_dir)
        if preview is not None:
            artifacts["fst"] = str(preview.path)
            yield ""
            yield f"[pywellen] Tail slice of {preview.path.name}:"
            if preview.error:
                yield f"[pywellen] Failed to slice waveform: {preview.error}"
            else:
                waveform_table = preview.table
                for table_line in waveform_table.splitlines():
                    yield table_line

        tests = parse_cocotb_results(tb_dir / "results.xml")
        coverage, coverage_logs = (
            await collect_verilator_coverage(tb_dir)
            if (cfg.coverage and rc == 0)
            else (None, [])
        )
        for log_line in coverage_logs:
            yield log_line

        yield self._build_result(
            run_id, rc, diagnostics, artifacts, waveform_table, tests, coverage
        )

    def _clear_stale_outputs(self, tb_dir: Path) -> None:
        # Remove outputs from a previous run so a failed run cannot report stale results.
        (tb_dir / "results.xml").unlink(missing_ok=True)
        (tb_dir / "coverage.info").unlink(missing_ok=True)
        for cov_dat in tb_dir.rglob("coverage.dat"):
            cov_dat.unlink(missing_ok=True)

    async def _spawn_process(self, cmd: list[str]) -> asyncio.subprocess.Process:
        # Raises FileNotFoundError if the executable is missing, SandboxError if the
        # run cannot be cut off from the network; run() reports both.
        # No network: the testbench is Python the agent may have written.
        return await asyncio.create_subprocess_exec(
            *without_network(cmd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

    def _parse_diagnostic(self, line: str) -> Diagnostic | None:
        match = VERILATOR_DIAG_RE.match(line)
        if not match:
            return None
        level, file_path, line_no, text = match.groups()
        return Diagnostic(
            severity="error" if level == "Error" else "warning",
            file=file_path,
            line=int(line_no),
            message=text,
        )

    def _preview_waveform(self, tb_dir: Path) -> WaveformPreview | None:
        fst = next(tb_dir.rglob("*.fst"), None)
        if fst is None:
            return None
        try:
            return WaveformPreview(path=fst, table=slice_waveform_tail(fst))
        except Exception as exc:  # noqa: BLE001 - a waveform preview problem must not fail the whole run
            return WaveformPreview(path=fst, error=str(exc))

    def _build_result(
        self,
        run_id: str,
        rc: int,
        diagnostics: list[Diagnostic],
        artifacts: dict[str, str],
        waveform_table: str,
        tests: dict | None,
        coverage: dict | None,
    ) -> ToolRunResult:
        passed = rc == 0 and not any(d.severity == "error" for d in diagnostics)

        parts = []
        if tests:
            parts.append(f"{tests['passed']}/{tests['total']} tests passed")
        if coverage:
            parts.append(f"{coverage['line_pct']:.1f}% line coverage")
            if coverage.get("branches_found"):
                parts.append(f"{coverage['branch_pct']:.1f}% branch coverage")
        detail = f" ({', '.join(parts)})" if parts else ""
        summary = (
            f"Simulation passed{detail}."
            if passed
            else f"Simulation failed{detail} (exit code {rc})."
        )
        
        return ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="passed" if passed else "failed",
            summary=summary,
            diagnostics=diagnostics,
            artifacts=artifacts,
            metadata={
                "return_code": rc,
                "tests": tests,
                "coverage": coverage,
                "waveform_slice": waveform_table
            },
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
