# HW Workbench

A local web workbench for SoC design and verification: browse a Git-backed `workspace/` (spec, RTL, cocotb tests), run EDA tools with live logs, and drive them through an AI agent.

- **Backend:** FastAPI (`backend/`), tool adapters for an SoC top-level generator, Verilator lint, and Verilator + cocotb simulation with line, branch and toggle coverage.
- **Frontend:** React + Vite (`frontend/`): file explorer, viewers, tools pane with live logs, agent chat.
- **AI agent:** tool-use loop (Claude, Gemini or OpenAI) with a fixed tool allowlist, workspace-confined paths, content checks on writes, and tools that have no network and reach only their own files.

**[Architecture document](https://liorkoren77.github.io/hw-workbench/docs/hw-workbench-architecture.html)**: architecture, agent design, LLMs for RTL, security review and roadmap (source: [`docs/hw-workbench-architecture.html`](docs/hw-workbench-architecture.html)).

## Run

```bash
./scripts/run_backend.sh            # needs OSS CAD Suite (Verilator) at ~/tools/oss-cad-suite
cd frontend && npm install && npm run dev
./scripts/check_all.sh              # ruff + frontend typecheck/lint/tests
(cd frontend && npm run build && npm run test:browser)   # the page in Chromium; first: npx playwright-core install --only-shell chromium
```

The agent defaults to `AGENT_PROVIDER=anthropic`; sign in with `ant auth login` or set `ANTHROPIC_API_KEY`.
