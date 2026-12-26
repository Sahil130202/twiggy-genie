# Twiggy Genie — Production Operations Runbook

This runbook documents production deployment, probes, distributed rate limiting, retention maintenance, and authenticated encrypted PostgreSQL backup/restore procedures introduced in Wave 2C (**F-09**, **F-19**, **F-24**).

---

## 1. Production Deployment (`docker-compose.prod.yml`)

Use [docker-compose.prod.yml](file:///Users/sahilnayak/Desktop/India%20AI%20Open/docker-compose.prod.yml) rather than the local development compose file:

- **Mandatory Secrets (fail-fast if missing):** `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `JWT_SECRET` (32+ char high-entropy random secret generated via `openssl rand -hex 32`), `GEMINI_API_KEY`, `APP_ORIGIN` (`https://...`).
- **Network Isolation:** `postgres` and `redis` attach strictly to the `internal: true` bridge network with zero host ports published.
- **Non-Root Containers & Limits:** `backend` runs as `appuser` (`2.0 CPU / 1024 MiB`), `frontend` runs as `node` (`1.0 CPU / 512 MiB`), `postgres` (`2.0 CPU / 1024 MiB`), `redis` (`0.5 CPU / 320 MiB`).
- **Graceful Shutdown:** Backend runs `uvicorn --workers ${WEB_CONCURRENCY:-2} --timeout-graceful-shutdown 30` with `stop_grace_period: 35s`.
- **Default Production Model:** `GEMINI_MODEL=gemini-3.5-flash-lite`.
- **Eval Endpoint:** Disabled by default (`ENABLE_EVAL_TOKEN_ENDPOINT=false`, `ALLOW_EVAL_TOKEN_IN_PRODUCTION=false`). If ever enabled in production, startup requires a strong `EVAL_TOKEN_HEADER_SECRET`.

---

## 2. Health, Liveness & Readiness Probes

| Endpoint | Checks | Purpose |
| :--- | :--- | :--- |
| `GET /livez` | Process event loop only (no DB or Redis) | Kubernetes/ECS liveness probe — prevents restart loops during transient dependency blips. |
| `GET /readyz` | PostgreSQL `SELECT 1` + Redis `PING` (when Redis backend enabled) | Load balancer / orchestrator readiness probe — drains traffic (`503`) if PostgreSQL or Redis is unreachable. |
| `GET /health` | PostgreSQL `SELECT 1` | Backward-compatible health check retained from Phase 1. |

---

## 3. Distributed Rate Limiting (`F-09`)

- **Production Backend:** `RATE_LIMIT_BACKEND=redis` using an atomic Lua sliding-window script powered by Redis server `TIME` (`PEXPIRE` automatic TTL, immune to worker clock skew).
- **Failure Mode (`RATE_LIMIT_REDIS_FAILURE_MODE`):**
  - `fail_closed` *(production default)*: returns HTTP `503 RATE_LIMITER_UNAVAILABLE` when Redis is unreachable/timed-out/misauthenticated so abuse protection never silently fails open across replicas.
  - `fallback_local` *(explicit opt-in)*: degrades to bounded per-worker `SlidingWindowRateLimiter` (`max_keys=10,000` LRU + TTL eviction) while emitting structured `degraded_rate_limit_protection` warnings and reporting Redis unhealthy on `/readyz`.

---

## 4. PostgreSQL Timeouts & Observability

- **Session Timeouts (configured per connection in `build_async_engine`):**
  - `statement_timeout=15000` (15 s)
  - `lock_timeout=5000` (5 s)
  - `idle_in_transaction_session_timeout=30000` (30 s)
  - `asyncpg command_timeout=20.0` (20 s)
- **Request Correlation & Secret Redaction:** Every HTTP/SSE request receives an `X-Request-Id` header propagated into structured JSON logs (`JsonLogFormatter`). JWTs, Bearer tokens, API keys (`AIza...`, `sk-...`), DB/Redis URL credentials, and sensitive extra keys are scrubbed from messages, extras, and exception tracebacks.

---

## 5. Periodic Retention Maintenance

Run on a scheduled cron / job runner (idempotent, batched):

```bash
cd backend
DATABASE_URL="postgresql+asyncpg://..." uv run python -m app.services.maintenance_service \
  --eval-max-age-minutes 120 \
  --batch-size 500
```

Safely purges:
1. Expired `is_eval_user=true` accounts (preserving regular users, unexpired eval users, and `tool_audit_logs` via `ON DELETE SET NULL`).
2. Expired/invalidated `order_confirmations` not referenced by `orders.confirmation_id` (`NOT EXISTS`).
3. Expired `revoked_tokens` whose JWT `exp` has already elapsed.

---

## 6. Encrypted PostgreSQL Backup & Restore Drill

All backups use streaming chunked **AES-256-GCM** (`TWIGGYGCM1`, PBKDF2-HMAC-SHA256 `600,000` iterations, per-chunk nonce & AAD binding chunk index + final-chunk flag). Plaintext dumps are **never** written to disk.

### Create & Verify an Encrypted Backup

```bash
export BACKUP_ENCRYPTION_KEY="<strong-passphrase-stored-in-secret-manager>"
export PGPASSWORD="<postgres-password>"

./infra/scripts/backup_postgres.sh \
  --host 127.0.0.1 \
  --port 5432 \
  --user twiggy \
  --database twiggy_genie \
  --output /secure/backups/twiggy_$(date -u +%Y%m%dT%H%M%SZ).dump.gcm
```

### Restore Drill (Into a Fresh Disposable Database)

```bash
export BACKUP_ENCRYPTION_KEY="<strong-passphrase>"
export PGPASSWORD="<postgres-password>"

createdb -h 127.0.0.1 -p 5432 -U twiggy twiggy_restore_drill

./infra/scripts/restore_postgres.sh \
  --host 127.0.0.1 \
  --port 5432 \
  --user twiggy \
  --target-db twiggy_restore_drill \
  --input /secure/backups/twiggy_20261226T000000Z.dump.gcm
```

### Production Destruction Guardrails

- `restore_postgres.sh` **refuses** to target `twiggy_genie`, `postgres`, `*prod*`, `*live*`, or any non-empty database unless **both** `--allow-destructive-restore` AND `--confirm-target-db <exact_db_name>` are explicitly passed.
- `restore_postgres.sh` verifies all AES-256-GCM authentication tags **before** running `pg_restore`; any wrong key, bit flip, chunk reordering, or truncation aborts immediately with exit code `2`.
