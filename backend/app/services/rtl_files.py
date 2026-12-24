"""Which files are the design. verilator_lint, the check before a simulation (hdl_guard) and
the simulation itself must read the same ones, or each of them is about another design."""

import os
from pathlib import Path


def verilog_files(directory: Path) -> list[Path]:
    """The .sv files under directory and then the .v files, in the order they are compiled,
    which is that of make's $(sort). Not the hidden ones, and none through a link to a
    directory, but directory itself can be one."""
    directory = directory.resolve()
    found = [p for p in directory.rglob("*") if p.suffix in {".sv", ".v"}
             and not any(part.startswith(".") for part in p.relative_to(directory).parts)]
    return sorted(found, key=lambda p: (p.suffix, p.as_posix()))


def project_of(workspace: Path, directories: list[str]) -> Path:
    """The directory of the rtl/ that these (as the caller named them: an rtl/ can be a link)
    are under, as a testbench's directory is next to it; the workspace if they are not all
    under one."""
    common = Path(os.path.commonpath([os.path.normpath(workspace / d) for d in directories]))
    under = common.relative_to(workspace).parts if common.is_relative_to(workspace) else ()
    return workspace.joinpath(*under[:under.index("rtl")]) if "rtl" in under else workspace


def include_dirs(workspace: Path, project: Path) -> list[Path]:
    """Where an `include in the RTL is searched first: `include "cfg.svh" in rtl/, and
    `include "rtl/cfg.svh" from project, the directory of rtl/ and tb/. After these, Verilator
    looks in its current directory, which is another one for each tool. Only directories of the
    workspace, also after a link: an error message can print a line of an included file."""
    return [d for d in ((project / "rtl").resolve(), project) if d.is_dir() and d.is_relative_to(workspace)]
