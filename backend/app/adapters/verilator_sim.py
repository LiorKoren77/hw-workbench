import asyncio
import contextlib
import os
import re
import shutil
import sys
import threading
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field

from app.adapters.base import USER_ONLY, DiagnosticList, ToolAdapter, ToolParams
from app.models import Diagnostic, ToolCapability, ToolRunResult
from app.services import bsc_sources
from app.services.cocotb_answers import known_answers, write_programs
from app.services.hdl_guard import bsc_verilog_lib, check_design, verilator_files
from app.services.landlock_exec import LANDLOCK_UNAVAILABLE
from app.services.rtl_files import include_dirs, verilog_files
from app.services.sandbox import (
    SandboxError,
    kill_process_group,
    resolve_in_workspace,
    spawn_contained,
    to_the_end,
    tool_env,
    without_network,
)
from app.services.testbench import (
    BUILD_DIR,
    SUBDIRS,
    Copied,
    Stage,
    TestbenchError,
    clear_outputs,
    copy_testbench,
    finish_build,
    outputs,
    publish,
)
from app.services.tool_jail import (
    MAX_LINE_BYTES,
    NoRunDirectory,
    cut,
    heavy_tool_slot,
    jailed,
    read_lines,
    run_directory,
    to_thread_to_the_end,
)
from app.services.trace_table import trace_table
from app.services.verilator_reports import (
    MAX_TEST_NAME_CHARS,
    parse_cocotb_results,
    read_coverage,
)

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
# g++, or its linker, whose compiler was ended.
BUILD_KILLED_RE = re.compile(r"[^:\s]+: fatal error: (?:Killed signal terminated program |\S+ terminated with signal 9\b)")
TOO_MUCH = "(probably because it took more memory than this server has)"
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
    used: Counter[str] = Counter()
    for here, dirs, names in os.walk(workspace):
        # In build/ are copies: of runs that go on, and of those that a restart cut short.
        dirs[:] = [d for d in dirs if not (d.startswith(".") or d == "build" and Path(here) == workspace)]
        used.update(names)
    return {p.name: p for p in sources if used[p.name] == 1}


class VerilatorSimParams(ToolParams):
    tb_dir: str = Field(default="tb", description="Testbench directory under workspace. The simulation "
                        "gets a copy of it and sees no other file of the workspace, except the design.")
    coverage: bool = Field(default=True, description="Enable Verilator code coverage")
    testcase: str | None = Field(
        default=None,
        description="Run only the cocotb test function with exactly this name, with all its parameters "
        "if it is parametrized. Omit to run all tests.",
    )
    allow_outdated: bool = Field(
        default=False, description=bsc_sources.ALLOW_OUTDATED, json_schema_extra=USER_ONLY
    )
    allow_unchecked_python: bool = Field(
        default=False, json_schema_extra=USER_ONLY,
        description="Also run Python files of the testbench that the safety check refuses (they import os or "
        "open files, for example). They still have no network and reach only the copy of the testbench.",
    )


@dataclass
class WaveformPreview:
    path: Path
    table: str = ""  # ASCII table of the last timestamps; empty if slicing failed
    error: str = ""  # set when slicing failed


# Switches Verilator's warnings off for bsc's output and library, and nothing else. It goes
# before the sources in VERILOG_SOURCES, so it works with any testbench's Makefile.
# verilator_lint uses it too. The guard does not need it: warnings do not stop its parse.
BSC_WARNINGS_OFF = Path(__file__).resolve().with_name("bsc_generated.vlt")
# Compiled into every simulation: see there.
SIM_TMPFILE = Path(__file__).resolve().with_name("sim_tmpfile.cpp")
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


def _ccache_dir() -> Path | None:
    """ccache's usual directory, made if it is missing; None if that is not possible."""
    path = Path(os.environ.get("CCACHE_DIR") or Path.home() / ".cache" / "ccache")
    try:
        (path / "tmp").mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return path.resolve()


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
        cfg = VerilatorSimParams.model_validate(params)
        # One heavy tool at a time: Verilator's C++ build can take hundreds of MB, and so can
        # bsc and the formal solvers, in a container shared with uvicorn (see memory_guard).
        async with heavy_tool_slot:
            root = Path(workspace_dir).resolve()
            try:
                # New for every run: make and Verilator compare file times, so in an old one they
                # would reuse a build made from other files or with other flags.
                async with (
                    run_directory(root, BUILD_DIR, run_id, SUBDIRS) as run_dir,
                    contextlib.aclosing(self._run(run_id, root, cfg, Stage(run_dir))) as items,
                ):
                    async for item in items:
                        yield item
            except NoRunDirectory as exc:
                yield f"[verilator] ERROR: {exc}"
                yield self._failed_result(run_id, str(exc))

    async def _run(
        self, run_id: str, root: Path, cfg: VerilatorSimParams, stage: Stage
    ) -> AsyncIterator[str | ToolRunResult]:
        try:
            tb_dir = resolve_in_workspace(root, cfg.tb_dir)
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
        lib = bsc_verilog_lib()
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
        unsafe = unsafe_for_make([*sources, *includes, stage.run_dir, *([lib] if lib is not None else [])])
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

        yield f"[verilator] Copying and checking {tb_dir.relative_to(root)}/..."
        try:
            copied = await self._copy_testbench(root, tb_dir, cfg, stage)
        except (OSError, TestbenchError) as exc:
            msg = f"Could not prepare the testbench, so nothing was run: {exc}"
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return
        for path, why in copied.left_out.items():
            yield f"[verilator] LEFT OUT {path}: {why}"
        if not (stage.tb / "Makefile").is_file():
            msg = f"The Makefile in {tb_dir} is not a file of the workspace."
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return
        if defines := _defines_of(stage.tb / "Makefile"):
            msg = (f"The testbench's Makefile gives Verilator a macro ({defines}), which the design would not get: "
                   "it is checked and put together before make runs. Put a `define in a header under rtl/.")
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        yield f"[verilator] Checking {len(sources)} RTL file(s) for unsafe system tasks..."
        design = stage.design / "design.sv"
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

        by_name = await to_thread_to_the_end(unambiguous, root, sources)
        for own in (BSC_WARNINGS_OFF, SIM_TMPFILE):
            await to_thread_to_the_end(shutil.copyfile, own, stage.design / own.name)
        cmd = [
            "make",
            "-C",
            str(stage.tb),
            "SIM=verilator",
            "WAVES=1",
            f"RTL_COVERAGE={1 if cfg.coverage else 0}",
            # Exactly the text the guard checked, next to files of the app, and no directory to
            # find more in; overrides the Makefile's variables.
            f"VERILOG_SOURCES={stage.design / BSC_WARNINGS_OFF.name} {design} {stage.design / SIM_TMPFILE.name}",
            "VERILOG_INCLUDE_DIRS=",
            f"SIM_BUILD={stage.build}",
        ]
        if lib is not None:
            # The Makefile adds -y $(BSC_VERILOG_LIB), so bsc's FIFO2, RegN, ... are found.
            cmd.append(f"BSC_VERILOG_LIB={lib}")
        cmd += _test_selection(cfg.testcase)
        if answers := await known_answers(self._env(stage)):
            cmd.append(f"PYTHON_BIN={await to_thread_to_the_end(write_programs, answers, stage.programs)}")

        diagnostics = DiagnosticList()
        for path, why in copied.left_out.items():
            diagnostics.add(Diagnostic(severity="warning", file=path, message=f"Left out of the simulation: {why}"))
        expected = named = 0
        expected_names: list[str] = []
        rc, built, killed = 0, False, False
        try:
            # Two steps, so that the simulation can change neither its program nor the compiler's
            # cache, from which other runs take theirs. -o: the second one takes the program as it
            # is. By the times of the files it would build it again, which it may not, if the
            # clock was set back meanwhile.
            for build in (True, False):
                step = [*cmd, f"{stage.build}/Vtop"] if build else [*cmd, "-o", f"{stage.build}/Vtop"]
                yield f"[verilator] {'Building' if build else 'Running'}: {' '.join(step)}"
                async with contextlib.aclosing(self._output(stage, step, build, lib, not cfg.allow_unchecked_python)) as lines:
                    async for line in lines:
                        if isinstance(line, int):
                            rc = line
                            continue
                        line = line.replace(str(stage.tb), str(tb_dir))  # tracebacks name the copy
                        yield line
                        if diag := self._parse_diagnostic(line, by_name) or (build and self._no_target(line)):
                            diagnostics.add(diag)
                        elif build:
                            killed = killed or bool(BUILD_KILLED_RE.match(line))
                        elif match := PASSED_RE.match(line):
                            named += 1
                            expected += bool(match.group(2))
                            if match.group(2) and expected <= MAX_EXPECTED:
                                expected_names.append(cut(match.group(1), MAX_TEST_NAME_CHARS))
                if rc == LANDLOCK_UNAVAILABLE:
                    msg = "This kernel has no Landlock, which every simulation runs under, so nothing was run."
                    yield f"[verilator] ERROR: {msg}"
                    yield self._failed_result(run_id, msg)
                    return
                if build:
                    built = rc == 0 and await to_thread_to_the_end(finish_build, stage)
                if not built:
                    if killed:  # ccache can have tried again, so only now
                        diagnostics.add(Diagnostic(severity="error", message=(
                            f"The C++ compiler did not end normally: Killed {TOO_MUCH}")))
                    break
        except SandboxError as exc:
            yield f"[verilator] ERROR: {exc}"
            yield self._failed_result(run_id, str(exc))
            return
        except FileNotFoundError as exc:
            msg = f"Executable not found: {exc}"
            yield f"[verilator] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        tests = await to_thread_to_the_end(parse_cocotb_results, stage.tb / "results.xml")
        if tests is not None:
            for failure in tests["failures"]:
                failure["message"] = failure["message"].replace(str(stage.tb), str(tb_dir))
            expected = min(expected, tests["passed"])
            # The testbench or its Makefile can turn cocotb's log off, or give it another form.
            tests |= {"not_in_log": max(tests["passed"] - named, 0), "passed": tests["passed"] - expected,
                      "expected_failures": expected, "expected_failure_names": expected_names[:expected]}

        artifacts: dict[str, str] = {}
        waveform_table = ""
        kept = await to_thread_to_the_end(outputs, stage)
        preview = await self._preview_waveform(kept.waves, tests)
        if preview is not None:
            yield ""
            yield f"[pywellen] {preview.path.name}:"
            if preview.error:
                yield f"[pywellen] Failed to slice waveform: {preview.error}"
            else:
                waveform_table = preview.table
                for table_line in waveform_table.splitlines():
                    yield table_line

        coverage, coverage_logs = (
            await to_thread_to_the_end(read_coverage, kept.coverage, tb_dir, root, stage.tb)
            if (cfg.coverage and rc == 0)
            else (None, [])
        )
        for log_line in coverage_logs:
            yield log_line

        if kept.not_kept:
            yield f"[verilator] {kept.not_kept} more waveform(s), or files with unusual names, were not kept."
        for source in (stage.tb / "results.xml", kept.coverage, *kept.waves):
            if source is None or not os.path.lexists(source):
                continue
            # Next to the testbench if it has no such directory: the simulation made it.
            inside = source.relative_to(stage.tb)
            inside = inside if (tb_dir / inside.parent).is_dir() else Path(inside.name)
            rel = (tb_dir.relative_to(root) / inside).as_posix()
            try:
                await to_thread_to_the_end(publish, stage, source, root, rel)
            except (OSError, ValueError) as exc:
                yield f"[verilator] Could not keep {rel}: {exc}"
                continue
            if source.suffix == ".fst" and "fst" not in artifacts:
                artifacts["fst"] = rel

        yield fresh.mark(self._build_result(
            run_id, rc, diagnostics, artifacts, waveform_table, tests, coverage, cfg.testcase,
            no_coverage=bool(coverage_logs) and coverage is None, left_out=list(copied.left_out), built=built,
        ))

    async def _copy_testbench(self, root: Path, tb_dir: Path, cfg: VerilatorSimParams, stage: Stage) -> Copied:
        stop = threading.Event()

        def prepare() -> Copied:
            rel = tb_dir.relative_to(root).as_posix()
            clear_outputs(root, rel)
            return copy_testbench(root, rel, stage.tb, cfg.allow_unchecked_python, stop)

        return await to_thread_to_the_end(prepare, on_cancel=stop.set)

    async def _output(
        self, stage: Stage, cmd: list[str], build: bool, lib: Path | None, cached: bool
    ) -> AsyncIterator[str | int]:
        """Run one step: its lines, and at the end its exit code. Closed early, it kills it."""
        proc = await self._spawn_process(stage, cmd, build, lib, cached)
        try:
            assert proc.stdout is not None
            async with contextlib.aclosing(read_lines(proc.stdout, MAX_LINE_BYTES)) as lines:
                async for line in lines:
                    yield line
            yield await proc.wait()
        finally:
            # Also after a normal exit: without a PID namespace (HW_SANDBOX_ALLOW_NETWORK=1) a
            # child that it left behind could still write what is read next.
            await to_the_end(kill_process_group(proc))

    @staticmethod
    def _no_target(line: str) -> Diagnostic | None:
        """An `override SIM_BUILD`, or a Makefile without cocotb's rules."""
        if not (line.startswith("make: *** No rule to make target") and "/Vtop'" in line):
            return None
        return Diagnostic(severity="error", message=(
            "The Makefile has no rule for a simulation in the directory it is given. Remove SIM_BUILD from it "
            "and include cocotb's Makefile.sim, as tb/Makefile does."))

    @staticmethod
    def _env(stage: Stage) -> dict[str, str]:
        """A minimal environment (no API keys) for make."""
        # The server's own Python settings would lead the build to modules that nobody checked.
        env = {k: v for k, v in tool_env().items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
        # --assert: without it Verilator ignores the RTL's assertions. In the environment, so
        # it reaches any testbench's Makefile and `EXTRA_ARGS +=` there adds to it; on make's
        # command line it would replace the Makefile's own flags.
        return env | {"EXTRA_ARGS": "--assert", "HOME": str(stage.tmp), "TMPDIR": str(stage.tmp), "PWD": str(stage.tb)}

    async def _spawn_process(
        self, stage: Stage, cmd: list[str], build: bool, lib: Path | None, cached: bool
    ) -> asyncio.subprocess.Process:
        # Raises FileNotFoundError if an executable is missing, SandboxError if the run cannot
        # be cut off from the network; _run() reports both.
        # Own process group; killed by the run's process_scope.
        env = self._env(stage)
        path = env["PATH"]
        env["PATH"] = f"{stage.programs}{os.pathsep}{path}"  # which may not be there
        ro = [*verilator_files(), stage.design, *map(Path, dict.fromkeys((sys.prefix, sys.base_prefix)))]
        rw = [stage.tb, stage.tmp, Path(os.devnull)]
        cache = []
        if build:
            # The Makefile calls cocotb's tools with `python -m`, in the testbench's directory: a
            # file there with the name of a module that they import would run now, before its time.
            env["PYTHONSAFEPATH"] = "1"
            ro += [lib] if lib is not None else []
            rw.append(stage.build)
            # Every build starts empty, so without a cache each run compiles Verilator's runtime
            # again (about a minute). ccache keeps objects by the content they are made from
            # (compiler, flags, preprocessed source), never by file times. Verilator's makefile
            # puts OBJCACHE in front of every C++ compile and sets the rest. Not with unchecked
            # Python, which the owner's Makefile may call: other runs trust what is in the cache.
            if cached and shutil.which("ccache", path=path) and (cache_dir := await asyncio.to_thread(_ccache_dir)):
                env |= {"OBJCACHE": "ccache", "CCACHE_MAXSIZE": "500M", "CCACHE_DIR": str(cache_dir),
                        "CCACHE_TEMPDIR": str(cache_dir / "tmp"),
                        # A file of the run has the same name for it in every run.
                        "CCACHE_BASEDIR": str(stage.run_dir)}
                cache.append(cache_dir)
        else:
            ro.append(stage.build)
        return await spawn_contained(
            without_network(jailed(cmd, ro, rw, cache)),
            cwd=str(stage.tb),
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
            why = f" {TOO_MUCH}" if match.group(1) == "Killed" else ""
            return Diagnostic(severity="error", message=f"The simulator did not end normally: {match.group(1)}{why}")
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

    async def _preview_waveform(self, waves: list[Path], tests: dict | None = None) -> WaveformPreview | None:
        """The end of the first test that failed; without one, of the simulation. waves: what the
        simulation, which has ended, wrote."""
        failure = tests["failures"][0] if tests and tests["failures"] else {}
        fst = next((p for p in waves if p.suffix == ".fst"), None)
        if fst is None:
            return None
        table, error = await trace_table("tail", fst, [failure.get("test") or "", failure.get("ended_at_ns") or ""])
        return WaveformPreview(path=fst, table=table or "", error=error or "")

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
        left_out: list[str] | None = None,
        built: bool = True,
    ) -> ToolRunResult:
        errors = diagnostics.counts["error"]
        failure_reason = first_error = None
        if errors:
            first = next(d for d in diagnostics.listed if d.severity == "error")
            place = f"{first.file}:{first.line}: " if first.file and first.line else f"{first.file}: " if first.file else ""
            first_error = f"{errors} error(s) in the output, the first: {cut(place + first.message, 300)}"
        if not built:
            failure_reason = "the build failed, so no tests ran"
        elif tests is None:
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
        if left_out:
            parts.append(f"{len(left_out)} file(s) of the testbench LEFT OUT, see the diagnostics: "
                         + cut(", ".join(left_out[:5]), 300) + (", ..." if len(left_out) > 5 else ""))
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
