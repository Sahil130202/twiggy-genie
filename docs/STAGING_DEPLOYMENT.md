# Twiggy Genie — Private Staging Deployment & Rollback Runbook (Wave 5)

This runbook defines the exact infrastructure prerequisites, immutable release build steps, pre-migration safety checklist, verification gates, and rollback procedure for deploying Twiggy Genie to an isolated **private staging** environment.

> [!IMPORTANT]
> Never reuse production credentials, JWT secrets, backup keys, databases, Redis instances, or storage buckets in staging. Never expose staging publicly without VPN, Identity-Aware Proxy (IAP), or explicit IP allowlisting.

---

## 1. Infrastructure Prerequisites Required Before Deployment

Before executing a private staging deployment, provision or designate the following isolated staging resources:

| Component | Requirement | Notes |
| :--- | :--- | :--- |
| **Hosting Target** | Dedicated private staging VM/cluster (e.g., GCP Compute Engine / Cloud Run / GKE, AWS EC2 / ECS, or private Linux host with Docker Engine 24+ and Compose v2) | Separate cloud project/account or isolated VPC from production. |
| **Database** | Dedicated **PostgreSQL 16** (`twiggy_genie_staging`) with `pg_trgm` enabled | Private network only; zero connectivity to production or `twiggy_genie_eval`. |
| **Redis** | Dedicated **Redis 7** (`--maxmemory 256mb --maxmemory-policy noeviction`), preferably managed Multi-AZ HA with `rediss://` TLS | Required for `RATE_LIMIT_BACKEND=redis` + `RATE_LIMIT_REDIS_FAILURE_MODE=fail_closed`. |
| **Off-Site Backup Storage** | Dedicated staging object-storage bucket (`gs://<staging-bucket>/twiggy-genie-staging` or `s3://<staging-bucket>/twiggy-genie-staging`) | Least-privilege IAM service account; separate from production backup bucket. |
| **DNS & TLS** | Private or staging DNS hostname (e.g., `staging.twiggy.example.com`) + valid TLS 1.2/1.3 certificate (ACME/Let's Encrypt or cloud managed cert) | Served via [nginx.staging.conf](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/proxy/nginx.staging.conf) or Caddy with VPN / IAP / IP allowlist. |
| **Secret Management** | Cloud Secret Manager (GCP/AWS) or `chmod 600` host secrets outside Git | Populate all 16+ variables in [env.staging.example](file:///Users/sahilnayak/Desktop/India%20AI%20Open/env.staging.example). |
| **Monitoring & Alerting** | Prometheus scraping `/metrics` with `METRICS_BEARER_TOKEN` + Alertmanager receiver (staging Slack/email/PagerDuty) | Uses [prometheus.staging.yml](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/monitoring/prometheus.staging.yml) and [alerts.yml](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/monitoring/alerts.yml). |

---

## 2. Immutable SHA-Tagged Release Build

Always build and deploy immutable images tagged with the exact clean Git commit SHA (never untagged `latest`):

```bash
export GIT_SHA="$(git rev-parse --short HEAD)"
export RELEASE_TAG="staging-${GIT_SHA}"
export APP_ORIGIN="https://staging.twiggy.example.com"

# Build immutable backend and frontend images
docker build -t "twiggy-genie/backend:${RELEASE_TAG}" ./backend
docker build --build-arg "NEXT_PUBLIC_API_URL=${APP_ORIGIN}" -t "twiggy-genie/frontend:${RELEASE_TAG}" ./frontend

# Record immutable image IDs / digests before pushing or deploying
docker inspect --format '{{.RepoTags}} {{.Id}} {{.RepoDigests}}' \
  "twiggy-genie/backend:${RELEASE_TAG}" \
  "twiggy-genie/frontend:${RELEASE_TAG}"
```

Verify containers run non-root (`appuser` for backend, `node` for frontend):

```bash
docker inspect --format '{{.Config.User}}' "twiggy-genie/backend:${RELEASE_TAG}"
docker inspect --format '{{.Config.User}}' "twiggy-genie/frontend:${RELEASE_TAG}"
```

---

## 3. Pre-Migration Backup, Migration & Seed Safety

Before running Alembic migrations on the staging database:

1. **Verify target database identity** (must be `twiggy_genie_staging`, never `twiggy_genie` or `twiggy_genie_eval`).
2. **Create a verified encrypted staging backup** (`TWIGGYGCM2` + `TWIGGYMANIFEST1`):
   ```bash
   ./infra/scripts/scheduled_backup.sh \
     --host "${STAGING_PG_HOST}" --port 5432 --user "${POSTGRES_USER}" \
     --database "${POSTGRES_DB}" --key-id "${BACKUP_KEY_ID}" \
     --offsite-uri "${OFFSITE_BACKUP_URI}"
   ```
3. **Apply migrations & verify head (`0005_wave3_db_constraints_and_indexes`):**
   ```bash
   docker compose -f docker-compose.staging.yml run --rm backend alembic upgrade head
   docker compose -f docker-compose.staging.yml run --rm backend alembic current
   docker compose -f docker-compose.staging.yml run --rm backend alembic check
   ```
4. **Seed idempotently and verify exact catalog counts (`120` restaurants, `3,000` dishes) + `pg_trgm`:**
   ```bash
   docker compose -f docker-compose.staging.yml run --rm backend python -m app.seed.load_dataset
   ```

---

## 4. Private Staging Deployment & Health Verification

```bash
docker compose -f docker-compose.staging.yml up -d
```

Verify immediately:
- `GET https://<staging-host>/` -> HTTP `200` (from authorized VPN/IP only; `403` from unauthorized external IPs)
- `GET /livez` -> HTTP `200`
- `GET /readyz` -> HTTP `200` (`database.status == "connected"`, `redis.write_ready == true`)
- `GET /metrics` -> HTTP `401` without token, HTTP `200` with `Authorization: Bearer <METRICS_BEARER_TOKEN>`
- `GET /docs`, `GET /openapi.json` -> HTTP `404`
- `POST /api/eval/token` -> HTTP `403` (unless explicitly enabled with strong `X-Eval-Token-Secret` for bounded M6 evaluation)
- `POST /mcp` -> Streamable HTTP `initialize`, `tools/list` (8 tools), `tools/call` authenticated via Bearer JWT

---

## 5. Rollback Procedure (Section 14)

Prefer an **application rollback with forward-compatible migrations**; do **not** automatically run `alembic downgrade` if it could drop tables or lose staging data.

1. **Record rollback reference before every release:**
   - Previous known-good `RELEASE_TAG` and image digests (`twiggy-genie/backend@sha256:...`, `twiggy-genie/frontend@sha256:...`).
   - Pre-deploy encrypted staging backup filename + `TWIGGYMANIFEST1` SHA-256.
   - Previous staging environment configuration revision in Secret Manager.
2. **Execute application rollback:**
   ```bash
   export RELEASE_TAG="<previous-known-good-staging-sha>"
   docker compose -f docker-compose.staging.yml up -d --no-build backend frontend
   ```
3. **If a schema regression requires database restoration (only after verifying backup integrity):**
   - Stop `backend` traffic (`docker compose -f docker-compose.staging.yml stop backend`).
   - Run `./infra/scripts/restore_drill.sh` against a disposable database first to confirm backup integrity, then restore to the designated staging database using `infra/scripts/restore_postgres.sh`.
4. **Post-rollback verification:**
   - Confirm `/livez` `200`, `/readyz` `200`, authenticated `/metrics` `200`, `/api/auth/login`, `/mcp` `tools/list`, and a smoke order preview.
