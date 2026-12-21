# HW Workbench deployment: AWS vs Azure

Dec 21, 2026 · Lior Koren

> **Outcome:** HW Workbench was deployed on **Azure** on 2026-12-21, on a B2als v2 VM (4 GiB) with Caddy and
> a model on Microsoft Foundry instead of the free 1 GiB VM, the Cloudflare gate and the OpenAI API. See the
> [Azure deployment](azure.md) and the [Azure runbook](azure-runbook.md). The comparison below is the
> analysis as it stood before that decision.

## Recommendation

Deploy on a **new AWS Lightsail Small-2GB instance ($10/month)** unless keeping the cost at $0 matters more than headroom; then use the Azure B2ats v2 free VM.

The deciding factor is memory: one simulation needs about 0.5 GB. Lightsail's 2 GB runs it with room to spare, and it fits the setup already running osjovens.pt and syssim. Azure's free VM has 1 GiB, works only with swap and one simulation at a time, and its free period, public IP cost and a second cloud account are open questions.

Full plans: [AWS Lightsail plan](aws-lightsail.md) · [Azure plan](azure.md).

## What both plans share

Most of the work is the same on either cloud, so the host can change later without rework.

- **App changes:** same-origin URLs, the `openai` package, Help and Info buttons, a workspace reset, the new hostname in `ALLOWED_ORIGINS`.
- **Docker image:** Verilator 5.036 or later (cocotb 2.1 needs it), built off the server and pulled from ghcr.io.
- **Sandbox:** a seccomp profile adding only `unshare` to Docker's default, tested on 2026-12-21; both hosts run Ubuntu 24.04 and need the same AppArmor check.
- **Access path:** Cloudflare Tunnel to nginx, Cloudflare Access with invited emails, no open inbound ports.
- **Model:** the OpenAI API with gpt-4.1-mini, behind a project spend limit.

## Side by side

| | AWS Lightsail Small-2GB | Azure B2ats v2 (free account) |
| --- | --- | --- |
| RAM | 2 GB | 1 GiB |
| CPU | 2 vCPUs | 2 vCPUs, AMD x86 |
| Disk | 60 GB | 64 GB P6 SSD |
| Monthly cost | $10 | $0 while free VM hours last; public IP cost unconfirmed |
| Free period | none needed | $200 credit for 30 days; VM hours 12 months or always (to confirm) |
| Simulations at once | 1 to 2 | 1, with swap and a memory cap |
| Setup effort | lower: same account, console and SSH pattern as syssim | higher: new account, budget alert, network setup, first login via portal |
| Accounts and bills | one (AWS) | two (AWS for the sites, Azure for this) |
| Isolation from live sites | separate instance | separate cloud |
| Portfolio angle | AWS | Azure |
| OpenAI, Cloudflare, Docker image | same | same |

## AWS Lightsail: pros and cons

**Pros**

- Twice the RAM of the Azure free VM; simulations and the backend fit without swap pressure.
- Same account, console, `cloudflared` SSH pattern and deploy style as syssim and osjovens.
- A fixed, known price ($10/month) with no free-period cliff.
- Its own instance, so HW Workbench cannot take the two live sites down.

**Cons**

- Costs $10/month ($120/year), or $5/month on Micro-1GB with the same 1 GB limits as Azure.
- No new cloud on the portfolio.
- One more Lightsail instance to patch (unattended upgrades cover most of it).

## Azure VM: pros and cons

**Pros**

- $0 for the VM and disk while the free allowance lasts, and $200 of credit in the first month.
- Shows Azure next to AWS on the portfolio.
- Fully separate from the AWS account that runs the live sites.
- Same image and Cloudflare setup, so moving to AWS later is a redeploy, not a rewrite.

**Cons**

- 1 GiB RAM: swap, a memory cap and one simulation at a time; slow with a bigger design or two visitors.
- The free period is unclear (12 months or always), and anything still running after it is billed at pay-as-you-go rates.
- New virtual networks have no internet by default; the VM needs a public IP whose cost is unconfirmed.
- A second cloud account, console and bill to look after.
- Container Apps and Foundry hosting do not fit this app, so the Azure-native services are not used.

## Decisions needed

- [ ] Host: AWS Small-2GB ($10/month), AWS Micro-1GB ($5/month) or the Azure free VM.
- [ ] Login: Cloudflare Access with email one-time PIN, or a shared username and password through nginx basic auth.
- [ ] Model: gpt-4.1-mini (assumed in both plans) or another OpenAI model.
- [ ] Monthly OpenAI spend limit for the demo key.

The app changes and the Docker image can start before these are settled, since both plans need them.
