# HW Workbench deployment: Azure

Dec 21, 2026 · Lior Koren

## Summary

HW Workbench runs on an Azure VM as one Docker container behind Caddy, at
**https://hw-workbench-demo.swedencentral.cloudapp.azure.com**. Caddy provides the HTTPS certificate and a
username/password login. The agent's model is **gpt-4.1-mini on Microsoft Foundry** in the same Azure
subscription, so no OpenAI account is involved. Every merge to `main` builds a new image and deploys it.

- **Status:** live since 2026-12-21; smoke test passed (login, lint, simulation, agent chat, live logs).
- **How it was built, step by step:** [Azure runbook](azure-runbook.md).
- **Changed from the first plan:** no Cloudflare Tunnel or Access and no custom domain yet. The Azure DNS
  name and Caddy replace them. The model moved from the OpenAI API to Foundry. The VM is B2als v2 (4 GiB)
  instead of B2ats v2 (1 GiB).

## Architecture

```mermaid
flowchart LR
  B["Visitor's browser"] -- "HTTPS, Basic Auth" --> CA
  subgraph VM["Azure VM vm-hwwb-demo, B2als v2, Ubuntu 24.04"]
    CA["Caddy :80/:443<br/>Let's Encrypt cert, login"] --> APP
    subgraph DC["app container, seccomp profile + unshare"]
      APP["FastAPI :8000<br/>frontend, API, WebSocket, agent loop"] --> SIM["Verilator, cocotb<br/>unshare --net, no secrets in env"]
    end
  end
  APP -- "HTTPS, API key" --> FD["Microsoft Foundry<br/>gpt-4.1-mini"]
  GH["GitHub Actions"] -- "image" --> GHCR["ghcr.io"]
  GH -- "OIDC, az vm run-command" --> VM
  VM -- "docker pull" --> GHCR
```

## Resources

All in subscription "Azure subscription 1" (free trial), resource group **`rg-hw-workbench-demo`**, region
**Sweden Central**.

- **VM:** `vm-hwwb-demo`, Standard_B2als_v2 (2 vCPUs, 4 GiB), Ubuntu 24.04, 30 GiB Standard SSD, 2 GB swap
  file, user `azureuser`, SSH key login.
- **Public IP:** `vm-hwwb-demo-ip` (static), DNS name `hw-workbench-demo.swedencentral.cloudapp.azure.com`.
- **Firewall:** `vm-hwwb-demo-nsg` allows 80 and 443 from anywhere, 22 only from the owner's home IP.
- **Model:** Foundry (AI Services) resource `aif-hwwb-demo-lk77`, deployment `gpt-4.1-mini`
  (version 2025-04-14, Global Standard, 50K tokens per minute). Microsoft lists its retirement as
  2027-04-14. The EU-only Data Zone option had zero quota on the trial.
- **Budget:** `hw-workbench-demo-cap`, $10 a month on the resource group, email at 50% and 100%.
- **Deploy identity:** Entra app `gh-deploy-hw-workbench`, with no client secret and a federated credential
  `github-main` for subject `repo:LiorKoren77@91222748/hw-workbench@1493228616:ref:refs/heads/main`
  (GitHub's immutable format, with owner and repo IDs). Its only role is **Virtual Machine Contributor** on
  the VM. Its IDs are in the repository variables `AZURE_CLIENT_ID`, `AZURE_TENANT_ID` and
  `AZURE_SUBSCRIPTION_ID`. First automatic deploy: 2026-12-21, `DEPLOY-OK`.

## On the VM

- Stack in `~/hw-workbench/deploy`: `compose.yml`, `Caddyfile`, `seccomp-hw-workbench.json`
  (see [deploy/README.md](../../deploy/README.md)).
- Secrets only in `/etc/hw-workbench.env` (model settings and key, read by the app) and
  `/etc/hw-workbench-caddy.env` (site address and login hash, read by Caddy), both owned by `azureuser`,
  mode 600. Both are required: Compose refuses to start without them.
- The tool sandbox works on this host as is: `unshare` inside the container succeeded with the seccomp
  profile despite Ubuntu's `apparmor_restrict_unprivileged_userns=1`.

## Deploy, update and roll back

- **Automatic:** merging to `main` runs `.github/workflows/build-image.yml`: the page's browser tests, then
  the image, which is started and tested before it is pushed as `ghcr.io/liorkoren77/hw-workbench:<sha>` and
  `:latest`. The `deploy` job logs in to Azure with OIDC, then runs `deploy/remote-deploy.sh` on the VM
  through `az vm run-command`. The script fetches the deploy files at that commit, writes that commit's image
  into `compose.yml`, pulls it, restarts and checks `/api/health`. If the new version does not answer, it
  starts the one before again, and the run fails.
  - Changes to `docs/`, `security/` and the README files only don't trigger it. The agent's prompt and its
    skills are Markdown too, but part of the image, so they do.
  - Runs on `main` wait for each other. An old run that is started again is refused once there is a newer one.
  - "Run workflow" on `main` builds and deploys the newest commit by hand.
- **By hand on the VM:** `cd ~/hw-workbench/deploy && docker compose pull && docker compose up -d --no-build`
  starts the version that was deployed last (`compose.yml` there names its commit).
- **Roll back:** Actions → "Build and deploy" → "Run workflow" on `main`, with the whole id of the commit to
  go back to. It deploys that commit's image and deploy files (Caddy's too) without a build. The next push to
  `main` deploys the newest commit again, so revert the bad one there too. Without GitHub: on the VM, set
  `image: ghcr.io/liorkoren77/hw-workbench:<previous sha>` in `compose.yml` and run
  `docker compose up -d --no-build`.
- **Pinned versions:** Caddy (by digest) and the GitHub Actions (by commit) change only by commit. Dependabot
  opens a pull request for newer ones every week; CI tests it, and merging it deploys it.
- **During a deploy** visitors' requests wait a few seconds for the new version. An open chat reply or log ends
  after 3 seconds.
- **The workspace is inside the image,** so every deploy or restart resets visitors' edits.

## Costs

List prices, Sweden Central, Linux, December 2026; the trial credit pays all of it until 2027-01-17.

- **VM B2als v2:** $0.0389 an hour, about $28 a month.
- **Disk and static public IP:** a few dollars a month.
- **gpt-4.1-mini:** about $0.40 per million input tokens and $1.60 per million output tokens: cents per
  agent session.
- **After the trial:** upgrade to pay-as-you-go to keep it running, and consider resizing to B2ats v2
  (1 GiB, about $7 a month, in the 12-month free VM hours), or let Azure stop it.

## Risks and follow-ups

- **Trial end, 2027-01-17:** resources stop unless the subscription is upgraded.
- **Basic Auth is one shared password:** fine for a demo; Cloudflare Access or Entra login would give
  per-person access and revocation.
- **Spend guards:** `compose.yml` sets `AGENT_DAILY_LIMIT=30` agent requests per UTC day and
  `AGENT_MAX_STEPS=15` model calls per request; past the cap the chat explains it and the Tools pane still
  works. The count is in memory, so a restart or deploy resets it. Change the numbers in `compose.yml`;
  merging deploys them.
- **Uptime check:** `.github/workflows/uptime.yml` runs every 15 minutes. It checks the public `/healthz`
  (the only path without a login), that `/` still answers 401, and that the certificate has 14 or more days
  left. A failed run emails the repo owner. GitHub pauses scheduled workflows after 60 days without
  repository activity.
- **SSH rule pinned to a home IP:** if it changes, update the NSG rule's source in the portal.
- **Custom domain later:** add a CNAME `hw-workbench.stackchameleon.com` → the Azure DNS name (DNS only,
  not proxied) and change `SITE_ADDRESS` in `/etc/hw-workbench-caddy.env`.

See also: [Azure runbook](azure-runbook.md) · [AWS Lightsail plan](aws-lightsail.md) ·
[AWS vs Azure comparison](aws-vs-azure.md)
