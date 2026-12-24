import asyncio
import contextlib
import os
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field

from app.adapters.base import USER_ONLY, DiagnosticList, ToolAdapter, ToolParams
from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services import bsc_sources
from app.services.hdl_guard import bsc_verilog_lib, check_design
from app.services.rtl_files import include_dirs, verilog_files
from app.services.sandbox import (
    SandboxError,
    kill_process_group,
    resolve_in_workspace,
    spawn_contained,
    tool_env,
    without_network,
)
from app.services.tool_jail import (
    MAX_LINE_BYTES,
    cut,
    heavy_tool_slot,
    read_lines,
    remove_tree,
    to_thread_to_the_end,
)
from app.services.verilator_reports import (
    MAX_TEST_NAME_CHARS,
    parse_cocotb_results,
    read_coverage,
)
from app.services.waveform_slicer import slice_waveform_tail

# A design can print any line. Matching takes time linear in its length only if the file name
# cannot start with a space: the space before it could be divided in many ways otherwise.
VERILATOR_DIAG_RE = re.compile(
    r"^%(Error|Warning)(?:-[A-Z0-9_]+)?:\s+([^:\s][^:]*):(\d{1,9})(?::\d+)?:\s+(.*)$"
)
NO_DATA_FILE_RE = re.compile(r"^%Warning: (.+):0: \$readmem file not found$")
# An error that has no file: "%Error: No top level module found". The count at the end is not one.
NO_PLACE_RE = re.compile(r"^%Error(?:-[A-Z0-9_]+)?: +(?!Exiting due to )(\S.*)$")
# What $error, $warning or a failed assertion of the RTL prints during the simulation:
# "[time] %Error: file:line: Assertion failed in top: text", "[time] %Warning: file:line: top: text".
# The design chooses how the time looks ($timeformat), and with a `line directive the file: a
# line that has the mark of an error anywhere is one.
RUNTIME_RES = [("error", re.compile(r"^\[.*?\] %(?:Error|Fatal): (.*)$")),
               ("warning", re.compile(r"^\[.*?\] %Warning: (.*)$"))]
PLACE_RE = re.compile(r"([^:\s][^:]*):(\d{1,9}): (.*)$")
# cocotb's rule ignores how the simulator ended, and make then says it.
SIM_EXIT_RE = re.compile(r"^make(?:\[\d+\])?: \[(?:[^\]]*[ /])?results\.xml\] (.+) \(ignored\)$")
# results.xml has a test that failed as its author said it would (expect_fail, expect_error, xfail)
# as passed; only the log tells. It has a line for every test that passed.
PASSED_RE = re.compile(
    r"^[ \d.-]{1,40}ns INFO +cocotb\.regression +(\S.*) passed(: (?:failed|errored) as expected \(result was .*)?$")
MAX_EXPECTED = 100  # listed


def _defines_of(makefile: Path) -> str:
    """The first macro that it gives Verilator, or "". Not one for the C++ compiler."""
    text = makefile.read_text(encoding="utf-8", errors="replace").replace("\\\n", " ")
    text = re.sub(r"-CFLAGS\s+(\"[^\"]*\"|'[^']*'|\S+)|^[ \w]*(CFLAGS|CXXFLAGS|CPPFLAGS|LDFLAGS)\s*[:+?]*=.*", "",
                  text, flags=re.MULTILINE)
    found = re.search(r"^[^#\n]*?(?<![\w-])(-D ?\w+|\+define\+\w+)", text, re.MULTILINE)
    return found.group(1) if found else ""


def error_without_place(line: str) -> Diagnostic | None:
    match = NO_PLACE_RE.match(line)
    return Diagnostic(severity="error", message=match.group(1)) if match else None


def unambiguous(workspace: Path, sources: list[Path]) -> dict[str, Path]:
    """The sources whose file name occurs once in the workspace, by name. A runtime message
    has only the name, and an `include`d file may share it with a source."""
    used = Counter(p.name for p in workspace.rglob("*"))
    return {p.name: p for p in sources if used[p.name] == 1}


class VerilatorSimParams(ToolParams):
    tb_dir: str = Field(default="tb", description="Testbench directory under workspace")
    coverage: bool = Field(default=True, description="Enable Verilator code coverage")
    testcase: str | None = Field(
        default=None,
        description="Run only the cocotb test function with exactly this name, with all its parameters "
        "if it is parametrized. Omit to run all tests.",
    )
    allow_outdated: bool = Field(
        default=False, description=bsc_sources.ALLOW_OUTDATED, json_schema_extra=USER_ONLY
    )

@dataclass
class WaveformPreview:
    path: Path
    table: str = ""  # ASCII table of the last timestamps; empty if slicing failed
    error: str = ""  # set when slicing failed

WAVEFORM_PREVIEW_TIMEOUT_S = 20.0

# Where the testbench builds, under its directory. Passed on make's command line, so it also
# replaces a SIM_BUILD set in the Makefile. Removed before every run: make and Verilator
# compare file times, so they would reuse a build made from other files or with other flags.
SIM_BUILD = "sim_build"
# Switches Verilator's warnings off for bsc's output and library, and nothing else. It goes
# before the sources in VERILOG_SOURCES, so it works with any testbench's Makefile.
# verilator_lint uses it too. The guard does not need it: warnings do not stop its parse.
BSC_WARNINGS_OFF = Path(__file__).resolve().with_name("bsc_generated.vlt")
# A path make passes on without splitting or expanding it: no space, $, quote, #, ...
_MAKE_SAFE_PATH = re.compile(r"[A-Za-z0-9_./+-]+")


def sim_sources(tb_dir: Path) -> list[Path]:
    """The RTL every simulation compiles, in order: the hand-written files under rtl/, as
    verilator_lint reads them, and bsc's output. The adapter checks these files and then gives
    make this exact list (VERILOG_SOURCES=... on make's command line replaces the Makefile's
    own), so the build compiles what the guard parsed."""
    generated = sorted(p for p in (tb_dir.parent / "rtl_gen").glob("*.v") if not p.name.startswith("."))
    return verilog_files(tb_dir.parent / "rtl") + generated


def unsafe_for_make(paths: list[Path]) -> list[str]:
    """Paths make would split or expand, so the build would not get them as checked."""
    return [str(p) for p in paths if not _MAKE_SAFE_PATH.fullmatch(str(p))]


def _test_selection(testcase: str | None) -> list[str]:
    """Make variables that run only the test functions called testcase, or all tests. All of
    cocotb's are set, so that one in the Makefile cannot make a run of all tests a partial one.

    Not with COCOTB_TESTCASE: cocotb looks for it at the end of each name, so "ok" would run
    test_ok too. A test is called module.function, or module.function/parameter=value. Quoted,
    because cocotb's makefile puts the value in a shell command as it is; without a "$", which
    make would expand."""
    only = rf"'^([^/]*\.)?{testcase}(/|\Z)'" if testcase else ""
    return ["TESTCASE=", "COCOTB_TESTCASE=", f"COCOTB_TEST_FILTER={only}"]


class VerilatorSimAdapter(ToolAdapter):
    tool_id = "verilator_sim"
    display_name = "Verilator + cocotb"
    capability = ToolCapability.SIMULATOR
    params_model = VerilatorSimParams
    heavy = True
    time_limit_hint = ("Check for a test that never ends (a loop with no exit condition, or a wait without a "
                       "timeout), or run fewer tests at once (testcase).")

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        # One heavy tool at a time: Verilator's C++ build can take hundreds of MB, and so can
        # bsc and the formal solvers, in a 1500 MB container shared with uvicorn.
        async with heavy_tool_slot:
            # For the text of the design as it was checked. Not in the workspace: nobody else writes there.
            with tempfile.TemporaryDirectory(prefix="verilator-sim-") as tmp:
                async with contextlib.aclosing(self._run(run_id, workspace_dir, params, Path(tmp))) as items:
                    async for item in items:
                        yield item

    async def _run(
        self, run_id: str, workspace_dir: str, params: dict, tmp: Path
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
        if defines := _defines_of(tb_dir / "Makefile"):
            msg = (f"The testbench's Makefile gives Verilator a macro ({defines}), which the design would not get: "
                   "it is checked and put together before make runs. Put a `define in a header under rtl/.")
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
        lib = bsc_verilog_lib()
        root = Path(workspace_dir).resolve()
        # Before Verilator reads them: its messages print lines of the files. The directories
        # first: one elsewhere is not even listed.
        outside = [d for d in (tb_dir.parent / "rtl", tb_dir.parent / "rtl_gen") if not d.resolve().is_relative_to(root)]
        sources = sim_sources(tb_dir) if not outside else []
        if outside := outside or [p for p in sources if not p.resolve().is_relative_to(root)]:
            msg = "These are outside the workspace, or links to there: " + ", ".join(str(p) for p in outside[:8])
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return
        includes = include_dirs(root, tb_dir.parent)
        unsafe = unsafe_for_make([*sources, *includes, BSC_WARNINGS_OFF, *([lib] if lib is not None else [])])
        if unsafe:
            msg = ("Rename these files (letters, digits and _ . + - only), so make gets "
                   "them as checked: " + ", ".join(unsafe[:8]))
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return
        # Before the build: a result about Verilog that is not from the .bs files as they are.
        fresh = await to_thread_to_the_end(
            bsc_sources.check, root,
            [p.relative_to(root).as_posix() for p in sources if p.is_relative_to(root)])
        if (msg := fresh.refusal()) and not cfg.allow_outdated:
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg).model_copy(update={"diagnostics": fresh.warnings("error")})
            return
        for note in fresh.notes():
            yield f"[verilator] {note}"
        yield f"[verilator] Checking {len(sources)} RTL file(s) for unsafe system tasks..."
        design = tmp / "design.sv"
        try:
            problems = await check_design(
                root, tb_dir, sources, [lib] if lib is not None else None, includes, design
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
            # Exactly the text the guard checked, after the warning settings, and no directory
            # to find more in; overrides the Makefile's variables.
            f"VERILOG_SOURCES={BSC_WARNINGS_OFF} {design}",
            "VERILOG_INCLUDE_DIRS=",
            f"SIM_BUILD={SIM_BUILD}",
        ]
        if lib is not None:
            # The Makefile adds -y $(BSC_VERILOG_LIB), so bsc's FIFO2, RegN, ... are found.
            cmd.append(f"BSC_VERILOG_LIB={lib}")
        cmd += _test_selection(cfg.testcase)
        yield f"[verilator] Running: {' '.join(cmd)}"

        try:
            await to_thread_to_the_end(self._clear_stale_outputs, tb_dir)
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
        expected = named = 0
        expected_names: list[str] = []
        assert proc.stdout is not None
        try:
            async with contextlib.aclosing(read_lines(proc.stdout, MAX_LINE_BYTES)) as lines:
                async for line in lines:
                    yield line
                    if diag := self._parse_diagnostic(line, by_name):
                        diagnostics.add(diag)
                    elif match := PASSED_RE.match(line):
                        named += 1
                        expected += bool(match.group(2))
                        if match.group(2) and expected <= MAX_EXPECTED:
                            expected_names.append(cut(match.group(1), MAX_TEST_NAME_CHARS))
            rc = await proc.wait()
        finally:
            # On cancellation or an early close: the build and the simulation are gone
            # before run() gives up heavy_tool_slot.
            if proc.returncode is None:
                await asyncio.shield(kill_process_group(proc))

        tests = await asyncio.to_thread(parse_cocotb_results, tb_dir / "results.xml")
        if tests is not None:
            expected = min(expected, tests["passed"])
            # The testbench or its Makefile can turn cocotb's log off, or give it another form.
            tests |= {"not_in_log": max(tests["passed"] - named, 0), "passed": tests["passed"] - expected,
                      "expected_failures": expected, "expected_failure_names": expected_names[:expected]}
        if tests is not None and not (tb_dir / SIM_BUILD / "Vtop.mk").is_file():
            # An `override SIM_BUILD`, or a Makefile without cocotb's rules.
            msg = (f"The tests ran, but on a build that is not in {tb_dir / SIM_BUILD}, so it may be "
                   "of older files. Remove SIM_BUILD from the Makefile and include cocotb's Makefile.sim.")
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        artifacts: dict[str, str] = {}
        waveform_table = ""
        preview = await self._preview_waveform(tb_dir, tests)
        if preview is not None:
            try:
                artifacts["fst"] = preview.path.relative_to(Path(workspace_dir).resolve()).as_posix()
            except ValueError:
                artifacts["fst"] = preview.path.name
            yield ""
            yield f"[pywellen] {preview.path.name}:"
            if preview.error:
                yield f"[pywellen] Failed to slice waveform: {preview.error}"
            else:
                waveform_table = preview.table
                for table_line in waveform_table.splitlines():
                    yield table_line

        coverage, coverage_logs = (
            await to_thread_to_the_end(read_coverage, tb_dir, root)
            if (cfg.coverage and rc == 0)
            else (None, [])
        )
        for log_line in coverage_logs:
            yield log_line

        yield fresh.mark(self._build_result(
            run_id, rc, diagnostics, artifacts, waveform_table, tests, coverage, cfg.testcase,
            no_coverage=bool(coverage_logs) and coverage is None,
        ))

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
        (tb_dir / "coverage.info").unlink(missing_ok=True)  # written by earlier versions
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
        for severity, pattern in RUNTIME_RES:
            if not (match := pattern.match(line)):
                continue
            if not (place := PLACE_RE.match(match.group(1))):
                return Diagnostic(severity=severity, message=match.group(1))
            name, line_no, text = place.groups()
            # Verilator prints the file without its directory here.
            return Diagnostic(
                severity=severity,
                file=str(by_name.get(name, name)),
                line=int(line_no),
                message=text,
            )
        if match := NO_DATA_FILE_RE.match(line):
            # Verilator only warns, and the memory stays empty: the tests are of another design.
            return Diagnostic(severity="error", file=match.group(1), message=(
                "$readmem file not found (its name is relative to the testbench's directory)"))
        if match := SIM_EXIT_RE.match(line):
            return Diagnostic(severity="error", message=f"The simulator did not end normally: {match.group(1)}")
        match = VERILATOR_DIAG_RE.match(line)
        if not match:
            return error_without_place(line)
        level, file_path, line_no, text = match.groups()
        return Diagnostic(
            severity="error" if level == "Error" else "warning",
            file=file_path,
            line=int(line_no),
            message=text,
        )

    async def _preview_waveform(self, tb_dir: Path, tests: dict | None = None) -> WaveformPreview | None:
        """The end of the first test that failed; without one, of the simulation."""
        failure = tests["failures"][0] if tests and tests["failures"] else {}
        fst = next(tb_dir.rglob("*.fst"), None)
        if fst is None:
            return None
        try:
            # Off the event loop: parsing a large FST would otherwise stall all HTTP/WS traffic.
            table = await asyncio.wait_for(
                asyncio.to_thread(slice_waveform_tail, fst, failed_test=failure.get("test"),
                                  until_ns=failure.get("ended_at_ns")),
                timeout=WAVEFORM_PREVIEW_TIMEOUT_S,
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
        testcase: str | None = None,
        no_coverage: bool = False,
    ) -> ToolRunResult:
        errors = diagnostics.counts["error"]
        failure_reason = first_error = None
        if errors:
            first = next(d for d in diagnostics.listed if d.severity == "error")
            place = f"{first.file}:{first.line}: " if first.file and first.line else f"{first.file}: " if first.file else ""
            first_error = f"{errors} error(s) in the output, the first: {cut(place + first.message, 300)}"
        if tests is None:
            failure_reason = "no tests ran (results.xml missing, unreadable or too large)"
        elif tests["total"] == 0:
            failure_reason = "no tests ran (" + (
                f"no test function is called '{testcase}')" if testcase and not tests["skipped"]
                else "results.xml reports 0 tests)")
        elif tests["failed"] > 0:
            failure_reason = f"{tests['failed']}/{tests['total']} tests failed"
        if first_error and not (tests and tests["failed"]):
            failure_reason = f"{failure_reason}; {first_error}" if failure_reason else first_error
        passed = rc == 0 and not errors and failure_reason is None

        # A run of one test says little about the rest: neither its pass nor its coverage does.
        only = testcase if tests and tests["total"] else None
        parts = [f"ONLY {only} was run"] if only else []
        if tests and tests["total"]:
            parts.append(f"{tests['passed']}/{tests['total']} tests passed")
            if missing := tests.get("not_in_log"):
                parts.append(f"{missing} of them NOT NAMED IN COCOTB'S LOG: they may have failed as expected")
            if expected := tests.get("expected_failures", 0):
                names = tests["expected_failure_names"]
                parts.append(f"{expected} FAILED AS EXPECTED: " + ", ".join(names[:5]) + (", ..." if expected > 5 else ""))
        if tests and tests.get("skipped"):
            parts.append(f"{tests['skipped']} skipped")
        if coverage:
            for found, pct, what in (
                (coverage["lines_found"], coverage["line_pct"], "line"),
                (coverage["branches_found"], coverage["branch_pct"], "branch"),
                (coverage["toggle"]["found"], coverage["toggle"]["pct"], "toggle"),
            ):
                if found:
                    parts.append(f"{pct:.1f}% {what} coverage" + (" by it" if only else ""))
        if no_coverage:
            parts.append("no coverage: see the log")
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
                "testcase": testcase,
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
