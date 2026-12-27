#!/usr/bin/env bash
# ==============================================================================
# Twiggy Genie — Isolated Live Full-Stack Playwright Chromium E2E Runner (O-1, A-11)
#
# Guarantees:
# 1. Uses a dedicated disposable `twiggy_genie_e2e` database — NEVER mutates
#    `twiggy_genie`, `twiggy_genie_eval`, or `twiggy_genie_test`.
# 2. Migrates (`alembic upgrade head`) and seeds (`app.seed.load_dataset`) fresh.
# 3. Runs real Chromium against live Next.js + live FastAPI + PostgreSQL 16 + Redis 7:
#    - Suite 1 (`e2e/twiggy_e2e.spec.ts`, standard 300s confirmation TTL)
#    - Suite 2 (`e2e/expiry_and_replay.spec.ts`, real 3s wall-clock TTL expiry + single-use replay)
# 4. ALWAYS terminates servers and drops `twiggy_genie_e2e` in `trap cleanup EXIT`.
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

PG_HOST="${PGHOST:-127.0.0.1}"
PG_PORT="${PGPORT:-55432}"
PG_USER="${PGUSER:-twiggy}"
PG_PASSWORD="${PGPASSWORD:-twiggy_dev_password}"
PG_ADMIN_DB="${PG_ADMIN_DB:-postgres}"
E2E_DB_NAME="${E2E_DB_NAME:-twiggy_genie_e2e}"

# Safety guard: NEVER allow E2E runner to touch persistent or eval/test databases.
if [[ ! "${E2E_DB_NAME}" =~ ^twiggy_genie_e2e(_[a-z0-9_]{1,20})?$ ]]; then
  echo "ERROR: E2E_DB_NAME must match ^twiggy_genie_e2e(_[a-z0-9_]{1,20})?$ (got '${E2E_DB_NAME}')." >&2
  exit 3
fi

E2E_BACKEND_PORT="${E2E_BACKEND_PORT:-8100}"
E2E_FRONTEND_PORT="${E2E_FRONTEND_PORT:-3100}"
E2E_DATABASE_URL="postgresql+asyncpg://${PG_USER}:${PG_PASSWORD}@${PG_HOST}:${PG_PORT}/${E2E_DB_NAME}"
E2E_REDIS_URL="${E2E_REDIS_URL:-redis://:test_redis_pass_3c@127.0.0.1:56379/0}"
E2E_JWT_SECRET="${E2E_JWT_SECRET:-wave4a-e2e-jwt-secret-key-at-least-32-chars-ok}"

BACKEND_PID=""
FRONTEND_PID=""
DB_CREATED="false"
TMP_LOGS="$(mktemp -d)"

stop_backend() {
  if [[ -n "${BACKEND_PID}" ]]; then
    kill "${BACKEND_PID}" >/dev/null 2>&1 || true
    wait "${BACKEND_PID}" >/dev/null 2>&1 || true
    BACKEND_PID=""
  fi
}

cleanup() {
  if [[ -n "${FRONTEND_PID}" ]]; then
    kill "${FRONTEND_PID}" >/dev/null 2>&1 || true
    wait "${FRONTEND_PID}" >/dev/null 2>&1 || true
    FRONTEND_PID=""
  fi
  stop_backend
  if [[ "${DB_CREATED}" == "true" ]]; then
    PGPASSWORD="${PG_PASSWORD}" psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${PG_ADMIN_DB}" --quiet \
      -v target_db="${E2E_DB_NAME}" \
      -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :'target_db' AND pid <> pg_backend_pid();" >/dev/null 2>&1 || true
    PGPASSWORD="${PG_PASSWORD}" dropdb --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --if-exists -- "${E2E_DB_NAME}" >/dev/null 2>&1 || true
  fi
  rm -rf "${TMP_LOGS}"
}
trap cleanup EXIT

# 1. Create fresh isolated twiggy_genie_e2e database, migrate, and seed.
PGPASSWORD="${PG_PASSWORD}" psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${PG_ADMIN_DB}" --quiet \
  -v target_db="${E2E_DB_NAME}" \
  -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :'target_db' AND pid <> pg_backend_pid();" >/dev/null 2>&1 || true
PGPASSWORD="${PG_PASSWORD}" dropdb --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --if-exists -- "${E2E_DB_NAME}" >/dev/null 2>&1 || true
PGPASSWORD="${PG_PASSWORD}" createdb --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" -- "${E2E_DB_NAME}"
DB_CREATED="true"

(
  cd "${REPO_ROOT}/backend"
  DATABASE_URL="${E2E_DATABASE_URL}" .venv/bin/alembic upgrade head >/dev/null
  DATABASE_URL="${E2E_DATABASE_URL}" .venv/bin/python -m app.seed.load_dataset >/dev/null
)

start_backend() {
  local ttl_seconds="$1"
  stop_backend
  (
    cd "${REPO_ROOT}/backend"
    exec env \
      ENVIRONMENT=test \
      DATABASE_URL="${E2E_DATABASE_URL}" \
      RATE_LIMIT_BACKEND=redis \
      REDIS_URL="${E2E_REDIS_URL}" \
      RATE_LIMIT_REDIS_FAILURE_MODE=fail_closed \
      JWT_SECRET="${E2E_JWT_SECRET}" \
      CORS_ORIGINS="http://127.0.0.1:${E2E_FRONTEND_PORT}" \
      CONFIRMATION_TTL_SECONDS="${ttl_seconds}" \
      LLM_PROVIDER=mock \
      E2E_MOCK_SCENARIO=true \
      .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${E2E_BACKEND_PORT}"
  ) >"${TMP_LOGS}/backend_${ttl_seconds}.log" 2>&1 &
  BACKEND_PID=$!

  for _ in $(seq 1 40); do
    if curl -sf "http://127.0.0.1:${E2E_BACKEND_PORT}/readyz" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.25
  done
  echo "ERROR: E2E backend (ttl=${ttl_seconds}) failed /readyz:" >&2
  cat "${TMP_LOGS}/backend_${ttl_seconds}.log" >&2
  exit 1
}

# 2. Start live FastAPI backend (standard 300s TTL) & live Next.js production server.
start_backend 300

(
  cd "${REPO_ROOT}/frontend"
  exec env \
    NODE_ENV=production \
    APP_ORIGIN="http://127.0.0.1:${E2E_FRONTEND_PORT}" \
    COOKIE_SECURE=false \
    TRUST_PROXY_HEADERS=false \
    BACKEND_INTERNAL_URL="http://127.0.0.1:${E2E_BACKEND_PORT}" \
    npx next start -H 127.0.0.1 -p "${E2E_FRONTEND_PORT}"
) >"${TMP_LOGS}/frontend.log" 2>&1 &
FRONTEND_PID=$!

for _ in $(seq 1 40); do
  if curl -sf "http://127.0.0.1:${E2E_FRONTEND_PORT}/login" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done
if ! curl -sf "http://127.0.0.1:${E2E_FRONTEND_PORT}/login" >/dev/null 2>&1; then
  echo "ERROR: E2E frontend failed to start:" >&2
  cat "${TMP_LOGS}/frontend.log" >&2
  exit 1
fi

cd "${REPO_ROOT}/frontend"
if [[ $# -gt 0 ]]; then
  E2E_BASE_URL="http://127.0.0.1:${E2E_FRONTEND_PORT}" \
  E2E_BACKEND_URL="http://127.0.0.1:${E2E_BACKEND_PORT}" \
  npx playwright test "$@"
else
  # Suite 1: Main 15-flow E2E suite + Multi-tab cart optimistic concurrency (300s confirmation TTL)
  E2E_BASE_URL="http://127.0.0.1:${E2E_FRONTEND_PORT}" \
  E2E_BACKEND_URL="http://127.0.0.1:${E2E_BACKEND_PORT}" \
  npx playwright test e2e/twiggy_e2e.spec.ts e2e/cart_concurrency.spec.ts

  # Suite 2: Real wall-clock preview TTL expiry (3s) + single-use confirmation replay (A-11)
  start_backend 3
  E2E_BASE_URL="http://127.0.0.1:${E2E_FRONTEND_PORT}" \
  E2E_BACKEND_URL="http://127.0.0.1:${E2E_BACKEND_PORT}" \
  npx playwright test e2e/expiry_and_replay.spec.ts
fi
