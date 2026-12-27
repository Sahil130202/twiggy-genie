#!/usr/bin/env bash
# ==============================================================================
# Twiggy Genie — Authenticated AES-256-GCM PostgreSQL Backup Script (F-24, O-5)
#
# Streams `pg_dump --format=custom` directly into `app.services.backup_crypto`
# (`TWIGGYGCM2` AES-256-GCM + authenticated key_id + PBKDF2-HMAC-SHA256 600k)
# so unencrypted dumps NEVER touch disk, then verifies GCM tags immediately.
#
# Required env:
#   BACKUP_ENCRYPTION_KEY   Passphrase (>= 16 chars) or BACKUP_KEYRING_JSON
#   PGPASSWORD              PostgreSQL password (when using host/port mode)
#
# Optional env:
#   BACKUP_KEY_ID           Authenticated key_id embedded in TWIGGYGCM2 header (default: default)
# ==============================================================================
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-${REPO_ROOT}/backend/.venv/bin/python}"

PG_HOST="${PGHOST:-127.0.0.1}"
PG_PORT="${PGPORT:-5432}"
PG_USER="${PGUSER:-twiggy}"
PG_DATABASE="${PGDATABASE:-twiggy_genie}"
KEY_ID="${BACKUP_KEY_ID:-default}"
ARCHIVE_FORMAT="v2"
OUTPUT_PATH=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) PG_HOST="$2"; shift 2 ;;
    --port) PG_PORT="$2"; shift 2 ;;
    --user) PG_USER="$2"; shift 2 ;;
    --database) PG_DATABASE="$2"; shift 2 ;;
    --key-id) KEY_ID="$2"; shift 2 ;;
    --format) ARCHIVE_FORMAT="$2"; shift 2 ;;
    --output) OUTPUT_PATH="$2"; shift 2 ;;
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

if [[ -z "${OUTPUT_PATH}" ]]; then
  mkdir -p "${REPO_ROOT}/backups"
  OUTPUT_PATH="${REPO_ROOT}/backups/${PG_DATABASE}_$(date -u +%Y%m%dT%H%M%SZ).dump.gcm"
fi

mkdir -p "$(dirname "${OUTPUT_PATH}")"
TMP_OUTPUT="${OUTPUT_PATH}.tmp.$$"
trap 'rm -f "${TMP_OUTPUT}"' EXIT

# Stream pg_dump directly into AES-256-GCM encryption (zero plaintext on disk).
pg_dump \
  --host="${PG_HOST}" \
  --port="${PG_PORT}" \
  --username="${PG_USER}" \
  --dbname="${PG_DATABASE}" \
  --format=custom \
  --no-owner \
  --no-privileges \
  | PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.backup_crypto encrypt \
      --input - \
      --output "${TMP_OUTPUT}" \
      --key-id "${KEY_ID}" \
      --format "${ARCHIVE_FORMAT}"

# Authenticate every GCM chunk before promoting atomic output file.
PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.backup_crypto verify \
  --input "${TMP_OUTPUT}"

mv "${TMP_OUTPUT}" "${OUTPUT_PATH}"
chmod 600 "${OUTPUT_PATH}"
echo "BACKUP_SUCCESS path=${OUTPUT_PATH} key_id=${KEY_ID} format=${ARCHIVE_FORMAT}"
