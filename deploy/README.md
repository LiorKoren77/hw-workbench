# Deploying HW Workbench

One Docker image (FastAPI backend, built React frontend, Verilator 5.036, cocotb) behind Caddy
(automatic HTTPS and a Basic Auth login). The live setup on Azure and how to rebuild it from
scratch are in [docs/deploy/azure.md](../docs/deploy/azure.md) and
[docs/deploy/azure-runbook.md](../docs/deploy/azure-runbook.md).

## Files

- `compose.yml`: the `app` and `caddy` services. Both env files are **required**: a missing or
  unreadable file stops startup instead of running without a key or a login.
- `Caddyfile`: site address, Basic Auth, reverse proxy to `app:8000`.
- `seccomp-hw-workbench.json`: Docker's default seccomp profile plus `unshare`, needed by the
  tool sandbox.
- `env.example` → `/etc/hw-workbench.env` (LLM settings, read only by the app).
- `caddy.env.example` → `/etc/hw-workbench-caddy.env` (site address and login, read only by Caddy).
- `remote-deploy.sh`: run on the VM by the GitHub Actions deploy job (see below).

## Build and run locally

```bash
docker build -t hw-workbench:local .

# Without an API key (tools work, the agent chat does not):
docker run --rm -p 127.0.0.1:8000:8000 \
  --security-opt seccomp=deploy/seccomp-hw-workbench.json hw-workbench:local
```

With Compose, copy `env.example` to `deploy/local.env`, fill in the LLM settings, and name both
env files (Caddy is not started, but Compose still checks its file):

```bash
cd deploy
APP_ENV_FILE=./local.env CADDY_ENV_FILE=./caddy.env.example \
  docker compose -f compose.yml -f compose.local.yml up --build app
```

## On the VM

Env files are owned by the user that runs `docker compose` (mode 600). Generate the login hash
with `docker run --rm -it caddy:2-alpine caddy hash-password` and keep it in single quotes
(`BASIC_AUTH_HASH='$2a$14$...'`) so Compose does not expand the `$` signs.

```bash
cd ~/hw-workbench/deploy
docker compose pull && docker compose up -d --no-build
```

## Automatic deploy

`.github/workflows/build-image.yml` builds `ghcr.io/liorkoren77/hw-workbench` on every merge to
`main`, tests it (`scripts/smoke-server.sh` starts it with this folder's `compose.yml` and
`Caddyfile`; then the whole backend suite runs inside it) and pushes it. Then its `deploy` job logs
in to Azure with OIDC (no stored password) and runs `remote-deploy.sh` on the VM with
`az vm run-command`. No inbound port is opened for it.

The script:

- fetches this folder's files at the commit it deploys and writes that commit's image into `compose.yml`,
  in place of `:latest`, which a later build may have moved already;
- stops with nothing changed if Compose has anything to say about the env files on the VM. It does not
  print what, because the message can hold a secret: run `docker compose config -q` there;
- checks the new `Caddyfile` with `caddy validate` before using it, so a broken config is refused with
  nothing changed on the VM;
- keeps the files of the version that runs in `.before/`, always recreates the app, and recreates Caddy
  only when its version or the `Caddyfile` changed (a running container keeps the old copy of a replaced
  mounted file). Otherwise Caddy goes on running, and visitors' requests wait there for the new app;
- prints `DEPLOY-OK` only after `/healthz` answers through Caddy on the VM (TLS, Caddy and the app) and
  the container runs that commit's image. Then it deletes the images of the versions before;
- if that does not happen within 60 seconds, prints the logs, puts the files of `.before/` back and starts
  that version again. The deploy still ends with `DEPLOY-FAILED`.

## Memory

`compose.yml` gives the app 600 MB and no swap, so it fits a VM with 1 GB. Heavy tools run one at a time. The
server ends a tool that takes too much (`backend/app/services/memory_guard.py`) before the container is full,
and the run says so; the page and the chat go on. For that the server keeps its own program code locked in
memory (`memlock` in `compose.yml`; `scripts/smoke-server.sh` checks it). With more memory in the VM, raise
`mem_limit` and `memswap_limit` together, and the same numbers in `build-image.yml`, which tests the image with them.

## Spend guards and uptime

- `compose.yml` sets `AGENT_DAILY_LIMIT` (agent requests per UTC day, kept in memory) and
  `AGENT_MAX_STEPS` (model calls per request) for the demo. Unset or 0 means no limit, as in local dev.
- `/healthz` is the only path Caddy serves without the login: it is rewritten to the app's `/api/health`.
  `.github/workflows/uptime.yml` checks it every 15 minutes, along with the login and the certificate.

## Sandbox and Ubuntu AppArmor

Tool runs use `unshare --net --map-root-user` and fail closed if it is unavailable. On Ubuntu
24.04 (`kernel.apparmor_restrict_unprivileged_userns=1`) it works inside the container with the
seccomp profile above; this was tested on the Azure VM on 2026-12-21.
