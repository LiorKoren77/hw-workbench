# HW Workbench deployment plan: Azure

Dec 21, 2026 · Lior Koren

## Summary

HW Workbench runs as one Docker container on an Azure **B2ats v2** virtual machine from the free account, served at **hw-workbench.stackchameleon.com** through a Cloudflare Tunnel, with Cloudflare Access as the login gate and the OpenAI API (gpt-4.1-mini) as the model.

- **Why Azure:** a new free account gives 750 VM hours a month on small burstable sizes, enough for one VM running all month at $0, plus a $200 credit for the first 30 days.
- **What stays the same as AWS:** the Docker image, the seccomp profile, nginx, the tunnel, Access and the OpenAI key. Only the host changes.
- **The catch:** the free sizes have 1 GiB RAM, so the VM needs a swap file and runs one simulation at a time.

## Architecture

```mermaid
flowchart LR
  B["Visitor's browser<br/>invited emails only"] --> A
  subgraph CF["Cloudflare"]
    A["Access<br/>email PIN login"] --> T["Tunnel<br/>public hostname"]
  end
  T -- "outbound tunnel, no inbound rules" --> CD
  subgraph VM["Azure VM B2ats v2, 1 GiB, Ubuntu 24.04"]
    CD["cloudflared<br/>system service"] --> NG["nginx :8082<br/>frontend + /docs"]
    NG --> BE
    subgraph DC["Docker container, mem_limit 800m"]
      BE["FastAPI backend :8090<br/>agent loop, EDA tools, frontend API"] --> SIM["Simulations (Verilator, cocotb)<br/>unshare --net, no secrets in env"]
    end
  end
  BE -- "HTTPS, API key from env file" --> OA["OpenAI API<br/>gpt-4.1-mini"]
```

The request path is the AWS one with a different host: Cloudflare Access checks the email, the tunnel reaches nginx on the VM, and the VM's security group allows no inbound traffic.

## Account and virtual machine

Use a **B2ats v2** VM (2 vCPUs, AMD x86, 1 GiB RAM) with Ubuntu 24.04 on a 64 GB SSD.

| Free size | CPU | RAM | Fit |
| --- | --- | --- | --- |
| B2ats v2 | 2 vCPUs, AMD x86 | 1 GiB | recommended: same x86 image as the laptop, faster Verilator compile |
| B2pts v2 | 2 vCPUs, Arm | 1 GiB | needs an Arm build of the image |
| B1s | 1 vCPU, x86 | 1 GiB | works, slower compiles |

Free account terms, from Microsoft's pages:

- **$200 credit, 30 days.** To keep the free services after that, the account moves to pay-as-you-go.
- **750 hours a month** for each of the three sizes above. Microsoft's pages disagree on whether this lasts 12 months or always; check the account's free-services page before relying on it. Anything still running after a free period ends is billed at normal rates.
- **Disk:** two 64 GB P6 SSD managed disks for 12 months (seen on a regional pricing page).
- **One free account per new customer,** with a card for verification.

**Networking:** new Azure virtual networks get private subnets by default, so a VM has no internet access unless it has a public IP or a NAT gateway. The VM needs outbound internet for `cloudflared`, OpenAI and image pulls, so give it a public IP and a network security group that allows **no inbound ports**. Whether that public IP is free is not confirmed.

## Why a VM, not Container Apps or Foundry

A plain VM is the only Azure option where the simulation sandbox works unchanged.

- **Container Apps:** has a monthly free grant (180,000 vCPU-seconds, 360,000 GiB-seconds, 2 million requests), but its containers cannot get the `unshare` permission the sandbox needs, so every simulation would fail closed or run with network access. It also gives the app a public `*.azurecontainerapps.io` address that skips Cloudflare Access.
- **Microsoft Foundry:** hosts models and agent frameworks, not a FastAPI app that runs Verilator and make. It could serve the model (Azure OpenAI gpt-4.1-mini) at about the same per-token price, at the cost of an extra code change; the direct OpenAI API is simpler.

## App changes and Docker image

These are identical to the AWS plan; see its sections "App changes before deploying" and "Docker image and sandbox" in the [AWS Lightsail plan](aws-lightsail.md).

- Same-origin URLs, the new hostname in `ALLOWED_ORIGINS`, the `openai` package, the Help and Info buttons, a workspace reset and a spend limit.
- One image with Verilator 5.036 or later, built off the server and pulled from ghcr.io.
- The narrow seccomp profile that adds only `unshare`, tested on 2026-12-21. Azure's Ubuntu 24.04 image has the same AppArmor user-namespace restriction to check on day one.

Azure-specific: with 1 GiB RAM, cap the container's memory (`mem_limit: 800m` in the compose file) so a runaway simulation is killed instead of freezing the VM.

## Setup, one time

1. **Account:** create the Azure free account; set a **budget alert** at $1 in Cost Management so any charge is noticed at once.
2. **VM:** create a B2ats v2 VM, Ubuntu 24.04 LTS, 64 GB Standard SSD, SSH key login, a public IP, and a network security group with **no inbound rules** (not even SSH).
3. **First login:** use the Azure portal's Run Command or serial console to install `cloudflared` and connect it to a new Cloudflare tunnel. From then on, SSH goes through the tunnel: an SSH public hostname behind Access, and `Host hw-azure` in `~/.ssh/config` with `ProxyCommand cloudflared access ssh --hostname %h`.
4. **Base packages:** `apt-get update && apt-get upgrade`, Docker Engine from Docker's apt repository, nginx, a 2 GB swap file, unattended security updates.
5. **Sandbox check:** run the `unshare` test with `hw-workbench.json`. `NET-BLOCKED` = go on; "Operation not permitted" = add the AppArmor profile first.
6. **Secrets:** `/etc/hw-workbench.env` with `OPENAI_API_KEY`, `AGENT_PROVIDER=openai`, `AGENT_MODEL=gpt-4.1-mini`, `AGENT_MAX_STEPS`; owner root, mode 600.
7. **Container:** the same `docker compose` file as AWS, plus `mem_limit`.
8. **nginx:** the same site on `127.0.0.1:8082`, proxying `/api` and `/ws` to 8090 with WebSocket headers and `proxy_buffering off`.
9. **Public hostname and login gate:** in the tunnel add `hw-workbench` on `stackchameleon.com` → `localhost:8082`, and the Access application with the invited emails, exactly as in the AWS plan.

## Deploy, update and roll back

The same procedure as AWS, against the `hw-azure` SSH alias.

1. Build and push `ghcr.io/liorkoren77/hw-workbench:<git sha>` from the laptop or GitHub Actions.
2. On the VM: set the tag, `docker compose pull && docker compose up -d`.
3. Smoke test: Access login, Help, Info, lint, one simulation, one chat message, and confirm a simulation cannot reach the network.
4. Roll back: the previous tag, `docker compose up -d`.

Before a risky change, take a disk snapshot in the portal (1 GB of snapshot storage is in the free allowance; a full 64 GB snapshot may be billed).

## Costs

| Item | Cost |
| --- | --- |
| B2ats v2 VM, 750 hours/month | $0 while the free VM hours last (12 months or always: to confirm) |
| 64 GB P6 SSD | $0 for 12 months |
| Public IP | not confirmed free; check in the pricing calculator |
| OpenAI gpt-4.1-mini | $0.40 per 1M input tokens, $1.60 per 1M output tokens; capped by the project spend limit |
| Cloudflare Tunnel and Access | $0 on the Zero Trust free plan for a small invite list |
| $200 credit | covers any of the above for the first 30 days |

## Risks

- **1 GiB RAM:** one simulation at a time with swap; a bigger design or two visitors at once will be slow or hit the memory cap.
- **Free period ends:** if the VM hours are 12 months only, the VM starts billing at pay-as-you-go rates with no warning other than the budget alert.
- **Second cloud:** another account, console and bill to look after, separate from the Lightsail sites.
- **AppArmor and the denylist policy:** the same as the AWS plan.

## Open questions

- Are the B2ats v2 VM hours free for 12 months or always on your new account?
- Is the VM's public IP billed, and is a NAT gateway cheaper?
- Which Azure region (closest to you and your visitors)?

## Sources

- [Azure free account FAQ](https://azure.microsoft.com/free/free-account-faq)
- [Azure free virtual machines](https://azure.microsoft.com/free/virtual-machines/)
- [Azure free services](https://azure.microsoft.com/en-ca/pricing/free-services)
- [Default outbound access in Azure](https://learn.microsoft.com/azure/virtual-network/ip-services/default-outbound-access)
- [Azure Container Apps billing](https://learn.microsoft.com/azure/container-apps/billing)
- [OpenAI GPT-4.1 mini model page](https://developers.openai.com/api/docs/models/gpt-4.1-mini)

See also: [AWS Lightsail plan](aws-lightsail.md) · [AWS vs Azure comparison](aws-vs-azure.md)
