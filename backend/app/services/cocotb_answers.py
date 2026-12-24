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
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from app.services.sandbox import process_scope, spawn_contained

_QUESTIONS = ("--makefiles", "--python-bin", "--share", "--lib-dir", "--libpython", "--pygpi-entry-point")
_ARCHITECTURE = "from platform import architecture; print(architecture()[0])"  # as in Makefile.inc
_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class Answers:
    config: str  # the real cocotb-config
    python: str  # the real Python that has cocotb
    config_says: dict[tuple[str, ...], str]  # by the arguments
    python_says: dict[tuple[str, ...], str]

    def usable(self) -> bool:
        """Whether what they name is there: it can be removed later."""
        return all(os.path.exists(path) for path in (
            self.python, *(self.config_says[(question,)] for question in ("--makefiles", "--share", "--libpython"))))


_known: dict[tuple, Answers] = {}  # by cocotb-config, as it was when it was asked


async def known_answers(env: Mapping[str, str]) -> Answers | None:
    """The answers of the cocotb that a tool with env finds. None if there is none or it does not
    answer: then make asks it, and says what is wrong."""
    config = shutil.which("cocotb-config", path=env.get("PATH"))
    if config is None or not os.path.isabs(config):  # a relative one is another in each directory
        return None
    try:
        made = os.stat(config)
        key = (config, made.st_dev, made.st_ino, made.st_size, made.st_mtime_ns, made.st_ctime_ns)
        answers = _known.pop(key, None)
        if answers is None or not answers.usable():
            answers = await _ask_all(config, env)
        if not answers.usable():
            return None
        _known[key] = answers
        return answers
    except (OSError, ValueError, ExceptionGroup):  # OSError: also the time limit
        return None


async def _ask_all(config: str, env: Mapping[str, str]) -> Answers:
    # Not from the directory of the server: Python would take modules from there.
    env = {**env, "PYTHONSAFEPATH": "1"}

    async def ask(*cmd: str) -> str:
        proc = await spawn_contained([*cmd], cwd="/", env=env, stdin=asyncio.subprocess.DEVNULL,
                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        said = (await proc.communicate())[0].decode().removesuffix("\n")
        if proc.returncode != 0 or not said or not said.isprintable():
            raise ValueError(f"{cmd}: exit code {proc.returncode}, {said!r}")
        return said

    # Its own scope: with the first that fails, or a cancel, all of them end.
    async with process_scope(), asyncio.timeout(_TIMEOUT_S):
        python = await ask(config, "--python-bin")
        if not os.path.isabs(python):
            raise ValueError(f"not a full path: {python!r}")
        async with asyncio.TaskGroup() as group:
            says = {q: group.create_task(ask(python, "-m", "cocotb_tools.config", q)) for q in _QUESTIONS}
            architecture = group.create_task(ask(python, "-c", _ARCHITECTURE))
    config_says = {(question,): answer.result() for question, answer in says.items()}
    python_says = {("-m", "cocotb_tools.config", *question): answer for question, answer in config_says.items()}
    return Answers(config, python, config_says, python_says | {("-c", _ARCHITECTURE): architecture.result()})


def write_programs(answers: Answers, directory: Path) -> Path:
    """Make directory with cocotb-config in it, which goes first on make's PATH, and the program
    for make's PYTHON_BIN, whose path is returned."""
    directory.mkdir()
    for name, real, says in (("cocotb-config", answers.config, answers.config_says),
                             ("python-of-cocotb", answers.python, answers.python_says)):
        known = ""
        for asked, answer in says.items():
            same = "".join(f' && [ "${i}" = {shlex.quote(argument)} ]' for i, argument in enumerate(asked, 1))
            known += f"if [ $# = {len(asked)} ]{same}; then printf '%s\\n' {shlex.quote(answer)}; exit; fi\n"
        program = directory / name
        program.write_text(f'#!/bin/sh\n{known}exec {shlex.quote(real)} "$@"\n')
        program.chmod(0o755)
    return program
