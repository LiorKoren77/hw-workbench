# HW Workbench deployment plan: AWS Lightsail

Dec 21, 2026 · Lior Koren

## Summary

HW Workbench runs as one Docker container on a Lightsail instance, served at **hw-workbench.stackchameleon.com** through the existing Cloudflare Tunnel, with Cloudflare Access as the login gate and the OpenAI API (gpt-4.1-mini) as the model.

- **Why AWS:** the same pattern as syssim.stackchameleon.com and osjovens.pt, one bill, one way to reach servers (`ssh lightsail` over `cloudflared`).
- **The catch:** the current instance has 414 MB RAM with about 225 MB free. A simulation needs about 0.5 GB, so HW Workbench needs its own, larger instance.
- **Who can use it:** only people whose email you add to the Access policy.

## Architecture

```mermaid
flowchart LR
  B["Visitor's browser<br/>invited emails only"] --> A
  subgraph CF["Cloudflare"]
    A["Access<br/>email PIN login"] --> T["Tunnel<br/>public hostname"]
  end
  T -- "encrypted tunnel, no open ports" --> CD
  subgraph LS["Lightsail Small-2GB, Ubuntu 24.04"]
    CD["cloudflared<br/>system service"] --> NG["nginx :8082<br/>frontend + /docs"]
    NG --> BE
    subgraph DC["Docker container"]
      BE["FastAPI backend :8090<br/>agent loop, EDA tools, frontend API"] --> SIM["Simulations (Verilator, cocotb)<br/>unshare --net, no secrets in env"]
    end
  end
  BE -- "HTTPS, API key from env file" --> OA["OpenAI API<br/>gpt-4.1-mini"]
```

The server has no public port: Cloudflare Access checks the visitor's email, the tunnel carries the request to nginx, and only the backend calls OpenAI. Simulations run inside the container with no network and no API keys.

## Server

Create a new **Small-2GB Linux IPv6-only** instance ($10/month, 2 GB RAM, 2 vCPUs, 60 GB disk) for HW Workbench, and leave osjovens and syssim on the current one.

| Option | RAM | Price | Verdict |
| --- | --- | --- | --- |
| Current instance (shared) | 414 MB, about 225 MB free | already paid | too small: one simulation needs about 0.5 GB |
| New Micro-1GB, IPv6-only | 1 GB | $5/month | works with a 2 GB swap file and one simulation at a time |
| New Small-2GB, IPv6-only | 2 GB | $10/month | recommended: room for the backend, a simulation and Docker |

Prices are from the [Lightsail bundles page](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-bundles.html); Lightsail bills hourly up to the monthly price. A separate instance also means a crash or memory spike in HW Workbench cannot take the two live sites down.

Measured memory, current 221-line design: Verilator plus the C++ compile peaked at about 260 MB; cocotb and the idle backend add an estimated 200 to 300 MB.

## App changes before deploying

These changes are the same for AWS and Azure, and are tested locally before any server work.

- [ ] **Same-origin URLs:** replace the hardcoded `http://localhost:8000` and `ws://localhost:8000` in `apiClient.ts`, `workspaceClient.ts` and `AgentChatPane.tsx` with relative `/api/...` paths and a `wss://` URL built from the page location.
- [ ] **Allowed origins:** add `https://hw-workbench.stackchameleon.com` to `ALLOWED_ORIGINS` in `backend/app/dependencies.py`.
- [ ] **OpenAI:** add the `openai` package to `backend/pyproject.toml` (not installed today); set `AGENT_PROVIDER=openai`, `AGENT_MODEL=gpt-4.1-mini`.
- [ ] **Help button:** a new `GET /api/capabilities` returns the enabled EDA tools (from `tools.yaml`), the agent's workspace tools and the skills in `backend/app/skills/`; a modal lists them with example prompts.
- [ ] **Info button:** serve `docs/hw-workbench-architecture.html` at `/docs/`; the button opens it in a new tab.
- [ ] **Workspace reset:** all visitors share one workspace, so add a Reset button and a nightly reset from a clean copy.
- [ ] **Cost guard:** a low `AGENT_MAX_STEPS` and a monthly spend limit on the OpenAI project that holds the key.

## Docker image and sandbox

One image holds everything; it is built on the laptop or in GitHub Actions, never on the server.

- **Build stage:** Verilator 5.036 or later, compiled from source or copied from the OSS CAD Suite. cocotb 2.1 refuses older versions, and Ubuntu 24.04's apt package is 5.020.
- **Runtime stage:** Python 3.12, g++, make, the Verilator from the build stage, the backend with `openai`, and the built frontend. About 1.5 to 2 GB on disk.
- **Registry:** GitHub Container Registry (ghcr.io), pulled by the server.
- **Runs as:** a non-root user, port 8090 bound to 127.0.0.1, `--env-file /etc/hw-workbench.env`, `workspace/` mounted as a volume.

The backend cuts simulations off the network with `unshare --net --map-root-user`. Docker's default seccomp profile refuses that. A profile that adds only the `unshare` syscall to Docker's default was tested on 2026-12-21:

1. Default profile: `unshare` refused, the backend fails closed.
2. Narrow profile (`seccomp=hw-workbench.json`): the sandboxed child gets "Network is unreachable", the app keeps internet access, `mount` stays blocked.
3. Still to test on the server: Ubuntu's AppArmor restriction on user namespaces. If it blocks `unshare`, add a small AppArmor profile for the container rather than turning the restriction off host-wide.

The profile file goes in the repo as `deploy/seccomp/hw-workbench.json`.

## Setup, one time

1. **Instance:** in the Lightsail console create a Small-2GB Linux IPv6-only instance, Ubuntu 24.04, in the same region as the current one.
2. **Reach it:** in Cloudflare Zero Trust create a tunnel for it, install `cloudflared` as a service, and add an SSH public hostname (for example `ssh-hw.stackchameleon.com`) behind an Access policy for your email. Add `Host hw-lightsail` to `~/.ssh/config` with `ProxyCommand cloudflared access ssh --hostname %h`, like the existing `lightsail` alias.
3. **Base packages:** `apt-get update && apt-get upgrade`, then Docker Engine from Docker's apt repository, nginx, and a 2 GB swap file.
4. **Sandbox check:** copy `hw-workbench.json` over and run the `unshare` test from the Docker section. `NET-BLOCKED` = go on; "Operation not permitted" = add the AppArmor profile first.
5. **Secrets:** `/etc/hw-workbench.env` with `OPENAI_API_KEY`, `AGENT_PROVIDER=openai`, `AGENT_MODEL=gpt-4.1-mini`, `AGENT_MAX_STEPS`; owner root, mode 600, never in git.
6. **Container:** `docker compose` file in `/srv/hw-workbench` running the ghcr.io image with the seccomp profile, the env file, the workspace volume, `restart: unless-stopped`, port `127.0.0.1:8090:8090`.
7. **nginx:** a site on `127.0.0.1:8082` that serves the frontend and `/docs/`, and proxies `/api` and `/ws` to 8090 with WebSocket upgrade headers and `proxy_buffering off` for the chat's server-sent events.
8. **Public hostname:** in the tunnel, add `hw-workbench` on `stackchameleon.com`, type HTTP, URL `localhost:8082`. Cloudflare creates the DNS record.
9. **Login gate:** in Zero Trust → Access → Applications, add a self-hosted application for `hw-workbench.stackchameleon.com` with an Allow policy listing the invited emails and the one-time PIN login method.

## Deploy, update and roll back

Each release is one image tag; `deploy/deploy.sh` does the rest, in the style of system-sim's script.

1. Build and push: `docker build -t ghcr.io/liorkoren77/hw-workbench:<git sha> .` and `docker push`.
2. On the server over `ssh hw-lightsail`: set the tag in the compose file, `docker compose pull && docker compose up -d`.
3. Smoke test: log in through Access, open Help and Info, run lint, run one simulation, send one chat message, check that a simulation cannot reach the network.
4. Roll back: set the previous tag and run `docker compose up -d` again. The workspace volume is untouched.

The container restarts itself after a crash or a server reboot (`restart: unless-stopped`), and nginx and `cloudflared` start at boot.

## Costs

| Item | Cost |
| --- | --- |
| Lightsail Small-2GB, IPv6-only | $10/month ($5 for Micro-1GB) |
| OpenAI gpt-4.1-mini | $0.40 per 1M input tokens, $1.60 per 1M output tokens; capped by the project spend limit |
| Cloudflare Tunnel and Access | $0 on the Zero Trust free plan for a small invite list (confirm the user limit in your account) |
| GitHub Container Registry | $0 for this image |

## Risks

- **AppArmor** may block `unshare` in the container on Ubuntu 24.04; fallback is a small AppArmor profile (Setup step 4 finds out on day one).
- **Shared workspace:** two visitors editing at once see each other's files; the Reset button and nightly reset limit the damage.
- **Denylist policy:** the testbench content check cannot be complete; the network sandbox and the no-secrets environment are the real boundary.
- **Spend:** a visitor can run many agent turns; the spend limit and `AGENT_MAX_STEPS` bound it.

## Open questions

- Access login: email one-time PIN (recommended) or a shared username and password through nginx basic auth?
- Micro-1GB with swap, or Small-2GB?
- Same AWS region as the current instance?

## Sources

- [Lightsail instance bundles](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-bundles.html)
- [Lightsail pricing](https://aws.amazon.com/lightsail/pricing/)
- [OpenAI GPT-4.1 mini model page](https://developers.openai.com/api/docs/models/gpt-4.1-mini)
- system-sim's `docs/deploy.md` (the syssim deployment this plan copies)

See also: [Azure plan](azure.md) · [AWS vs Azure comparison](aws-vs-azure.md)
