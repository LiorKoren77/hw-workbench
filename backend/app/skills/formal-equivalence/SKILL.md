---
name: formal-equivalence
description: Use when asked to check or prove that two designs behave the same, typically bsc's Verilog for a Bluespec (.bs) module against a hand-written Verilog/SystemVerilog one (or an old design against a refactor). Covers writing the miter wrapper, a quick BMC search, the PDR proof, reading a counterexample, and the report.
---

# Formal equivalence (miter + SymbiYosys)

Goal: show that two designs give the same outputs on every clock cycle for every input sequence, or find the first cycle where they differ. You work through `list_files`, `read_file`, `write_file`, `edit_file`, `bsc_compile`, `verilator_lint` and `formal_check`. The worked example is in the workspace: `bh/GCD.bs` (compiled to `rtl_gen/mkGCD.v`), the hand-written `formal/gcd_hand.v`, and the miter `formal/eq_gcd.sv`. Read the miter before writing a new one, and copy its structure.

## Guardrails

- Never edit either design to make the check pass unless the user asks. A difference is a finding: report it.
- Never weaken or delete an assert. An `assume` may only state what the real callers of the design guarantee (for bsc: an Action method is enabled only while it is ready). Each assume you add goes in the report.
- Never edit `rtl_gen/` files: fix the `.bs` and run `bsc_compile` again.
- Put the miter (and a hand-written design written only for the check) in `formal/`. Everything in `rtl/` is compiled into every simulation and linted together, where an extra top-level module fails lint (`MULTITOP`).

## 1. Get both designs

1. `bsc_compile` the `.bs` (with `top` set to the module). Read the port table at the top of `rtl_gen/<module>.v`.
2. Read the other design and list its ports.
3. Map the ports one to one. bsc's naming: `CLK`, `RST_N` (synchronous reset, active low); for each method `RDY_<m>` (ready); for an `Action` or `ActionValue` method `EN_<m>` (enable) and its arguments `<m>_1`, `<m>_2`, ...; for a value or `ActionValue` method the result `<m>`.
4. Check that the two designs are meant to match cycle for cycle (same latency, same reset values, an output that changes on the same cycle). If they are not (one takes more cycles), a cycle-by-cycle miter will fail on the first cycle they drift apart: tell the user, and compare transactions instead (each design's result when its own done/valid is high, matched in order with a small counter or FIFO in the miter). Ask before writing that.

## 2. Write the miter: `formal/eq_<name>.sv`

One module (the top for `formal_check`) that instantiates both designs:

- **Shared inputs.** Every input of the designs is a port of the miter, driven into both, so the solver chooses it freely on every cycle. Same clock to both.
- **Reset.** `reg init = 1'b1; always @(posedge clk) init <= 1'b0;` and drive both resets from `rst_n = rst_n_in && !init`. Both start from reset in the first cycle; the free `rst_n_in` lets the solver also reset both later.
- **EN→RDY assumptions.** For each bsc Action/ActionValue method: `always @(*) assume (!EN_<m> || RDY_<m>);` Drive the other design's matching enable from the same signal.
- **Output asserts.** In `always @(*)` under `if (!init)`: every `RDY_` equals the other design's matching ready/valid, and every method result equals the other design's matching output while its `RDY_` is high (a result is undefined while not ready).
- Plain immediate `assert`/`assume`; no hierarchical references into the designs.

Then `verilator_lint` with `files` set to the two designs and the miter, and fix what it reports in the miter.

## 3. Quick search: BMC

`formal_check` with `files` (bsc's `.v`, the other design, the miter), `top` (the miter), `mode: "bmc"`, `depth: 6`.

- Keep the depth small. Finding a difference is fast, but showing there is none up to a depth gets much slower as the depth grows with datapaths (on the example: depth 6 ~1 s, 8 ~10 s, 10 ~80 s; the time limit is 230 s). The proof in step 4 covers every depth anyway.
- PASS here only means no difference in the first `depth` cycles. Say so if you stop here.
- FAIL: go to step 5.

## 4. The proof: PDR

`formal_check` with `mode: "prove"`, `engine: "abc_pdr"`.

- PASS: the designs are equivalent on every cycle from reset, under the listed assumptions.
- FAIL: a real difference, at some depth BMC did not reach: go to step 5.
- Timeout or UNKNOWN: say the proof did not close. Do not report equivalence. Options to offer the user: a smaller data width in both designs (if they are parameterized), or matching the designs' state more closely. `smtbmc`'s k-induction (`prove` without `abc_pdr`) usually ends UNKNOWN on a miter, because it does not know the two designs' registers hold the same values.

## 5. A difference: read the counterexample

The result gives the failing assert's `file:line` (which output differs) and `metadata.counterexample.table`: one row per step from reset, the failing step marked `fails`. The miter's asserts are in `always @(*)`, so they check the marked row itself.

1. Name the step and the inputs that led there (`go`/`EN_` and data, step by step from reset).
2. Name the outputs that differ on the marked row, and from which earlier step the designs' behaviour split.
3. If you need internal signals, rerun with `trace_signals` naming them (e.g. `bsv.x`, `hand.y`).
4. Decide where the bug is: in one of the designs (say which, and the line), or in the miter (a wrong port mapping, or an input the real callers never drive, which needs an assume you can justify). Report before changing anything.

To show that the check has teeth (only when the user asks): change one thing in the hand-written design, run the BMC of step 3, show the FAIL and the table, then undo the change and rerun it.

## 6. Report

1. What was compared: the two designs, the miter file, the port mapping.
2. The assumptions (every `assume`), and why each is justified.
3. Each check run: mode, engine, depth, result and time.
4. Verdict: equivalent (PDR PASS), not equivalent (the counterexample, explained as in step 5), or not proven (what ran, what did not close).
