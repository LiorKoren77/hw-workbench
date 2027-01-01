#!/usr/bin/env bash
# Starts an image the way the VM does (deploy/compose.yml: its limits, its seccomp profile, Caddy with
# the login in front) and asks what a visitor's browser asks first: the health check, the page, the
# list of tools, and one lint run. Prints SMOKE-OK at the end. Usage: scripts/smoke-server.sh <image>
set -euo pipefail

image="$1"
port=18443
site="https://localhost:$port"
login="smoke:smoke"
cd "$(dirname "${BASH_SOURCE[0]}")/../deploy"
tmp="$(mktemp -d)"
export APP_ENV_FILE="$tmp/app.env" CADDY_ENV_FILE="$tmp/caddy.env"

compose() { docker compose -p hwwb-smoke -f compose.yml -f "$tmp/override.yml" "$@"; }
clean_up() { compose down -v --timeout 2 >/dev/null 2>&1 || true; rm -r "$tmp"; }
trap clean_up EXIT
fail() { compose ps -a || true; compose logs --tail 40 || true; echo "$1"; echo "SMOKE-FAILED"; exit 1; }
# Caddy signs the certificate of "localhost" itself, so curl does not check it (-k).
ask() { curl -kfsS --max-time 20 -u "$login" "$@"; }

cat > "$tmp/override.yml" <<YAML
services:
  app:
    image: $image
  caddy:
    ports: !override ["127.0.0.1:$port:443"]
YAML
printf 'AGENT_PROVIDER=openai\nAGENT_MODEL=none\nOPENAI_API_KEY=none\n' > "$APP_ENV_FILE"
echo "SITE_ADDRESS=localhost" > "$CADDY_ENV_FILE"
hash="$(compose run --rm --no-deps -T caddy caddy hash-password --plaintext "${login#*:}")"
printf "BASIC_AUTH_USER=%s\nBASIC_AUTH_HASH='%s'\n" "${login%:*}" "$hash" >> "$CADDY_ENV_FILE"

compose up -d --no-build --quiet-pull
for _ in $(seq 1 30); do
  body="$(curl -kfsS --max-time 5 "$site/healthz" 2>/dev/null)" && break
  sleep 2
done
[ "${body:-}" = '{"status":"ok"}' ] || fail "The server did not answer /healthz within 60 seconds."

code="$(curl -ks -o /dev/null -w '%{http_code}' --max-time 20 "$site/")" || true
[ "$code" = 401 ] || fail "GET / without the login: $code (expected 401)."

page="$(ask "$site/")" || fail "GET / with the login does not work."
scripts="$(grep -oE '/assets/[^"]+\.js' <<<"$page")" || fail "GET / is not the page."
script="${scripts%%$'\n'*}"
type="$(ask -o /dev/null -w '%{content_type}' "$site$script")" || fail "The page's $script is missing."
[[ "$type" == *javascript* ]] || fail "The page's $script is served as $type."

json() { python3 -c "import json,sys; d = json.load(sys.stdin); print($1)"; }
enabled="$(sed -n 's/^  \([a-z_]*\): true$/\1/p' ../tools.yaml | LC_ALL=C sort | xargs)"
served="$(ask "$site/api/tools" | json '*sorted(t["tool_id"] for t in d["tools"])')" || fail "GET /api/tools does not work."
[ "$served" = "$enabled" ] || fail "Tools: '$served' (tools.yaml enables '$enabled')."

# A run needs the sandbox to work in the container that compose.yml describes.
run="$(ask --json '{"tool_id": "verilator_lint", "params": {}}' "$site/api/runs" | json 'd["run_id"]')" || fail "No run could be started."
for _ in $(seq 1 30); do
  status="$(ask "$site/api/runs/$run" | json '(d["result"] or {}).get("status", "running")')" || fail "The run cannot be read."
  [ "$status" = running ] || break
  sleep 1
done
[ "$status" = passed ] || { ask "$site/api/runs/$run" || true; echo; fail "The lint run ended as '$status'."; }

compose exec -T app grep -qE '^VmLck:\s+[1-9]' /proc/1/status || fail "The server's code is not locked in memory (memory_guard.py)."

echo "health, login, page ($script), tools ($served) and a lint run: ok"
echo "SMOKE-OK"
