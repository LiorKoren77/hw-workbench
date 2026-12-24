import asyncio
import contextlib
import os
import re
import shutil
from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from app.adapters.base import DiagnosticList, ToolAdapter
from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services.hdl_guard import bsc_verilog_lib, check_design
from app.services.sandbox import (
    SandboxError,
    kill_process_group,
    resolve_in_workspace,
    spawn_contained,
    tool_env,
    without_network,
)
from app.services.tool_jail import heavy_tool_slot, remove_tree
from app.services.verilator_reports import (
    collect_verilator_coverage,
    parse_cocotb_results,
)
from app.services.waveform_slicer import slice_waveform_tail

VERILATOR_DIAG_RE = re.compile(
    r"^%(Error|Warning)(?:-[A-Z0-9_]+)?:\s+([^:]+):(\d{1,9})(?::\d+)?:\s+(.*)$"
)
# What a failed RTL assertion prints during the simulation: "[time] %Error: file:line: ...".
ASSERTION_RE = re.compile(r"^\[[^\]]*\] %(?:Error|Fatal): ([^:]+):(\d{1,9}): (Assertion failed in .*)$")


async def _to_thread_to_the_end(func: Callable, *args) -> None:
    """asyncio.to_thread, but a cancel (or several) is passed on only once func is done. A
    cancel does not stop the thread, and it must not delete files of the next run."""
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    cancelled = None
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError as exc:
            cancelled = exc
    error = task.exception()
    if cancelled or error:
        raise cancelled or error


def unambiguous(workspace: Path, sources: list[Path]) -> dict[str, Path]:
    """The sources whose file name occurs once in the workspace, by name. A runtime message
    has only the name, and an `include`d file may share it with a source."""
    used = Counter(p.name for p in workspace.rglob("*"))
    return {p.name: p for p in sources if used[p.name] == 1}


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

WAVEFORM_PREVIEW_TIMEOUT_S = 20.0

# The RTL every simulation compiles: hand-written SystemVerilog and Verilog, and bsc's
# output. The adapter checks these files and then gives make this exact list
# (VERILOG_SOURCES=... on make's command line overrides the Makefile's own wildcard), so
# the build compiles what the guard parsed, in the same order. Dot files are skipped, as
# make's $(wildcard) skips them when the Makefile is run by hand.
SIM_SOURCE_GLOBS = (("rtl", "*.sv"), ("rtl", "*.v"), ("rtl_gen", "*.v"))
# Where the testbench builds, under its directory. Passed on make's command line, so it also
# replaces a SIM_BUILD set in the Makefile. Removed before every run: make and Verilator
# compare file times, so they would reuse a build made from other files or with other flags.
SIM_BUILD = "sim_build"
# Switches Verilator's warnings off for bsc's output and library, and nothing else. It goes
# before the sources in VERILOG_SOURCES, so it works with any testbench's Makefile. The guard
# does not need it: its parse is not stopped by warnings.
BSC_WARNINGS_OFF = Path(__file__).resolve().with_name("bsc_generated.vlt")
# A path make passes on without splitting or expanding it: no space, $, quote, #, ...
_MAKE_SAFE_PATH = re.compile(r"[A-Za-z0-9_./+-]+")


def sim_sources(tb_dir: Path) -> list[Path]:
    """The RTL files the testbench build compiles, in order."""
    return [
        p for d, pattern in SIM_SOURCE_GLOBS
        for p in sorted((tb_dir.parent / d).glob(pattern))
        if not p.name.startswith(".")
    ]


def unsafe_for_make(paths: list[Path]) -> list[str]:
    """Paths make would split or expand, so the build would not get them as checked."""
    return [str(p) for p in paths if not _MAKE_SAFE_PATH.fullmatch(str(p))]


class VerilatorSimAdapter(ToolAdapter):
    tool_id = "verilator_sim"
    display_name = "Verilator + cocotb"
    capability = ToolCapability.SIMULATOR
    params_model = VerilatorSimParams
    heavy = True

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        # One heavy tool at a time: Verilator's C++ build can take hundreds of MB, and so can
        # bsc and the formal solvers, in a 1500 MB container shared with uvicorn.
        async with heavy_tool_slot, contextlib.aclosing(self._run(run_id, workspace_dir, params)) as items:
            async for item in items:
                yield item

    async def _run(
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

        # Check the files the build compiles, as Verilator parses them (with bsc's library
        # on the search path), before anything is compiled or run.
        sources = sim_sources(tb_dir)
        lib = bsc_verilog_lib()
        unsafe = unsafe_for_make([*sources, BSC_WARNINGS_OFF, *([lib] if lib is not None else [])])
        if unsafe:
            msg = ("Rename these files (letters, digits and _ . + - only), so make gets "
                   "them as checked: " + ", ".join(unsafe[:8]))
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return
        yield f"[verilator] Checking {len(sources)} RTL file(s) for unsafe system tasks..."
        try:
            problems = await check_design(
                Path(workspace_dir), tb_dir, sources, [lib] if lib is not None else None
            )
        except SandboxError as exc:
            problems = [str(exc)]
        except FileNotFoundError as exc:
            problems = [f"Executable not found: {exc}"]
        if problems:
            msg = "Refused to run the design: " + "; ".join(problems[:8])
            for problem in problems[:8]:
                yield f"[verilator] REFUSED: {problem}"
            yield self._failed_result(run_id, msg)
            return

        by_name = await asyncio.to_thread(unambiguous, Path(workspace_dir), sources)
        cmd = [
            "make",
            "-C",
            str(tb_dir),
            "SIM=verilator",
            "WAVES=1",
            f"RTL_COVERAGE={1 if cfg.coverage else 0}",
            # Exactly the files the guard checked, after the warning settings; overrides the
            # Makefile's VERILOG_SOURCES.
            "VERILOG_SOURCES=" + " ".join(str(p) for p in [BSC_WARNINGS_OFF, *sources]),
            f"SIM_BUILD={SIM_BUILD}",
        ]
        if lib is not None:
            # The Makefile adds -y $(BSC_VERILOG_LIB), so bsc's FIFO2, RegN, ... are found.
            cmd.append(f"BSC_VERILOG_LIB={lib}")
        if cfg.testcase:
            cmd.append(f"COCOTB_TESTCASE={cfg.testcase}")  # TESTCASE is deprecated in cocotb 2.x
        yield f"[verilator] Running: {' '.join(cmd)}"

        try:
            await _to_thread_to_the_end(self._clear_stale_outputs, tb_dir)
        except OSError as exc:
            msg = f"Could not remove the previous run's files, so nothing was run: {exc}"
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return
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

        diagnostics = DiagnosticList()
        assert proc.stdout is not None
        try:
            async for raw_line in proc.stdout:
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                yield line
                if diag := self._parse_diagnostic(line, by_name):
                    diagnostics.add(diag)
            rc = await proc.wait()
        finally:
            # On cancellation or an early close: the build and the simulation are gone
            # before run() gives up heavy_tool_slot.
            if proc.returncode is None:
                await asyncio.shield(kill_process_group(proc))

        tests = await asyncio.to_thread(parse_cocotb_results, tb_dir / "results.xml")
        if tests is not None and not (tb_dir / SIM_BUILD / "Vtop.mk").is_file():
            # An `override SIM_BUILD`, or a Makefile without cocotb's rules.
            msg = (f"The tests ran, but on a build that is not in {tb_dir / SIM_BUILD}, so it may be "
                   "of older files. Remove SIM_BUILD from the Makefile and include cocotb's Makefile.sim.")
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        artifacts: dict[str, str] = {}
        waveform_table = ""
        preview = await self._preview_waveform(tb_dir)
        if preview is not None:
            try:
                artifacts["fst"] = preview.path.relative_to(Path(workspace_dir).resolve()).as_posix()
            except ValueError:
                artifacts["fst"] = preview.path.name
            yield ""
            yield f"[pywellen] Tail slice of {preview.path.name}:"
            if preview.error:
                yield f"[pywellen] Failed to slice waveform: {preview.error}"
            else:
                waveform_table = preview.table
                for table_line in waveform_table.splitlines():
                    yield table_line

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
        # The whole build, also what a killed run left half written. A link is removed, not
        # followed: what it points to may be outside the workspace.
        build = tb_dir / SIM_BUILD
        if build.is_symlink() or build.is_file():
            build.unlink()
        remove_tree(build)
        if os.path.lexists(build):
            raise OSError(f"cannot remove {build}")
        # Remove outputs from a previous run so a failed run cannot report stale results.
        (tb_dir / "results.xml").unlink(missing_ok=True)
        (tb_dir / "coverage.info").unlink(missing_ok=True)
        for cov_dat in tb_dir.rglob("coverage.dat"):
            cov_dat.unlink(missing_ok=True)
        # Waveform dumps too, otherwise _preview_waveform would show an earlier run's.
        for pattern in ("*.fst", "*.vcd", "*.fst.hier"):
            for dump in tb_dir.rglob(pattern):
                rel = dump.relative_to(tb_dir)
                if any(part.startswith(".") for part in rel.parts[:-1]):
                    continue
                if dump.is_file() or dump.is_symlink():
                    dump.unlink(missing_ok=True)

    async def _spawn_process(self, cmd: list[str]) -> asyncio.subprocess.Process:
        # Raises FileNotFoundError if the executable is missing, SandboxError if the
        # run cannot be cut off from the network; run() reports both.
        # No network: the testbench is Python the agent may have written.
        # Own process group + minimal env (no API keys); killed by the run's process_scope.
        # --assert: without it Verilator ignores the RTL's assertions. In the environment, so
        # it reaches any testbench's Makefile and `EXTRA_ARGS +=` there adds to it; on make's
        # command line it would replace the Makefile's own flags.
        env = {**tool_env(), "EXTRA_ARGS": "--assert"}
        # Every build starts empty (see SIM_BUILD), so without a cache each run compiles
        # Verilator's runtime again (about a minute). ccache keeps objects by the content they
        # are made from (compiler, flags, preprocessed source), never by file times.
        # Verilator's makefile puts OBJCACHE in front of every C++ compile and sets the rest.
        if shutil.which("ccache", path=env["PATH"]):
            env |= {"OBJCACHE": "ccache", "CCACHE_MAXSIZE": "500M"}
        return await spawn_contained(
            without_network(cmd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

    def _parse_diagnostic(self, line: str, by_name: dict[str, Path]) -> Diagnostic | None:
        if match := ASSERTION_RE.match(line):
            name, line_no, text = match.groups()
            # Verilator prints the file without its directory here.
            return Diagnostic(
                severity="error",
                file=str(by_name.get(name, name)),
                line=int(line_no),
                message=text,
            )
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

    async def _preview_waveform(self, tb_dir: Path) -> WaveformPreview | None:
        fst = next(tb_dir.rglob("*.fst"), None)
        if fst is None:
            return None
        try:
            # Off the event loop: parsing a large FST would otherwise stall all HTTP/WS traffic.
            table = await asyncio.wait_for(
                asyncio.to_thread(slice_waveform_tail, fst), timeout=WAVEFORM_PREVIEW_TIMEOUT_S
            )
            return WaveformPreview(path=fst, table=table)
        except TimeoutError:
            return WaveformPreview(
                path=fst, error=f"timed out after {WAVEFORM_PREVIEW_TIMEOUT_S:g}s"
            )
        except Exception as exc:  # noqa: BLE001 - a waveform preview problem must not fail the whole run
            return WaveformPreview(path=fst, error=str(exc))

    def _build_result(
        self,
        run_id: str,
        rc: int,
        diagnostics: DiagnosticList,
        artifacts: dict[str, str],
        waveform_table: str,
        tests: dict | None,
        coverage: dict | None,
    ) -> ToolRunResult:
        has_errors = diagnostics.counts["error"] > 0
        failure_reason = None
        if tests is None:
            failure_reason = "no tests ran (results.xml missing, unreadable or too large)"
        elif tests["total"] == 0:
            failure_reason = "no tests ran (results.xml reports 0 tests)"
        elif tests["failed"] > 0:
            failure_reason = f"{tests['failed']}/{tests['total']} tests failed"
        passed = rc == 0 and not has_errors and failure_reason is None

        parts = []
        if tests and tests["total"]:
            parts.append(f"{tests['passed']}/{tests['total']} tests passed")
        if tests and tests.get("skipped"):
            parts.append(f"{tests['skipped']} skipped")
        if coverage:
            parts.append(f"{coverage['line_pct']:.1f}% line coverage")
            if coverage.get("branches_found"):
                parts.append(f"{coverage['branch_pct']:.1f}% branch coverage")
        detail = f" ({', '.join(parts)})" if parts else ""
        if passed:
            summary = f"Simulation passed{detail}."
        else:
            why = f": {failure_reason}" if failure_reason else ""
            summary = f"Simulation failed{why}{detail} (exit code {rc})."

        return ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="passed" if passed else "failed",
            summary=summary + diagnostics.note(),
            diagnostics=diagnostics.listed,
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
