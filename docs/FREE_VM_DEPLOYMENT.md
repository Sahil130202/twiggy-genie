# Twiggy Genie — Zero-Cost Single-VM Deployment Guide (Oracle Cloud Always Free)

This guide deploys the complete, unweakened Twiggy Genie stack on **one ₹0 Oracle Cloud Always Free `VM.Standard.A1.Flex` VM** (2 OCPUs, 12 GB RAM, ARM64) with automatic **Let's Encrypt TLS** via Caddy v2.

> [!CAUTION]
> **Cost-safety rule:** Stay strictly on the **Always Free** tier (`VM.Standard.A1.Flex` ≤ 2 OCPUs / ≤ 12 GB RAM, boot volume ≤ 200 GB total). Do **not** upgrade to Pay-As-You-Go unless you explicitly accept billing risk, and create a **\$0 / \$1 Budget Alert** immediately after signup.

---

## 1. Create the Free VM (Manual User Step — Requires Card Verification)

1. Sign up at [cloud.oracle.com/free](https://www.oracle.com/free) using your real identity and a standard credit/debit card (Oracle performs a temporary verification authorization hold — typically ~\$100 USD equivalent — that is automatically reversed; virtual/prepaid cards are often rejected).
2. Choose a home region close to your users (e.g., `ap-mumbai-1` or `ap-hyderabad-1`).
3. Create an **Always Free-eligible** Compute Instance:
   - **Image:** Ubuntu 24.04 Minimal (`aarch64` / ARM64)
   - **Shape:** `VM.Standard.A1.Flex` — **2 OCPUs, 12 GB RAM** (Always Free max: 1,500 OCPU-hrs & 9,000 GB-hrs/mo)
   - **Boot Volume:** 50 GB (well within 200 GB Always Free allowance)
   - **Public IPv4:** Assign a public IPv4 address (note: Oracle includes Always Free ephemeral/reserved public IPv4)
   - **SSH Key:** Upload your local SSH public key (`~/.ssh/id_ed25519.pub`)
   - *Tip:* If your home region shows **"Out of capacity"**, retry another Availability Domain or wait and retry — do **not** pick a paid shape.
4. Configure **VCN Security List** ingress rules (allow **only** these ports):
   - TCP `22` (restrict to your own IP `/32`!)
   - TCP `80` (source `0.0.0.0/0` — Let's Encrypt HTTP-01 + HTTP→HTTPS redirect)
   - TCP `443` (source `0.0.0.0/0` — HTTPS)
   - UDP `443` (source `0.0.0.0/0` — HTTP/3 optional)
   - **Do NOT open** `5432`, `6379`, `8000`, `3000`, or `9090`.
5. Also allow `80`/`443` in Ubuntu's default `iptables`/`ufw` on the VM (Oracle Ubuntu images block non-SSH ports in host `iptables` by default).

---

## 2. Choose a Free HTTPS Subdomain (₹0)

- **Instant zero-signup option (`sslip.io`):** If your VM public IP is `203.0.113.10`, set `APP_DOMAIN=203-0-113-10.sslip.io`. No registration needed — Let's Encrypt issues a real TLS certificate automatically.
- **Persistent named option (`duckdns.org`):** Sign in at [duckdns.org](https://www.duckdns.org), claim `<name>.duckdns.org`, point it to your VM IP, and set `APP_DOMAIN=<name>.duckdns.org`.

---

## 3. Install Docker & Clone Private Repo on the VM

```bash
ssh ubuntu@<VM_PUBLIC_IP>

# Install Docker Engine + Compose v2
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
newgrp docker

# Clone your PRIVATE GitHub repository (use a fine-grained read-only PAT or deploy key)
git clone https://github.com/Sahil130202/twiggy-genie.git
cd twiggy-genie
```

---

## 4. Configure Secrets Securely (Never Committed)

Create `.env.free-vm.local` (`chmod 600`) from [env.free-vm.example](file:///Users/sahilnayak/Desktop/India%20AI%20Open/env.free-vm.example):

```bash
cp env.free-vm.example .env.free-vm.local
chmod 600 .env.free-vm.local

# Generate unique strong secrets directly on the VM
sed -i "s|^JWT_SECRET=.*|JWT_SECRET=$(openssl rand -hex 32)|" .env.free-vm.local
sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(openssl rand -hex 24)|" .env.free-vm.local
sed -i "s|^REDIS_PASSWORD=.*|REDIS_PASSWORD=$(openssl rand -hex 24)|" .env.free-vm.local
sed -i "s|^METRICS_BEARER_TOKEN=.*|METRICS_BEARER_TOKEN=$(openssl rand -hex 32)|" .env.free-vm.local
sed -i "s|^BACKUP_ENCRYPTION_KEY=.*|BACKUP_ENCRYPTION_KEY=$(openssl rand -base64 48 | tr -d '\n')|" .env.free-vm.local
sed -i "s|^RELEASE_TAG=.*|RELEASE_TAG=$(git rev-parse --short HEAD)|" .env.free-vm.local
```

Then set `APP_DOMAIN`, `ACME_EMAIL`, and copy your existing `GEMINI_API_KEY` from your local machine's `.env` into `.env.free-vm.local` (via SSH editor or `scp`, never via Git or chat logs).

If enabling Prometheus monitoring (`--profile monitoring`):
```bash
mkdir -p secrets && chmod 700 secrets
grep '^METRICS_BEARER_TOKEN=' .env.free-vm.local | cut -d= -f2- | tr -d '\n' > secrets/metrics_bearer_token
chmod 600 secrets/metrics_bearer_token
```

---

## 5. Build, Migrate, Seed & Launch

```bash
# Build ARM64 images and start Postgres + Redis first
docker compose --env-file .env.free-vm.local -f docker-compose.free-vm.yml up -d --build postgres redis

# Apply Alembic head (0005_wave3_db_constraints_and_indexes) and seed 120 restaurants / 3,000 dishes
docker compose --env-file .env.free-vm.local -f docker-compose.free-vm.yml run --rm backend alembic upgrade head
docker compose --env-file .env.free-vm.local -f docker-compose.free-vm.yml run --rm backend alembic check
docker compose --env-file .env.free-vm.local -f docker-compose.free-vm.yml run --rm backend python -m app.seed.load_dataset

# Start full stack (with loopback-only Prometheus)
docker compose --env-file .env.free-vm.local -f docker-compose.free-vm.yml --profile monitoring up -d
```

---

## 6. Verify Live Deployment

- `https://<APP_DOMAIN>/` → Next.js app over valid Let's Encrypt TLS
- `https://<APP_DOMAIN>/livez` → `200`
- `https://<APP_DOMAIN>/readyz` → `200` (`database.status == "connected"`, `redis.write_ready == true`)
- `https://<APP_DOMAIN>/metrics` → `403 Forbidden` (blocked publicly!)
- `https://<APP_DOMAIN>/docs` → `404 Not Found` (disabled in hardened mode!)
- `https://<APP_DOMAIN>/api/eval/token` → `403 Forbidden` (disabled!)
- Access Prometheus privately anytime via SSH tunnel: `ssh -L 9090:127.0.0.1:9090 ubuntu@<VM_PUBLIC_IP>` → `http://127.0.0.1:9090`.

---

## 7. Automated Encrypted Backups (`TWIGGYGCM2` + `TWIGGYMANIFEST1`)

Keep the backup cron job from `infra/cron/twiggy-ops.cron` storing encrypted archives locally (or in Oracle Always Free 20 GB Object Storage bucket) — plaintext dumps are never written to disk.
