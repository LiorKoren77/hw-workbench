#!/usr/bin/env bash
# Runs on the VM as root, through `az vm run-command invoke` from the GitHub Actions deploy job.
# The workflow replaces __SHA__ with the merged commit before sending the script.
# Prints DEPLOY-OK on success; the workflow fails unless it sees that marker.
set -euo pipefail

SHA="__SHA__"
DEPLOY_USER="azureuser"
DIR="/home/${DEPLOY_USER}/hw-workbench/deploy"
BASE="https://raw.githubusercontent.com/LiorKoren77/hw-workbench/${SHA}/deploy"
CADDY_ENV="/etc/hw-workbench-caddy.env"
IMAGE="ghcr.io/liorkoren77/hw-workbench"

as_user() { sudo -u "$DEPLOY_USER" -H bash -euo pipefail -c "$1"; }
compose() { as_user "cd '$DIR' && docker compose $1"; }
fail() { echo "$1"; echo "DEPLOY-FAILED"; exit 1; }
# For the steps before anything is replaced.
refuse() { as_user "rm -f '$DIR'/*.new '$DIR/compose.check.yml'"; fail "$1 Nothing was changed on the VM."; }

echo "Deploying commit ${SHA}"

# The downloads have time limits, together shorter than the job's: a job that ends first would leave
# this script running here, and the next deploy could not start.
# 1. Fetch the deploy files at the merged commit into *.new (env files on the VM are never touched).
as_user "
  mkdir -p '$DIR' && cd '$DIR'
  for f in compose.yml Caddyfile seccomp-hw-workbench.json; do
    curl -fsSL --connect-timeout 10 --max-time 30 --retry 2 -o \"\$f.new\" '$BASE/'\"\$f\"
  done
"
# The image of this very commit: another build may have moved :latest since. It stays in the
# compose.yml on the VM, so a start by hand brings the same version.
as_user "cd '$DIR' && sed -i 's#image: ${IMAGE}:latest\$#image: ${IMAGE}:${SHA}#' compose.yml.new && grep -q 'image: ${IMAGE}:${SHA}\$' compose.yml.new" \
  || refuse "compose.yml does not name ${IMAGE}:latest."

# 2. Pull the images, and check the new Caddyfile with the Caddy that will run it, so a broken config
#    never replaces a working one. Uses the new compose file so the env file is read the same way as in production.
#    The check copy of compose.yml mounts Caddyfile.new in place of Caddyfile.
as_user "cd '$DIR' && timeout 600 docker compose -f compose.yml.new pull --quiet" \
  || refuse "The images of this commit could not be pulled."
as_user "cd '$DIR' && sed 's#\./Caddyfile:#./Caddyfile.new:#' compose.yml.new > compose.check.yml"
if ! compose "-f compose.check.yml run --rm --no-deps -T caddy \
      caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile"; then
  refuse "The new Caddyfile is invalid."
fi

# 3. Put the new files in place and restart what changed.
as_user "cd '$DIR' && rm -f compose.check.yml && for f in compose.yml Caddyfile seccomp-hw-workbench.json; do mv \"\$f.new\" \"\$f\"; done"
compose "up -d --no-build --remove-orphans"

# Compose only tracks compose.yml and images, not the files a service mounts or reads: a running
# container keeps the old copy of a replaced Caddyfile, and the seccomp profile is read only when the
# container is created. So recreate a service when its file differs from the one last applied
# (recorded in a stamp file only after success, so a retried deploy still applies it).
apply_if_changed() {  # $1 = file, $2 = service
  local now applied stamp="$DIR/.applied-$1.sha256"
  now="$(sha256sum "$DIR/$1" | cut -d' ' -f1)"
  applied="$(cat "$stamp" 2>/dev/null || true)"
  if [ "$now" != "$applied" ]; then
    echo "$1 changed: recreating $2"
    compose "up -d --no-build --no-deps --force-recreate $2"
    as_user "echo '$now' > '$stamp'"
  fi
}
apply_if_changed seccomp-hw-workbench.json app
apply_if_changed Caddyfile caddy

# 4. Health check through Caddy on this VM, exactly as a visitor's request travels (TLS, Caddy, app).
SITE="$(sed -n 's/^SITE_ADDRESS=//p' "$CADDY_ENV" | tr -d "'\" ")"
[ -n "$SITE" ] || fail "SITE_ADDRESS is missing from $CADDY_ENV."
for _ in $(seq 1 30); do
  if body="$(curl -fsS --max-time 5 --resolve "$SITE:443:127.0.0.1" "https://$SITE/healthz" 2>/dev/null)" \
      && [[ "$body" == *'"ok"'* ]]; then
    running="$(docker inspect --format '{{.Config.Image}}' "$(compose "ps -q app")")"
    [ "$running" = "${IMAGE}:${SHA}" ] || fail "The site answers, but with ${running}."
    compose "ps --format '{{.Service}}: {{.Status}}'"
    # The images of the versions before have a tag each, so prune alone would leave them all.
    docker images --format '{{.Repository}}:{{.Tag}}' "$IMAGE" | grep -vxF "${IMAGE}:${SHA}" | xargs -r docker rmi >/dev/null || true
    docker image prune -f >/dev/null || true
    echo "DEPLOY-OK"
    exit 0
  fi
  sleep 2
done

compose "ps" || true
compose "logs --tail 30 app caddy" || true
fail "The site did not answer /healthz through Caddy within 60 seconds."
