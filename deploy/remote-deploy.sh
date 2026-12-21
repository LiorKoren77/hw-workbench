#!/usr/bin/env bash
# Runs on the VM as root, through `az vm run-command invoke` from the GitHub Actions deploy job.
# The workflow replaces __SHA__ with the merged commit before sending the script.
# Prints DEPLOY-OK on success; the workflow fails unless it sees that marker.
set -euo pipefail

SHA="__SHA__"
DEPLOY_USER="azureuser"
DIR="/home/${DEPLOY_USER}/hw-workbench/deploy"
BASE="https://raw.githubusercontent.com/LiorKoren77/hw-workbench/${SHA}/deploy"

as_user() { sudo -u "$DEPLOY_USER" -H bash -euo pipefail -c "$1"; }

echo "Deploying commit ${SHA}"

# 1. Fetch the deploy files at the merged commit (env files on the VM are never touched).
fingerprint() { as_user "cd '$DIR' && sha256sum $1 2>/dev/null || true"; }
old_caddyfile="$(fingerprint Caddyfile)"
old_seccomp="$(fingerprint seccomp-hw-workbench.json)"

as_user "
  mkdir -p '$DIR' && cd '$DIR'
  for f in compose.yml Caddyfile seccomp-hw-workbench.json; do
    curl -fsSL -o \"\$f.new\" '$BASE/'\"\$f\" && mv \"\$f.new\" \"\$f\"
  done
"

# 2. Pull the new image and restart what changed. Compose only notices changes to compose.yml and
#    images, not to the files it mounts or reads (a replaced Caddyfile is not seen by a running
#    container), so those services are recreated when their file changed.
as_user "cd '$DIR' && docker compose pull --quiet && docker compose up -d --no-build --remove-orphans"
if [ "$(fingerprint seccomp-hw-workbench.json)" != "$old_seccomp" ]; then
  echo "Seccomp profile changed: recreating app"
  as_user "cd '$DIR' && docker compose up -d --no-build --force-recreate app"
fi
if [ "$(fingerprint Caddyfile)" != "$old_caddyfile" ]; then
  echo "Caddyfile changed: recreating caddy"
  as_user "cd '$DIR' && docker compose up -d --no-build --force-recreate caddy"
fi

# 3. Health check from inside the app container (the app port is not published on the host).
for _ in $(seq 1 30); do
  if as_user "cd '$DIR' && docker compose exec -T app python -c \"import urllib.request, sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status != 200)\"" 2>/dev/null; then
    as_user "cd '$DIR' && docker compose ps --format '{{.Service}}: {{.Status}}'"
    docker image prune -f >/dev/null || true
    echo "DEPLOY-OK"
    exit 0
  fi
  sleep 2
done

as_user "cd '$DIR' && docker compose ps && docker compose logs --tail 30 app" || true
echo "DEPLOY-FAILED"
exit 1
