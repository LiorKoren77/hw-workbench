"""make gets cocotb's answers from the server, without starting Python for each of them."""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from app.services import cocotb_answers
from app.services.cocotb_answers import known_answers, write_programs
from tests.test_bsc_compile import needs_cocotb


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """A cocotb-config and its Python that note what they are asked."""
    monkeypatch.setattr(cocotb_answers, "_known", {})
    (tmp_path / "real").mkdir()
    (tmp_path / "it's a $HOME").mkdir()
    log, config, python = tmp_path / "log", tmp_path / "real/cocotb-config", tmp_path / "real/python"
    log.write_text("")
    config.write_text(f'#!/bin/sh\necho "config $*" >> {log}\necho {python}\n')
    python.write_text(f'#!/bin/sh\necho "python $*" >> {log}\ncase "$*" in *--share) echo "{tmp_path}/it\'s a \\$HOME";; '
                      f'*--makefiles|*--libpython) echo {tmp_path};; *check*) echo "$# $PWD"; exit 3;; '
                      '*) echo "/of $*";; esac\n')
    config.chmod(0o755)
    python.chmod(0o755)
    return {"PATH": f"{config.parent}{os.pathsep}{os.defpath}"}, log, config, python


def _asked(log: Path) -> list[str]:
    asked = log.read_text().splitlines()
    log.write_text("")
    return asked


def test_the_programs_answer_as_the_real_ones_and_ask_them_once(fake, tmp_path):
    env, log, _, python = fake
    answers = asyncio.run(known_answers(env))
    assert len(_asked(log)) == 8
    assert asyncio.run(known_answers(env)) is answers and _asked(log) == []

    stand_in = write_programs(answers, tmp_path / "bin")
    config = tmp_path / "bin/cocotb-config"

    def say(*cmd):
        return subprocess.run(cmd, capture_output=True, text=True, cwd=tmp_path, env=env, check=True).stdout

    assert say(config, "--python-bin") == "/of -m cocotb_tools.config --python-bin\n"
    assert say(stand_in, "-m", "cocotb_tools.config", "--share") == say(config, "--share") == f"{tmp_path}/it's a $HOME\n"
    assert say(stand_in, "-c", "from platform import architecture; print(architecture()[0])").startswith("/of -c")
    assert _asked(log) == []
    # Anything else goes to the real one, with its arguments, directory and exit code.
    got = subprocess.run([stand_in, "-m", "check", "two words"], capture_output=True, text=True, cwd=tmp_path, check=False)
    assert (got.returncode, got.stdout) == (3, f"3 {tmp_path}\n")
    assert say(config, "--version") == f"{python}\n"
    assert _asked(log) == ["python -m check two words", "config --version"]
    # The same words in other arguments are no question.
    for other in (("-m cocotb_tools.config", "--share"), ("-m", "cocotb_tools.config --share", ""),
                  ("-c from", "platform import architecture; print(architecture()[0])")):
        assert say(stand_in, *other) and _asked(log) == [f"python {' '.join(other)}"]


def test_cocotb_is_asked_again_after_it_is_installed_again(fake):
    env, log, config, _ = fake
    asyncio.run(known_answers(env))
    os.utime(config, (1, 1))
    asyncio.run(known_answers(env))
    assert len(_asked(log)) == 16
    share, elsewhere = config.parent.parent / "it's a $HOME", config.parent / "elsewhere"
    share.rename(elsewhere)  # what they name is gone: make finds out what is wrong
    assert asyncio.run(known_answers(env)) is None and len(_asked(log)) == 8
    elsewhere.rename(share)
    assert asyncio.run(known_answers(env)) is asyncio.run(known_answers(env)) is not None
    assert len(_asked(log)) == 8


@pytest.mark.parametrize("says", ["exit 1", "echo", "printf 'a\\nb\\n'", "printf '\\377'", "kill $$"])
def test_no_answer_is_not_remembered(fake, says):
    """make then asks cocotb itself, and shows what is wrong."""
    env, _, config, python = fake
    working = python.read_text()
    python.write_text(f"#!/bin/sh\n{says}\n")
    assert asyncio.run(known_answers(env)) is None
    python.write_text(working)
    assert asyncio.run(known_answers(env)) is not None
    config.unlink()
    assert asyncio.run(known_answers({"PATH": str(config.parent)})) is None


@pytest.mark.parametrize("how", ["cancelled", "too slow", "one fails"])
def test_nothing_goes_on_after_the_questions_end(fake, tmp_path, monkeypatch, how):
    env, _, _, python = fake
    python.write_text(f"""#!/bin/sh
case "$*" in *--share) [ '{how}' = 'one fails' ] && sleep 0.3 && exit 1;; esac
sleep 60 & echo $! >> {tmp_path}/started; wait
""")
    if how == "too slow":
        monkeypatch.setattr(cocotb_answers, "_TIMEOUT_S", 0.5)

    async def scenario():
        asking = asyncio.create_task(known_answers(env))
        if how == "cancelled":
            await asyncio.sleep(0.5)
            asking.cancel()
        return (await asyncio.wait_for(asyncio.gather(asking, return_exceptions=True), 20))[0]

    ended = asyncio.run(scenario())
    assert isinstance(ended, asyncio.CancelledError) if how == "cancelled" else ended is None
    started = [int(pid) for pid in (tmp_path / "started").read_text().split()]
    assert len(started) == (6 if how == "one fails" else 7)
    for pid in started:
        state = Path(f"/proc/{pid}/stat")
        assert not state.exists() or state.read_text().split()[2] == "Z", pid


def test_a_relative_path_is_not_remembered(fake, tmp_path, monkeypatch):
    env, log, config, _ = fake
    monkeypatch.chdir(tmp_path)
    assert asyncio.run(known_answers({"PATH": f"real{os.pathsep}{os.defpath}"})) is None
    config.write_text("#!/bin/sh\necho python3\n")
    assert asyncio.run(known_answers(env)) is None and _asked(log) == []


@needs_cocotb
def test_make_does_the_same_with_them_and_starts_no_python_to_read_the_makefiles(tmp_path):
    from app.adapters.verilator_sim import VerilatorSimAdapter
    from app.services.testbench import Stage

    env = VerilatorSimAdapter._env(Stage(tmp_path))
    answers = asyncio.run(known_answers(env))
    assert answers is not None
    (tmp_path / "tmp").mkdir()
    (tmp_path / "sim_build").mkdir()
    (tmp_path / "sim_build/Vtop").write_text("")
    (tmp_path / "top.sv").write_text("module top; endmodule")
    (tmp_path / "Makefile").write_text("TOPLEVEL = top\nMODULE = test_top\nVERILOG_SOURCES = top.sv\n"
                                       "include $(shell cocotb-config --makefiles)/Makefile.sim\n"
                                       "$(info $(GPI_USERS) $(PYGPI_PYTHON_BIN) $(PYTHON_ARCH) $(COCOTB_MAKEFILES_DIR))\n")
    # Whatever they pass on would be noted.
    noting = tmp_path / "noting"
    noting.write_text(f'#!/bin/sh\necho "$*" >> {tmp_path}/passed_on\nexec {answers.python} "$@"\n')
    noting.chmod(0o755)
    program = write_programs(cocotb_answers.Answers(str(noting), str(noting), answers.config_says, answers.python_says),
                             tmp_path / "bin")

    def plan(env, *more):
        """What make would do to build, and to run what was built."""
        return "".join(subprocess.run(["make", "-n", "SIM=verilator", *more, *step], cwd=tmp_path, env=env,
                                      capture_output=True, text=True, check=True).stdout
                       for step in (["sim_build/Vtop.mk"], ["-o", "sim_build/Vtop"]))

    asked = plan(env)
    told = plan(env | {"PATH": f"{program.parent}{os.pathsep}{env['PATH']}"}, f"PYTHON_BIN={program}")
    assert "-lcocotbvpi_verilator" in told and "COCOTB_TOPLEVEL=top" in told and "check_results" in told
    assert told.replace(str(program), answers.python) == asked
    assert not (tmp_path / "passed_on").exists()
