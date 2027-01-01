"""Check a design as Verilator reads it, before it is compiled and run.

Verilator turns RTL into C++ and runs it natively, so ``$system``, ``$c`` and file I/O in
RTL run on this machine. The agent's write check (``app.agent.policy.check_hdl_source``)
scans source text, and a text scan can disagree with the real parser. This guard runs before
every simulation, whoever wrote the files: the agent, the SoC generator, or anyone else
sharing the workspace. It has two steps, and nothing is compiled or run in them:

1. ``verilator -E`` prints the text of the design: with the includes and macros put in, and
   without comments. A DPI import and the name of a ``$dumpfile`` are looked for there: the
   second step does not show them. No directive that could bring in more text may be left.
2. ``verilator --xml-only`` parses that text. The run is refused if the design calls
   something unsafe.

The build then compiles that text, not the files it came from: what runs is what was checked,
whatever happens to the files, and no macro of the design reaches a library module. Its
`line directives keep the names and lines of the files in every message.

The files that the text comes from (sources and includes) also go through the source check,
which names the file and the reason in more cases. Verilator runs under Landlock here, so an
`include cannot bring a file of the server into an error message.

``--xml-only`` works in Verilator 5.020 and 5.036 (5.036 warns it is deprecated in favour
of ``--json-only``, which 5.020 lacks). If a future Verilator drops it, the parse fails
and every simulation is refused: the guard fails closed, it never silently skips.
"""

import asyncio
import os
import re
import shutil
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from typing import TextIO

from app.agent.policy import SAFE_PATH, PolicyError, check_hdl_source
from app.services.landlock_exec import LANDLOCK_UNAVAILABLE
from app.services.sandbox import (
    kill_process_group,
    spawn_contained,
    to_the_end,
    tool_env,
    without_network,
)
from app.services.tool_jail import jailed, read_beneath, to_thread_to_the_end

PARSE_TIMEOUT_S = 60.0
# Address space of each Verilator process here. A design of 1 MB takes up to 820 MB as XML; this has
# the heavy tool slot, so nothing else large runs. Where the container has less, memory_guard ends it.
PARSE_MEMORY_BYTES = 1024 * 1024 * 1024
# What Verilator prints when it has no memory left (not always enough for the readable name), or
# when the kernel has none and ends it.
NO_MEMORY_RE = re.compile(r"^(?:terminate called after throwing an instance of '(?:std::|St9)bad_alloc'"
                          r"|%Error: Verilator threw signal 9)", re.MULTILINE)
# The files of one design together, sources and includes. A bsc compile adds at most 8 MiB.
MAX_DESIGN_BYTES = 16 * 1024 * 1024
MAX_XML_BYTES = 256 * 1024 * 1024
MAX_TEXT_BYTES = 64 * 1024 * 1024  # with the includes and macros put in
_MAX_PROBLEMS = 100  # collected; one is enough to refuse the design
_FEED_CHARS = 64 * 1024
_ERR_TAIL_BYTES = 8 * 1024


def bsc_home() -> Path | None:
    """bsc's install directory (bin/, lib/), or None if bsc is not on PATH."""
    exe = shutil.which("bsc")
    return Path(exe).resolve().parent.parent if exe else None


def bsc_verilog_lib() -> Path | None:
    """bsc's Verilog library (FIFO2, RegN, ...: the modules its output instantiates), or
    None without bsc. Verilator finds them there with ``-y``."""
    home = bsc_home()
    lib = home / "lib" / "Verilog" if home is not None else None
    return lib if lib is not None and lib.is_dir() else None


def _trusted_library(path: Path) -> bool:
    """Files a design may read from outside the workspace: Verilator's include files and
    the .v modules directly in bsc's Verilog library (those bsc's output instantiates).
    Both are root-owned parts of the image; bsc's file-loading modules and main.v (a
    testbench top that takes its dump file name from a plusarg) are deleted from it, and
    the Dockerfile checks the rest for file and command tasks."""
    if "/share/verilator/include/" in path.as_posix():
        return True
    home = bsc_home()
    return (home is not None and path.parent == home / "lib" / "Verilog"
            and path.suffix == ".v" and path.name != "main.v")

# Parsed-design nodes that run native code, a shell command or touch host files.
_FORBIDDEN = {
    "systemt": "$system", "systemf": "$system",
    "ucstmt": "$c (inline C++)", "ucfunc": "$c (inline C++)",
    "fopen": "$fopen", "fopenmcd": "$fopen", "fclose": "$fclose", "fflush": "$fflush",
    "fscanf": "$fscanf", "fgets": "$fgets", "fgetc": "$fgetc", "fungetc": "$ungetc",
    "fread": "$fread", "fseek": "$fseek", "ftell": "$ftell", "frewind": "$rewind",
    "ferror": "$ferror", "feof": "$feof",
    "schdr": "`systemc_header", "scimp": "`systemc_imp_header", "scimphdr": "`systemc_imp_header",
    "scint": "`systemc_interface", "scctor": "`systemc_ctor", "scdtor": "`systemc_dtor",
}
# Nodes whose first argument is a file name: a relative path inside the workspace. Only $readmem
# may have one that is no constant. The value of a parameter here is not always that of the build,
# which knows the top module: what a simulation can read is limited by where it runs (testbench.py).
_FILE_NODES = {"readmem": "$readmem", "writemem": "$writemem"}
_HEX_CONST = re.compile(r"\d+'h([0-9a-fA-F]+)")


def _const_text(name: str) -> str | None:
    """The string value of a Verilator constant: "x.hex" or 40'h782e686578."""
    if len(name) >= 2 and name[0] == name[-1] == '"':
        return name[1:-1]
    m = _HEX_CONST.fullmatch(name)
    if not m:
        return None
    digits = m.group(1)
    if len(digits) % 2:
        digits = "0" + digits
    return bytes.fromhex(digits).lstrip(b"\0").decode("latin-1")


# In the text that Verilator compiles, as -E prints it. It goes through the preprocessor once
# more, so nothing may be left there that does something then: a directive that two macros made
# together, or a `pragma line, which is skipped to its end (V3PreLex.l of 5.036). Strings are
# not told apart: a message that holds one of these is refused too.
# (what each starts with, all of it, why)
_CUT = rb"(?:\\\n)*"  # a string can go on in the next line
_FORBIDDEN_TEXT = [
    (b"`", re.compile(rb"`(?:pragma|define|undef|undefineall|include|ifdef|ifndef|elsif|else|endif)\b"),
     "`pragma, or a directive that is made by a macro or is in a string"),
    (b'"', re.compile(b'"' + _CUT + _CUT.join([b"D", b"P", b"I"]) + rb"(?:" + _CUT + _CUT.join([b"-", b"C"])
                      + b")?" + _CUT + b'"'), "DPI imports/exports run native code"),
    (b"$dumpfile", re.compile(rb"\$dumpfile\b(?!\s*\(\s*" + SAFE_PATH.encode() + rb"\s*\))"),
     "$dumpfile needs one relative \"path\" literal inside the workspace"),
]
_LINE_DIRECTIVE = re.compile(rb'\n?`line (\d+) "([^"\n]*)"')


def problems_in_text(text: bytes, stop: threading.Event | None = None) -> list[str]:
    """What is unsafe in the output of ``verilator -E``. Setting stop ends it with an InterruptedError."""
    found: list[tuple[int, str]] = []
    for start, pattern, why in _FORBIDDEN_TEXT:
        # find() is fast; a search with the pattern would hold Python's lock to its end.
        at, left = text.find(start), _MAX_PROBLEMS
        while at >= 0 and left:
            if stop is not None and stop.is_set():
                raise InterruptedError
            if pattern.match(text, at):
                found.append((at, why))
                left -= 1
            at = text.find(start, at + 1)
    problems: dict[str, None] = {}
    seen, file, line = 0, "?", 0
    for at, why in sorted(found):  # each part of the text is counted once
        if directive := _LINE_DIRECTIVE.match(text, max(seen, text.rfind(b"\n`line ", seen, at))):
            file, line, seen = directive[2].decode("utf-8", errors="replace"), int(directive[1]) - 1, directive.end()
        line += text.count(b"\n", seen, at)
        seen = at
        problems[f"{file}:{line}: {why}"] = None
    return list(problems)


def _safe_relative(path: str) -> bool:
    if not path or path[0] in "/~" or any(c in path for c in "$%`\\\0"):
        return False
    return ".." not in PurePosixPath(path).parts


def _looks_like_text(s: str | None) -> bool:
    return bool(s) and all(32 <= ord(c) < 127 for c in s)


class _DesignWalk:
    """Finds the unsafe nodes while Verilator's XML is parsed (an XMLParser target): the XML
    is several times larger than the design, and as a tree larger again."""

    def __init__(self) -> None:
        self.files: dict[str | None, str] = {}
        self.found: dict[tuple[str, str], None] = {}  # (loc, what), in order
        # Per open element: the (tag, loc) of a file node that still waits for its first child.
        self._open: list[tuple[str, str] | None] = []

    def _add(self, loc: str, what: str) -> None:
        if len(self.found) < _MAX_PROBLEMS:
            self.found[loc, what] = None

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        if self._open and self._open[-1]:
            self._file_node(*self._open[-1], attrib.get("name", "") if tag == "const" else None)
            self._open[-1] = None
        loc = attrib.get("loc", "")
        self._open.append((tag, loc) if tag in _FILE_NODES or tag == "dumpctl" else None)
        if tag == "file":
            self.files[attrib.get("id")] = attrib.get("filename", "?")
        elif tag in _FORBIDDEN:
            self._add(loc, _FORBIDDEN[tag])

    def end(self, _tag: str) -> None:
        waiting = self._open.pop()
        if waiting:
            self._file_node(*waiting, None)

    def _file_node(self, tag: str, loc: str, first: str | None) -> None:
        """A node whose first argument is a file name; first: that argument, if constant."""
        text = _const_text(first) if first is not None else None
        if tag == "dumpctl":
            # $dumpfile("name") and $dumpvars(0, top) share this node: only a text
            # argument is a file name; a non-constant one was refused by the source check.
            if _looks_like_text(text) and not _safe_relative(text):
                self._add(loc, f"$dumpfile outside the workspace ({text!r})")
        elif text is None and tag == "readmem":
            return
        elif text is None or not _safe_relative(text):
            shown = repr(text) if text is not None else "not a constant"
            self._add(loc, f"{_FILE_NODES[tag]} file name must be a relative path inside the workspace ({shown})")

    def where(self, loc: str) -> str:
        parts = loc.split(",")
        return f"{self.files.get(parts[0], '?')}:{parts[1]}" if len(parts) >= 2 else "?"


def problems_in_xml(xml: TextIO, stop: threading.Event | None = None) -> tuple[list[str], list[str]]:
    """Return (problems, files the parse read) for Verilator --xml-only output. Setting stop
    ends it with an InterruptedError."""
    walk = _DesignWalk()
    parser = ET.XMLParser(target=walk)
    # In pieces: one feed holds Python's lock, so the server stands still for its length.
    while piece := xml.read(_FEED_CHARS):
        if stop is not None and stop.is_set():
            raise InterruptedError
        parser.feed(piece)
    parser.close()
    problems = [f"{walk.where(loc)}: {what}" for loc, what in walk.found]
    return list(dict.fromkeys(problems)), sorted({name for name in walk.files.values() if not name.startswith("<")})


async def check_design(
    workspace: Path, tb_dir: Path, sources: list[Path], lib_dirs: list[Path] | None = None,
    include_dirs: list[Path] | None = None, checked: Path | None = None,
) -> list[str]:
    """Read sources the way the testbench build does (same directory, same language flags,
    same include and ``-y`` library directories, assertions on) and return what makes the
    design unsafe to run; [] means that ``checked``, the text of the design, may be built with
    these library directories and run. Every module must be in sources or in a library
    directory; outside the workspace, it must be a trusted library file.
    No sources is a problem too: there is nothing to check, so nothing to run."""
    if not sources:
        return ["No RTL source files (*.sv or *.v under rtl/, *.v in rtl_gen/)"]
    size = sum(p.stat().st_size for p in sources if p.is_file())
    if size > MAX_DESIGN_BYTES:
        return [(f"The RTL is too large to check: {size / 2**20:.1f} MiB in {len(sources)} files, more than "
                 f"{MAX_DESIGN_BYTES // 2**20} MiB. Remove what this design does not use from rtl/ and rtl_gen/.")]
    libs = [arg for d in lib_dirs or [] for arg in ("-y", str(d))]
    includes = [f"+incdir+{d}" for d in include_dirs or []]
    flags = [
        "--sv", "--timing",
        # Without these two the parse drops assertions and covers, with any $system in
        # them, that the build compiles (a cover needs both). Always on: a run without
        # coverage only compiles less than what is checked here.
        "--assert", "--coverage",
        "-Wno-fatal", "-Wno-lint", "-Wno-style",
    ]
    with tempfile.TemporaryDirectory(prefix="hdl-guard-") as tmp:
        text_file, empty, mdir = checked or Path(tmp) / "design.sv", Path(tmp) / "empty", Path(tmp) / "out"
        empty.mkdir()
        mdir.mkdir()
        if problems := await _run_verilator(
                ["-E", *flags, "--Mdir", str(mdir), *includes, *libs, *[str(p) for p in sources]],
                tb_dir, [workspace.resolve()], mdir, MAX_TEXT_BYTES, text_file):
            return problems
        # In threads: for a large design these take seconds.
        stop = threading.Event()
        if problems := await to_thread_to_the_end(
                lambda: problems_in_text(text_file.read_bytes(), stop), on_cancel=stop.set):
            return problems
        if problems := await _run_verilator(
                ["--xml-only", *flags, "--Mdir", str(mdir), *libs, str(text_file)],
                empty, [empty, text_file.parent, workspace.resolve(), *(lib_dirs or [])], mdir, MAX_XML_BYTES):
            return problems
        xml_files = list(mdir.glob("*.xml"))
        if not xml_files:
            return ["Verilator wrote no description of the design, so it was not run."]
        return await to_thread_to_the_end(
            _problems, workspace.resolve(), tb_dir, xml_files[0], text_file, sources,
            [tb_dir, *(include_dirs or [])], stop, on_cancel=stop.set)


def verilator_jail(cmd: list[str], ro: list[Path], rw: list[Path]) -> list[str]:
    """cmd, which can read only Verilator, ro and rw: its errors quote the files it reads. Give
    directories, not files: it lists the directory of a file before it opens it."""
    return jailed(cmd, [*verilator_files(), *ro], [*rw, Path(os.devnull)])


def verilator_files() -> list[Path]:
    """What Verilator, a compiler and a shell read: what is in /usr, and the directory of a
    Verilator that is installed elsewhere (<prefix>/bin/verilator)."""
    exe = shutil.which("verilator", path=tool_env()["PATH"])
    if exe is None:
        raise FileNotFoundError("verilator")
    return [p for p in (Path("/usr"), Path("/etc/ld.so.cache"), Path(exe).resolve().parents[1]) if p.exists()]


def than(said: str, cap: int) -> str:
    """How much memory was not enough, for a message, from what Verilator said (NO_MEMORY_RE)."""
    ended = "threw signal 9" in said  # by memory_guard or the kernel, before it reached its cap
    return "memory than this server has" if ended else f"than {cap // 2**20} MB"


async def _run_verilator(args: list[str], cwd: Path, ro: list[Path], mdir: Path, max_bytes: int,
                         stdout: Path | None = None) -> list[str]:
    """Run it in cwd. It can read ro and write mdir, with at most max_bytes for each file. Why
    the design cannot be checked, or []."""
    cmd = without_network(["prlimit", f"--fsize={max_bytes}", f"--as={PARSE_MEMORY_BYTES}", "--",
                           *verilator_jail(["verilator", *args], ro, [mdir])])
    with (stdout or Path(os.devnull)).open("wb") as out:
        proc = await spawn_contained(cmd, cwd=str(cwd), stdout=out, stderr=asyncio.subprocess.PIPE)
    try:
        async with asyncio.timeout(PARSE_TIMEOUT_S):
            err = await _tail(proc.stderr)
            await proc.wait()
    except TimeoutError:
        return [f"Verilator did not finish parsing the design within {PARSE_TIMEOUT_S:.0f}s."]
    finally:
        if proc.returncode is None:  # too slow, or this run was cancelled
            await to_the_end(kill_process_group(proc))
    if proc.returncode == LANDLOCK_UNAVAILABLE:
        return [f"The design was not checked, so it was not run: {err.decode(errors='replace').strip()[-300:]}"]
    written = [stdout] if stdout else mdir.glob("*.xml")
    if any(f.stat().st_size >= max_bytes for f in written):
        what = "with its includes and macros put in, it" if stdout else "its parsed form"
        return [f"The design is too large to check: {what} has more than {max_bytes / 2**20:.0f} MiB."]
    if proc.returncode != 0 and NO_MEMORY_RE.search(err.decode(errors="replace")):
        return [(f"The design is too large to check: Verilator needs more {than(err.decode(errors='replace'), PARSE_MEMORY_BYTES)} "
                "for it. Look for a generate loop, an array or a parameter that is larger than you want.")]
    if proc.returncode != 0:
        # From the first error, without the list of all the files it looked for (far indented, and
        # no source text) and without notes about the text that was put together here.
        lines = [ln for ln in err.decode(errors="replace").strip().splitlines()
                 if (ln[:12].strip() or "|" in ln) and "note: In file included" not in ln]
        first = next((i for i, ln in enumerate(lines) if ln.startswith("%Error")), max(len(lines) - 8, 0))
        tail = "\n".join(lines[first:first + 8])
        # tb/ is not searched: see step 2 above.
        hint = "\nThe modules of a design must be in rtl/ or rtl_gen/." if b"containing module" in err else ""
        return [f"The design does not parse, so it was not run:\n{tail}{hint}"]
    return []


async def _tail(stream: asyncio.StreamReader) -> bytes:
    """Read stream to its end and return its last bytes: a design can make Verilator print
    any number of errors."""
    tail = b""
    while chunk := await stream.read(_FEED_CHARS):
        tail = (tail + chunk)[-_ERR_TAIL_BYTES:]
    return tail


def _problems(root: Path, tb_dir: Path, xml_file: Path, text_file: Path, sources: list[Path],
              searched: list[Path], stop: threading.Event) -> list[str]:
    """What is unsafe in the parsed text_file, and in the text of every file it comes from.
    searched: where the build looks for a module before it looks in the libraries."""
    try:
        with xml_file.open(encoding="utf-8", errors="replace") as xml:
            problems, read = problems_in_xml(xml, stop)
    except ET.ParseError as exc:
        return [f"Verilator's description of the design cannot be read ({exc}), so it was not run."]
    left = MAX_DESIGN_BYTES
    read = [*map(str, sources), *(name for name in read if name != str(text_file))]
    # By path: one file can be read under several names (a source, and an `include of it).
    for path, name in {(tb_dir / name).resolve(): name for name in read}.items():
        if stop.is_set():
            raise InterruptedError
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            if not _trusted_library(path):
                problems.append(f"The design reads a file outside the workspace: {name}")
            problems += [f"{own.relative_to(root)} has the name of a module of the library ({name}): rename it."
                         for d in searched for end in ("", ".v", ".sv")
                         if os.path.lexists(own := d.resolve() / (path.stem + end)) and own.is_relative_to(root)]
            continue
        if not path.is_file():  # a name from a `line directive
            continue
        try:
            source = read_beneath(root, rel, left)
        except ValueError as exc:
            problems.append(f"{rel} was not checked ({exc}). The files of a design may have "
                            f"{MAX_DESIGN_BYTES // 2**20} MiB in all.")
            continue
        left -= len(source)
        try:
            # surrogateescape: a byte that is no UTF-8 stays visible. Verilator leaves some out.
            check_hdl_source(rel, source.decode("utf-8", errors="surrogateescape"))
        except PolicyError as exc:
            problems.append(str(exc))
    return problems
