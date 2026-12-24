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
