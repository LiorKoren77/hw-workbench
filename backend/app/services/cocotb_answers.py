"""What cocotb's Makefiles ask cocotb, answered without starting Python each time.

Whenever make starts, cocotb's Makefiles ask about a dozen times where cocotb's files are, each
time with a new Python: more than 2 s, and a simulation starts make twice. The answers are the
same as long as cocotb is not installed again, so the server asks once (known_answers) and gives
make two small scripts (write_programs) that know them, in place of cocotb-config and of Python.
Any other question, and all that is not a question, goes on to the real program.
"""

import asyncio
import os
import shlex
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_QUESTIONS = ("--makefiles", "--python-bin", "--share", "--lib-dir", "--libpython", "--pygpi-entry-point")
_ARCHITECTURE = "from platform import architecture; print(architecture()[0])"  # as in Makefile.inc
_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class Answers:
    config: str  # the real cocotb-config
    python: str  # the real Python that has cocotb
    config_says: dict[str, str]
    python_says: dict[str, str]


_known: dict[tuple[str, int], Answers] = {}  # by cocotb-config and when it was installed


async def known_answers(env: Mapping[str, str]) -> Answers | None:
    """The answers of the cocotb that a tool with env finds. None if there is none or it does not
    answer: then make asks it, and says what is wrong."""
    config = shutil.which("cocotb-config", path=env.get("PATH"))
    if config is None:
        return None
    try:
        key = config, os.stat(config).st_mtime_ns
        if key not in _known:
            _known[key] = await _ask_all(config, env)
        return _known[key]
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


async def _ask_all(config: str, env: Mapping[str, str]) -> Answers:
    # Not from the directory of the server: Python would take modules from there.
    env = {**env, "PYTHONSAFEPATH": "1"}

    def ask(*cmd: str) -> str:
        said = subprocess.run(cmd, cwd="/", env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=_TIMEOUT_S, check=True).stdout.decode().removesuffix("\n")
        if not said or not said.isprintable():
            raise ValueError(f"{cmd}: {said!r}")
        return said

    python = await asyncio.to_thread(ask, config, "--python-bin")
    *said, architecture = await asyncio.gather(
        *(asyncio.to_thread(ask, python, "-m", "cocotb_tools.config", question) for question in _QUESTIONS),
        asyncio.to_thread(ask, python, "-c", _ARCHITECTURE))
    config_says = dict(zip(_QUESTIONS, said, strict=True))
    python_says = {f"-m cocotb_tools.config {question}": answer for question, answer in config_says.items()}
    return Answers(config, python, config_says, python_says | {f"-c {_ARCHITECTURE}": architecture})


def write_programs(answers: Answers, directory: Path) -> Path:
    """Make directory with cocotb-config in it, which goes first on make's PATH, and the program
    for make's PYTHON_BIN, whose path is returned."""
    directory.mkdir()
    for name, real, says in (("cocotb-config", answers.config, answers.config_says),
                             ("python-of-cocotb", answers.python, answers.python_says)):
        known = "".join(f"{shlex.quote(asked)}) printf '%s\\n' {shlex.quote(answer)}; exit;;\n"
                        for asked, answer in says.items())
        program = directory / name
        program.write_text(f'#!/bin/sh\ncase "$*" in\n{known}esac\nexec {shlex.quote(real)} "$@"\n')
        program.chmod(0o755)
    return program
