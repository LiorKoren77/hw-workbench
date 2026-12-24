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
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath

from app.agent.policy import PolicyError, check_hdl_source
from app.services.sandbox import kill_process_group, spawn_contained, without_network

PARSE_TIMEOUT_S = 60.0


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


def problems_in_xml(xml_text: str) -> tuple[list[str], list[str]]:
    """Return (problems, files the parse read) for Verilator --xml-only output."""
    root = ET.fromstring(xml_text)
    files = {f.get("id"): f.get("filename", "?") for f in root.iter("file")}

    def where(node: ET.Element) -> str:
        loc = (node.get("loc") or "").split(",")
        if len(loc) >= 2:
            return f"{files.get(loc[0], '?')}:{loc[1]}"
        return "?"

    problems: list[str] = []
    for node in root.iter():
        tag = node.tag
        if tag in _FORBIDDEN:
            problems.append(f"{where(node)}: {_FORBIDDEN[tag]}")
        elif tag in _FILE_NODES or tag == "dumpctl":
            first = next(iter(node), None)
            text = _const_text(first.get("name", "")) if first is not None and first.tag == "const" else None
            if tag == "dumpctl":
                # $dumpfile("name") and $dumpvars(0, top) share this node: only a text
                # argument is a file name; a non-constant one was refused by the source check.
                if _looks_like_text(text) and not _safe_relative(text):
                    problems.append(f"{where(node)}: $dumpfile outside the workspace ({text!r})")
            elif text is None or not _safe_relative(text):
                shown = repr(text) if text is not None else "not a constant"
                problems.append(f"{where(node)}: {_FILE_NODES[tag]} file name must be a relative path inside the workspace ({shown})")
    read = sorted({name for name in files.values() if not name.startswith("<")})
    return list(dict.fromkeys(problems)), read


async def check_design(
    workspace: Path, tb_dir: Path, sources: list[Path], lib_dirs: list[Path] | None = None
) -> list[str]:
    """Parse sources the way the testbench build does (same directory, same language
    flags, same ``-y`` library directories, assertions on) and return what makes the
    design unsafe to run; [] means it may run. A module found in a library directory is
    read like any other file: outside the workspace, it must be a trusted library file.
    No sources is a problem too: there is nothing to check, so nothing to run."""
    if not sources:
        return ["No RTL source files (*.sv or *.v in rtl/, *.v in rtl_gen/)"]
    with tempfile.TemporaryDirectory(prefix="hdl-guard-") as mdir:
        libs = [arg for d in lib_dirs or [] for arg in ("-y", str(d))]
        cmd = [
            "verilator", "--xml-only", "--sv", "--timing",
            # Without these two the parse drops assertions and covers, with any $system in
            # them, that the build compiles (a cover needs both). Always on: a run without
            # coverage only compiles less than what is checked here.
            "--assert", "--coverage",
            "-Wno-fatal", "-Wno-lint", "-Wno-style",
            "--Mdir", mdir, *libs, *[str(p) for p in sources],
        ]
        proc = await spawn_contained(
            without_network(cmd),
            cwd=str(tb_dir),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), PARSE_TIMEOUT_S)
        except TimeoutError:
            await kill_process_group(proc)
            return [f"Verilator did not finish parsing the design within {PARSE_TIMEOUT_S:.0f}s."]
        xml_files = list(Path(mdir).glob("*.xml"))
        if proc.returncode != 0 or not xml_files:
            tail = "\n".join(err.decode(errors="replace").strip().splitlines()[-8:])
            return [f"The design does not parse, so it was not run:\n{tail}"]
        problems, read = problems_in_xml(xml_files[0].read_text(encoding="utf-8", errors="replace"))

    root = workspace.resolve()
    for name in read:
        path = (tb_dir / name).resolve()
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            if not _trusted_library(path):
                problems.append(f"The design reads a file outside the workspace: {name}")
            continue
        try:
            check_hdl_source(rel, path.read_text(encoding="utf-8", errors="replace"))
        except PolicyError as exc:
            problems.append(str(exc))
        except OSError:
            pass
    return problems
