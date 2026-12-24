"""PR 6: the seeded equivalence example (workspace/formal/eq_gcd.sv) and the
formal-equivalence skill. The end-to-end tests run bsc and sby for real, in CI inside the
image: bsc's mkGCD against the hand-written gcd_hand passes BMC and the PDR proof, and an
injected bug in gcd_hand fails, with a counterexample."""

import asyncio
import shutil
from pathlib import Path

import pytest

from app.adapters.bsc_compile import BscCompileAdapter
from app.adapters.formal_check import FormalCheckAdapter
from app.adapters.verilator_lint import VerilatorLintAdapter
from app.agent import policy, skills
from app.models import ToolRunResult
from tests.test_bsc_compile import needs_bsc
from tests.test_formal_check import needs_sby

REPO = Path(__file__).resolve().parents[2]
WS = REPO / "workspace"
FILES = ["rtl_gen/mkGCD.v", "formal/gcd_hand.v", "formal/eq_gcd.sv"]


def _run(adapter, ws: Path, params: dict) -> tuple[list, ToolRunResult]:
    async def go():
        return [x async for x in adapter.run("r1", str(ws), params)]

    out = asyncio.run(go())
    return out, [x for x in out if isinstance(x, ToolRunResult)][-1]


@pytest.fixture
def gcd_ws(tmp_path):
    """A workspace with the seeded files, and bsc's mkGCD compiled into rtl_gen/."""
    for rel in ("bh/GCD.bs", "formal/gcd_hand.v", "formal/eq_gcd.sv"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(WS / rel, tmp_path / rel)
    _, res = _run(BscCompileAdapter(), tmp_path, {"file": "bh/GCD.bs", "top": "mkGCD"})
    assert res.status == "passed", res
    return tmp_path


# ---------------- the seeded files and the skill, no tools needed ----------------

def test_seeded_files_pass_the_write_check():
    for rel in ("formal/gcd_hand.v", "formal/eq_gcd.sv"):
        policy.check_hdl_source(rel, (WS / rel).read_text())


def test_hand_design_is_not_in_rtl():
    """Everything in rtl/ goes into every sim and the default lint (a second top fails
    -Wall with MULTITOP), so the example's hand-written design stays in formal/."""
    assert not list((WS / "rtl").glob("gcd*"))


def test_miter_wires_the_ports_bsc_generates():
    """The miter's port names match the Verilog bsc generates for bh/GCD.bs (checked
    against the real output in the image by the end-to-end tests)."""
    text = (WS / "formal/eq_gcd.sv").read_text()
    for port in (".CLK(", ".RST_N(", ".start_1(", ".start_2(", ".EN_start(", ".RDY_start(",
                 ".result(", ".RDY_result("):
        assert port in text


def test_skill_is_listed_and_loads():
    index = skills.skills_index()
    assert "`formal-equivalence`" in index
    body = skills.load_skill("formal-equivalence").body
    for needle in ("miter", "assume", "EN_", "RDY_", "bmc", "abc_pdr", "formal/eq_gcd.sv",
                   "counterexample", '"cover"', "_mutant.v"):
        assert needle in body, needle


# ---------------- end to end, with the real bsc and sby ----------------

@needs_bsc
@needs_sby
def test_bsc_gcd_equals_the_hand_written_one(gcd_ws):
    # The skill's order: a short BMC search, then the PDR proof (each ~1 s here).
    _, bmc = _run(FormalCheckAdapter(), gcd_ws, {"files": FILES, "top": "eq_gcd", "mode": "bmc", "depth": 6})
    assert bmc.status == "passed", bmc
    assert bmc.metadata["result"] == "PASS"
    assert "3 assertion(s), under 1 assumption(s) (" in bmc.summary

    _, proof = _run(FormalCheckAdapter(), gcd_ws,
                    {"files": FILES, "top": "eq_gcd", "mode": "prove", "engine": "abc_pdr"})
    assert proof.status == "passed", proof
    assert proof.metadata["result"] == "PASS"
    assert "contradiction only in the first 20 step(s)" in proof.summary

    # The same miter with bsc's result on too narrow a wire would compare only its low byte.
    miter = gcd_ws / "formal/eq_gcd.sv"
    text = miter.read_text()
    assert text.count("wire [15:0] bsv_result;") == 1
    miter.write_text(text.replace("wire [15:0] bsv_result;", "wire [7:0] bsv_result;"))
    _, narrow = _run(FormalCheckAdapter(), gcd_ws,
                     {"files": FILES, "top": "eq_gcd", "mode": "prove", "engine": "abc_pdr"})
    assert narrow.status == "failed" and "eq_gcd.bsv.result has 8 bit(s), the port 16" in narrow.summary, narrow


@needs_bsc
@needs_sby
def test_bsc_gcd_injected_bug_is_found(gcd_ws):
    hand = gcd_ws / "formal/gcd_hand.v"
    text = hand.read_text()
    assert text.count("if (x > y) begin") == 1
    # x == y now swaps (a no-op) instead of subtracting: equal inputs never finish.
    hand.write_text(text.replace("if (x > y) begin", "if (x >= y) begin"))

    params = {"files": FILES, "top": "eq_gcd", "mode": "bmc", "depth": 6,
              "trace_signals": ["bsv.y", "hand.y"]}
    _, res = _run(FormalCheckAdapter(), gcd_ws, params)
    assert res.status == "failed", res
    assert res.metadata["result"] == "FAIL"
    where = [d for d in res.diagnostics if d.severity == "error" and d.file == "formal/eq_gcd.sv"]
    assert where, res.diagnostics
    # Equal inputs never finish in the buggy design: its ready and done (both y == 0) stay
    # low while bsc's go high, so one of those two asserts is the one reported.
    lines = (gcd_ws / "formal/eq_gcd.sv").read_text().splitlines()
    assert any(f"assert ({a})" in lines[d.line - 1] for d in where
               for a in ("hand_ready == bsv_rdy_start", "hand_done == bsv_rdy_result")), where
    table = res.metadata["counterexample"]["table"]
    header = table.splitlines()[0]
    # The internal registers asked for come first, then the miter's own signals.
    assert header.index("bsv.y") < header.index("hand.y") < header.index("hand_done")
    assert "fails" in table and "bsv_rdy_result" in table

    # The PDR proof finds it too.
    _, proof = _run(FormalCheckAdapter(), gcd_ws,
                    {"files": FILES, "top": "eq_gcd", "mode": "prove", "engine": "abc_pdr"})
    assert proof.metadata["result"] == "FAIL", proof


@needs_bsc
@needs_sby
def test_bsc_gcd_miter_is_not_vacuous(gcd_ws):
    _, res = _run(FormalCheckAdapter(), gcd_ws, {"files": FILES, "top": "eq_gcd", "mode": "cover", "depth": 6})
    assert res.status == "passed", res
    assert res.metadata["unreached_covers"] == []


@needs_bsc
@needs_sby
def test_bsc_gcd_vacuous_miter_passes_bmc_but_fails_cover(gcd_ws):
    """Why the skill runs cover: an assume that rules out every call makes BMC pass even
    against a broken design, and only the covers show it."""
    hand = gcd_ws / "formal/gcd_hand.v"
    hand.write_text(hand.read_text().replace("if (x > y) begin", "if (x >= y) begin"))
    miter = gcd_ws / "formal/eq_gcd.sv"
    text = miter.read_text()
    assert text.count("assume (!go || bsv_rdy_start);") == 1
    miter.write_text(text.replace("assume (!go || bsv_rdy_start);", "assume (!go);"))

    _, bmc = _run(FormalCheckAdapter(), gcd_ws, {"files": FILES, "top": "eq_gcd", "mode": "bmc", "depth": 6})
    assert bmc.status == "passed", bmc
    _, cover = _run(FormalCheckAdapter(), gcd_ws, {"files": FILES, "top": "eq_gcd", "mode": "cover", "depth": 6})
    assert cover.status == "failed", cover
    assert len(cover.metadata["unreached_covers"]) == 2, cover.metadata


# ---------------- memories: the skill's own lines, with the real tools ----------------

MEM_BS = """package Mem where
import RegFile

interface Mem =
    write :: Bit 2 -> Bit 8 -> Action
    read :: Bit 2 -> Bit 8

{-# verilog mkMem #-}
mkMem :: Module Mem
mkMem = module
    rf :: RegFile (Bit 2) (Bit 8) <- mkRegFileFull
    interface
        write a d = rf.upd a d
        read a = rf.sub a
"""
MEM_HAND = """module mem_hand(input wire clk, input wire we, input wire [1:0] waddr, input wire [7:0] wdata,
                input wire [1:0] raddr, output wire [7:0] rdata);
    reg [7:0] mem [0:3];
    always @(posedge clk) if (we) mem[waddr] <= wdata;
    assign rdata = mem[raddr];
endmodule
"""
MEM_MITER = """module eq_mem(input wire clk, input wire we, input wire [1:0] waddr, input wire [7:0] wdata,
              input wire [1:0] raddr, input wire [1:0] watch_in);
    reg init = 1'b1;
    always @(posedge clk) init <= 1'b0;
    wire [7:0] a_rdata, b_rdata;
    wire rdy_write, rdy_read;
    mkMem a(.CLK(clk), .RST_N(!init), .write_1(waddr), .write_2(wdata), .EN_write(we), .RDY_write(rdy_write),
            .read_1(raddr), .read(a_rdata), .RDY_read(rdy_read));
    mem_hand b(.clk(clk), .we(we), .waddr(waddr), .wdata(wdata), .raddr(raddr), .rdata(b_rdata));
    always @(*) if (!init) assert (rdy_write && rdy_read);
COMPARE
endmodule
"""


def _skill_lines() -> str:
    return skills.load_skill("formal-equivalence").body.split("```verilog\n")[1].split("```")[0]


@needs_sby
@pytest.mark.parametrize(("delayed", "result"), [(True, "PASS"), (False, "FAIL")])
def test_a_memory_with_a_synchronous_read(tmp_path, delayed, result):
    """Two equal ones, with `hit` as the skill says for data that comes a cycle later."""
    lines = _skill_lines()
    if delayed:
        assert lines.count("if (!init && hit)") == 1
        lines = "reg hit_q = 1'b0;\nalways @(posedge clk) hit_q <= !init && hit;\n" + lines.replace("if (!init && hit)", "if (!init && hit_q)")
    ram = MEM_HAND.replace("output wire", "output reg").replace("assign rdata =", "always @(posedge clk) rdata <=")
    miter = MEM_MITER.replace("COMPARE", lines).replace("RDY_write(rdy_write)", "").split("    wire rdy_write")
    miter = miter[0] + """    ram_a a(.clk(clk), .we(we), .waddr(waddr), .wdata(wdata), .raddr(raddr), .rdata(a_rdata));
    mem_hand b(""" + miter[1].split("mem_hand b(")[1].replace("    always @(*) if (!init) assert (rdy_write && rdy_read);\n", "")
    files = {"ram_a.v": ram.replace("mem_hand", "ram_a"), "ram_b.v": ram, "eq_mem.sv": miter}
    for name, text in files.items():
        policy.check_write(name, text)
        (tmp_path / name).write_text(text)
    _, proof = _run(FormalCheckAdapter(), tmp_path,
                    {"files": list(files), "top": "eq_mem", "mode": "prove", "engine": "abc_pdr"})
    assert proof.metadata["result"] == result, proof


@needs_bsc
@needs_sby
@pytest.mark.parametrize(("compare", "hand", "result"), [
    ("skill", MEM_HAND, "PASS"),
    ("skill", MEM_HAND.replace("if (we)", "if (we && waddr != 2)"), "FAIL"),  # and it still finds a bug
    ("always @(*) if (!init) assert (a_rdata == b_rdata);", MEM_HAND, "FAIL"),  # what the skill warns about
], ids=["as the skill says", "with a bug", "compared from the start"])
def test_a_memory_is_compared_after_it_was_written(tmp_path, compare, hand, result):
    if compare == "skill":
        compare = _skill_lines()
    for rel, text in (("bh/Mem.bs", MEM_BS), ("formal/mem_hand.v", hand),
                      ("formal/eq_mem.sv", MEM_MITER.replace("COMPARE", compare))):
        (tmp_path / rel).parent.mkdir(exist_ok=True)
        (tmp_path / rel).write_text(text)
        policy.check_write(rel, text)
    _, made = _run(BscCompileAdapter(), tmp_path, {"file": "bh/Mem.bs"})
    assert made.status == "passed", made
    params = {"files": ["rtl_gen/mkMem.v", "formal/mem_hand.v", "formal/eq_mem.sv"], "top": "eq_mem"}
    _, proof = _run(FormalCheckAdapter(), tmp_path, {**params, "mode": "prove", "engine": "abc_pdr"})
    assert proof.metadata["result"] == result, proof
    if result == "PASS":
        _, cover = _run(FormalCheckAdapter(), tmp_path, {**params, "mode": "cover", "depth": 6})
        assert cover.status == "passed", cover
        _, lint = _run(VerilatorLintAdapter(), tmp_path, {"files": params["files"]})
        assert not [d for d in lint.diagnostics if d.file == "formal/eq_mem.sv" and d.severity == "error"], lint
