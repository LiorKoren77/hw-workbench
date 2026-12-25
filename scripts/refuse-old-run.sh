#!/usr/bin/env bash
# For .github/workflows/build-image.yml on main. The runs of main go one after the other, so the newest
# commit is deployed last. Only an old run that somebody starts again ("Re-run jobs") could put its old
# commit live over a newer one, so only the newest run may be started again. Needs GH_TOKEN with "actions: read".
set -euo pipefail

newest=0
# Not one question for all events: a pull request from a fork's branch "main" counts as a run on main.
for event in push workflow_dispatch; do
  number="$(gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/build-image.yml/runs?branch=main&event=${event}&per_page=1" \
    --jq '.workflow_runs[0].run_number // 0')"
  [[ "$number" =~ ^[0-9]+$ ]] || { echo "GitHub did not say which run is the newest: '$number'"; exit 1; }
  if [ "$number" -gt "$newest" ]; then newest="$number"; fi
done

echo "Run ${GITHUB_RUN_NUMBER}, attempt ${GITHUB_RUN_ATTEMPT}; the newest run on main is ${newest}."
if [ "$GITHUB_RUN_ATTEMPT" -gt 1 ] && [ "$GITHUB_RUN_NUMBER" -ne "$newest" ]; then
  echo "::error::This is not the newest run, so it may not deploy its older commit again. To go back to it, see \"Roll back\" in docs/deploy/azure.md."
  exit 1
fi
