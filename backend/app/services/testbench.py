"""The directories of one simulation: a private copy of the testbench, and what is built.

A simulation runs code that others wrote, so it gets a new directory under ``build/sim`` and,
under Landlock (``landlock_exec``), nothing else: not the workspace, the app or another run.

- ``tb`` is a copy of the testbench's directory. The build and the simulation start there and
  may write there. A Python file is copied only if it passes the check that a file of the agent
  passes when it is written (``policy.check_python_source``), whoever wrote it and whenever.
- ``design`` has the text of the design, which ``hdl_guard`` checked.
- ``sim_build`` is written by the build. The simulation can read and run what is there, not
  change it, and it cannot run anything that it wrote itself.

What is left of a run in the workspace is moved there by the server (publish).
"""

import contextlib
import importlib.machinery
import os
import re
import stat
import threading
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
_OUTPUT_RE = re.compile(r"results\.xml|coverage\.(?:dat|info)|.+\.(?:fst|vcd|fst\.hier)")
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
                copied.left_out[f"{rel}/{inside / name}"] = "a link to a directory"
        dirs.sort()
        (into / inside).mkdir(exist_ok=True)
        for name in sorted(names):
            if stop is not None and stop.is_set():
                raise InterruptedError
            if name.startswith(".") or _OUTPUT_RE.fullmatch(name):
                continue
            shown = f"{rel}/{inside / name}"
            source = (Path(here) / name).resolve() if (Path(here) / name).is_symlink() else Path(here) / name
            if not source.is_relative_to(root):
                copied.left_out[shown] = "a link to outside the workspace"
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
                    data = read_beneath(root, from_root, python_left)
                    python_left -= len(data)
                    if why := _refusal(shown, data):
                        copied.left_out[shown] = why
                        continue
                    (into / inside / name).write_bytes(data)
                    left -= len(data)
                else:
                    left -= copy_beneath(root, from_root, into / inside / name, left)
            except TooLarge as exc:
                what, limit = ("Python files", MAX_PYTHON_BYTES) if check else ("files", MAX_BYTES)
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
