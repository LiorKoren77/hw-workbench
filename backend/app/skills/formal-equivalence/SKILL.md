---
name: formal-equivalence
description: Use when asked to check or prove that two designs behave the same, typically bsc's Verilog for a Bluespec (.bs) module against a hand-written Verilog/SystemVerilog one (or an old design against a refactor). Covers writing the miter wrapper, a quick BMC search, the PDR proof, the vacuity check, reading a counterexample, and the report.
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
- **Output asserts.** In `always @(*)` under `if (!init)`: every `RDY_` equals the other design's matching ready/valid, and every method result equals the other design's matching output while its `RDY_` is high (a result is undefined while not ready). Every `RDY_` must be asserted: one that is only used in an assume could stay low and silently block every call. If the other design has no ready output for a method, assert that `RDY_<m>` is always 1 (or tell the user the interfaces differ).
- **State without a reset value.** A memory (bsc's `RegFile`, a BRAM, a `reg [7:0] mem [0:15]`) and a register made with `mkRegU` start with unknown contents, and the solver chooses them separately for each design: a design then even differs from a copy of itself. Look for them in both designs before you write the asserts. Compare what is read from such state only after it was written. For a memory, watch one address that the solver chooses (`watch_in`, `we`, `waddr`, `raddr` and `wdata` are ports of the miter; the proof then holds for every address):

  ```verilog
  reg [1:0] watch;                 // as wide as the address
  reg       written = 1'b0;
  always @(posedge clk) begin
      if (init) watch <= watch_in;
      else if (we && waddr == watch) written <= 1'b1;
  end
  wire hit = written && raddr == watch;
  always @(*) if (!init && hit) begin
      assert (a_rdata == b_rdata);
      cover (a_rdata != 0);
  end
  ```

  These lines are for a read that answers in the same cycle and a write of the whole word. If the data comes L cycles after the address (a BRAM: 1), use `hit` (and the read enable, or `!we` if a write holds the read data) delayed by L registers that start at 0. With byte enables, keep one `written` bit for each byte and compare only the bytes that were written. If the read data has a `RDY_`, add it to the condition of the `assert` and the `cover`, after any delay.

  A memory of a design that is not visible at its ports (a cache, a register file inside a processor) cannot be watched this way. If its contents reach an output before they were written, ask the user whether both designs really start with the same contents (loaded from the same file, or cleared by software); do not assume it yourself.
- **Covers (vacuity).** In `always @(*)` under `if (!init)`, a `cover` for each kind of transaction actually happening: a call is busy (`!RDY_start`), and a call finishes with a non-trivial result (track "was busy" in a register). A mistake in the reset or an assume that rules out every call makes every assert hold trivially: the covers catch that.
- Plain immediate `assert`/`assume`; no hierarchical references into the designs. Declare every wire, as wide as the port it is on, and use one clock: `formal_check` refuses the rest.

Then `verilator_lint` with `files` set to the two designs and the miter, and fix what it reports in the miter.

## 3. Quick search: BMC

`formal_check` with `files` (bsc's `.v`, the other design, the miter), `top` (the miter), `mode: "bmc"`, `depth: 6`.

- Keep the depth small. Finding a difference is fast, but showing there is none up to a depth gets much slower as the depth grows with datapaths (on the example: depth 6 ~1 s, 8 ~10 s, 10 ~80 s; the time limit is 230 s). The proof in step 5 covers every depth anyway.
- PASS here only means no difference in the first `depth` cycles. Say so if you stop here.
- FAIL: go to step 6.

## 4. Not vacuous: cover

`formal_check` with `mode: "cover"` (same files and top) and a small `depth`: the fewest cycles one call needs to start and finish for some inputs, plus a couple (6 for the example). Not the default 20: a cover that cannot be reached makes the solver search every one of those cycles, which on a datapath runs into the time limit. Every cover must be reached. If one is not, the assumptions or the reset rule out real behaviour: fix the miter (never the designs) before trusting any PASS. Run this once per new or changed miter.

## 5. The proof: PDR

`formal_check` with `mode: "prove"`, `engine: "abc_pdr"`.

- PASS: the designs are equivalent on every cycle after reset, under the listed assumptions and with results compared while ready, provided step 4's covers were reached. It gives the number of assertions and assumptions: they must be those of the miter, plus any inside the designs.
- FAIL: a real difference, at some depth BMC did not reach: go to step 6.
- Timeout or UNKNOWN: say the proof did not close. Do not report equivalence. Options to offer the user: a smaller data width in both designs (if they are parameterized), or matching the designs' state more closely. `smtbmc`'s k-induction (`prove` without `abc_pdr`) usually ends UNKNOWN on a miter, because it does not know the two designs' registers hold the same values.

## 6. A difference: read the counterexample

The result gives the failing assert's `file:line` (which output differs) and `metadata.counterexample.table`: one row per step from reset, the failing step marked `fails`. The miter's asserts are in `always @(*)`, so they check the marked row itself.

1. Name the step and the inputs that led there (`go`/`EN_` and data, step by step from reset).
2. Name the outputs that differ on the marked row, and from which earlier step the designs' behaviour split.
3. If you need internal signals, rerun with `trace_signals` naming them (e.g. `bsv.x`, `hand.y`).
4. Rule out unknown starting contents: the outputs split where a value is read from a memory or register that has no reset value in both designs, and no input wrote it (that address) since the start (add the read data to `trace_signals`). Then the designs are not shown to differ: correct the miter as step 2 says, and run again. If only one design lacks the reset value, or an input did write it, it is a real difference.
5. Decide where the bug is: in one of the designs (say which, and the line), or in the miter (a wrong port mapping, or an input the real callers never drive, which needs an assume you can justify). Report before changing anything.

To show that the check has teeth (only when the user asks): never edit the real design for this. Copy it to `formal/<name>_mutant.v` or `.sv` (the same extension as the original, which decides how it is parsed; the same module name), change one thing in the copy, and run the BMC of step 3 with the copy in `files` in place of the original. Show the FAIL and the table. The original is never touched, so nothing is left broken if the request stops early; say the mutant file can be deleted.

## 7. Report

1. What was compared: the two designs, the miter file, the port mapping.
2. The conditions of the result: every `assume` and why it is justified, and every output compared only while its `RDY_` is high (so a user whose logic reads that output without checking ready knows it was not compared then). Also every memory or register without a reset value that was compared only after it was written: the designs may differ in what they give before.
3. Each check run: mode, engine, depth, result and time; the cover result.
4. Verdict: equivalent (PDR PASS and every cover reached), not equivalent (the counterexample, explained as in step 6), or not proven (what ran, what did not close, or a cover not reached).
