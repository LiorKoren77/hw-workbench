"""Formal checks (BMC, proof, cover) with SymbiYosys.

The agent never writes a ``.sby`` or a Yosys script: it gives structured parameters, and
this module writes the job from them. Every name in the job is one checked here (a
plain relative path, an identifier, a number or a fixed engine), so no parameter can add
a Yosys command or a file to the job.

Yosys reads the design the way bsc does (see ``bsc_compile``): ``$readmem`` and
`` `include`` read files while it elaborates, so the run is contained the same way:
- The files listed are read here (regular files, no link anywhere on the path,
  size-capped), pass ``check_hdl_source``, and those exact bytes are copied into a new run
  directory, ``build/formal/<run id>-XXXX/src``, at the same relative paths (so an
  `` `include`` between listed files works). sby runs on that copy.
- It runs without network, in its own PID namespace, and under Landlock: it may read the
  toolchain (``/usr``, the app's Python environment for sby's ``click``, bsc's Verilog
  library) and the copy, and create only directories and regular files in ``<run>/out``.
- Every process has an address-space cap (``prlimit --as``), the run a timeout, the output
  kept here is capped, and one heavy tool (this, bsc or a simulation) runs at a time.

The result is PASS/FAIL (or why there is neither), with the failing assertion or the
unreached cover statement as a diagnostic at its file and line. A failing assertion's
trace (and a failed induction step's) is shown as a table, one row per step: sby has
exited by then, and the trace is read by ``waveform_slicer`` in its own jailed process.
"""

import asyncio
import contextlib
import os
import re
import shutil
import sys
import time
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from app.adapters.base import ToolAdapter
from app.agent.policy import PolicyError, check_hdl_source
from app.models import Diagnostic, Ident, ToolCapability, ToolRunResult
from app.services import landlock_exec, waveform_slicer
from app.services.hdl_guard import bsc_home
from app.services.sandbox import (
    SandboxError,
    kill_process_group,
    spawn_contained,
    tool_env,
    without_network,
)
from app.services.tool_jail import (
    CappedOutput,
    heavy_tool_slot,
    jailed,
    new_run_dir,
    read_beneath,
    regular_size_beneath,
    remove_tree,
)

BUILD_DIR = "build/formal"
WORK = "out/work"  # sby's work directory, relative to the run directory
# Address space per process (sby, yosys, the solver, ...), as RLIMIT_AS. The solver is the
# large one. One solver: 768 + sby's and smtbmc's Python (~100) + uvicorn (~200) < 1500 MB,
# the container's limit. An smtbmc proof runs two solvers at once: 2 x 512 + ~160 + ~200.
# Nothing else heavy runs meanwhile: bsc, verilator_sim and this share heavy_tool_slot.
MEMORY_CAP_BYTES = 768 * 1024 * 1024
MEMORY_CAP_TWO_SOLVERS = 512 * 1024 * 1024
# The agent waits EDA_TIMEOUT_SEC (300 s) for a run: sby and then reading its trace fit in it.
RUN_TIMEOUT_S = 250.0
SBY_TIMEOUT_S = 230  # sby stops its engines first and reports TIMEOUT
MAX_DEPTH = 200
MAX_FILES = 64
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_DIAGNOSTICS = 50
MAX_LOG_LINES = 4000
MAX_LINE_CHARS = 2000

# A plain relative path: each part starts with a letter, digit or underscore (so no "..",
# no hidden files and nothing that reads as a flag), and nothing that means anything in a
# .sby file or a Yosys script (no space, quote, ';' or '#').
_SAFE_PATH = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:sv|v|svh|vh)")
_HEADER_SUFFIXES = (".svh", ".vh")
_SAFE_DIR = re.compile(r"/[A-Za-z0-9_./-]+")  # bsc's library directory, written into the script

ENGINES = {"smtbmc": "smtbmc z3", "abc_pdr": "abc pdr", "abc_bmc3": "abc bmc3"}
_ENGINE_MODES = {"smtbmc": {"bmc", "prove", "cover"}, "abc_pdr": {"prove"}, "abc_bmc3": {"bmc"}}

# sby's own lines start with this; what yosys or a solver prints carries a step name after it.
# The hour is padded with a space ("SBY  9:05:00").
_SBY = r"^SBY +\d+:\d+:\d+ \[" + re.escape(WORK) + r"\] "
_DONE_RE = re.compile(_SBY + r"DONE \((PASS|FAIL|UNKNOWN|TIMEOUT|ERROR), rc=(\d+)\)$")
_SUMMARY_RE = re.compile(_SBY + r"summary: (.*)$")
_FAILED_RE = re.compile(r"\s*failed assertion (\S+) at (\S+?)(?: step (\d+))?$")
_REACHED_RE = re.compile(r"\s*reached cover statement (\S+) at (\S+) step (\d+)$")
_UNREACHED_RE = re.compile(r"\s+(\S+) at (\S+)$")
_ERROR_RE = re.compile(_SBY + r"(?:[\w.]+: )?(?:(\S+?):(\d+): )?ERROR: ?(.*)$")
_LOC_RE = re.compile(r"(.+):(\d+)\.\d+(?:-\d+\.\d+)?")
_OUT_OF_MEMORY = ("std::bad_alloc", "MemoryError", "out of memory", "Cannot allocate memory")
_NOISE = re.compile(r"Checking (?:assumptions|assertions) in step|Trying induction in step")
_RC = {"PASS": 0, "FAIL": 2, "UNKNOWN": 4, "TIMEOUT": 8, "ERROR": 16}
# "counterexample trace: out/work/engine_0/trace.vcd" (bmc, abc), "counterexample trace
# [basecase]: .../trace.vcd" and "... [induction]: .../trace_induct.vcd" (an smtbmc proof)
_TRACE_RE = re.compile(r"counterexample trace(?: \[(basecase|induction)\])?: "
                       + re.escape(WORK) + r"/(engine_\d+/trace(?:_induct)?\.vcd)")

# Counterexample tables: the slicer runs as its own jailed process (waveform_slicer.__main__).
MAX_TRACE_SIGNALS = 16
_SIGNAL_PATTERN = r"^[A-Za-z_][A-Za-z0-9_$]*(?:\.[A-Za-z_][A-Za-z0-9_$]*)*$"
MAX_TRACE_BYTES = 64 * 1024 * 1024  # larger traces are not shown
TRACE_MEMORY_CAP_BYTES = 512 * 1024 * 1024
TRACE_TIMEOUT_S = 30.0  # after sby; RUN_TIMEOUT_S + this stays under EDA_TIMEOUT_SEC
MAX_TABLE_LINES = 40
MAX_TABLE_CHARS = 4000


class FormalCheckParams(BaseModel):
    files: list[str] = Field(
        min_length=1, max_length=MAX_FILES,
        description="Verilog/SystemVerilog files to read, relative to the workspace (e.g. "
        "rtl_gen/mkGCD.v, formal/eq_gcd.sv). List included headers (.vh/.svh) too. bsc's "
        "library modules (FIFO2, RegN, ...) are found without listing them.",
    )
    top: Ident = Field(description="The top module to check (the one with the assertions).")
    mode: Literal["bmc", "prove", "cover"] = Field(
        default="bmc",
        description="bmc: look for a failing assertion in the first `depth` steps. prove: "
        "show the assertions always hold. cover: show each cover statement can be reached.",
    )
    depth: int = Field(default=20, ge=1, le=MAX_DEPTH,
                       description="Steps (clock cycles) to check; for smtbmc prove, the induction depth.")
    engine: Literal["smtbmc", "abc_pdr", "abc_bmc3"] = Field(
        default="smtbmc",
        description="smtbmc (z3): any mode; prove uses k-induction. abc_pdr: prove only, "
        "usually better at proofs that k-induction cannot close. abc_bmc3: bmc only.",
    )
    trace_signals: list[Annotated[str, Field(pattern=_SIGNAL_PATTERN, max_length=200)]] = Field(
        default_factory=list, max_length=MAX_TRACE_SIGNALS,
        description="Signals to show first in the counterexample table, named below the top "
        "module (e.g. q, u_fifo.count). Without them it shows the top module's own signals.",
    )

    @model_validator(mode="after")
    def _engine_fits_mode(self) -> "FormalCheckParams":
        if self.mode not in _ENGINE_MODES[self.engine]:
            raise ValueError(f"engine {self.engine} cannot run mode {self.mode} "
                             f"(it runs: {', '.join(sorted(_ENGINE_MODES[self.engine]))})")
        return self


# ---------------- the job ----------------

def sby_job(cfg: FormalCheckParams, files: list[str], libdir: Path | None) -> str:
    """The .sby text. files are checked relative paths; sby copies src/<f> to <f> in its
    own work directory, so `include paths between them stay the same."""
    script = [f"read -formal {f}" for f in files if not f.endswith(_HEADER_SUFFIXES)]
    if libdir is not None:
        script.append(f"hierarchy -libdir {libdir} -top {cfg.top}")
    script.append(f"prep -top {cfg.top}")
    return "\n".join([
        "[options]",
        f"mode {cfg.mode}",
        f"depth {cfg.depth}",
        f"timeout {SBY_TIMEOUT_S}",
        # abc's counterexample is replayed with this solver (yices is not installed); sby
        # refuses the option for an smtbmc job.
        *(["aigsmt z3"] if cfg.engine.startswith("abc") else []),
        "",
        "[engines]",
        ENGINES[cfg.engine],
        "",
        "[script]",
        *script,
        "",
        "[files]",
        *[f"{f} src/{f}" for f in files],
        "",
    ])


def check_path(rel: str) -> str:
    """rel as a plain workspace path for a design file, or ValueError."""
    if not _SAFE_PATH.fullmatch(rel):
        raise ValueError(f"not a plain relative path to a .v/.sv/.vh/.svh file: {rel!r}")
    if PurePosixPath(rel).parts[0] == "build":
        raise ValueError(f"design files may not be under build/: {rel}")
    return rel


# ---------------- sby's output ----------------

def _loc(text: str) -> tuple[str | None, int | None]:
    m = _LOC_RE.fullmatch(text)
    return (m.group(1), int(m.group(2))) if m else (text or None, None)


class SbyParser:
    """What sby reported, fed one line at a time (every line, also those not kept for the
    log): its final status and rc, failed assertions, cover statements, errors, whether
    the base case passed and induction failed, and whether a process ran out of memory.
    Only sby's own lines count: what yosys or a solver prints carries a step name."""

    MAX_ITEMS = 200  # per list

    def __init__(self) -> None:
        self.res: dict = {"status": None, "rc": None, "failed": [], "reached": [], "unreached": [],
                          "errors": [], "basecase_passed": False, "induction_failed": False,
                          "out_of_memory": False, "trace": None, "induction_trace": None}
        self._in_unreached = False

    def _add(self, key: str, item: dict) -> None:
        if len(self.res[key]) < self.MAX_ITEMS:
            self.res[key].append(item)

    def feed(self, line: str) -> None:
        res = self.res
        if m := _DONE_RE.match(line):
            res["status"], res["rc"] = m.group(1), int(m.group(2))
            self._in_unreached = False
            return
        if m := _SUMMARY_RE.match(line):
            text = m.group(1)
            if text.startswith("unreached cover statements"):
                self._in_unreached = True
                return
            if self._in_unreached and (u := _UNREACHED_RE.fullmatch(text)):
                self._add("unreached", {"name": u.group(1), "where": u.group(2)})
                return
            self._in_unreached = False
            if f := _FAILED_RE.fullmatch(text):
                self._add("failed", {"name": f.group(1), "where": f.group(2),
                                     "step": int(f.group(3)) if f.group(3) else None})
            elif r := _REACHED_RE.fullmatch(text):
                self._add("reached", {"name": r.group(1), "where": r.group(2), "step": int(r.group(3))})
            elif text.endswith("returned FAIL for induction"):
                res["induction_failed"] = True
            elif text.endswith("returned pass for basecase"):
                res["basecase_passed"] = True
            elif t := _TRACE_RE.fullmatch(text):
                key = "induction_trace" if t.group(1) == "induction" else "trace"
                if res[key] is None:
                    res[key] = t.group(2)
            return
        self._in_unreached = False
        if any(s in line for s in _OUT_OF_MEMORY):
            res["out_of_memory"] = True
        if m := _ERROR_RE.match(line):
            self._add("errors", {"file": m.group(1), "line": int(m.group(2)) if m.group(2) else None,
                                 "message": m.group(3).strip()})


def parse_sby_output(lines: list[str]) -> dict:
    parser = SbyParser()
    for line in lines:
        parser.feed(line)
    return parser.res


def memory_cap(cfg: "FormalCheckParams") -> int:
    """Bytes of address space per process. An smtbmc proof runs its base case and its
    induction step at once: two solvers, each beside its own smtbmc Python."""
    return MEMORY_CAP_TWO_SOLVERS if (cfg.mode, cfg.engine) == ("prove", "smtbmc") else MEMORY_CAP_BYTES


def verdict_is(res: dict, rc: int, status: str) -> bool:
    """sby's last line says status, and its exit code agrees."""
    return res["status"] == status and res["rc"] == _RC[status] and rc == _RC[status]


def first_fail_step(res: dict) -> int | None:
    """The step of the first assertion that fails from reset (an induction failure has none)."""
    return next((f["step"] for f in res["failed"] if f["step"] is not None), None)


def _induction_unknown(res: dict) -> bool:
    return res["status"] == "UNKNOWN" and res["induction_failed"] and res["basecase_passed"]


def _named(name: str) -> str:
    """ " (label)" for a labelled assertion; "" for an unnamed one (Yosys calls it
    top._witness_.check_<file>_<line>_assert_<n>: the file and line say more)."""
    return "" if "._witness_." in name or "." not in name else f" ({name.split('.', 1)[1]})"


def _where(text: str) -> str:
    file, line = _loc(text)
    return f"{file}:{line}" if line is not None else (file or "?")


def diagnostics_for(res: dict, cfg: FormalCheckParams) -> list[Diagnostic]:
    diags: list[Diagnostic] = []
    for e in res["errors"]:
        diags.append(Diagnostic(severity="error", file=e["file"], line=e["line"], message=e["message"]))
    for f in res["failed"]:
        file, line = _loc(f["where"])
        if _induction_unknown(res) and f["step"] is None:
            diags.append(Diagnostic(severity="warning", file=file, line=line, message=(
                f"Not proved: this assertion{_named(f['name'])} holds for the first "
                f"{cfg.depth} steps, but the induction step failed. Either it fails later than "
                f"step {cfg.depth}, or a state not reachable from reset breaks the induction. "
                "Try engine abc_pdr (it decides which), a larger depth, or an extra assertion "
                "that holds in every reachable state; do not add an assume to close it.")))
        else:
            at = f" at step {f['step']}" if f["step"] is not None else ""
            diags.append(Diagnostic(severity="error", file=file, line=line,
                                    message=f"Assertion{_named(f['name'])} fails{at}."))
    for u in res["unreached"]:
        file, line = _loc(u["where"])
        diags.append(Diagnostic(severity="error", file=file, line=line, message=(
            f"Cover statement{_named(u['name'])} not reached within {cfg.depth} steps.")))
    for r in res["reached"]:
        file, line = _loc(r["where"])
        diags.append(Diagnostic(severity="info", file=file, line=line,
                                message=f"Cover statement{_named(r['name'])} reached at step {r['step']}."))
    errors = [d for d in diags if d.severity == "error"]
    return (errors + [d for d in diags if d.severity != "error"])[:MAX_DIAGNOSTICS]


def summary_for(res: dict, cfg: FormalCheckParams, rc: int, timed_out: bool) -> tuple[bool, str]:
    """(passed, summary). PASS counts only if sby's exit code agrees with its last line."""
    status = res["status"]
    how = f"{cfg.mode}, {cfg.engine}, depth {cfg.depth}"
    verdict = status is not None and _RC.get(status) == rc
    if timed_out or (verdict and status == "TIMEOUT"):
        return False, f"Formal check of {cfg.top} stopped after its time limit ({how}): no result."
    # Out of memory only explains a run without a verdict: a name such as MemoryError in
    # the design's own output must not hide a PASS or a FAIL.
    if res["out_of_memory"] and not (verdict and status in ("PASS", "FAIL", "UNKNOWN")):
        return False, (f"Formal check of {cfg.top} ran out of memory (capped at "
                       f"{memory_cap(cfg) // 2**20} MB per process) ({how}). Lower depth or "
                       "make the design smaller.")
    if not verdict:
        return False, f"sby did not report a result for {cfg.top} (exit code {rc})."
    if status == "PASS":
        what = {"bmc": f"No assertion fails in the first {cfg.depth} steps",
                "prove": "Proved: every assertion always holds",
                "cover": "Every cover statement was reached"}[cfg.mode]
        return True, f"PASS: {what} ({cfg.top}; {how})."
    if status == "FAIL":
        if cfg.mode == "cover":
            n = len(res["unreached"]) or "a"
            return False, f"FAIL: {n} cover statement(s) of {cfg.top} not reached ({how})."
        stepped = [f for f in res["failed"] if f["step"] is not None]
        first = (stepped or res["failed"] or [None])[0]
        where = f" at {_where(first['where'])}" + (f", step {first['step']}" if first["step"] is not None else "") if first else ""
        return False, f"FAIL: an assertion of {cfg.top} fails{where} ({how})."
    if status == "UNKNOWN":
        why = " k-induction did not close." if _induction_unknown(res) else ""
        return False, f"UNKNOWN: neither proved nor refuted ({how}).{why}"
    first = res["errors"][0]["message"] if res["errors"] else "see the log"
    return False, f"sby stopped with an error on {cfg.top}: {first}"


# ---------------- the adapter ----------------

class FormalCheckAdapter(ToolAdapter):
    tool_id = "formal_check"
    display_name = "SymbiYosys formal check"
    capability = ToolCapability.FORMAL
    params_model = FormalCheckParams
    description = (
        "Formal check with SymbiYosys: BMC, a proof, or cover, of the assertions in a top "
        "module. PASS, or FAIL with the failing assertion's file, line and step, and the "
        "counterexample as a table of signal values per step."
    )

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        cfg = FormalCheckParams.model_validate(params)
        root = Path(workspace_dir).resolve()
        # In the slot: inputs waiting for a running check are not held in memory, and the
        # reading, the write check and the staging run off the event loop.
        async with heavy_tool_slot:
            try:
                sources, problems = await asyncio.to_thread(self._load, root, cfg.files)
            except ValueError as exc:
                yield f"[sby] ERROR: {exc}"
                yield self._failed(run_id, str(exc))
                return
            if problems:
                for p in problems:
                    yield f"[sby] REFUSED: {p}"
                yield self._failed(run_id, "Refused to check: " + "; ".join(problems[:8]))
                return

            sby, prlimit = shutil.which("sby"), shutil.which("prlimit")
            if not sby or not prlimit:
                msg = f"Executable not found: {'sby' if not sby else 'prlimit'}"
                yield f"[sby] ERROR: {msg}"
                yield self._failed(run_id, msg)
                return
            home = bsc_home()
            libdir = home / "lib" / "Verilog" if home is not None else None
            if libdir is not None and not (libdir.is_dir() and _SAFE_DIR.fullmatch(str(libdir))):
                libdir = None

            try:
                run_dir = await asyncio.to_thread(new_run_dir, root, BUILD_DIR, run_id, ("src", "out/tmp", "out/home"))
            except (OSError, ValueError) as exc:
                yield f"[sby] ERROR: {exc}"
                yield self._failed(run_id, str(exc))
                return
            try:
                await asyncio.to_thread(self._stage, run_dir, sources, sby_job(cfg, list(sources), libdir))
                del sources
                async with contextlib.aclosing(
                    self._check(run_id, run_dir, cfg, str(Path(sby).resolve()), prlimit, libdir)
                ) as items:
                    async for item in items:
                        yield item
            finally:
                await asyncio.shield(asyncio.to_thread(remove_tree, run_dir))

    def _load(self, root: Path, files: list[str]) -> tuple[dict[str, bytes], list[str]]:
        """(the files' bytes, why the write check refuses any of them)."""
        sources = self._read_sources(root, files)
        problems = []
        for rel, data in sources.items():
            try:
                check_hdl_source(rel, data.decode("utf-8", errors="replace"))
            except PolicyError as exc:
                problems.append(str(exc))
        return sources, problems

    @staticmethod
    def _stage(run_dir: Path, sources: dict[str, bytes], job: str) -> None:
        for rel, data in sources.items():
            dest = run_dir / "src" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        (run_dir / "job.sby").write_text(job, encoding="utf-8")

    def _read_sources(self, root: Path, files: list[str]) -> dict[str, bytes]:
        sources: dict[str, bytes] = {}
        total = 0
        for rel in dict.fromkeys(files):
            check_path(rel)
            try:
                data = read_beneath(root, rel, MAX_FILE_BYTES)
            except (ValueError, OSError) as exc:
                raise ValueError(f"Cannot read {rel}: {exc}") from exc
            total += len(data)
            if total > MAX_TOTAL_BYTES:
                raise ValueError(f"The design files are larger than {MAX_TOTAL_BYTES // 2**20} MiB in all")
            sources[rel] = data
        return sources

    async def _check(
        self, run_id: str, run_dir: Path, cfg: FormalCheckParams, sby: str, prlimit: str,
        libdir: Path | None,
    ) -> AsyncIterator[str | ToolRunResult]:
        yield f"[sby] {cfg.mode} of {cfg.top} with {cfg.engine}, depth {cfg.depth}"
        cmd = [prlimit, f"--as={memory_cap(cfg)}", "--",
               sys.executable, "-I", sby, "-f", "-d", WORK, "job.sby"]
        ro = [Path("/usr"), Path(sys.prefix), run_dir / "src", run_dir / "job.sby"]
        ro += [p for p in (Path("/etc/ld.so.cache"), libdir) if p is not None and p.exists()]
        env = {k: v for k, v in tool_env().items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
        # sby starts yosys-smtbmc and yosys-witness by name, and they need click: the app's
        # Python environment comes first.
        env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"])
        env["HOME"] = str(run_dir / "out" / "home")
        env["TMPDIR"] = str(run_dir / "out" / "tmp")
        try:
            proc = await spawn_contained(
                without_network(jailed(cmd, ro, [run_dir / "out", Path(os.devnull)])),
                cwd=str(run_dir),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (FileNotFoundError, SandboxError) as exc:
            msg = f"Executable not found: {exc}" if isinstance(exc, FileNotFoundError) else str(exc)
            yield f"[sby] ERROR: {msg}"
            yield self._failed(run_id, msg)
            return

        parser = SbyParser()
        last: deque[str] = deque(maxlen=8)

        def seen(line: str) -> None:  # every line, also those past the log cap
            parser.feed(line)
            if line.strip():
                last.append(line)

        out = CappedOutput(MAX_LOG_LINES, MAX_LINE_CHARS, on_line=seen)
        deadline = time.monotonic() + RUN_TIMEOUT_S
        try:
            assert proc.stdout is not None
            async with contextlib.aclosing(out.stream(proc.stdout, deadline)) as stream:
                async for line in stream:
                    if not _NOISE.search(line):
                        yield line
            if not out.timed_out:
                try:
                    await asyncio.wait_for(proc.wait(), max(0.0, deadline - time.monotonic()))
                except TimeoutError:
                    out.timed_out = True
        finally:
            # Also after a normal exit: without a PID namespace (HW_SANDBOX_ALLOW_NETWORK=1)
            # a child sby left behind could still be writing in the run directory.
            await asyncio.shield(kill_process_group(proc))
        if out.dropped:
            yield f"[sby] ({out.dropped} more output line(s) not shown)"
        rc = proc.returncode if proc.returncode is not None else -1

        res = parser.res
        diagnostics = diagnostics_for(res, cfg)
        passed, summary = summary_for(res, cfg, rc, out.timed_out)
        if rc == landlock_exec.LANDLOCK_UNAVAILABLE and res["status"] is None:
            passed, summary = False, ("sby was not run: this kernel has no Landlock, which keeps "
                                      "it from reading or writing host files.")
        if not passed and not any(d.severity in ("error", "warning") for d in diagnostics):
            tail = " | ".join(last) or "no output"
            diagnostics.insert(0, Diagnostic(severity="error", message=f"{summary} Last output: {tail}"))

        # A FAIL shows the trace from reset (in a proof, the base case's; its induction
        # trace may also be there, and is not shown); an UNKNOWN, the induction step's.
        counterexample, trace, induction = None, None, False
        if verdict_is(res, rc, "FAIL") and cfg.mode != "cover":
            trace = res["trace"]
        elif verdict_is(res, rc, "UNKNOWN") and _induction_unknown(res):
            trace, induction = res["induction_trace"], True
        if trace is not None and not out.timed_out:
            mark = None if induction else first_fail_step(res)
            table, error = await self._slice_trace(run_dir, trace, cfg, mark, prlimit)
            counterexample = {"trace": trace, "induction": induction}
            yield ""
            if induction:
                about = ("Induction counterexample: it may start from a state reset never reaches; "
                         "the assertion holds in the first steps and fails in the last one.")
            else:
                about = "Counterexample, from reset" + (f"; the assertion fails at step {mark}:" if mark is not None else ":")
            if table is not None:
                counterexample["table"] = table
                yield f"[sby] {about}"
                for row in table.splitlines():
                    yield row
            else:
                counterexample["error"] = error
                yield f"[sby] Could not show the counterexample: {error}"
        yield f"[sby] {summary}"
        yield ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="passed" if passed else "failed",
            summary=summary,
            diagnostics=diagnostics[:MAX_DIAGNOSTICS],
            metadata={
                "result": res["status"] or ("TIMEOUT" if out.timed_out else "ERROR"),
                "return_code": rc, "top": cfg.top, "mode": cfg.mode, "engine": cfg.engine,
                "depth": cfg.depth, "files": list(dict.fromkeys(cfg.files)),
                "failed_assertions": res["failed"], "unreached_covers": res["unreached"],
                "counterexample": counterexample,
            },
        )

    async def _slice_trace(
        self, run_dir: Path, rel: str, cfg: FormalCheckParams, mark: int | None, prlimit: str,
    ) -> tuple[str | None, str | None]:
        """(the counterexample table, or why there is none). sby has exited and its PID
        namespace is gone, so nothing changes the run directory any more; the trace is read
        by waveform_slicer in its own process, jailed like sby (read only the trace and the
        toolchain, no network, an address-space cap, a timeout, capped output)."""
        work = run_dir / WORK
        try:
            size = await asyncio.to_thread(regular_size_beneath, run_dir, f"{WORK}/{rel}")
        except (OSError, ValueError) as exc:
            return None, str(exc)
        if size > MAX_TRACE_BYTES:
            return None, f"the trace is larger than {MAX_TRACE_BYTES // 2**20} MiB"
        trace = work / rel
        slicer = Path(waveform_slicer.__file__).resolve()
        cmd = [prlimit, f"--as={TRACE_MEMORY_CAP_BYTES}", "--", sys.executable, "-I", "-B", str(slicer),
               "formal", str(trace), cfg.top, "-" if mark is None else str(mark), *cfg.trace_signals]
        ro = [Path("/usr"), Path(sys.prefix), slicer, trace]
        ro += [p for p in (Path("/etc/ld.so.cache"),) if p.exists()]
        env = {k: v for k, v in tool_env().items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
        try:
            proc = await spawn_contained(
                without_network(jailed(cmd, ro, [Path(os.devnull)])),
                cwd=str(run_dir / "out"), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
        except (FileNotFoundError, SandboxError) as exc:
            return None, str(exc)
        out = CappedOutput(MAX_TABLE_LINES, MAX_TABLE_CHARS)
        lines: list[str] = []
        deadline = time.monotonic() + TRACE_TIMEOUT_S
        try:
            assert proc.stdout is not None
            async with contextlib.aclosing(out.stream(proc.stdout, deadline)) as stream:
                async for line in stream:
                    lines.append(line)
            if not out.timed_out:
                try:
                    await asyncio.wait_for(proc.wait(), max(0.0, deadline - time.monotonic()))
                except TimeoutError:
                    out.timed_out = True
        finally:
            await asyncio.shield(kill_process_group(proc))
        if out.timed_out:
            return None, f"reading the trace took longer than {TRACE_TIMEOUT_S:g} s"
        if proc.returncode != 0:
            why = next((ln for ln in lines if ln.strip()), f"exit code {proc.returncode}")
            if proc.returncode == landlock_exec.LANDLOCK_UNAVAILABLE:
                why = "this kernel has no Landlock"
            return None, why[:500]
        if out.dropped:
            lines.append(f"({out.dropped} more line(s) not shown)")
        return "\n".join(lines), None

    def _failed(self, run_id: str, msg: str) -> ToolRunResult:
        return ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="failed",
            summary=msg,
            diagnostics=[Diagnostic(severity="error", message=msg)],
        )
