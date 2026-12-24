"""The directories of one simulation: a private copy of the testbench, and what is built.

A simulation runs code that others wrote, so it gets a new directory under ``build/sim`` and,
under Landlock (``landlock_exec``), nothing else: not the workspace, the app or another run.

- ``tb`` is a copy of the testbench's directory. The build and the simulation start there and
  may write there. A Python file is copied only if it passes the check that a file of the agent
  passes when it is written (``policy.check_python_source``), whoever wrote it and whenever.
- ``design`` has the text of the design, which ``hdl_guard`` checked, and files of the server. The
  build and the simulation can only read and run them.
- ``sim_build`` is written by the build. The simulation can read and run what is there, not
  change it, and it cannot run anything that it wrote itself.

What is left of a run in the workspace is moved there by the server (publish).
"""

import contextlib
import importlib.machinery
import itertools
import os
import re
import stat
import threading
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from app.agent.policy import PolicyError, check_python_source
from app.services.tool_jail import (
    TooLarge,
    copy_beneath,
    open_parent_beneath,
    read_beneath,
)

BUILD_DIR = "build/sim"
SUBDIRS = ("tb", "design", "sim_build", "tmp")
# Where the build of a testbench used to be, and where it is after a run by hand.
SIM_BUILD = "sim_build"

MAX_FILES = 2000
MAX_BYTES = 256 * 1024 * 1024
MAX_PYTHON_BYTES = 1024 * 1024  # of one file, and of all together: the check takes seconds for it
# What a simulation writes, so an earlier one's is not copied.
_OUTPUT_RE = re.compile(r"results\.xml|coverage\.(?:dat|info)|.+\.(?:fst|vcd|fst\.hier)", re.DOTALL)
# What is kept of a run. It goes into logs, results and the workspace, so only with a plain name.
_KEPT_RE = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.+-]*/)*(?:coverage\.dat|[A-Za-z0-9_][A-Za-z0-9_.+-]*\.(?:fst|vcd))")
MAX_WAVES = 8
MAX_WALKED = 20_000  # files and directories that are looked at to find them
_COMPILED_PYTHON = tuple(s for s in importlib.machinery.all_suffixes() if s != ".py")


class TestbenchError(Exception):
    """The testbench cannot be copied."""

    __test__ = False  # not a test, whatever pytest thinks of its name


@dataclass(frozen=True)
class Stage:
    run_dir: Path

    @property
    def tb(self) -> Path:
        return self.run_dir / "tb"

    @property
    def design(self) -> Path:
        return self.run_dir / "design"

    @property
    def programs(self) -> Path:
        """For cocotb_answers; made only if it has some."""
        return self.design / "bin"

    @property
    def build(self) -> Path:
        return self.run_dir / "sim_build"

    @property
    def tmp(self) -> Path:
        return self.run_dir / "tmp"


@dataclass
class Copied:
    files: int = 0
    # The path in the workspace of each file that is not in the copy, and why.
    left_out: dict[str, str] = field(default_factory=dict)


@dataclass
class Outputs:
    coverage: Path | None = None
    waves: list[Path] = field(default_factory=list)  # .fst before .vcd
    not_kept: int = 0


def _shown(path: str) -> str:
    """path for a log or a result: some file names are not text, or have a line end in them."""
    return path if path.isprintable() else ascii(path)


def copy_testbench(root: Path, rel: str, into: Path, unchecked_python: bool = False,
                   stop: threading.Event | None = None) -> Copied:
    """Copy the directory root/rel to into, without hidden files, outputs of a run and compiled
    Python. unchecked_python: also take Python that the check refuses. Raises TestbenchError if
    it is too large. Setting stop ends it with an InterruptedError."""
    copied = Copied()
    top = root / rel
    left, python_left = MAX_BYTES, MAX_PYTHON_BYTES
    for here, dirs, names in os.walk(top):  # which does not follow links
        inside = Path(here).relative_to(top)
        for name in sorted(dirs):
            if name.startswith(".") or name in ("__pycache__", SIM_BUILD):
                dirs.remove(name)
            elif (Path(here) / name).is_symlink():
                dirs.remove(name)
                copied.left_out[_shown(f"{rel}/{inside / name}")] = "a link to a directory"
        dirs.sort()
        (into / inside).mkdir(exist_ok=True)
        for name in sorted(names):
            if stop is not None and stop.is_set():
                raise InterruptedError
            if name.startswith(".") or _OUTPUT_RE.fullmatch(name):
                continue
            shown = _shown(f"{rel}/{inside / name}")
            linked = (Path(here) / name).is_symlink()
            source = (Path(here) / name).resolve() if linked else Path(here) / name
            if not source.is_relative_to(root):
                copied.left_out[shown] = "a link to outside the workspace"
                continue
            real = source.relative_to(root).parts
            if linked and (real[0] == "build" or any(p.startswith(".") for p in real)):
                copied.left_out[shown] = "a link to a hidden file, or to a file of another run"
                continue
            if copied.files >= MAX_FILES:
                raise TestbenchError(f"{rel}/ has more than {MAX_FILES} files.")
            from_root = source.relative_to(root).as_posix()
            check = name.endswith(".py") and not unchecked_python
            if name.endswith(_COMPILED_PYTHON) and not unchecked_python:
                copied.left_out[shown] = "compiled Python, which cannot be checked"
                continue
            try:
                if check:
                    data = read_beneath(root, from_root, min(python_left, left))
                    python_left -= len(data)
                    left -= len(data)
                    if why := _refusal(shown, data):
                        copied.left_out[shown] = why
                        continue
                    (into / inside / name).write_bytes(data)
                else:
                    left -= copy_beneath(root, from_root, into / inside / name, left)
            except TooLarge as exc:
                what, limit = ("Python files", MAX_PYTHON_BYTES) if check and python_left <= left else ("files", MAX_BYTES)
                raise TestbenchError(f"The {what} in {rel}/ have more than {limit // 2**20} MiB in all.") from exc
            except ValueError as exc:
                copied.left_out[shown] = str(exc)
                continue
            copied.files += 1
    return copied


def _refusal(shown: str, data: bytes) -> str:
    """Why this Python file may not run, or ""."""
    try:
        check_python_source(shown, data.decode("utf-8"))
    except UnicodeDecodeError:
        return "not UTF-8 text"
    except PolicyError as exc:
        return str(exc).removeprefix(f"{shown}: ")
    return ""


def finish_build(stage: Stage) -> bool:
    """Make the simulation that was built a program: in the jail, chmod does nothing. False if
    there is none."""
    try:
        fd = os.open(stage.build / "Vtop", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        os.fchmod(fd, 0o700)
        return True
    finally:
        os.close(fd)


def clear_outputs(root: Path, rel: str) -> None:
    """Remove what an earlier run left in the testbench's directory, so that nobody takes it for
    the result of this one. Links are removed, not followed."""
    top = root / rel
    for here, dirs, names in os.walk(top):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != SIM_BUILD]
        for name in names:
            if _OUTPUT_RE.fullmatch(name):
                (Path(here) / name).unlink(missing_ok=True)


def outputs(stage: Stage) -> Outputs:
    """The coverage and the waveforms that the simulation wrote; of several, those in the testbench's
    own directory first. It can have written anything, so the search has an end, also within one
    directory."""
    found: list[Path] = []
    strange = 0
    for entry in itertools.islice(_entries(stage.tb), MAX_WALKED):
        if entry.name != "coverage.dat" and not entry.name.endswith((".fst", ".vcd")):
            continue
        path = Path(entry.path)
        if entry.is_file(follow_symlinks=False) and _KEPT_RE.fullmatch(path.relative_to(stage.tb).as_posix()):
            found.append(path)
        elif not entry.is_dir(follow_symlinks=False):
            strange += 1
    found.sort(key=lambda p: (p.suffix == ".vcd", len(p.parts), p.as_posix()))
    waves = [p for p in found if p.name != "coverage.dat"]
    usual = stage.tb / "coverage.dat"  # found among any number of other files
    if usual.is_symlink() or not usual.is_file():
        usual = next((p for p in found if p.name == "coverage.dat"), None)
    return Outputs(usual, waves[:MAX_WAVES], strange + len(waves[MAX_WAVES:]))


def _entries(top: Path) -> Iterator[os.DirEntry]:
    """What is in top, one entry at a time and without the directories, the nearest first. Links are
    not followed, and a directory that cannot be read is passed over."""
    left = deque([str(top)])
    while left:
        with contextlib.suppress(OSError), os.scandir(left.popleft()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    left.append(entry.path)
                yield entry


def publish(stage: Stage, source: Path, root: Path, rel: str) -> None:
    """Move a file that the simulation wrote (source, under stage.tb) to root/rel. Only a regular
    file, and through no link on either side. ValueError or OSError if that is not possible."""
    src_fd, name = open_parent_beneath(stage.run_dir, source.relative_to(stage.run_dir).as_posix())
    try:
        info = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"{name}: not a regular file")
        dst_fd, dst_name = open_parent_beneath(root, rel)
        try:
            with contextlib.suppress(FileNotFoundError):
                if not stat.S_ISREG(os.stat(dst_name, dir_fd=dst_fd, follow_symlinks=False).st_mode):
                    raise ValueError(f"{rel}: not a regular file")
            os.replace(name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        finally:
            os.close(dst_fd)
    finally:
        os.close(src_fd)
