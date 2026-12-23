# Plan (MVP): Bluespec (BH) compile + SymbiYosys formal in HW Workbench

## Goal
The agent compiles Bluespec Haskell (`.bs`) to Verilog with `bsc`, then proves equivalence (or other asserts) with SymbiYosys. It reports PASS, or FAIL with a counterexample.

## How we work (token budget)
- The main session runs on Sonnet and implements everything itself, with no subagents. Switch to Opus with `/model` for PR 2 and PR 7 only.
- Three sessions: 1 = PR 1–2, 2 = PR 3–5, 3 = PR 6–7. Start each with `/clear` (a new session) rather than `/compact`. Use `/compact` only if a session grows long.
- At the end of each PR, add a short "Done / notes" line under that PR here, for the next session.
- You review and merge each PR before the next one starts.
- Check `/usage` after each PR and stop there if it's low. Target: 8–12 M input tokens, mostly on Sonnet.

## PRs: each small and reviewable on its own
1. **Toolchain in the image (Dockerfile only).**
   - bsc tarball, Yosys built from source and pinned, sby, z3. A CI smoke step runs `bsc -help`, `yosys -V` and a 5-line `sby` proof.
   - Report the image size and RAM use. No app code.
   - **Done / notes:** Image 852 MB → 1.12 GB (+265 MB: bsc 94 MB, yosys 23 MB, z3 and libs the rest). bsc 2026.07.1 (debian-12 tarball, sha256-pinned; its dir is on `PATH`, not symlinked, or it can't find its libs). Yosys v0.72 now builds with CMake ≥ 3.28, so the builder stage takes cmake from PyPI (bookworm has 3.25); that stage takes ~12 min cold, cached afterwards. sby has no tags past yosys-0.47, so it is pinned by commit. z3 is the apt 4.8.12 (no boolector/yices yet). Smoke test is `scripts/smoke-formal.sh`, run as a CI step after the push and verified locally: peak RAM of the whole smoke run is 53 MB, so the 4 GB VM is not at risk from the tools themselves (solver load comes in PR 4). The new CI step is untested until the first main build.
2. **Accept `.bs` files (Opus).**
   - Add `.bs` to the writable extensions, with a write-time check that refuses `BDPI`/`foreign` imports and elaboration-time file I/O. Policy tests.
3. **`bsc_compile` tool.**
   - The adapter writes to `rtl_gen/`, in the sandbox, with bsc errors parsed into Diagnostics.
   - Generated Verilog goes through `check_hdl_source`; bsc's library folder is allow-listed in `hdl_guard`.
   - Agent wiring (prompt + tool list), the `bh/GCD.bs` example and tests.
4. **`formal_check` tool.**
   - The adapter generates the `.sby` from structured parameters (mode, depth, engine, files inside the workspace); the agent never writes `.sby` or `.ys` files.
   - Sandbox, timeout and memory limit; PASS/FAIL and the failing assert; agent wiring and tests.
5. **Counterexamples.**
   - The failing trace's VCD goes to the agent through `waveform_slicer`, so it can say which cycle and which signals diverge. Tests.
6. **`formal-equivalence` skill + example.**
   - The skill: how to write a miter wrapper (shared inputs, reset, EN→RDY assumptions, output asserts), then BMC, then PDR.
   - Seed `rtl/gcd_hand.v` and `formal/eq_gcd.sv`; an end-to-end test (PASS, then an injected bug, then FAIL); one Help-splash example prompt.
7. **Security pass (Opus).**
   - A short red team on bsc elaboration I/O, sby script and path injection, and solver runaway. Fixes, architecture-doc rows, deploy and a live check.

## Left out of the MVP
- `.bsv` syntax, dedicated UI panels, and a full red-team pass.

## Estimate
- 7 PRs of about 100–300 changed lines each; 10–13 h of work over 3 sessions.
- The main risks: image size and RAM on the 4 GB VM (found in PR 1, before any app code), and bsc's Verilog primitives under the existing guards (PR 3).
