#!/usr/bin/env bash
# Start the FastAPI backend with the OSS CAD Suite (Verilator etc.) on PATH.
# Usage: ./scripts/run_backend.sh [extra uvicorn args]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OSS_CAD_BIN="${OSS_CAD_BIN:-$HOME/tools/oss-cad-suite/bin}"

if [[ ! -x "$OSS_CAD_BIN/verilator" ]]; then
  echo "error: verilator not found at $OSS_CAD_BIN/verilator" >&2
  echo "set OSS_CAD_BIN to your oss-cad-suite/bin directory" >&2
  exit 1
fi

export PATH="$OSS_CAD_BIN:$PATH"

# AI agent provider. Claude credentials come from `ant auth login` (or ANTHROPIC_API_KEY).
# Override per run, e.g.: AGENT_PROVIDER=gemini ./scripts/run_backend.sh
export AGENT_PROVIDER="${AGENT_PROVIDER:-anthropic}"
# Max LLM calls per chat message (each can run several tools). Default 40 in the backend.
# Override per run, e.g.: AGENT_MAX_STEPS=60 ./scripts/run_backend.sh

cd "$ROOT/backend"
exec uv run uvicorn app.main:app --reload "$@"
