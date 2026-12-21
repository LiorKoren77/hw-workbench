# Deploying HW Workbench

Single-container FastAPI + React + Verilator/cocotb app fronted by Caddy (automatic HTTPS + Basic Auth).

## Build locally

```bash
docker build -t hw-workbench:local .
```

## Run locally (no TLS / no API key required)

With `docker run`:

```bash
docker run --rm -p 127.0.0.1:8000:8000 \
  --security-opt seccomp=deploy/seccomp-hw-workbench.json \
  hw-workbench:local
```

Or with Compose (builds if needed, publishes only on `127.0.0.1:8000`):

```bash
docker compose -f deploy/compose.yml -f deploy/compose.local.yml up --build app
```

To test the AI agent locally, copy `deploy/env.example` to `deploy/local.env`, fill in the LLM vars, and run with `APP_ENV_FILE=./local.env`.

## Run on the Azure VM

1. Install Docker Engine + Compose plugin and open inbound TCP ports `80` and `443` (leave `8000` closed).
2. Create two env files, both `chmod 600`:
   - `/etc/hw-workbench.env` from `deploy/env.example` (LLM settings, read only by the app).
   - `/etc/hw-workbench-caddy.env` from `deploy/caddy.env.example` (site address and login, read only by Caddy).
   Generate `BASIC_AUTH_HASH` with:
   ```bash
   docker run --rm caddy:2-alpine caddy hash-password
   ```
   Wrap the hash in single quotes (`BASIC_AUTH_HASH='$2a$14$...'`) so Compose does not interpolate `$` segments.
3. Start the stack from the `deploy/` directory (or pass `-f deploy/compose.yml`):
   ```bash
   docker compose -f deploy/compose.yml pull
   docker compose -f deploy/compose.yml up -d
   ```

## Sandbox & Ubuntu AppArmor note

Tool runs use `unshare --net --map-root-user` and fail closed if unavailable. `compose.yml` applies `deploy/seccomp-hw-workbench.json` (Docker's default profile plus `unshare`).

On Ubuntu 24.04+ hosts, `kernel.apparmor_restrict_unprivileged_userns=1` can still block `unshare` inside containers even with the seccomp profile. If tool runs report a sandbox error on Ubuntu, check `sysctl kernel.apparmor_restrict_unprivileged_userns` and ensure your Docker/AppArmor policy permits unprivileged user namespaces for this container.
