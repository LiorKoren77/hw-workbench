# Azure runbook: deploy a Dockerized web app with an AI agent to an Azure VM

Dec 21, 2026 · Lior Koren

The exact steps used to deploy HW Workbench on 2026-12-21, written to be repeated for a similar app:
a FastAPI + React app in one Docker image, a model on Microsoft Foundry, Caddy for HTTPS and a login, and
GitHub Actions for build and deploy. Values used for HW Workbench are shown; replace them for another app.

## Values

- Resource group `rg-hw-workbench-demo`, region `swedencentral` (Sweden Central).
- Foundry resource `aif-hwwb-demo-lk77` (globally unique), model deployment `gpt-4.1-mini`.
- VM `vm-hwwb-demo`, size `Standard_B2als_v2`, user `azureuser`, SSH key `~/.ssh/azure-hwwb`.
- DNS label `hw-workbench-demo` → `hw-workbench-demo.swedencentral.cloudapp.azure.com`.
- Image `ghcr.io/liorkoren77/hw-workbench` (lowercase), repo `LiorKoren77/hw-workbench`.

## Step 1: Azure CLI and login

1. Install the CLI in WSL. Run it in a normal terminal, because sudo needs a password prompt:
   `curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash`.
2. Log in to the tenant: `az login --tenant <tenant id>`, and choose the subscription.
3. Check: `az account show`. For the offer type and spending limit:
   `az rest --method get --url "https://management.azure.com/subscriptions/<sub id>?api-version=2020-01-01"
   --query subscriptionPolicies` (`FreeTrial_...` with `spendingLimit: On` means no charges to the card).

Pitfalls:

- `az login --use-device-code` fails with **AADSTS530035** when the tenant has security defaults on. Use
  the browser login instead.
- In WSL, the browser opened automatically got a cut-off URL (**AADSTS900144**, missing `client_id`): the
  `&` characters were lost. Copy the full URL from the terminal into the browser by hand.

## Step 2: Resource group and budget

1. `az group create -n rg-hw-workbench-demo -l swedencentral --tags project=hw-workbench`
2. Budget on the resource group: $10 a month, email at 50% and 100% of actual spend. The CLI's budget command
   can't set alerts, so use REST: `az rest --method put --url
   ".../resourceGroups/<rg>/providers/Microsoft.Consumption/budgets/<name>?api-version=2023-05-01"
   --body @budget.json`, with `category: Cost`, `timeGrain: Monthly`, a `startDate` on the first of the
   current month, and two `notifications` with `thresholdType: Actual`.

A budget only sends emails; on a free trial the spending limit is what actually stops spending.

## Step 3: Model on Foundry

1. Check availability and quota first:
   - `az cognitiveservices model list -l <region> --query "[?model.name=='gpt-4.1-mini']"` gives the
     versions, deployment types and retirement date.
   - `az cognitiveservices usage list -l <region>` gives the quotas; names look like
     `OpenAI.GlobalStandard.gpt4.1-mini`, **without the dot after "gpt"**.
2. `az cognitiveservices account create -n aif-hwwb-demo-lk77 -g <rg> -l <region> --kind AIServices --sku S0
   --custom-domain aif-hwwb-demo-lk77 --yes`
3. `az cognitiveservices account deployment create -n aif-hwwb-demo-lk77 -g <rg> --deployment-name gpt-4.1-mini
   --model-name gpt-4.1-mini --model-version 2025-04-14 --model-format OpenAI --sku-name GlobalStandard
   --sku-capacity 50` (capacity is in thousands of tokens per minute).
4. Test with the plain OpenAI SDK, with no Azure-specific code:
   `OPENAI_BASE_URL=https://<resource>.openai.azure.com/openai/v1/`, `OPENAI_API_KEY=<key 1>`,
   `model="gpt-4.1-mini"`. Include a tool definition in the test if the app is an agent.

Pitfall: the free trial had **0 quota for Data Zone Standard (EU)** and 200K TPM for Global Standard. EU
data residency needs a quota request, usually after upgrading to pay-as-you-go.

## Step 4: Make the app one image

Changes made in PR #2 (see `Dockerfile` and `deploy/`):

- The backend serves the built frontend (`FRONTEND_DIST`) and has `/api/health`. The origin check also
  accepts the site's own origin.
- The frontend builds API and WebSocket URLs from `location` in production, and `localhost:8000` in dev.
- Multi-stage `Dockerfile`: node builds the frontend, a Debian stage builds Verilator from source (apt's is
  too old), and the Python runtime uses `uv sync --frozen --no-dev`. It runs as a non-root user.
- `deploy/compose.yml`: `app` (not published) and `caddy` (80/443) services, a seccomp profile that adds
  only `unshare`, and two separate **required** env files so Caddy never sees the API key.
- Verify locally before pushing: run tests and lint, build the image, run it with the seccomp profile,
  run a real tool, check the sandbox fails closed without the profile, and run one live agent turn with the
  real key.

## Step 5: Build the image on GitHub

- `.github/workflows/build-image.yml` builds on merge to `main` with the GitHub Actions layer cache, and
  pushes `:latest` and `:<sha>` to ghcr.io with `GITHUB_TOKEN` (`packages: write`).
- After the first build, make the package **public** (Packages → Package settings → Change visibility) so
  the VM can pull without a token. Check first that the image holds no secrets: env vars, `.env` files,
  private keys.

## Step 6: The VM

**6a. Create** (portal → Virtual machines → Create):

- Ubuntu Server 24.04 LTS x64 Gen2, `Standard_B2als_v2`, on-demand (Spot saved only about 10% on B sizes).
- SSH public key login: first create a dedicated key with
  `ssh-keygen -t ed25519 -f ~/.ssh/azure-hwwb`.
- Inbound ports 22, 80 and 443.
- Standard SSD OS disk, with the disk, IP and NIC deleted together with the VM.
- Auto-shutdown off; tag `project`.
- The portal registers `Microsoft.Compute` and `Microsoft.Network` on a new subscription by itself.

**6b. Network and login:**

- Public IP → Configuration → DNS name label `hw-workbench-demo`. Check it's free:
  `az rest ... /providers/Microsoft.Network/locations/<region>/CheckDnsNameAvailability?domainNameLabel=...`.
- NSG → the SSH rule → Source = your public IP (`curl https://api.ipify.org`).
- `ssh -i ~/.ssh/azure-hwwb azureuser@<dns name>`, then check `free -h`, `df -h /` and
  `sysctl kernel.apparmor_restrict_unprivileged_userns`.

**6c. Docker, swap and the sandbox test:**

```bash
curl -fsSL https://get.docker.com | sudo sh && sudo usermod -aG docker azureuser   # then log out and in
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
docker run --rm --security-opt seccomp=/tmp/seccomp.json <image> unshare --net --map-root-user sh -c 'echo SANDBOX-OK'
```

`SANDBOX-OK` means no AppArmor change is needed. It worked on Ubuntu 24.04 with the restriction set to 1.

**6d. Configure and start** in `~/hw-workbench/deploy`, after downloading `compose.yml`, `Caddyfile` and the
seccomp profile from the repo's `main`:

1. App env file: `sudo install -o azureuser -g azureuser -m 600 /dev/null /etc/hw-workbench.env`, then fill
   in `AGENT_PROVIDER`, `AGENT_MODEL`, `OPENAI_BASE_URL` and `OPENAI_API_KEY`. Get the key from the portal:
   Foundry resource → Keys and Endpoint.
2. Login hash: `docker run --rm -it caddy:2-alpine caddy hash-password`. You type the new demo password;
   it prints a bcrypt hash.
3. Caddy env file, created the same way: `SITE_ADDRESS`, `BASIC_AUTH_USER`, and the hash **in single
   quotes**: `BASIC_AUTH_HASH='$2a$14$...'`.
4. `docker compose config -q` must print nothing, here and after every later change of an env file. A deploy
   refuses files that it complains about. Then `docker compose config | grep -cE "OPENAI_API_KEY|BASIC_AUTH_HASH|SITE_ADDRESS"` must print 3.
5. `docker compose pull && docker compose up -d --no-build`, then check that
   `docker compose logs caddy` shows "certificate obtained successfully".

Pitfall: env files must be readable by the user running `docker compose`. A root-only file used to be
skipped silently; it is now a startup error, because the files are marked required.

## Step 7: Smoke test

- From outside:
  - `http://` → 308 to `https://`.
  - `https://` without a login, and with a wrong one → 401.
  - The certificate is from Let's Encrypt.
  - Port 8000 is unreachable.
- In the browser, after logging in:
  - the UI and file tree load
  - an agent chat that lints and simulates works
  - a tool run's log streams live, over the WebSocket through Caddy

## Step 8: Automatic deploy on merge

The `deploy` job in `build-image.yml` runs after the image is pushed. It uses OIDC, so no password or key
is stored in GitHub, and `az vm run-command`, so no inbound port is opened.

Done in the portal on 2026-12-21; the CLI equivalents are given too.

1. **Register the app:** Microsoft Entra ID → App registrations → New registration, named
   `gh-deploy-hw-workbench`, single tenant, no redirect URI. The Application (client) ID on its Overview
   page is `AZURE_CLIENT_ID`. CLI: `az ad app create --display-name gh-deploy-hw-workbench`, then
   `az ad sp create --id <appId>`. Create **no** client secret.
2. **Federated credential:** the app → Certificates & secrets → Federated credentials → Add credential →
   "GitHub Actions deploying Azure resources", entity type Branch, branch `main`.
   - The portal asks for the **organization ID and repository ID**, because the repo uses GitHub's
     immutable subject format. Get them with
     `gh api repos/<owner>/<repo> --jq '{repo_id: .id, owner_id: .owner.id}'`.
   - Check the format with `gh api repos/<owner>/<repo>/actions/oidc/customization/sub`.
   - The subject must read exactly
     `repo:LiorKoren77@91222748/hw-workbench@1493228616:ref:refs/heads/main` (issuer
     `https://token.actions.githubusercontent.com`, audience `api://AzureADTokenExchange`).
   - The older form `repo:LiorKoren77/hw-workbench:ref:refs/heads/main` would not match, and the Azure
     login would fail.
3. **Role:** the VM → Access control (IAM) → Add role assignment → **Virtual Machine Contributor** →
   members: `gh-deploy-hw-workbench`. Scope it to the VM only. CLI: `az role assignment create
   --assignee-object-id <sp object id> --assignee-principal-type ServicePrincipal --role "Virtual Machine
   Contributor" --scope <VM resource id>`.
4. **Repository variables**, not secrets, since these are IDs, not credentials: GitHub → Settings → Secrets
   and variables → Actions → Variables. Add `AZURE_CLIENT_ID`, `AZURE_TENANT_ID` and
   `AZURE_SUBSCRIPTION_ID`. The job is skipped while `AZURE_CLIENT_ID` is empty.
5. **Test:** Actions → Build and deploy → Run workflow on `main`. The deploy log must end with
   `DEPLOY-OK`. The first run on 2026-12-21 passed; containers whose config didn't change were left
   running.

Anyone who can push to `main` can run commands on the VM through this job, so keep `main` limited to
trusted people.

See also: [Azure deployment](azure.md) · [deploy/README.md](../../deploy/README.md)
