#!/usr/bin/env bash
# Generate TypeScript types from backend/app/models.py into scripts/outputs/.
# Nothing is written to frontend/ - diff the output and copy what you want.
#
#   ./scripts/generate_types.sh
#   diff frontend/src/types/workspace.ts scripts/outputs/workspace.generated.ts
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="$ROOT/scripts/outputs"
OUT_FILE="$OUT_DIR/workspace.generated.ts"

mkdir -p "$OUT_DIR"

# Run from backend/ so `uv` uses the backend venv and `app` is importable.
cd "$ROOT/backend"
PYTHONPATH=. uv run pydantic2ts \
  --module app.models \
  --output "$OUT_FILE" \
  --json2ts-cmd "npx --yes -p json-schema-to-typescript json2ts"

echo "Wrote $OUT_FILE"
