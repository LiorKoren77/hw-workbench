#!/usr/bin/env bash
# Run all project checks: backend ruff, then frontend typecheck, lint and tests.
# Runs every check even if an earlier one fails, then exits non-zero if any failed.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
failed=()

run() {
  local name="$1"; shift
  echo "==> $name"
  if "$@"; then
    echo "    OK: $name"
  else
    echo "    FAILED: $name"
    failed+=("$name")
  fi
  echo
}

run "backend ruff" bash -c "cd '$ROOT/backend' && uv run ruff check ."
run "frontend check" bash -c "cd '$ROOT/frontend' && npm run check"
run "frontend tests" bash -c "cd '$ROOT/frontend' && npm test"

if ((${#failed[@]})); then
  echo "Failed checks: ${failed[*]}"
  exit 1
fi
echo "All checks passed."
