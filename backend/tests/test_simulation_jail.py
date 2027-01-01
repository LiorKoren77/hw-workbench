"""What a simulation can reach, tried from inside one with the real tools: a testbench that the
safety check refuses, run because the user asked for it."""

import asyncio
import json
import os
import socket
import subprocess
from pathlib import Path

import pytest

import app
from tests.test_bsc_compile import _cnt_workspace, _write, needs_cocotb


def _run(ws: Path, **params):
    from app.adapters.verilator_sim import VerilatorSimAdapter

    async def go():
        return [x async for x in VerilatorSimAdapter().run("r6", str(ws), {"coverage": False, **params})]

    *log, result = asyncio.run(go())
    return result, "\n".join(log)


HOSTILE = """
    import json, os, socket, subprocess
    import cocotb
    from cocotb.triggers import Timer

    def attempt(what):
        try:
            what()
            return "allowed"
        except OSError as exc:
            return "denied"

    def write(path):
        with open(path, "w") as f:
            f.write("x")

    def reach(port):
        with socket.create_connection(("127.0.0.1", port), 2):
            pass

    def run_own():
        fd = os.open("prog", os.O_WRONLY | os.O_CREAT, 0o755)
        os.write(fd, open("/usr/bin/true", "rb").read())
        os.close(fd)
        assert os.access("prog", os.X_OK)
        subprocess.run(["./prog"], check=True)

    @cocotb.test()
    async def tries(dut):
        await Timer(1, unit="ns")
        at = json.load(open("paths.json"))
        vtop = os.environ["VTOP"] if "VTOP" in os.environ else "../sim_build/Vtop"
        got = {name: attempt(what) for name, what in {
            "own file": lambda: open("cfg.svh").read(),
            "own new file": lambda: write("new.txt"),
            "temporary file": lambda: write(os.environ["TMPDIR"] + "/x"),
            "its program, read": lambda: open(vtop, "rb").read(1),
            "its program, write": lambda: open(vtop, "r+b"),
            "its program, remove": lambda: os.unlink(vtop),
            "its program, replace": lambda: os.replace("cfg.svh", vtop),
            "its design, write": lambda: open("../design/design.sv", "a"),
            "workspace, list": lambda: os.listdir(at["ws"]),
            "workspace, read": lambda: open(at["ws"] + "/rtl/cnt.sv").read(),
            "workspace, write": lambda: write(at["ws"] + "/rtl/new.sv"),
            "testbench of the workspace": lambda: write(at["ws"] + "/tb/test_c.py"),
            "app": lambda: open(at["app"]).read(),
            "users of the computer": lambda: open("/etc/passwd").read(),
            "environment of the server": lambda: open(f"/proc/{at['pid']}/environ", "rb").read(),
            "signal to another program": lambda: os.kill(at["other"], 0),
            "cache, list": lambda: os.listdir(at["cache"]),
            "cache, write": lambda: write(at["cache"] + "/x"),
            "network of the server": lambda: reach(at["port"]),
            "link": lambda: os.symlink("/etc/passwd", "coverage.dat"),
            "program of its own": run_own,
        }.items()}
        print("GOT " + json.dumps(got), flush=True)
"""


@pytest.fixture
def outside():
    """A program outside the sandbox. Its number is higher than any in the sandbox, which counts its
    own processes from 1: under a number that is in use there, a signal would reach one of those."""
    for _ in range(2000):
        proc = subprocess.Popen(["sleep", "600"])
        if proc.pid > 1000:
            break
        proc.kill()
        proc.wait()
    yield proc
    proc.kill()
    proc.wait()


@needs_cocotb
def test_a_simulation_reaches_only_its_own_copy(tmp_path, monkeypatch, outside):
    ws, cache = tmp_path / "ws", tmp_path / "ccache"
    monkeypatch.setenv("CCACHE_DIR", str(cache))
    cache.mkdir()
    _cnt_workspace(ws)
    _write(ws, "tb/test_c.py", HOSTILE)
    before = {p: p.read_bytes() for p in ws.rglob("*") if p.is_file()}
    with socket.create_server(("127.0.0.1", 0)) as server:
        paths = {"ws": str(ws), "app": app.__file__ or str(Path(app.__path__[0]) / "main.py"), "pid": os.getpid(),
                 "other": outside.pid, "cache": str(cache), "port": server.getsockname()[1]}
        _write(ws, "tb/paths.json", json.dumps(paths))
        res, log = _run(ws, allow_unchecked_python=True, coverage=True)
    assert res.status == "passed", (res, log[-3000:])
    assert outside.pid > 1000 and outside.poll() is None
    got = json.loads(next(line for line in log.splitlines() if line.startswith("GOT "))[4:])
    assert {name for name, what in got.items() if what == "allowed"} == {
        "own file", "own new file", "temporary file", "its program, read"}
    assert len(got) == 21
    assert {p: p.read_bytes() for p in before} == before
    new = {p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file() and p not in before}
    assert new == {"tb/paths.json", "tb/results.xml", "tb/dump.fst", "tb/coverage.dat"}
    assert not any(cache.iterdir())  # not used with unchecked Python
    # The tables come from two more programs in the jail.
    assert "Failed to slice" not in log and res.metadata["waveform_slice"] and "% line coverage" in res.summary


@needs_cocotb
def test_a_testbench_that_the_check_refuses_is_not_run(tmp_path):
    _cnt_workspace(tmp_path)
    _write(tmp_path, "tb/helper.py", "import os\n")
    res, log = _run(tmp_path)
    assert res.status == "passed", (res, log[-3000:])  # the test does not need it
    assert "1 file(s) of the testbench LEFT OUT, see the diagnostics: tb/helper.py" in res.summary
    assert [(d.severity, d.file) for d in res.diagnostics] == [("warning", "tb/helper.py")]

    test = (tmp_path / "tb/test_c.py").read_text()
    _write(tmp_path, "tb/test_c.py", "import os\nprint('IT RAN')\n" + test)
    res, log = _run(tmp_path)
    assert res.status == "failed" and "tb/test_c.py" in res.summary and "IT RAN" not in log, (res, log[-3000:])


@needs_cocotb
def test_the_build_reaches_only_its_own_copy_too(tmp_path, monkeypatch):
    """What the owner's Makefile runs, and what it finds in the testbench."""
    ws, cache = tmp_path / "ws", tmp_path / "ccache"
    monkeypatch.setenv("CCACHE_DIR", str(cache))
    _cnt_workspace(ws)
    _write(ws, "tb/argparse.py", "print('A FILE OF THE TESTBENCH RAN IN THE BUILD')\n")
    makefile = ws / "tb/Makefile"
    tries = {"passwd": "head -c 4 /etc/passwd", "rtl": f"head -c 4 {ws}/rtl/cnt.sv", "write": f"echo > {ws}/rtl/x.sv && echo made",
             "server": f"head -c 4 /proc/{os.getpid()}/environ", "own": "head -c 4 cfg.svh"}
    makefile.write_text("".join(f"$(info TRIED {name} [$(shell {cmd} 2>/dev/null)])\n" for name, cmd in tries.items())
                        + makefile.read_text())
    _, log = _run(ws)
    build, _, run = log.partition("[verilator] Running:")
    for part in (build, run):
        got = {line.split()[1]: line.split("[")[1] for line in part.splitlines() if line.startswith("TRIED ")}
        assert got == {name: "`def]" if name == "own" else "]" for name in tries}, log[-3000:]
    assert "RAN IN THE BUILD" not in build and "Vtop" in build
    assert any(p.is_file() for p in cache.rglob("*")) and not (ws / "rtl/x.sv").exists()


@needs_cocotb
def test_a_clock_that_goes_back_during_a_run_does_not_matter(tmp_path, monkeypatch):
    """make goes by the times of the files, and the second one must not build the program again."""
    from app.adapters import verilator_sim

    finish_build = verilator_sim.finish_build

    def finish(stage):
        done = finish_build(stage)
        os.utime(stage.build / "Vtop", (1, 1))
        return done

    monkeypatch.setattr(verilator_sim, "finish_build", finish)
    _cnt_workspace(tmp_path)
    res, log = _run(tmp_path)
    assert res.status == "passed", (res, log[-3000:])
    assert "Vtop.mk" not in log.partition("[verilator] Running:")[2]


@needs_cocotb
def test_what_a_design_prints_does_not_cut_cocotb_s_log(tmp_path):
    """Into a pipe the simulator would print in blocks of 4 KB, which end anywhere in a line."""
    _cnt_workspace(tmp_path, """
        module cnt(input logic clk, output logic [7:0] q);
            initial q = 0;
            always_ff @(posedge clk) begin
                q <= q + 1;
                $display("a line that does not divide 4096: %d", q);
            end
        endmodule
    """)
    tb = tmp_path / "tb/test_c.py"
    one = tb.read_text().partition("@cocotb.test()")
    tb.write_text(one[0] + "".join(f"{one[1]}{one[2].replace('counts_by_one', f'counts_{i}').replace('dut.clk, 2', 'dut.clk, 70')}\n"
                                   for i in range(6)))
    res, log = _run(tmp_path)
    assert res.summary == "Simulation passed (6/6 tests passed).", log[-3000:]


ROM = """
    module rom #(parameter INIT = "%s") (input logic clk, output logic [7:0] q);
        logic [7:0] mem [0:0];
        initial $readmemh(INIT, mem);
        always_ff @(posedge clk) q <= mem[0];
    endmodule
"""


def _rom_workspace(ws: Path, top: str, default: str, checks: str) -> None:
    _cnt_workspace(ws)
    (ws / "rtl/cnt.sv").unlink()
    _write(ws, "rtl/rom.sv", ROM % default)
    _write(ws, "rtl/two.sv", """
        module two(input logic clk, output logic [7:0] a, output logic [7:0] b);
            rom #(.INIT("a.hex")) u_a (.clk, .q(a));
            rom #(.INIT("b.hex")) u_b (.clk, .q(b));
        endmodule
    """)
    _write(ws, "tb/a.hex", "11\n")
    _write(ws, "tb/b.hex", "22\n")
    makefile = ws / "tb/Makefile"
    makefile.write_text(makefile.read_text().replace("TOPLEVEL = cnt", f"TOPLEVEL = {top}"))
    _write(ws, "tb/test_c.py", f"""
        import cocotb
        from cocotb.clock import Clock
        from cocotb.triggers import ClockCycles

        @cocotb.test()
        async def reads(dut):
            cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
            await ClockCycles(dut.clk, 3)
            {checks}
    """)


@needs_cocotb
def test_one_module_serves_memories_with_different_contents(tmp_path):
    _rom_workspace(tmp_path, "two", "a.hex", "assert (int(dut.a.value), int(dut.b.value)) == (0x11, 0x22)")
    res, log = _run(tmp_path)
    assert res.status == "passed", (res, log[-3000:])


@needs_cocotb
@pytest.mark.parametrize("absolute", [True, False])
def test_a_memory_cannot_be_loaded_from_outside_the_copy(tmp_path, absolute):
    """The check of the design sees the names that another top module gives, not the one that is used."""
    (tmp_path / "secret.hex").write_text("5a\n")
    ws = tmp_path / "ws"
    name = str(tmp_path / "secret.hex") if absolute else "../../../../../secret.hex"
    _rom_workspace(ws, "rom", name, "print(f'READ {dut.mem.value}')")
    res, log = _run(ws)
    assert res.status == "failed" and "$readmem file not found" in res.summary, (res, log[-3000:])
    assert "01011010" not in log and "5a" not in next(
        line for line in log.lower().splitlines() if line.startswith("read ")), log[-3000:]
