#!/usr/bin/env bash
# ==============================================================================
# Twiggy Genie — Live Full-Stack Playwright Chromium E2E Runner (O-1)
#
# Starts live FastAPI (PostgreSQL 16 + Redis 7 + DeterministicE2EMockProvider)
# and live Next.js production server, runs the Chromium Playwright suite, and
# tears down both processes cleanly via trap EXIT.
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

E2E_BACKEND_PORT="${E2E_BACKEND_PORT:-8100}"
E2E_FRONTEND_PORT="${E2E_FRONTEND_PORT:-3100}"
E2E_DATABASE_URL="${E2E_DATABASE_URL:-postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_eval}"
E2E_REDIS_URL="${E2E_REDIS_URL:-redis://:test_redis_pass_3c@127.0.0.1:56379/0}"
E2E_JWT_SECRET="${E2E_JWT_SECRET:-wave3c-e2e-jwt-secret-key-at-least-32-chars-ok}"

BACKEND_PID=""
FRONTEND_PID=""
TMP_LOGS="$(mktemp -d)"

cleanup() {
  if [[ -n "${FRONTEND_PID}" ]]; then
    kill "${FRONTEND_PID}" >/dev/null 2>&1 || true
    wait "${FRONTEND_PID}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${BACKEND_PID}" ]]; then
    kill "${BACKEND_PID}" >/dev/null 2>&1 || true
    wait "${BACKEND_PID}" >/dev/null 2>&1 || true
  fi
  rm -rf "${TMP_LOGS}"
}
trap cleanup EXIT

# 1. Start live FastAPI backend with real PostgreSQL 16 + Redis 7 + E2E mock provider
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
    LLM_PROVIDER=mock \
    E2E_MOCK_SCENARIO=true \
    .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${E2E_BACKEND_PORT}"
) >"${TMP_LOGS}/backend.log" 2>&1 &
BACKEND_PID=$!

# 2. Wait for backend /readyz (confirms live PostgreSQL 16 + Redis 7)
for _ in $(seq 1 40); do
  if curl -sf "http://127.0.0.1:${E2E_BACKEND_PORT}/readyz" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done
if ! curl -sf "http://127.0.0.1:${E2E_BACKEND_PORT}/readyz" >/dev/null 2>&1; then
  echo "ERROR: E2E backend failed /readyz:" >&2
  cat "${TMP_LOGS}/backend.log" >&2
  exit 1
fi

# 3. Start live Next.js production server against the live backend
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

# 4. Run real Chromium Playwright E2E suite
cd "${REPO_ROOT}/frontend"
E2E_BASE_URL="http://127.0.0.1:${E2E_FRONTEND_PORT}" \
E2E_BACKEND_URL="http://127.0.0.1:${E2E_BACKEND_PORT}" \
npx playwright test "$@"
