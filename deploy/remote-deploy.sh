#!/usr/bin/env bash
# Runs on the VM as root, through `az vm run-command invoke` from the GitHub Actions deploy job.
# The workflow replaces __SHA__ with the commit to deploy before sending the script.
# Prints DEPLOY-OK on success; the workflow fails unless it sees that marker. If the new version does
# not answer, the one before is started again, and the script still ends with DEPLOY-FAILED.
# Everything printed here is public: it goes to the workflow's log.
set -euo pipefail

SHA="__SHA__"
DEPLOY_USER="azureuser"
DIR="/home/${DEPLOY_USER}/hw-workbench/deploy"
BASE="https://raw.githubusercontent.com/LiorKoren77/hw-workbench/${SHA}/deploy"
CADDY_ENV="/etc/hw-workbench-caddy.env"
IMAGE="ghcr.io/liorkoren77/hw-workbench"
FILES="compose.yml Caddyfile seccomp-hw-workbench.json"

as_user() { sudo -u "$DEPLOY_USER" -H bash -euo pipefail -c "cd '$DIR' && $1" </dev/null; }
compose() { as_user "docker compose $1"; }
# For the steps before anything is replaced.
refuse() {
  as_user "rm -f ./*.new compose.check.yml" || true
  echo "$1 Nothing was changed on the VM."
  echo "DEPLOY-FAILED"
  exit 1
}

image_in() { sed -n "s#^ *image: \(${IMAGE}[:@].*\)\$#\1#p" "$DIR/$1"; }
# A container keeps the old copy of a mounted file that was replaced.
caddy_has_its_file() { compose "exec -T caddy cat /etc/caddy/Caddyfile" 2>/dev/null | cmp -s - "$DIR/Caddyfile"; }
# Do both containers run what the files in $DIR describe?
runs_these_files() {
  local id images
  images="$(for id in $(compose "ps -q"); do docker inspect --format '{{.Config.Image}}' "$id"; done | sort)" \
    && [ "$images" = "$(sed -n 's/^ *image: //p' "$DIR/compose.yml" | sort)" ] && caddy_has_its_file
}

# Asks through Caddy on this VM, exactly as a visitor's request travels (TLS, Caddy, app).
answers_within() {  # $1 = seconds
  local body end=$((SECONDS + $1))
  while true; do
    if body="$(curl -fsS --max-time 5 --resolve "$SITE:443:127.0.0.1" "https://$SITE/healthz" 2>/dev/null)" \
        && [[ "$body" == *'"ok"'* ]] && runs_these_files; then
      return 0
    fi
    [ "$SECONDS" -lt "$end" ] || return 1
    sleep 2
  done
}

# Starts what the files in $DIR describe. Compose does not see when a mounted file or the seccomp
# profile has changed. The app is always created anew, so it has the profile. Caddy is, if it still
# holds another Caddyfile; otherwise it goes on running, and visitors' requests wait there for the new app.
start() {
  local anew=""
  caddy_has_its_file || anew="--force-recreate"
  compose "up -d --no-build --no-deps --force-recreate app" \
    && compose "up -d --no-build --no-deps --remove-orphans $anew caddy" \
    && answers_within 60
}

# The images of other versions have a name each, so prune alone would leave them all. Docker does not
# remove the Caddy that is running.
remove_other_images() {
  docker images --format '{{.Repository}}:{{.Tag}}' "$IMAGE" | grep -vxF "$(image_in compose.yml)" | xargs -r docker rmi >/dev/null || true
  docker images -q --no-trunc caddy | sort -u | xargs -r -n 1 docker rmi >/dev/null 2>&1 || true
  docker image prune -f >/dev/null || true
}

echo "Deploying commit ${SHA}"

# The downloads have time limits, together shorter than the job's: a job that ends first would leave
# this script running here, and the next deploy could not start.
# 1. Fetch the deploy files at this commit into *.new (env files on the VM are never touched).
sudo -u "$DEPLOY_USER" -H mkdir -p "$DIR"
as_user "for f in $FILES; do curl -fsSL --connect-timeout 10 --max-time 30 --retry 2 -o \"\$f.new\" \"$BASE/\$f\"; done" \
  || refuse "The deploy files of this commit could not be fetched."
# The image of this very commit: another build may have moved :latest since. It stays in the
# compose.yml on the VM, so a start by hand brings the same version.
as_user "sed -i 's#image: ${IMAGE}:latest\$#image: ${IMAGE}:${SHA}#' compose.yml.new"
[ "$(image_in compose.yml.new)" = "${IMAGE}:${SHA}" ] || refuse "compose.yml does not name ${IMAGE}:latest."

# 2. Read the env files once without printing anything: Compose quotes a line that it cannot read, and
#    names what follows a \$, so its message could show a key. Its warnings count too.
if ! said="$(compose "-f compose.yml.new config -q" 2>&1)" || [ -n "$said" ]; then
  refuse "Compose does not accept the env files on the VM, or compose.yml. The message is not shown here, it can hold a secret: run 'docker compose config -q' on the VM."
fi
SITE="$(sed -n 's/^SITE_ADDRESS=//p' "$CADDY_ENV" | tr -d "'\" ")"
[ -n "$SITE" ] || refuse "SITE_ADDRESS is missing from $CADDY_ENV."

# 3. Pull the images, and check the new Caddyfile with the Caddy that will run it, so a broken config
#    never replaces a working one. Uses the new compose file so the env file is read the same way as in production.
#    The check copy of compose.yml mounts Caddyfile.new in place of Caddyfile. Caddy's message is not
#    shown either: with a space in the user name, it quotes the login's hash.
as_user "timeout 600 docker compose -f compose.yml.new pull --quiet" \
  || refuse "The images of this commit could not be pulled."
as_user "sed 's#\./Caddyfile:#./Caddyfile.new:#; s#=\./seccomp-hw-workbench\.json#&.new#' compose.yml.new > compose.check.yml"
compose "-f compose.check.yml run --rm --no-deps -T caddy \
    caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile" >/dev/null 2>&1 \
  || refuse "Caddy does not accept the new Caddyfile with $CADDY_ENV. CI has tested the Caddyfile, so look at the user and the hash there first. The message is not shown here, it can hold the hash."

# 4. Keep the files of the version that runs, if it does run, and put the new ones in place. (If it does
#    not, an earlier deploy ended halfway, and the files kept before that one are the good ones.)
if [ -f "$DIR/compose.yml" ] && answers_within 10; then
  as_user "rm -rf .before.new && mkdir .before.new && cp -p $FILES .before.new/ && rm -rf .before && mv .before.new .before"
fi
as_user "rm -f compose.check.yml && for f in $FILES; do mv \"\$f.new\" \"\$f\"; done"

# 5. Start it.
since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
if start; then
  compose "ps --format '{{.Service}}: {{.Status}}'"
  remove_other_images
  as_user "rm -f .applied-*.sha256" # of an earlier version of this script
  echo "DEPLOY-OK"
  exit 0
fi

compose "ps" || true
compose "logs --since $since --tail 30 app caddy" || true # not what the version before has logged
echo "The new version did not start, or did not answer /healthz through Caddy within 60 seconds."

# 6. Back to the version of before. Moved into place, not copied over: Caddy's container would see its
#    old file change, and look as if it already ran with it.
if [ -d "$DIR/.before" ]; then
  as_user "for f in $FILES; do cp -p \".before/\$f\" \"\$f.new\" && mv \"\$f.new\" \"\$f\"; done"
  if start; then
    remove_other_images
    echo "The version of before is live again: $(image_in compose.yml)"
  else
    compose "ps" || true
    echo "The version of before does not answer either: THE SITE IS DOWN."
  fi
fi
echo "DEPLOY-FAILED"
exit 1
