# OCI ARM (`VM.Standard.A1.Flex`) Auto-Retry GitHub Automation

GitHub Actions automation that retries launching an Oracle Cloud Infrastructure (OCI) Ampere Arm VM until it succeeds, then disables itself automatically.

## Target VM Spec
- **Shape:** `VM.Standard.A1.Flex`
- **CPU / RAM:** `2` OCPU / `12` GB RAM
- **Boot Volume:** `100` GB (`10` VPU/GB)
- **OS:** Canonical Ubuntu `24.04` (Arm / `aarch64`)

## Important Notes
1. **`sk-...` keys do NOT work for launching VMs.**  
   Oracle Cloud `sk-...` keys are Generative AI inference bearer tokens (similar to OpenAI-style keys). Launching a Compute VM requires an **OCI API Signing Key (RSA PEM private key)** plus your **User OCID, Tenancy OCID, Fingerprint, and Region**.
2. **GitHub Actions cron minimum is 5 minutes.**  
   GitHub Actions does not support `*/2 * * * *`. This workflow runs every 15 minutes (`*/15 * * * *`) and retries 7 times with a `120`-second gap inside each run (~every 2 minutes).
   - **Private repo free quota:** 2,000 runner minutes/month — a 15-minute loop running 24/7 will exhaust that quickly (~1.5 days). On a private repo, switch to `cron: '*/5 * * * *'` with `MAX_ATTEMPTS: '1'` (or run on a free-tier always-on host).
   - **Public repo:** Standard GitHub-hosted runners are free (secrets remain encrypted in GitHub Secrets, never committed to code). Note that heavy 24/7 looping is discouraged; always keep backoff enabled and let the workflow auto-disable on success.

## Required GitHub Secrets
Go to your repository: **Settings → Secrets and variables → Actions → New repository secret**

| Secret Name | Where to find it in OCI Console |
|---|---|
| `OCI_USER_OCID` | Profile icon → **My Profile** → Copy User OCID (`ocid1.user.oc1..`) |
| `OCI_TENANCY_OCID` | Profile icon → **Tenancy** → Copy Tenancy OCID (`ocid1.tenancy.oc1..`) |
| `OCI_FINGERPRINT` | Profile → **Tokens and Keys** → **API Keys** → Add API Key → Download `.pem` private key → Copy fingerprint |
| `OCI_PRIVATE_KEY` | Full contents of the downloaded `.pem` file (`-----BEGIN PRIVATE KEY-----` ... `-----END PRIVATE KEY-----`) |
| `OCI_REGION` | Region identifier (e.g. `ap-mumbai-1`, `ap-hyderabad-1`, `us-ashburn-1`) |
| `OCI_SUBNET_OCID` | **Networking → Virtual Cloud Networks → Your VCN → Public Subnet** → Copy OCID (`ocid1.subnet.oc1..`) |
| `SSH_PUBLIC_KEY` | Your SSH public key (`.pub` file contents, e.g. `ssh-ed25519 AAAA...`) |

### Optional Secrets
- `OCI_COMPARTMENT_OCID` — Defaults to `OCI_TENANCY_OCID` (root compartment) if omitted.
- `OCI_AVAILABILITY_DOMAIN` — Specific AD (or comma-separated ADs). If omitted, cycles through all ADs in the region automatically.
- `OCI_IMAGE_OCID` — Specific image OCID. If omitted, automatically selects the latest standard `Canonical Ubuntu 24.04` image for `VM.Standard.A1.Flex`.
- `TELEGRAM_BOT_TOKEN` & `TELEGRAM_CHAT_ID` — Optional Telegram alert when the VM is created.

## How to Deploy
1. Create a new GitHub repository and push this folder to the `main` branch.
2. Add the secrets listed above in **Settings → Secrets and variables → Actions**.
3. Open the **Actions** tab → select **OCI ARM VM Auto-Retry** → click **Run workflow** once to test manually.
4. Once confirmed, the scheduled workflow keeps retrying until the VM is created, prints the VM OCID in the run summary, sends an optional Telegram message, and automatically disables itself.
