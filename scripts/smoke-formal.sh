#!/usr/bin/env bash
# Smoke test for the formal toolchain inside the image: bsc (a real .bs compile), yosys, z3 and
# two sby proofs (one that must pass, one that must fail). Run it with -i, or bash reads nothing:
#   docker run --rm -i <image> bash -s < scripts/smoke-formal.sh
set -euo pipefail

# Everything runs inside main(), called on the last line: bash has read the whole script before any
# command starts, so a tool that reads stdin cannot eat the rest of it. Tools also get /dev/null.
main() {
[ "$(id -u)" = 10001 ] || { echo "not running as the workbench user"; exit 1; }
yosys -V </dev/null
z3 --version </dev/null

dir="$(mktemp -d)"
trap 'rm -rf "$dir"' EXIT
cd "$dir"

# bsc: compile a tiny BH module to Verilog; this also needs bsc's library lookup to work.
cat > Top.bs <<'BS'
package Top where

interface Ifc =
  x :: Bit 4

mkTop :: Module Ifc
mkTop = module
  r :: Reg (Bit 4) <- mkReg 0
  interface Ifc
    x = r
BS
bsc -verilog -u -g mkTop Top.bs </dev/null >bsc.log 2>&1 || { cat bsc.log; exit 1; }
test -s mkTop.v

# sby: a 4-bit counter. With depth 5 it reaches 5, so "c < 6" must PASS and "c < 5" must FAIL.
run_sby() { # $1 = bound, $2 = expected status
  cat > t.sv <<SV
module t(input clk);
  reg [3:0] c = 0;
  always @(posedge clk) c <= c + 1;
  always @* assert(c < $1);
endmodule
SV
  cat > t.sby <<'SBY'
[options]
mode bmc
depth 6
[engines]
smtbmc z3
[script]
read -formal t.sv
prep -top t
[files]
t.sv
SBY
  rm -rf t
  sby -f t.sby </dev/null >sby.log 2>&1 || true
  grep -q "DONE ($2" sby.log || { cat sby.log; echo "expected $2 for bound $1"; exit 1; }
}
run_sby 7 PASS
run_sby 5 FAIL
echo "SMOKE-OK"
}
main "$@"
