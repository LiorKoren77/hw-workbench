"""Check a design as Verilator parses it, before it is compiled and run.

Verilator turns RTL into C++ and runs it natively, so ``$system``, ``$c`` and file I/O in
RTL run on this machine. The agent's write check (``app.agent.policy.check_hdl_source``)
scans source text, and a text scan can disagree with the real parser. This guard does not
read the text: it asks Verilator for the parsed design (``--xml-only``: nothing is
compiled or run) and refuses the run if the design calls something unsafe. It runs before
every simulation, whoever wrote the files: the agent, the SoC generator, or anyone else
sharing the workspace.

DPI imports do not show in the XML, so every file the parse read (sources and includes)
also goes through the source check, which refuses ``import "DPI-C"``.

``--xml-only`` works in Verilator 5.020 and 5.036 (5.036 warns it is deprecated in favour
of ``--json-only``, which 5.020 lacks). If a future Verilator drops it, the parse fails
and every simulation is refused: the guard fails closed, it never silently skips.
"""

import asyncio
import re
import shutil
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from typing import TextIO

from app.agent.policy import PolicyError, check_hdl_source
from app.services.sandbox import kill_process_group, spawn_contained, without_network
from app.services.tool_jail import read_beneath, to_thread_to_the_end

PARSE_TIMEOUT_S = 60.0
# The files of one design together, sources and includes. A bsc compile adds at most 8 MiB.
MAX_DESIGN_BYTES = 16 * 1024 * 1024
MAX_XML_BYTES = 256 * 1024 * 1024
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
# Nodes whose first argument is a file name: it must be a constant, relative path inside
# the workspace.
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
    include_dirs: list[Path] | None = None,
) -> list[str]:
    """Parse sources the way the testbench build does (same directory, same language flags,
    same include and ``-y`` library directories, assertions on) and return what makes the
    design unsafe to run; [] means it may run. A module found in a library directory is
    read like any other file: outside the workspace, it must be a trusted library file.
    No sources is a problem too: there is nothing to check, so nothing to run."""
    if not sources:
        return ["No RTL source files (*.sv or *.v under rtl/, *.v in rtl_gen/)"]
    size = sum(p.stat().st_size for p in sources if p.is_file())
    if size > MAX_DESIGN_BYTES:
        return [(f"The RTL is too large to check: {size / 2**20:.1f} MiB in {len(sources)} files, more than "
                 f"{MAX_DESIGN_BYTES // 2**20} MiB. Remove what this design does not use from rtl/ and rtl_gen/.")]
    with tempfile.TemporaryDirectory(prefix="hdl-guard-") as mdir:
        libs = [arg for d in lib_dirs or [] for arg in ("-y", str(d))]
        cmd = [
            "verilator", "--xml-only", "--sv", "--timing",
            # Without these two the parse drops assertions and covers, with any $system in
            # them, that the build compiles (a cover needs both). Always on: a run without
            # coverage only compiles less than what is checked here.
            "--assert", "--coverage",
            "-Wno-fatal", "-Wno-lint", "-Wno-style",
            "--Mdir", mdir, *[f"+incdir+{d}" for d in include_dirs or []], *libs, *[str(p) for p in sources],
        ]
        proc = await spawn_contained(
            without_network(cmd),
            cwd=str(tb_dir),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(PARSE_TIMEOUT_S):
                err = await _tail(proc.stderr)
                await proc.wait()
        except TimeoutError:
            return [f"Verilator did not finish parsing the design within {PARSE_TIMEOUT_S:.0f}s."]
        finally:
            if proc.returncode is None:  # too slow, or this run was cancelled
                await asyncio.shield(kill_process_group(proc))
        xml_files = list(Path(mdir).glob("*.xml"))
        if proc.returncode != 0 or not xml_files:
            tail = "\n".join(err.decode(errors="replace").strip().splitlines()[-8:])
            return [f"The design does not parse, so it was not run:\n{tail}"]
        # In a thread: for a large design this takes seconds.
        stop = threading.Event()
        return await to_thread_to_the_end(
            _problems, workspace.resolve(), tb_dir, xml_files[0], stop, on_cancel=stop.set
        )


async def _tail(stream: asyncio.StreamReader) -> bytes:
    """Read stream to its end and return its last bytes: a design can make Verilator print
    any number of errors."""
    tail = b""
    while chunk := await stream.read(_FEED_CHARS):
        tail = (tail + chunk)[-_ERR_TAIL_BYTES:]
    return tail


def _problems(root: Path, tb_dir: Path, xml_file: Path, stop: threading.Event) -> list[str]:
    """What is unsafe in the parsed design, and in the text of every file the parse read."""
    if xml_file.stat().st_size > MAX_XML_BYTES:
        return [("The design is too large to check: Verilator's description of it is over "
                 f"{MAX_XML_BYTES // 2**20} MiB.")]
    try:
        with xml_file.open(encoding="utf-8", errors="replace") as xml:
            problems, read = problems_in_xml(xml, stop)
    except ET.ParseError as exc:
        return [f"Verilator's description of the design cannot be read ({exc}), so it was not run."]
    left = MAX_DESIGN_BYTES
    # By path: one file can be read under several names (a source, and an `include of it).
    for path, name in {(tb_dir / name).resolve(): name for name in read}.items():
        if stop.is_set():
            raise InterruptedError
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            if not _trusted_library(path):
                problems.append(f"The design reads a file outside the workspace: {name}")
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
            check_hdl_source(rel, source.decode("utf-8", errors="replace"))
        except PolicyError as exc:
            problems.append(str(exc))
    return problems
