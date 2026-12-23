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
   - **Done / notes:** Image 852 MB → 1.07 GB (+213 MB: bsc 57 MB after pruning bluetcl/Bluesim/tcllib/VPI, yosys 23 MB, z3 and libs the rest). Pins: bsc 2026.07.1 (debian-12 x86_64 tarball, sha256, fetched in its own stage so `curl` is not in the runtime image; its dir is on `PATH`, not symlinked, or it can't find its libs), Yosys v0.72 by commit, sby by commit (no tags past yosys-0.47), CMake 3.31.6 from Kitware by sha256 (Yosys ≥ 0.7x needs ≥ 3.28, bookworm has 3.25). Yosys stage takes ~12 min cold, then cached; its sources are deleted in the same layer. z3 is the apt 4.8.12 (no boolector/yices yet). `scripts/smoke-formal.sh` compiles a real `.bs` with `bsc -verilog`, then runs one sby proof that must PASS and one that must FAIL, as uid 10001. Peak RAM of the whole smoke run: 277 MB; the real ceiling is the app container's `mem_limit: 1500m` (deploy/compose.yml), shared with uvicorn, not the 4 GB VM. CI builds locally, smoke-tests under production's seccomp/1500m/512-PID limits, runs the bsc-gated policy tests inside the image, then pushes (only from main, so a bad image or a branch never reaches `:latest`); pull requests build and test without pushing, and only main writes the build cache. Verified on GitHub with PR 1's merge (pushed and deployed). An agy review and an Opus `/code-review` fed the later commits: the smoke step also requires the `SMOKE-OK` line (the script runs inside `main()` so stdin-reading tools can't eat it), and the push step tags and pushes the tested image instead of building again. Left as is: `packages: write` also applies to PR runs (splitting into build and push jobs wasn't worth it).
2. **Accept `.bs` files (Opus).**
   - Add `.bs` to the writable extensions, with a write-time check that refuses `BDPI`/`foreign` imports and elaboration-time file I/O. Policy tests.
   - **Done / notes:** `check_bh_source` in `policy.py` (dispatched for `.bs`), `.bs` in `ALLOWED_WRITE_EXTENSIONS`. Confirmed against the real bsc 2026.07.1: `openFile`/`hPutStrLn` wrote a host file during elaboration; `{-# properties m = { options = { "-verilog-filter", "sh" } } #-}` made bsc run `sh` on its output; and (found in review) a `-- #-}` comment inside a pragma hid `CLK = "<string>"` from a regex, which bsc spliced into the Verilog. So pragmas are allowlisted: every `{-#` anywhere must start `verilog m [{noReady, alwaysEnabled}]`, `noinline f..`, `properties m = {verilog, synthesize, alwaysReady, noReady, alwaysEnabled, bitBlast, scanInsert = n}` or one of the two `ASSERT`s, with no comment or string inside. The rest is raw text, comments and strings included: the Prelude's file-handle names, `foreign`, `verilog` (blocks `module verilog`), `primitive`/`prim*`, and file/env/command `$`-tasks. Linear time (the first regex took 22 s on 96 KB). bsc does not run the `` `define `` preprocessor on `.bs`; only Prelude and PrintType (type name only) mention the Prelude's IO, pinned by a bsc-gated test. Review: one Neon reviewer (gemini-4-neon-high, production-risk) through the review-fix loop, 2 verify rounds: F1 disputed and accepted, F2–F8 and N1 fixed. Left for PR 3: bsc's flags and package path (`-p`, so a workspace `Prelude.bs` can't shadow the library), bsc in the sandbox (network only today), generated Verilog through `check_hdl_source`/`hdl_guard` and the agent prompt. A team review (three Neon reviewers) over PR 1 and PR 2 then found two more confirmed attacks: a number literal ending in a letter (`0xaopenFile`) hid a refused name, so names now count even at the end of a longer word; and `mkRegFileLoad "/etc/passwd"` compiles to a Verilog parameter (no `$readmemh` to check), so the five file-loading Verilog modules are deleted from the image and `mk...Load`/`loadFormat` are refused. Tests: 305 passed, 7 skipped on the host; the 7 bsc-gated ones run in CI inside the image. Verify rounds: T1–T12 resolved; one new quadratic pattern (`mk...Load`) found and fixed.
3. **`bsc_compile` tool.**
   - The adapter writes to `rtl_gen/`, in the sandbox, with bsc errors parsed into Diagnostics.
   - Generated Verilog goes through `check_hdl_source`; bsc's library folder is allow-listed in `hdl_guard` (its file-loading modules are already deleted from the image, PR 2).
   - bsc runs with a heap cap (`GHCRTS=-M…`, checked to work) sized against the container's 1500 MB, not the VM's 4 GB.
   - Agent wiring (prompt + tool list), the `bh/GCD.bs` example and tests.
4. **`formal_check` tool.**
   - The adapter generates the `.sby` from structured parameters (mode, depth, engine, files inside the workspace); the agent never writes `.sby` or `.ys` files.
   - Sandbox, timeout and memory limit (budget against the container's 1500 MB, shared with uvicorn); PASS/FAIL and the failing assert; agent wiring and tests.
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
