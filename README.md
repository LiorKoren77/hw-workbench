# HW Workbench

A local web workbench for SoC design and verification: browse a Git-backed `workspace/` (spec, RTL, cocotb tests), run EDA tools with live logs, and drive them through an AI agent.

- **Backend:** FastAPI (`backend/`), tool adapters for an SoC top-level generator, Verilator lint, and Verilator + cocotb simulation with line, branch and toggle coverage.
- **Frontend:** React + Vite (`frontend/`): file explorer, viewers, tools pane with live logs, agent chat.
- **AI agent:** tool-use loop (Claude, Gemini or OpenAI) with a fixed tool allowlist, workspace-confined paths, content checks on writes, and tools that have no network and reach only their own files.

**[Architecture document](https://liorkoren77.github.io/hw-workbench/docs/hw-workbench-architecture.html)**: architecture, agent design, LLMs for RTL, security review and roadmap (source: [`docs/hw-workbench-architecture.html`](docs/hw-workbench-architecture.html)).

## The demo design

`workspace/` holds a small SoC around a real processor: [Piccolo](https://github.com/bluespec/Piccolo), a RISC-V core by
Bluespec, Inc. (Apache License 2.0; files and origin in [`workspace/rtl/piccolo/`](workspace/rtl/piccolo/README.md)), and
64 KB of RAM on two AXI4 buses. `spec/soc_spec.json` describes it, `soc_generator` writes `rtl/soc_top.sv` from that, and the
tests in `tb/test_soc.py` run short assembly programs on it. To run your own program, copy one of those tests and change
its text. `bh/GCD.bs` with `formal/` shows the way from Bluespec to Verilog and an equivalence proof.

## Run

```bash
./scripts/run_backend.sh            # needs OSS CAD Suite (Verilator) at ~/tools/oss-cad-suite
cd frontend && npm install && npm run dev
./scripts/check_all.sh              # ruff + frontend typecheck/lint/tests
(cd frontend && npm run build && npm run test:browser)   # the page in Chromium; first: npx playwright-core install --only-shell chromium
```

The agent defaults to `AGENT_PROVIDER=anthropic`; sign in with `ant auth login` or set `ANTHROPIC_API_KEY`.
