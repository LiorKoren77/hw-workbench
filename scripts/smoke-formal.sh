#!/usr/bin/env bash
# Smoke test for the formal toolchain inside the image: bsc, yosys, z3 and a 5-line sby proof.
# Run in the container: docker run --rm <image> bash -s < scripts/smoke-formal.sh
set -euo pipefail

bsc -help >/dev/null
yosys -V
z3 --version

dir="$(mktemp -d)"
trap 'rm -rf "$dir"' EXIT
cd "$dir"
cat > t.sv <<'SV'
module t(input clk);
  reg [3:0] c = 0;
  always @(posedge clk) c <= c + 1;
  always @* assert(c < 16);
endmodule
SV
cat > t.sby <<'SBY'
[options]
mode bmc
depth 5
[engines]
smtbmc z3
[script]
read -formal t.sv
prep -top t
[files]
t.sv
SBY
sby -f t.sby | tail -3
grep -q PASS t/status
echo "SMOKE-OK"
