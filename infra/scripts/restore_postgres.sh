#!/usr/bin/env bash
# ==============================================================================
# Twiggy Genie — Authenticated AES-256-GCM PostgreSQL Restore Script (F-24)
#
# Safety guarantees:
# 1. Authenticates ALL AES-256-GCM chunks BEFORE touching PostgreSQL.
# 2. Never writes unencrypted plaintext dumps to disk (streams into pg_restore).
# 3. Refuses to restore into protected/production database names (`twiggy_genie`,
#    `postgres`, `*prod*`, `*live*`) OR any non-empty database with existing rows
#    unless BOTH `--allow-destructive-restore` AND `--confirm-target-db <name>`
#    are explicitly supplied.
# 4. Runs post-restore integrity checks (`pg_trgm`, `alembic_version`,
#    `restaurants`, `dishes`).
# ==============================================================================
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-${REPO_ROOT}/backend/.venv/bin/python}"

PG_HOST="${PGHOST:-127.0.0.1}"
PG_PORT="${PGPORT:-5432}"
PG_USER="${PGUSER:-twiggy}"
TARGET_DB=""
INPUT_PATH=""
ALLOW_DESTRUCTIVE="false"
CONFIRM_TARGET_DB=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) PG_HOST="$2"; shift 2 ;;
    --port) PG_PORT="$2"; shift 2 ;;
    --user) PG_USER="$2"; shift 2 ;;
    --target-db) TARGET_DB="$2"; shift 2 ;;
    --input) INPUT_PATH="$2"; shift 2 ;;
    --allow-destructive-restore) ALLOW_DESTRUCTIVE="true"; shift 1 ;;
    --confirm-target-db) CONFIRM_TARGET_DB="$2"; shift 2 ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

if [[ -z "${BACKUP_ENCRYPTION_KEY:-}" && -z "${BACKUP_KEYRING_JSON:-}" ]]; then
  echo "ERROR: BACKUP_ENCRYPTION_KEY or BACKUP_KEYRING_JSON must be set." >&2
  exit 2
fi
if [[ -z "${INPUT_PATH}" || ! -f "${INPUT_PATH}" ]]; then
  echo "ERROR: Encrypted backup file not found: ${INPUT_PATH}" >&2
  exit 2
fi
if [[ -z "${TARGET_DB}" ]]; then
  echo "ERROR: --target-db is required." >&2
  exit 2
fi

# Guard 1: Protect production/system database names against accidental destruction.
LOWER_TARGET="$(printf '%s' "${TARGET_DB}" | tr '[:upper:]' '[:lower:]')"
IS_PROTECTED="false"
case "${LOWER_TARGET}" in
  twiggy_genie|postgres|template0|template1|*prod*|*production*|*live*)
    IS_PROTECTED="true"
    ;;
esac

if [[ "${IS_PROTECTED}" == "true" ]]; then
  if [[ "${ALLOW_DESTRUCTIVE}" != "true" || "${CONFIRM_TARGET_DB}" != "${TARGET_DB}" ]]; then
    echo "ERROR: Refusing to restore into protected/production database '${TARGET_DB}'." >&2
    echo "Pass BOTH --allow-destructive-restore AND --confirm-target-db ${TARGET_DB} to override." >&2
    exit 3
  fi
fi

# Guard 2: Verify AES-256-GCM authenticity & integrity BEFORE touching PostgreSQL.
PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.backup_crypto verify \
  --input "${INPUT_PATH}"

# Guard 3: Refuse to overwrite an existing non-empty database unless explicitly permitted.
EXISTING_TABLES="$(psql \
  --host="${PG_HOST}" \
  --port="${PG_PORT}" \
  --username="${PG_USER}" \
  --dbname="${TARGET_DB}" \
  --tuples-only --no-align \
  -c "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE';" \
  | tr -d '[:space:]')"

if [[ "${EXISTING_TABLES:-0}" -gt 0 ]]; then
  if [[ "${ALLOW_DESTRUCTIVE}" != "true" || "${CONFIRM_TARGET_DB}" != "${TARGET_DB}" ]]; then
    echo "ERROR: Target database '${TARGET_DB}' already contains ${EXISTING_TABLES} tables." >&2
    echo "Use a fresh empty database or pass BOTH --allow-destructive-restore AND --confirm-target-db ${TARGET_DB}." >&2
    exit 3
  fi
fi

# Ensure required pg_trgm extension exists before restoring schema/indexes.
psql \
  --host="${PG_HOST}" \
  --port="${PG_PORT}" \
  --username="${PG_USER}" \
  --dbname="${TARGET_DB}" \
  --quiet \
  -c "CREATE EXTENSION IF NOT EXISTS pg_trgm;"

# Stream authenticated decrypted custom-format dump directly into pg_restore (zero plaintext on disk).
RESTORE_FLAGS=(--host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${TARGET_DB}" --no-owner --no-privileges --exit-on-error)
if [[ "${EXISTING_TABLES:-0}" -gt 0 ]]; then
  RESTORE_FLAGS+=(--clean --if-exists)
fi

PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.backup_crypto decrypt \
  --input "${INPUT_PATH}" \
  --output - \
  | pg_restore "${RESTORE_FLAGS[@]}"

# Post-restore verification.
RESTAURANTS_COUNT="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${TARGET_DB}" -tAc "SELECT count(*) FROM restaurants;")"
DISHES_COUNT="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${TARGET_DB}" -tAc "SELECT count(*) FROM dishes;")"
ALEMBIC_REV="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${TARGET_DB}" -tAc "SELECT version_num FROM alembic_version LIMIT 1;")"
HAS_TRGM="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${TARGET_DB}" -tAc "SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm';")"

echo "RESTORE_SUCCESS target_db=${TARGET_DB} alembic_rev=${ALEMBIC_REV} pg_trgm=${HAS_TRGM} restaurants=${RESTAURANTS_COUNT} dishes=${DISHES_COUNT}"
