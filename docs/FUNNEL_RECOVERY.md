# Twiggy Genie — Tailscale Funnel Restart & Recovery Guide

This guide documents how to operate, restart, verify, and shut down the **₹0 live demo deployment** running via Docker Compose (`twiggy-funnel`) and **Tailscale Funnel** on macOS.

> [!WARNING]
> **Availability limitation:** This demo is served from a local Mac via Tailscale Funnel — **it is NOT 24/7 cloud hosting.** If the Mac sleeps, loses power, disconnects from the internet, or exits Docker Desktop, `https://twiggy-genie.tailf69fc0.ts.net` goes offline until restarted. Keep the Mac plugged in and awake (e.g. `caffeinate -dims`) during demo/judging windows. For permanent 24/7 uptime, use [render.yaml](file:///Users/sahilnayak/Desktop/India%20AI%20Open/render.yaml) (Render + Neon + Upstash + Vercel) or [FREE_VM_DEPLOYMENT.md](file:///Users/sahilnayak/Desktop/India%20AI%20Open/docs/FREE_VM_DEPLOYMENT.md) (Oracle Cloud Always Free).

---

## 1. Architecture & Exposed Surfaces

- **Public URL:** `https://twiggy-genie.tailf69fc0.ts.net` (Let's Encrypt TLS terminated by Tailscale Funnel)
- **Single local proxy target:** `127.0.0.1:18080` (`twiggy-funnel-caddy-1` running [Caddyfile.funnel](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/proxy/Caddyfile.funnel))
- **Internal-only (zero host ports):** `postgres` (`postgres:16-alpine`, persistent volume `postgres_funnel_data`), `redis` (`redis:7-alpine`, `256 MiB`, `noeviction`, `fail_closed`), `backend` (`appuser`), `frontend` (`node`).
- **Loopback-only monitoring:** `prometheus` (`127.0.0.1:19090` — blocked publicly with `403` on `/metrics`).
- **Secrets location:** `$HOME/.local/state/twiggy-funnel/.env.funnel` (`chmod 600`) — outside the Git repository and never committed.

---

## 2. Start / Restart Procedure

```bash
# 1. Start (or recover) all 6 Docker containers using persistent volume postgres_funnel_data
docker compose -p twiggy-funnel \
  --env-file "$HOME/.local/state/twiggy-funnel/.env.funnel" \
  -f docker-compose.funnel.yml --profile monitoring up -d

# 2. Ensure userspace tailscaled daemon is running (preserves cert & login state)
/opt/homebrew/opt/tailscale/bin/tailscaled \
  --tun=userspace-networking \
  --statedir="$HOME/.local/state/twiggy-tailscale" \
  --state="$HOME/.local/state/twiggy-tailscale/tailscaled.state" \
  --socket="$HOME/.local/state/twiggy-tailscale/tailscaled.sock" \
  --port=0 > "$HOME/.local/state/twiggy-tailscale/tailscaled.log" 2>&1 &

# 3. Ensure Funnel is routing HTTPS 443 -> 127.0.0.1:18080
tailscale --socket="$HOME/.local/state/twiggy-tailscale/tailscaled.sock" funnel --bg 18080
```

---

## 3. Health & Recovery Verification

```bash
# Container health
docker ps --filter "name=twiggy-funnel" --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'

# Local proxy probes
curl -sS -o /dev/null -w "livez=%{http_code}\n"   http://127.0.0.1:18080/livez
curl -sS -o /dev/null -w "readyz=%{http_code}\n"  http://127.0.0.1:18080/readyz
curl -sS -o /dev/null -w "metrics=%{http_code}\n" http://127.0.0.1:18080/metrics   # expect 403

# Tailscale Funnel status
tailscale --socket="$HOME/.local/state/twiggy-tailscale/tailscaled.sock" funnel status

# Flush macOS DNS cache if your own browser cached an old NXDOMAIN
sudo dscacheutil -flushcache && sudo killall -HUP mDNSResponder
```

---

## 4. Keep Mac Awake During Demo / Judging

```bash
# Run in a terminal while plugged into power
caffeinate -dims
```

---

## 5. Graceful Shutdown / Disable Public Access

```bash
# Disable public Funnel immediately (stops external access in seconds)
tailscale --socket="$HOME/.local/state/twiggy-tailscale/tailscaled.sock" funnel --https=443 off

# Stop containers WITHOUT deleting persistent database volume
docker compose -p twiggy-funnel \
  --env-file "$HOME/.local/state/twiggy-funnel/.env.funnel" \
  -f docker-compose.funnel.yml --profile monitoring down
```

*(Never pass `-v` unless you intentionally want to wipe `postgres_funnel_data`.)*
