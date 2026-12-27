# Twiggy Genie — Production Operations Runbook

This runbook documents production deployment, health probes, distributed Redis HA & rate limiting, authenticated encrypted PostgreSQL backup/restore/key-rotation procedures, TLS reverse proxies, and scheduled retention maintenance (**F-09**, **F-19**, **F-24**, **O-2** through **O-8**).

---

## 1. Production Deployment (`docker-compose.prod.yml`)

Use [docker-compose.prod.yml](file:///Users/sahilnayak/Desktop/India%20AI%20Open/docker-compose.prod.yml) rather than the local development compose file:

- **Mandatory Secrets (fail-fast if missing):** `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `JWT_SECRET` (32+ char high-entropy random secret generated via `openssl rand -hex 32`), `GEMINI_API_KEY`, `APP_ORIGIN` (`https://...`).
- **Network Isolation:** `postgres` and `redis` attach strictly to the `internal: true` bridge network with zero host ports published.
- **Non-Root Containers & Limits:** `backend` runs as `appuser` (`2.0 CPU / 1024 MiB`), `frontend` runs as `node` (`1.0 CPU / 512 MiB`), `postgres` (`2.0 CPU / 1024 MiB`), `redis` (`0.5 CPU / 320 MiB`).
- **Graceful Shutdown & Horizontal Scaling:** Backend runs `uvicorn --workers 1 --timeout-graceful-shutdown 30` with `stop_grace_period: 35s`. Scale horizontally via multiple container replicas (`--scale backend=N` or Kubernetes Deployment replicas) rather than multi-worker processes inside one container so Prometheus metrics (`RateLimiterMetrics`) and per-conversation turn locks stay strictly consistent per replica.
- **Trusted Proxy Isolation (`A-03`):** Production requires non-empty, non-wildcard `TRUSTED_PROXY_IPS` (defaults to `172.28.0.20/32` matching the `frontend` BFF container's static IP on the `172.28.0.0/24` `internal` network in `docker-compose.prod.yml`).
- **Metrics Security (`A-08`):** `GET /metrics` is disabled (`404`) in production unless a strong `METRICS_BEARER_TOKEN` is configured, and must additionally be restricted to private monitoring CIDRs at the reverse proxy.
- **Default Production Model:** `GEMINI_MODEL=gemini-3.5-flash-lite`.
- **Eval Endpoint:** Disabled by default (`ENABLE_EVAL_TOKEN_ENDPOINT=false`, `ALLOW_EVAL_TOKEN_IN_PRODUCTION=false`). If ever enabled in production, startup requires a strong `EVAL_TOKEN_HEADER_SECRET`.

---

## 2. Health, Readiness & Prometheus Metrics Probes

| Endpoint | Checks | Purpose |
| :--- | :--- | :--- |
| `GET /livez` | Process event loop only (no DB or Redis) | Liveness probe — prevents restart loops during transient dependency blips. |
| `GET /readyz` | PostgreSQL `SELECT 1` + Redis write-readiness probe (`SET NX PX 5000` + `DELETE`) + read-only memory/eviction telemetry | Readiness probe — drains traffic (`503`) if PostgreSQL or Redis is unreachable, OOM, or `READONLY`. |
| `GET /health` | PostgreSQL `SELECT 1` | Backward-compatible health check retained from Phase 1. |
| `GET /metrics` | Strictly read-only Prometheus text exposition (`INFO memory`/`stats`/`replication` + in-process counters; **zero Redis writes**; guarded by `METRICS_BEARER_TOKEN` + proxy CIDR allowlist) | Survives Redis OOM, `READONLY`, and connection loss with HTTP `200`, exposing `twiggy_redis_up`, `twiggy_redis_readonly`, `twiggy_redis_oom_saturated`, memory utilization, evictions, and rate-limiter counters/errors. |

---

## 3. Redis Availability, High Availability & Rate Limiting (`F-09`, `O-2`)

### Preferred Production Option: Managed Redis HA
Single-node Redis in [docker-compose.prod.yml](file:///Users/sahilnayak/Desktop/India%20AI%20Open/docker-compose.prod.yml) is suitable for staging or single-host deployments, **not** multi-AZ HA production. For production deployments, point `REDIS_URL` (TLS `rediss://`) at a **managed multi-AZ Redis service** (Google Cloud Memorystore for Redis HA, AWS ElastiCache Multi-AZ with Automatic Failover, or Azure Cache for Redis Zone-Redundant):
- Enable TLS in transit (`rediss://...` + `REDIS_TLS_CA_CERT=/etc/ssl/certs/redis-ca.pem`, `REDIS_TLS_CERT_REQS=required`).
- For self-hosted HA, configure Redis Sentinel (`REDIS_SENTINEL_NODES=sentinel-1:26379,sentinel-2:26379,sentinel-3:26379`, `REDIS_SENTINEL_MASTER_NAME=mymaster`, `REDIS_SENTINEL_PASSWORD=...`, `REDIS_PASSWORD=...`).

### Memory Eviction Policy (`noeviction`) & Availability Trade-Off (`A-01`, `A-05`)
- Production uses a **dedicated rate-limiting Redis instance** configured with `--maxmemory 256mb --maxmemory-policy noeviction` and container `mem_limit: 384m` (128 MiB container headroom above Redis `maxmemory`).
- `_REDIS_SLIDING_WINDOW_LUA` declares the Redis 7 `#!lua` shebang (omitting `allow-oom` and `no-writes`), exiting legacy `EVAL_COMPAT_MODE` so Redis enforces `maxmemory` **upfront before executing `EVALSHA`** even though `ZREMRANGEBYSCORE` runs before `ZADD`.
- **Security Guarantee:** Active sliding-window buckets are **never** silently evicted; an attacker cannot flood Redis with rotating keys to reset an active `429` bucket.
- **Explicit Availability Trade-Off:** Under `noeviction` + `RATE_LIMIT_REDIS_FAILURE_MODE=fail_closed`, if `used_memory` reaches `256mb` (~30,000–50,000 normal active buckets or ~750k–1M single-entry spray keys), rate-limited writes immediately fail closed with HTTP `503 RATE_LIMITER_UNAVAILABLE` until existing 60-second keys expire, and `/readyz` (`check_redis_write_readiness`) immediately marks the replica `503 not_ready` (`reason: "oom"`). To mitigate DDoS memory exhaustion, keep edge/WAF IP throttling in front of Redis and act on `TwiggyRedisMemoryPressureHigh` (`>= 80%`) alerts in [alerts.yml](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/monitoring/alerts.yml).
- Production startup rejects non-`redis` rate-limit backends and rejects `fallback_local` so rate limiting can never silently weaken in production.

---

## 4. TLS Reverse Proxy & Certificate Renewal (`O-6`)

Reference production configurations are provided in:
- [nginx.conf](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/proxy/nginx.conf) (TLS 1.2/1.3, HSTS, ACME webroot passthrough, `proxy_buffering off` + `X-Accel-Buffering: no` + 300s read timeout on `/api/chat/stream`, 128 KiB body limit + 120s timeout on `/mcp`, header sanitization stripping untrusted `Forwarded`/`X-Forwarded-Host`, private-CIDR-only `/metrics`).
- [Caddyfile](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/proxy/Caddyfile) (Automatic ACME HTTPS with TLS 1.2/1.3, `flush_interval -1` on `/api/chat/stream` and `/mcp`, 128 KB body limit on `/mcp` and `/api/chat/stream`, header sanitization, private-CIDR-only `/metrics`).

Set `TRUSTED_PROXY_IPS` in the backend and `TRUST_PROXY_HEADERS=true` in the frontend **only** to the exact proxy IP or CIDR (e.g., `127.0.0.1/32` or the ingress subnet).

### Certificate Renewal Procedures
- **Caddy (automatic):** Caddy renews Let's Encrypt/ZeroSSL certificates automatically 30 days before expiry with zero reload downtime. Verify with `caddy validate --config /etc/caddy/Caddyfile` and monitor TLS expiry via blackbox exporter.
- **Nginx + Certbot:** Renew via ACME HTTP-01 webroot (`/.well-known/acme-challenge/` -> `/var/www/certbot`) using a systemd timer or cron running:
  ```bash
  certbot renew --webroot -w /var/www/certbot --deploy-hook "nginx -t && systemctl reload nginx"
  ```
  Verify dry-run renewal quarterly with `certbot renew --dry-run`.

---

## 5. Encrypted Backups (`TWIGGYGCM2`), Key Escrow & Rotation (`O-3`, `O-4`, `O-5`)

All backups use streaming chunked **AES-256-GCM** (`TWIGGYGCM2` default; full read/verify/decrypt/rekey backward compatibility with `TWIGGYGCM1`). Plaintext dumps are **never** written to disk.

### Format & Header Authentication (`TWIGGYGCM2`)
- Header embeds `MAGIC ("TWIGGYGCM2")`, authenticated `key_id`, per-archive 16-byte random salt (PBKDF2-HMAC-SHA256 `600,000` iterations), 12-byte base nonce, and chunk size.
- The **entire serialized header** (including `key_id`) is bound into every chunk's AES-256-GCM AAD (`FULL_HEADER || chunk_index || is_final`). Any 1-bit modification to `key_id`, ciphertext, chunk ordering, or truncation fails authentication immediately.

### Dual-Custody Key Escrow & Recovery
1. **Generate** a 256-bit passphrase with a unique `key_id` (e.g., `prod-2026-q4`):
   ```bash
   openssl rand -base64 48
   ```
2. **Primary Storage:** Store active `BACKUP_ENCRYPTION_KEY`, `BACKUP_KEY_ID`, and historical `BACKUP_KEYRING_JSON` (`{"prod-2026-q3":"...","prod-2026-q4":"..."}`) in a cloud KMS/Secret Manager (GCP Secret Manager / AWS Secrets Manager) with IAM audit logging and least-privilege access restricted to the backup/restore service account.
3. **Offline Dual-Custody Break-Glass Escrow:** Split the recovery passphrase into 2-of-3 Shamir shares (or two sealed halves held by separate Engineering and Security custodians in hardware-encrypted offline vaults) labeled with `key_id` and SHA-256 fingerprint of the passphrase. Never store the key inside the PostgreSQL volume or the same S3/GCS bucket as the encrypted backups.

### Zero-Plaintext Key Rotation (`inspect` & streaming `rekey`)
```bash
# 1. Inspect archive metadata without needing keys:
PYTHONPATH=backend backend/.venv/bin/python -m app.services.backup_crypto inspect \
  --input /var/backups/twiggy-genie/backup.dump.gcm

# 2. Stream-rekey from old key (or keyring) to a new key_id without writing plaintext to disk:
export BACKUP_KEYRING_JSON='{"prod-2026-q4":"<old-passphrase>"}'
export BACKUP_NEW_ENCRYPTION_KEY="<new-passphrase>"
PYTHONPATH=backend backend/.venv/bin/python -m app.services.backup_crypto rekey \
  --input /var/backups/twiggy-genie/backup.dump.gcm \
  --output /var/backups/twiggy-genie/backup_rotated.dump.gcm \
  --new-key-id prod-2027-q1
```
After rotating all retained backups and updating `BACKUP_KEY_ID` + `BACKUP_ENCRYPTION_KEY` in the scheduler environment, verify with `restore_drill.sh` before retiring the old key from `BACKUP_KEYRING_JSON`.

### Authenticated Off-Site Backup Manifests (`TWIGGYMANIFEST1` — Wave 4A.1)
- Every off-site archive uploaded via `offsite_backup.py` writes a paired `.manifest.json` using the `TWIGGYMANIFEST1` format (`manifest_version`, `filename`, `sha256`, `size_bytes`, `format`, `key_id`, `plaintext_bytes`, `uploaded_at`, `mac_alg="HMAC-SHA256"`, `mac_salt`, `mac`).
- The MAC key is derived from the `key_id` passphrase via **PBKDF2-HMAC-SHA256** (`600,000` iterations) with a domain-separated salt (`TWIGGYMANIFEST1\x00 || random_16B_salt`) followed by **HKDF-SHA256** (`info="twiggy-backup-manifest-hmac-v1"`), guaranteeing cryptographic independence from AES-256-GCM archive keys and nonces.
- The HMAC authenticates the canonical UTF-8 JSON (`sort_keys=True, separators=(",", ":")`) of all metadata fields and is strictly bound to the archive's object filename, byte size, SHA-256 digest, format, `key_id`, and `plaintext_bytes`.
- **Key Rotation & Recovery Implications:** Retain historical passphrases in `BACKUP_KEYRING_JSON` for as long as older backups and their `TWIGGYMANIFEST1` manifests remain in off-site storage. When rotating backups with `backup_crypto rekey`, re-upload the rekeyed archive via `offsite_backup.py upload` so a fresh manifest is signed under the new `key_id` before retiring the old key from `BACKUP_KEYRING_JSON`. Unauthenticated legacy manifests are never accepted as authenticated and never drive destructive retention pruning.

### Scheduled Backups & Off-Site Upload (`O-3`, `O-4`)
- Install [twiggy-backup.service](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/systemd/twiggy-backup.service) + [twiggy-backup.timer](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/systemd/twiggy-backup.timer) (or [twiggy-ops.cron](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/cron/twiggy-ops.cron)).
- `scheduled_backup.sh` enforces non-blocking exclusive `flock` overlap protection (exit `4` + structured JSON telemetry on overlap), runs `backup_postgres.sh`, optionally uploads to `OFFSITE_BACKUP_URI` (`s3://bucket/prefix`, `gs://bucket/prefix`, or `file:///mnt/offsite`), verifies **both** the archive (SHA-256 + full AES-256-GCM) **and** the `TWIGGYMANIFEST1` manifest HMAC **after upload**, and prunes old archives while **strictly retaining at least 3 cryptographically verified backups**, aborting safely if cloud downloads fail, and **never pruning local backups if off-site upload failed**.

---

## 6. Automated Restore Drill (`O-7`)

Run daily (or after any key rotation / Alembic migration):

```bash
export BACKUP_ENCRYPTION_KEY="<passphrase>"   # or BACKUP_KEYRING_JSON
export PGPASSWORD="<postgres-password>"

# Local latest verified backup:
./infra/scripts/restore_drill.sh --host 127.0.0.1 --port 5432 --user twiggy --backup-dir /var/backups/twiggy-genie

# Or download latest from off-site storage and verify end-to-end recovery:
./infra/scripts/restore_drill.sh --host 127.0.0.1 --port 5432 --user twiggy --offsite-uri s3://my-twiggy-backups/prod
```

Guarantees:
- Creates a freshly named `twiggy_restore_drill_<timestamp>_<hex>` database; refuses any protected/production database name (`exit 3`).
- Streams authenticated decryption into `pg_restore` (zero plaintext on disk).
- Verifies Alembic head (`0005_wave3_db_constraints_and_indexes`), `pg_trgm`, `>= 15` tables, Wave 3B constraints/triggers/indexes, `120` restaurants, and `3,000` dishes.
- Always drops the temporary database via `trap EXIT` and emits a structured JSON report.

---

## 7. Scheduled Retention Maintenance (`O-8`)

Install [twiggy-maintenance.service](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/systemd/twiggy-maintenance.service) + [twiggy-maintenance.timer](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/systemd/twiggy-maintenance.timer) (hourly):

```bash
DATABASE_URL="postgresql+asyncpg://..." \
  ./infra/scripts/scheduled_maintenance.sh \
  --lock-file /run/twiggy-genie/maintenance.lock \
  --eval-max-age-minutes 120 \
  --batch-size 500
```

Prevents overlapping runs via exclusive `flock` (`exit 4` on overlap), safely purges expired unreferenced `order_confirmations`, expired `revoked_tokens`, and expired `is_eval_user=true` accounts, and emits structured JSON telemetry (`duration_seconds`, `status`, row counts, zero secrets).
