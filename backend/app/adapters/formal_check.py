"""Formal checks (BMC, proof, cover) with SymbiYosys.

The agent never writes a ``.sby`` or a Yosys script: it gives structured parameters, and
this module writes the job from them. Every name in the job is one checked here (a
plain relative path, an identifier, a number or a fixed engine), so no parameter can add
a Yosys command or a file to the job.

Yosys reads the design the way bsc does (see ``bsc_compile``): ``$readmem`` and
`` `include`` read files while it elaborates, so the run is contained the same way:
- The files listed are read here (regular files, no link anywhere on the path,
  size-capped), pass ``check_hdl_source`` (a data file for ``$readmem``: holds only data), and those
  exact bytes are copied into a new run directory, ``build/formal/<run id>-XXXX/src``, at the
  same relative paths (so an `` `include`` between listed files works). sby runs on that copy.
- It runs without network, in its own PID namespace, and under Landlock: it may read the
  toolchain (``/usr``, the app's Python environment for sby's ``click``, bsc's Verilog
  library) and the copy, and create only directories and regular files in ``<run>/out``.
- Every process has an address-space cap (``prlimit --as``), the run a timeout, the output
  kept here is capped, and one heavy tool (this, bsc or a simulation) runs at a time.

The result is PASS/FAIL (or why there is neither), with the failing assertion or the
unreached cover statement as a diagnostic at its file and line. sby also passes a design
it checked nothing in, so the job writes out what Yosys read (``NAMES``, ``PROPS``) and a
PASS needs more than sby's word: an assertion (or cover) below ``top``, one clock, no name
or port that Yosys silently made narrower, and assumptions some input satisfies (smtbmc
checks that itself; after an abc PASS a second, short sby run does). A failing assertion's
trace (and a failed induction step's) is shown as a table, one row per step: sby has
exited by then, and the trace is read by ``waveform_slicer`` in its own jailed process.
"""

import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import time
from collections import Counter, defaultdict, deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.adapters.base import USER_ONLY, ToolAdapter, ToolParams
from app.agent.policy import PolicyError, check_hdl_source
from app.models import Diagnostic, Ident, ToolCapability, ToolRunResult
from app.services import bsc_sources, landlock_exec, waveform_slicer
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
    NoRunDirectory,
    heavy_tool_slot,
    jailed,
    read_beneath,
    regular_size_beneath,
    run_directory,
    to_thread_to_the_end,
)

BUILD_DIR = "build/formal"
WORK = "out/work"  # sby's work directory, relative to the run directory
# Written by the job's own Yosys commands, as JSON: what the design prints cannot forge it.
NAMES = "model/read_names.json"  # per module, before anything is optimised away
PROPS = "model/read_props.json"  # the flattened design's properties, and the flip-flops they depend on
# Each. It is parsed in the server's process, one at a time, and takes several times that.
MAX_READ_BYTES = 16 * 1024 * 1024
# Address space per process (sby, yosys, the solver, ...), as RLIMIT_AS. The solver is the
# large one. One solver: 768 + sby's and smtbmc's Python (~100) + uvicorn (~200) < 1500 MB,
# the container's limit. An smtbmc proof runs two solvers at once: 2 x 512 + ~160 + ~200.
# Nothing else heavy runs meanwhile: bsc, verilator_sim and this share heavy_tool_slot.
MEMORY_CAP_BYTES = 768 * 1024 * 1024
MEMORY_CAP_TWO_SOLVERS = 512 * 1024 * 1024
# The agent waits EDA_TIMEOUT_SEC (300 s) for a run: sby and then reading its trace fit in it.
RUN_TIMEOUT_S = 250.0
SBY_TIMEOUT_S = 230  # sby stops its engines first and reports TIMEOUT
ASSUME_TIMEOUT_S = 60  # the assumption check after an abc PASS, inside RUN_TIMEOUT_S too
MAX_DEPTH = 200
MAX_FILES = 64
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_DIAGNOSTICS = 50
MAX_SUMMARY_BYTES = 1024 * 1024
MAX_LOG_LINES = 4000
MAX_LINE_CHARS = 2000

# A plain relative path: each part starts with a letter, digit or underscore (so no "..",
# no hidden files and nothing that reads as a flag), and nothing that means anything in a
# .sby file or a Yosys script (no space, quote, ';' or '#').
_SAFE_PATH = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*"
                        r"\.(?:sv|v|svh|vh|hex|mem|dat|txt)")
_HEADER_SUFFIXES = (".svh", ".vh")
_DATA_SUFFIXES = (".hex", ".mem", ".dat", ".txt")  # what a $readmem loads: no Verilog
# What such a file may hold: digits, x, z, @addresses and comments. So an `include of it brings
# in no Verilog that check_hdl_source did not see.
_DATA_RE = re.compile(rb"(?:[0-9a-fA-FxXzZ_@\s]|//[^\n]*|/\*(?:[^*]|\*(?!/))*+\*/)*+")
_NO_DATA_FILE_RE = re.compile(r"Can not open file `.*` for \\?\$readmem[bh]\.$")
_SAFE_DIR = re.compile(r"/[A-Za-z0-9_./-]+")  # bsc's library directory, written into the script

ENGINES = {"smtbmc": "smtbmc z3", "abc_pdr": "abc pdr", "abc_bmc3": "abc bmc3"}
_ENGINE_MODES = {"smtbmc": {"bmc", "prove", "cover"}, "abc_pdr": {"prove"}, "abc_bmc3": {"bmc"}}

# sby's own lines start with this; what yosys or a solver prints carries a step name after it.
# The hour is padded with a space ("SBY  9:05:00").
_SBY = r"^SBY +\d+:\d+:\d+ \[" + re.escape(WORK) + r"\] "
_DONE_RE = re.compile(_SBY + r"DONE \((PASS|FAIL|UNKNOWN|TIMEOUT|ERROR), rc=(\d+)\)$")
_SUMMARY_RE = re.compile(_SBY + r"summary: (.*)$")
# "step 4", or "steps 4, 9 and 3 further steps": the first one counts. sby leaves out step 0.
_STEPS = r" steps? (\d{1,9})(?:, \d{1,9})*(?: and \d{1,9} further steps?)?"
_FAILED_RE = re.compile(rf"\s*failed assertion (\S+) at (\S+?)(?:{_STEPS})?$")
_REACHED_RE = re.compile(rf"\s*reached cover statement (\S+) at (\S+?)(?:{_STEPS})?$")
_UNREACHED_RE = re.compile(r"\s+(\S+) at (\S+)$")
# In its output sby lists at most 5 traces, and 5 properties of each kind for a trace.
_FURTHER_RE = re.compile(r"\s*and (\d{1,9}) further (trace|assertion|cover statement|propert)(?:s|y|ies)?$")
_FURTHER = {"assertion": "failed", "cover statement": "reached", "propert": "unreached"}
_ERROR_RE = re.compile(_SBY + r"(?:[\w.]+: )?(?:(\S+?):(\d+): )?ERROR: ?(.*)$")
_LOC_RE = re.compile(r"(.+):(\d+)\.\d+(?:-\d+\.\d+)?")
_OUT_OF_MEMORY = ("std::bad_alloc", "MemoryError", "out of memory", "Cannot allocate memory")
# Yosys goes on after these: with a free 1-bit wire, with part of the bits, or with the
# drivers of one signal taken as equal (two `assign`s to z "prove" that both sources match).
_IMPLICIT_RE = re.compile(_SBY + r"base: (?:(\S+?):(\d+): )?Warning: Identifier `(\S+)")
_RESIZED_RE = re.compile(_SBY + r"base: Warning: Resizing cell port (.+?)(?: from (\d+) bits to (\d+) bits\.)?$")
_DRIVERS_RE = re.compile(_SBY + r"base: Warning: multiple conflicting drivers for (.+?)(?: \[\d+\])?:?$")
_READ_RE = re.compile(_SBY + r"base: finished \(returncode=0\)$")
_ASSUME_STEP_RE = re.compile(_SBY + r"engine_0(?:\.basecase)?: ##\s+\d+:\d\d:\d\d\s+"
                             r"(?:Checking assumptions in step (\d+)\.\.|(Assumptions are unsatisfiable!))$")
_NOISE = re.compile(r"Checking (?:assumptions|assertions) in step|Trying induction in step")
_RC = {"PASS": 0, "FAIL": 2, "UNKNOWN": 4, "TIMEOUT": 8, "ERROR": 16}
# "counterexample trace: out/work/engine_0/trace.vcd" (bmc, abc), "counterexample trace
# [basecase]: .../trace.vcd" and "... [induction]: .../trace_induct.vcd" (an smtbmc proof)
_TRACE_RE = re.compile(r"counterexample trace(?: \[(basecase|induction)\])?: "
                       + re.escape(WORK) + r"/(engine_\d+/trace(?:_induct)?\.vcd)")
# Any trace, a cover's too. The file with all of them has each one twice, as .vcd and as .yw.
_ANY_TRACE_RE = re.compile(r"(?:counterexample |cover )?trace(?: \[(\w+)\])?: (?:" + re.escape(WORK) + r"/)?(\S+?)(?:\.\w+)?$")

# Counterexample tables: the slicer runs as its own jailed process (waveform_slicer.__main__).
MAX_TRACE_SIGNALS = 16
_SIGNAL_PATTERN = r"^[A-Za-z_][A-Za-z0-9_$]*(?:\.[A-Za-z_][A-Za-z0-9_$]*)*$"
MAX_TRACE_BYTES = 64 * 1024 * 1024  # larger traces are not shown
TRACE_MEMORY_CAP_BYTES = 512 * 1024 * 1024
TRACE_TIMEOUT_S = 30.0  # after sby; RUN_TIMEOUT_S + this stays under EDA_TIMEOUT_SEC
MAX_TABLE_LINES = 40
MAX_TABLE_CHARS = 4000


class FormalCheckParams(ToolParams):
    files: list[str] = Field(
        min_length=1, max_length=MAX_FILES,
        description="Verilog/SystemVerilog files to read, relative to the workspace (e.g. "
        "rtl_gen/mkGCD.v, formal/eq_gcd.sv). List included headers (.vh/.svh) too, and the "
        "files that a $readmemh/$readmemb loads (.hex, .mem, .dat, .txt). bsc's library "
        "modules (FIFO2, RegN, ...) are found without listing them.",
    )
    top: Ident = Field(description="The top module to check (the one with the assertions).")
    mode: Literal["bmc", "prove", "cover"] = Field(
        default="bmc",
        description="bmc: look for a failing assertion in the first `depth` clock cycles. prove: "
        "show the assertions always hold. cover: show each cover statement can be reached.",
    )
    depth: int = Field(default=20, ge=1, le=MAX_DEPTH,
                       description="Clock cycles to check; for smtbmc prove, the induction depth. "
                       "In a proof it is also how far the assumptions are checked for a contradiction.")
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
    allow_outdated: bool = Field(
        default=False, description=bsc_sources.ALLOW_OUTDATED, json_schema_extra=USER_ONLY
    )

    @model_validator(mode="after")
    def _engine_fits_mode(self) -> "FormalCheckParams":
        if self.mode not in _ENGINE_MODES[self.engine]:
            raise ValueError(f"engine {self.engine} cannot run mode {self.mode} "
                             f"(it runs: {', '.join(sorted(_ENGINE_MODES[self.engine]))})")
        return self


# ---------------- the job ----------------

_SELECT_PROPERTIES = "select t:$check t:$assert t:$assume t:$cover"
# NAMES: the properties, the instances (also of parameterized modules), the public names with
# a dot in them, and the inputs (so that every module is there). proc only because write_json
# needs it; prep would run it next anyway.
_WRITE_NAMES = [
    "proc -noopt",
    rf"{_SELECT_PROPERTIES} t:\\* t:$paramod* w:\\*.* i:*",
    f"write_json -selected ../{NAMES}",
    "select -clear",
]
# PROPS, on a copy of the design: one flat module, so each instance's assertions count and a
# clock has one name; without outputs and $display, so only what a property depends on stays.
# opt_expr finds the properties that a constant, now also one on a port, switches off.
_WRITE_PROPS = [
    "design -push-copy",
    "setattr -mod -unset keep_hierarchy",
    "setattr -unset keep_hierarchy",
    "flatten",
    "opt_expr -keepdc",
    "delete -output",
    "delete t:$print",
    "opt_clean",
    f"{_SELECT_PROPERTIES} t:$*dff* t:$ff t:$mem*",
    "select -set checked %",
    "select @checked @checked %ci1:+[CLK,TRG,RD_CLK,WR_CLK] %u",
    f"write_json -selected ../{PROPS}",
    "design -pop",
]


def steps_for(cfg: FormalCheckParams) -> int:
    """sby's depth. A step is the state before a clock edge, and a property in an
    `always @(posedge clk)` is about the state one step earlier: one more step, or the last of
    the cycles is not checked."""
    return cfg.depth + 1


def staged(files: list[str]) -> dict[str, str]:
    """Where sby puts the files in the directory Yosys runs in: {path there: listed path}. A
    data file under tb/ is also there as the simulation, which runs in tb/, sees it: the same
    $readmem name works in both."""
    places = {f: f for f in files}
    for f in files:
        if f.startswith("tb/") and f.endswith(_DATA_SUFFIXES):
            name = f.removeprefix("tb/")
            if name in places:
                raise ValueError(f"{f} and {name} are both listed, and a $readmem of \"{name}\" means the first "
                                 "one in a simulation and the other one here: list only the one to load")
            places[name] = f
    return places


def sby_job(cfg: FormalCheckParams, files: list[str], libdir: Path | None,
            assume_timeout: int | None = None) -> str:
    """The .sby text. files are checked relative paths; sby copies src/<f> to <f> in its
    own work directory, so `include paths between them stay the same. With assume_timeout,
    the job that only checks the assumptions: smtbmc on the design without its assertions."""
    script = [f"read -formal {f}" for f in files if not f.endswith(_HEADER_SUFFIXES + _DATA_SUFFIXES)]
    script.append(f"hierarchy{f' -libdir {libdir}' if libdir is not None else ''} -top {cfg.top}")
    if assume_timeout is None:
        script += [*_WRITE_NAMES, f"prep -top {cfg.top}", *_WRITE_PROPS]
    else:
        script += [f"prep -top {cfg.top}", "chformal -assert -remove"]
    return "\n".join([
        "[options]",
        f"mode {cfg.mode if assume_timeout is None else 'bmc'}",
        f"depth {steps_for(cfg)}",
        f"timeout {assume_timeout or SBY_TIMEOUT_S}",
        # abc's counterexample is replayed with this solver (yices is not installed); sby
        # refuses the option for an smtbmc job.
        *(["aigsmt z3"] if cfg.engine.startswith("abc") and assume_timeout is None else []),
        "",
        "[engines]",
        ENGINES[cfg.engine if assume_timeout is None else "smtbmc"],
        "",
        "[script]",
        *script,
        "",
        "[files]",
        *[f"{place} src/{f}" for place, f in staged(files).items()],
        "",
    ])


def check_path(rel: str) -> str:
    """rel as a plain workspace path for a design file, or ValueError."""
    # A warning about it must fit in a line that is not cut (MAX_LINE_CHARS).
    if len(rel) > 400 or not _SAFE_PATH.fullmatch(rel):
        raise ValueError("not a plain relative path to a .v/.sv/.vh/.svh file, or to a .hex/.mem/.dat/.txt "
                         f"file for $readmem: {rel!r}")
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
    Only sby's own lines count: what yosys or a solver prints carries a step name. From
    those it takes only what can turn a PASS into a refusal: the names and ports Yosys
    guessed at, and how far smtbmc found the assumptions satisfiable."""

    MAX_ITEMS = 200  # per list
    MAX_GUESSES = 5_000  # names and ports in all; more is refused, not ignored

    def __init__(self) -> None:
        self.res: dict = {"status": None, "rc": None, "failed": [], "reached": [], "unreached": [],
                          "errors": [], "basecase_passed": False, "induction_failed": False,
                          "out_of_memory": False, "trace": None, "induction_trace": None,
                          "read": False, "implicit": [], "resized": [], "too_many_guesses": False,
                          "drivers": [],
                          "assume_step": 0, "assume_unsat": False,
                          # How many of each kind there are, also those that are not in the
                          # lists above. What was found in an omitted trace is not counted.
                          "count": Counter(), "shortened": False, "traces": set(), "omitted_traces": 0}
        self._in_unreached = False
        self._from_reset = False  # the trace of the lines that follow starts there

    def _add(self, key: str, item: dict) -> None:
        self.res["count"][key] += 1
        if len(self.res[key]) < self.MAX_ITEMS:
            self.res[key].append(item)

    def _guessed(self, key: str, item: dict) -> None:
        if len(self.res["implicit"]) + len(self.res["resized"]) < self.MAX_GUESSES:
            self.res[key].append(item)
        else:
            self.res["too_many_guesses"] = True

    def feed(self, line: str) -> None:
        res = self.res
        if m := _DONE_RE.match(line):
            res["status"], res["rc"] = m.group(1), int(m.group(2))
            self._in_unreached = False
            return
        if m := _SUMMARY_RE.match(line):
            self.summary(m.group(1))
            return
        self._in_unreached = False
        if any(s in line for s in _OUT_OF_MEMORY):
            res["out_of_memory"] = True
        if m := _ASSUME_STEP_RE.match(line):
            if m.group(2):
                res["assume_unsat"] = True
            else:
                res["assume_step"] = int(m.group(1))
        elif m := _IMPLICIT_RE.match(line):
            self._guessed("implicit", {"file": m.group(1), "line": int(m.group(2)) if m.group(2) else None,
                                       "name": m.group(3).removesuffix("'").removeprefix("\\")})
        elif m := _RESIZED_RE.match(line):
            # A connection wider than its port ("(1)", "(x + 1)") loses nothing of the port.
            if m.group(2) is None or int(m.group(2)) < int(m.group(3)):
                self._guessed("resized", {"port": m.group(1), "bits": m.group(2), "width": m.group(3)})
        elif m := _DRIVERS_RE.match(line):  # one line per bit, and again in each pass
            if not any(d["signal"] == m.group(1) for d in res["drivers"]):
                self._add("drivers", {"signal": m.group(1)})
        elif _READ_RE.match(line):
            res["read"] = True
        if m := _ERROR_RE.match(line):
            self._add("errors", {"file": m.group(1), "line": int(m.group(2)) if m.group(2) else None,
                                 "message": m.group(3).strip()})

    def summary(self, text: str) -> None:
        """A line of sby's summary, without its prefix."""
        res = self.res
        if text.startswith("unreached cover statements"):
            self._in_unreached = True
            return
        if self._in_unreached and (u := _UNREACHED_RE.fullmatch(text)):
            self._add("unreached", {"name": u.group(1), "where": u.group(2)})
            return
        self._in_unreached = False
        if named := _ANY_TRACE_RE.fullmatch(text):
            res["traces"].add(named.group(2))
            self._from_reset = named.group(1) != "induction"
        if f := _FAILED_RE.fullmatch(text):
            self._add("failed", {"name": f.group(1), "where": f.group(2),
                                 "step": int(f.group(3)) if f.group(3) else 0 if self._from_reset else None})
        elif r := _REACHED_RE.fullmatch(text):
            self._add("reached", {"name": r.group(1), "where": r.group(2), "step": int(r.group(3) or 0)})
        elif more := _FURTHER_RE.fullmatch(text):
            res["shortened"] = True
            if more.group(2) == "trace":
                res["omitted_traces"] += int(more.group(1))
            else:
                res["count"][_FURTHER[more.group(2)]] += int(more.group(1))
        elif text.endswith("returned FAIL for induction"):
            res["induction_failed"] = True
        elif text.endswith("returned pass for basecase"):
            res["basecase_passed"] = True
        elif t := _TRACE_RE.fullmatch(text):
            key = "induction_trace" if t.group(1) == "induction" else "trace"
            if res[key] is None:
                res[key] = t.group(2)


def complete_lists(run_dir: Path, res: dict) -> None:
    """Replace the lists that sby shortened in its output by those of the file it writes at its
    end, named after its status. Only if the file agrees with the output: it has no prefix that
    tells sby's lines from others. Otherwise they stay, with the number of what is missing."""
    try:
        text = read_beneath(run_dir, f"{WORK}/{res['status']}", MAX_SUMMARY_BYTES).decode(errors="replace")
    except (OSError, ValueError):
        return
    parser = SbyParser()
    parser.MAX_ITEMS = MAX_SUMMARY_BYTES  # all of them, to compare
    for line in text.split("\n"):
        parser.summary(line)
    full = parser.res
    if full["shortened"] or len(full["traces"]) != len(res["traces"]) + res["omitted_traces"]:
        return
    for key in _FURTHER.values():
        listed = {(x["name"], x["where"]) for x in res[key]}
        if (not listed <= {(x["name"], x["where"]) for x in full[key]}
                or full["count"][key] < res["count"][key]
                or (full["count"][key] > res["count"][key] and not (res["omitted_traces"] and key != "unreached"))):
            return
    for key in _FURTHER.values():
        res[key], res["count"][key] = full[key][:SbyParser.MAX_ITEMS], full["count"][key]
    res["omitted_traces"] = 0


class SbyRun:
    """One run of sby: its job file and memory cap, and what came out."""

    def __init__(self, job: str, memory_cap: int) -> None:
        self.job, self.memory_cap = job, memory_cap
        self.parser = SbyParser()
        self.last: deque[str] = deque(maxlen=8)
        self.timed_out, self.rc = False, -1

    def seen(self, line: str) -> None:  # every line, also those past the log cap
        self.parser.feed(line)
        if line.strip():
            self.last.append(line)


def parse_sby_output(lines: list[str]) -> dict:
    parser = SbyParser()
    for line in lines:
        parser.feed(line)
    return parser.res


# ---------------- what Yosys read ----------------

_SPAN_RE = re.compile(r"(.+):(\d+)\.\d+-(\d+)\.\d+")  # a module's src: file, first and last line
_PROPERTY_CELLS = {"$assert": "assert", "$assume": "assume", "$cover": "cover"}
_CLOCK_PORTS = ("CLK", "TRG", "RD_CLK", "WR_CLK")  # flip-flops, properties, memories


@dataclass
class Read:
    """The properties of the design as Yosys read it (one per instance), and why the check
    cannot be trusted (problem; the diagnostics say where), if it cannot."""
    count: dict[str, int]
    clocks: list[str]
    assumes: list[str]  # where each assumption is
    problem: str | None = None
    diagnostics: list[Diagnostic] = field(default_factory=list)


def _property(cell: dict) -> str | None:
    """assert, assume or cover; None for any other cell, and for a property whose enable is
    the constant 0: it sits in a branch that is never taken, so it checks nothing."""
    kind = (cell["parameters"].get("FLAVOR") if cell["type"] == "$check"
            else _PROPERTY_CELLS.get(cell["type"]))
    return kind if kind in ("assert", "assume", "cover") and cell["connections"].get("EN") != ["0"] else None


def _clocks(module: dict) -> list[str]:
    """Every clock (signal and edge) of the flattened module's cells, by name. An alias, or
    the same clock deeper in the hierarchy, is the same bit in Yosys's JSON."""
    edges = set()
    for cell in module["cells"].values():
        if cell["type"] == "$ff":
            edges.add(("$global_clock", ""))
        for port in _CLOCK_PORTS:
            bits = cell["connections"].get(port, [])
            if port == "TRG" and len(bits) > 1:
                continue  # an assertion next to an async reset: Yosys refuses it by itself
            enable = cell["parameters"].get(f"{port}_ENABLE", "1" * len(bits))
            edge = cell["parameters"].get(f"{port}_POLARITY", "1" * len(bits))
            # A parameter is written with bit 0 last, a connection with bit 0 first.
            edges |= {(bit, "posedge " if edge[-1 - i] == "1" else "negedge ")
                      for i, bit in enumerate(bits) if enable[-1 - i] == "1"}
    nets, names = module["netnames"], {}
    for net in sorted(nets, key=lambda n: (n not in module["ports"], nets[n]["hide_name"], n.count("."), n)):
        bits, first = nets[net]["bits"], nets[net].get("offset", 0)
        for i, bit in enumerate(bits):
            names.setdefault(bit, net if len(bits) == 1 else f"{net}[{first + i}]")
    return sorted(edge + str(names.get(bit, bit if bit == "$global_clock" else f"a constant ({bit})"))[:120]
                  for bit, edge in edges)


def _guesses(res: dict, modules: dict) -> list[Diagnostic]:
    """The names and ports Yosys guessed at (with a warning only) where an assertion can
    then hold because it sees part of a value: an error for each.

    Yosys has no hierarchical names: u_fifo.count becomes a new 1-bit wire, wrong anywhere.
    An undeclared plain name, or a signal narrower than its port, is legal Verilog and read
    as such; it counts in the modules between the assertions and the design (those that hold
    a property or have one below them), not inside the design itself."""
    spans = defaultdict(list)  # by file: a module, its first and last line
    for m, x in modules.items():
        if s := _SPAN_RE.fullmatch(x["attributes"].get("src", "")):
            spans[s.group(1)].append((m, int(s.group(2)), int(s.group(3))))

    def any_holds(ms: set[str], file: str | None, line: int | None) -> bool:
        return line is not None and any(m in ms and a <= line <= b for m, a, b in spans.get(file, ()))

    checking = {m for m, x in modules.items() if any(_property(c) for c in x["cells"].values())}
    while above := {m for m, x in modules.items() if m not in checking
                    and any(c["type"] in checking for c in x["cells"].values())}:
        checking |= above
    design = set(modules) - checking
    instances = {f"{m}.{c}": (m, c) for m, x in modules.items() for c in x["cells"]}
    diags = []
    for g in res["implicit"]:
        name, at = g["name"], (g["file"], g["line"])
        if "." in name:
            # A member of an interface is warned about too, before Yosys resolves it: its
            # wire then has the module's own place, not that of the expression.
            wires = [x["netnames"][name]["attributes"].get("src") == x["attributes"].get("src") is not None
                     for x in modules.values() if name in x["netnames"]]
            if wires and all(wires):
                continue
            message = (f"`{name}` is not a signal of the module that uses it: Yosys does not read "
                       "hierarchical names and would check a free 1-bit wire instead. Bring the signal "
                       "out through a port, or write the assertion inside the submodule.")
        else:
            if any_holds(design, *at) and not any_holds(checking, *at):
                continue
            message = (f"`{name}` is not declared: Yosys would check a 1-bit wire of that name instead. "
                       "Correct the name, or declare the signal with its width.")
        diags.append(Diagnostic(severity="error", file=at[0], line=at[1], message=message))
    for g in res["resized"]:
        # "<module>.<instance>.<port>": any of the three may have a dot in it.
        port = g["port"]
        found = [instances[port[:i]] for i, ch in enumerate(port) if ch == "." and port[:i] in instances]
        if found and all(m in design for m, _ in found):
            continue
        file, line = None, None
        if found:
            m, c = found[-1]
            file, line = _loc(modules[m]["cells"][c]["attributes"].get("src", ""))
        diags.append(Diagnostic(severity="error", file=file, line=line, message=(
            f"The signal on port {g['port']} has {g['bits'] or 'fewer'} bit(s), the port {g['width'] or 'more'}: "
            "the check would see only part of the value. Declare the signal as wide as the port.")))
    for g in res["drivers"]:
        # "<module>.\\<signal>", or a cell's output: "<module>.$<file>:<line>$add$2_Y".
        signal, cell = g["signal"].replace("\\", ""), re.search(r"\$([^$]+):(\d+)\$", g["signal"])
        diags.append(Diagnostic(
            severity="error", file=cell.group(1) if cell else None, line=int(cell.group(2)) if cell else None,
            message=f"More than one driver on {'the signal driven here' if cell else f'`{signal}`, or on a signal it is assigned to'}: "
                    "Yosys would take the drivers as equal, which can make a false assertion pass. "
                    "Give each signal one driver."))
    return diags


def _properties(modules: dict, cfg: FormalCheckParams) -> Read:
    """What PROPS, the flattened design, says there is to check."""
    top = modules.get(cfg.top, {"cells": {}, "netnames": {}, "ports": {}})  # none if it has nothing
    kinds = [(kind, c) for c in top["cells"].values() if (kind := _property(c))]
    return Read(count={k: sum(kind == k for kind, _ in kinds) for k in ("assert", "assume", "cover")},
                clocks=_clocks(top),
                assumes=[c["attributes"].get("src", "") for kind, c in kinds if kind == "assume"])


def read_design(run_dir: Path, res: dict, cfg: FormalCheckParams) -> Read:
    """What Yosys read, from the job's two JSON files and Yosys's warnings (res), and whether
    a PASS would mean anything. Without the files there is no PASS."""
    def modules(file: str) -> dict:
        return json.loads(read_beneath(run_dir, f"{WORK}/{file}", MAX_READ_BYTES).decode(errors="replace"))["modules"]

    try:
        read = _properties(modules(PROPS), cfg)
        # Only for the warnings; the parsed PROPS is gone from memory by now.
        judge = not res["too_many_guesses"] and (res["implicit"] or res["resized"] or res["drivers"])
        guessed = _guesses(res, modules(NAMES)) if judge else []
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RecursionError, MemoryError) as exc:
        return Read({}, [], [], problem=f"what Yosys read of {cfg.top} cannot be checked: {exc!r}")
    want, other = ("cover", "assert") if cfg.mode == "cover" else ("assert", "cover")
    if res["too_many_guesses"]:
        read.problem = f"more than {SbyParser.MAX_GUESSES} names in it are not declared"
    elif guessed:
        read.diagnostics = guessed
        more = f" (and {len(guessed) - 1} more like this)" if len(guessed) > 1 else ""
        where = f"{guessed[0].file}:{guessed[0].line}: " if guessed[0].file else ""
        read.problem = f"{where}{guessed[0].message}{more}"
    elif not read.count[want]:
        instead = (f" It has {read.count[other]} {other} statement(s): those need mode "
                   f"{'bmc or prove' if other == 'assert' else 'cover'}." if read.count[other] else "")
        read.problem = (
            f"no {'assertions' if want == 'assert' else 'cover statements'} found in {cfg.top} or below it, "
            f"so there is nothing to check.{instead} Is `top` the module that holds or instantiates them? "
            "Are they under `ifdef FORMAL (no other macro is defined), and not in a generate or if "
            "branch that is off?")
    elif len(read.clocks) > 1:
        read.problem = (
            f"what it checks depends on {len(read.clocks)} clock edges ({', '.join(read.clocks[:8])}"
            f"{', ...' if len(read.clocks) > 8 else ''}), and this tool only has one: they would all tick "
            "together on every step, which the hardware does not do. Check one clock at a time: a top module "
            "whose assertions depend on one clock and edge, with the signals from the other side as inputs.")
    return read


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
    """At most MAX_DIAGNOSTICS - 1: one place is left for the reason of a run without an error."""
    diags: list[Diagnostic] = []
    for e in res["errors"]:
        hint = (" List the file in `files`; its name is looked up from the workspace, from tb/ and next to "
                "the Verilog file." if _NO_DATA_FILE_RE.match(e["message"]) else "")
        diags.append(Diagnostic(severity="error", file=e["file"], line=e["line"], message=e["message"] + hint))
    for f in res["failed"]:
        file, line = _loc(f["where"])
        if _induction_unknown(res) and f["step"] is None:
            diags.append(Diagnostic(severity="warning", file=file, line=line, message=(
                f"Not proved: this assertion{_named(f['name'])} holds for the first "
                f"{cfg.depth} clock cycles, but the induction step failed. Either it fails later than "
                f"that, or a state not reachable from reset breaks the induction. "
                "Try engine abc_pdr (it decides which), a larger depth, or an extra assertion "
                "that holds in every reachable state; do not add an assume to close it.")))
        else:
            at = f" at step {f['step']}" if f["step"] is not None else ""
            diags.append(Diagnostic(severity="error", file=file, line=line,
                                    message=f"Assertion{_named(f['name'])} fails{at}."))
    for u in res["unreached"]:
        file, line = _loc(u["where"])
        diags.append(Diagnostic(severity="error", file=file, line=line, message=(
            f"Cover statement{_named(u['name'])} not reached within {cfg.depth} clock cycles.")))
    for r in res["reached"]:
        file, line = _loc(r["where"])
        diags.append(Diagnostic(severity="info", file=file, line=line,
                                message=f"Cover statement{_named(r['name'])} reached at step {r['step']}."))
    errors = [d for d in diags if d.severity == "error"]
    listed = (errors + [d for d in diags if d.severity != "error"])[:MAX_DIAGNOSTICS - 1]
    words = {"errors": "error(s)", "failed": "failed assertion(s)", "unreached": "unreached cover statement(s)",
             "reached": "reached cover statement(s)"}
    if len(listed) < sum(res["count"][k] for k in words) or res["omitted_traces"]:
        known = ", ".join(f"{res['count'][k]} {w}" for k, w in words.items() if res["count"][k]) or "nothing"
        listed[MAX_DIAGNOSTICS - 2:] = [Diagnostic(severity="info", message=(
            f"Not all are listed here. In all: {known}" + (
                f", and what is in {res['omitted_traces']} more trace(s)." if res["omitted_traces"] else ".")))]
    return listed


def _checked(cfg: FormalCheckParams, read: Read, assume_steps: int) -> str:
    """What a PASS is about: how many properties, and under what."""
    kind = "cover" if cfg.mode == "cover" else "assert"
    text = f"{read.count[kind]} {'cover statement(s)' if kind == 'cover' else 'assertion(s)'}"
    if n := read.count["assume"]:
        text += f", under {n} assumption(s)"
        # A reached cover, or a BMC of the same steps, needs no more than the steps it looked at.
        if cfg.mode == "prove":
            text += f" checked for a contradiction only in the first {assume_steps} step(s)"
    return text


def contradiction(cfg: FormalCheckParams, read: Read, step: int) -> tuple[str, list[Diagnostic]]:
    """(summary, diagnostics) for assumptions that no input satisfies up to step."""
    n = read.count["assume"]
    summary = (f"Not a check of {cfg.top}: its {n} assumption(s) contradict each other (or the design) at step "
               f"{step}: nothing can happen from there on, so every assertion would pass. Correct them; "
               "an assume may only state what the real environment guarantees.")
    diags = []
    for where in read.assumes[:MAX_DIAGNOSTICS]:
        file, line = _loc(where)
        diags.append(Diagnostic(severity="error", file=file, line=line, message=(
            f"This assumption cannot hold at step {step}{' together with the others' if n > 1 else ''}.")))
    return summary, diags


def summary_for(res: dict, cfg: FormalCheckParams, rc: int, timed_out: bool,
                read: Read | None, assume_steps: int | None = None) -> tuple[bool, str]:
    """(passed, summary). PASS counts only if sby's exit code agrees with its last line, and
    what it read is known. assume_steps: how far the assumptions were checked, if not to depth."""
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
        what = {"bmc": f"No assertion fails in the first {cfg.depth} clock cycles",
                "prove": "Proved: every assertion always holds",
                "cover": "Every cover statement was reached"}[cfg.mode]
        if read is None:
            return False, f"sby passed {cfg.top}, but what it checked is not known ({how}): no result."
        return True, f"PASS: {what}: {_checked(cfg, read, assume_steps or cfg.depth)} ({cfg.top}; {how})."
    if status == "FAIL":
        if cfg.mode == "cover":
            n = res["count"]["unreached"] or "a"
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
    heavy = True
    description = (
        "Formal check with SymbiYosys: BMC, a proof, or cover, of the assertions in a top "
        "module. PASS with the number of assertions checked, or FAIL with the failing "
        "assertion's file, line and step, and the counterexample as a table of signal values "
        "per step. Assertions may depend on one clock, and use only signals of their own module."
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
                sources, problems = await to_thread_to_the_end(self._load, root, cfg.files)
            except ValueError as exc:
                yield f"[sby] ERROR: {exc}"
                yield self._failed(run_id, str(exc))
                return
            if problems:
                for p in problems:
                    yield f"[sby] REFUSED: {p}"
                yield self._failed(run_id, "Refused to check: " + "; ".join(problems[:8]))
                return
            fresh = await to_thread_to_the_end(bsc_sources.check, root, cfg.files)
            if (msg := fresh.refusal()) and not cfg.allow_outdated:
                yield f"[sby] ERROR: {msg}"
                yield self._failed(run_id, msg).model_copy(update={"diagnostics": fresh.warnings("error")})
                return
            for note in fresh.notes():
                yield f"[sby] {note}"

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
                async with run_directory(root, BUILD_DIR, run_id, ("src", "out/tmp", "out/home")) as run_dir:
                    await to_thread_to_the_end(self._stage, run_dir, sources, sby_job(cfg, list(sources), libdir))
                    del sources
                    async with contextlib.aclosing(
                        self._check(run_id, run_dir, cfg, str(Path(sby).resolve()), prlimit, libdir)
                    ) as items:
                        async for item in items:
                            yield fresh.mark(item) if isinstance(item, ToolRunResult) else item
            except NoRunDirectory as exc:
                yield f"[sby] ERROR: {exc}"
                yield self._failed(run_id, str(exc))

    def _load(self, root: Path, files: list[str]) -> tuple[dict[str, bytes], list[str]]:
        """(the files' bytes, why the write check refuses any of them)."""
        sources = self._read_sources(root, files)
        problems = []
        staged(list(sources))  # raises for two files in one place
        for rel, data in sources.items():
            if rel.endswith(_DATA_SUFFIXES):
                end = _DATA_RE.match(data).end()
                if end < len(data):
                    problems.append(f"{rel}:{data.count(b'\n', 0, end) + 1}: not memory contents for $readmem "
                                    "(hex or binary numbers, @addresses and comments)")
                continue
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
        deadline = time.monotonic() + RUN_TIMEOUT_S
        run, read = SbyRun("job.sby", memory_cap(cfg)), None
        try:
            async with contextlib.aclosing(self._sby(run, run_dir, sby, prlimit, libdir, deadline)) as lines:
                async for line in lines:
                    yield line
                    # As soon as Yosys has read the design: a check that proves nothing is not run.
                    if run.parser.res["read"] and read is None:
                        read = await to_thread_to_the_end(read_design, run_dir, run.parser.res, cfg)
                        if read.problem:
                            break
        except (FileNotFoundError, SandboxError) as exc:
            msg = f"Executable not found: {exc}" if isinstance(exc, FileNotFoundError) else str(exc)
            yield f"[sby] ERROR: {msg}"
            yield self._failed(run_id, msg)
            return
        res, rc = run.parser.res, run.rc
        if res["read"] and read is None:  # its line was past the log cap
            read = await to_thread_to_the_end(read_design, run_dir, res, cfg)
        if res["shortened"]:
            await to_thread_to_the_end(complete_lists, run_dir, res)

        diagnostics = diagnostics_for(res, cfg)
        passed, summary = summary_for(res, cfg, rc, run.timed_out, read)
        result = res["status"] or ("TIMEOUT" if run.timed_out else "ERROR")
        # How far the assumptions are known not to contradict each other; a cover run does not look.
        assume_steps = cfg.depth if passed and cfg.mode != "cover" else None
        if read is not None and read.problem:
            passed, result = False, "ERROR"
            summary = f"Not a check of {cfg.top}: {read.problem}"
            diagnostics = read.diagnostics or [Diagnostic(severity="error", message=summary)]
        elif read is not None and res["assume_unsat"]:
            passed, result = False, "ERROR"
            summary, diagnostics = contradiction(cfg, read, res["assume_step"])
        elif passed and cfg.engine.startswith("abc") and read is not None and read.count["assume"]:
            # abc does not look whether any input satisfies the assumptions; smtbmc does. A
            # FAIL needs no such check: its trace satisfies them.
            second = SbyRun("assume.sby", MEMORY_CAP_BYTES)
            limit = min(ASSUME_TIMEOUT_S, int(deadline - time.monotonic()) - 5)
            if limit < 5:
                yield f"[sby] {cfg.engine} passed; no time left to check the assumptions"
            else:
                yield f"[sby] {cfg.engine} passed; now checking that the assumptions do not contradict each other"
                job = sby_job(cfg, list(dict.fromkeys(cfg.files)), libdir, assume_timeout=limit)
                await to_thread_to_the_end((run_dir / second.job).write_bytes, job.encode())
                try:
                    async with contextlib.aclosing(self._sby(second, run_dir, sby, prlimit, libdir, deadline)) as lines:
                        async for line in lines:
                            yield line
                except (FileNotFoundError, SandboxError) as exc:
                    yield f"[sby] ERROR: {exc}"
                run.last = second.last
            # Steps are counted from 0, and the last one begun has no answer.
            assume_steps = second.parser.res["assume_step"]
            if whole := verdict_is(second.parser.res, second.rc, "PASS"):
                assume_steps = cfg.depth
            if second.parser.res["assume_unsat"]:
                passed, result = False, "ERROR"
                summary, diagnostics = contradiction(cfg, read, assume_steps)
            elif not assume_steps or (cfg.mode == "bmc" and not whole):
                passed, result = False, "UNKNOWN"
                summary = (f"No result for {cfg.top}: {cfg.engine} passed, but whether its "
                           f"{read.count['assume']} assumption(s) contradict each other could be checked in only "
                           f"{assume_steps} of {steps_for(cfg)} steps, and from where they do every assertion passes. "
                           "Lower depth, or use mode cover with a cover of what should happen.")
            else:
                _, summary = summary_for(res, cfg, rc, run.timed_out, read, assume_steps)
        if rc == landlock_exec.LANDLOCK_UNAVAILABLE and res["status"] is None:
            passed, summary = False, ("sby was not run: this kernel has no Landlock, which keeps "
                                      "it from reading or writing host files.")
        if not passed and not any(d.severity in ("error", "warning") for d in diagnostics):
            tail = " | ".join(run.last) or "no output"
            diagnostics.insert(0, Diagnostic(severity="error", message=f"{summary} Last output: {tail}"))

        # A FAIL shows the trace from reset (in a proof, the base case's; its induction
        # trace may also be there, and is not shown); an UNKNOWN, the induction step's.
        counterexample, trace, induction = None, None, False
        if verdict_is(res, rc, "FAIL") and cfg.mode != "cover":
            trace = res["trace"]
        elif verdict_is(res, rc, "UNKNOWN") and _induction_unknown(res):
            trace, induction = res["induction_trace"], True
        if trace is not None and not run.timed_out:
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
                "result": result,
                "return_code": rc, "top": cfg.top, "mode": cfg.mode, "engine": cfg.engine,
                "depth": cfg.depth, "files": list(dict.fromkeys(cfg.files)),
                "failed_assertions": res["failed"], "unreached_covers": res["unreached"],
                "failed_total": res["count"]["failed"], "unreached_total": res["count"]["unreached"],
                "counterexample": counterexample,
                "properties": read.count if read is not None else None,
                "clocks": read.clocks[:64] if read is not None else None,
                "assumptions_checked_steps": assume_steps if read is not None and read.count.get("assume") else None,
            },
        )

    async def _sby(
        self, run: SbyRun, run_dir: Path, sby: str, prlimit: str, libdir: Path | None, deadline: float,
    ) -> AsyncIterator[str]:
        """Run sby on run.job in the jail, until the deadline, and yield its output. What
        it reported is in run. Closed early, it kills sby."""
        cmd = [prlimit, f"--as={run.memory_cap}", "--",
               sys.executable, "-I", sby, "-f", "-d", WORK, run.job]
        ro = [Path("/usr"), Path(sys.prefix), run_dir / "src", run_dir / run.job]
        ro += [p for p in (Path("/etc/ld.so.cache"), libdir) if p is not None and p.exists()]
        env = {k: v for k, v in tool_env().items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
        # sby starts yosys-smtbmc and yosys-witness by name, and they need click: the app's
        # Python environment comes first.
        env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"])
        env["HOME"] = str(run_dir / "out" / "home")
        env["TMPDIR"] = str(run_dir / "out" / "tmp")
        # More threads are not faster here, and their stacks do not fit under the memory cap:
        # Yosys then aborts on a large design.
        env["YOSYS_MAX_THREADS"] = "1"
        proc = await spawn_contained(
            without_network(jailed(cmd, ro, [run_dir / "out", Path(os.devnull)])),
            cwd=str(run_dir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out = CappedOutput(MAX_LOG_LINES, MAX_LINE_CHARS, on_line=run.seen)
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
            run.timed_out = out.timed_out
            run.rc = proc.returncode if proc.returncode is not None else -1
        if out.dropped:
            yield f"[sby] ({out.dropped} more output line(s) not shown)"

    async def _slice_trace(
        self, run_dir: Path, rel: str, cfg: FormalCheckParams, mark: int | None, prlimit: str,
    ) -> tuple[str | None, str | None]:
        """(the counterexample table, or why there is none). sby has exited and its PID
        namespace is gone, so nothing changes the run directory any more; the trace is read
        by waveform_slicer in its own process, jailed like sby (read only the trace and the
        toolchain, no network, an address-space cap, a timeout, capped output)."""
        work = run_dir / WORK
        try:
            size = await to_thread_to_the_end(regular_size_beneath, run_dir, f"{WORK}/{rel}")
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
