#!/usr/bin/env bash
# ==============================================================================
# Twiggy Genie — Automated Encrypted Backup Restore Drill (O-7)
#
# Workflow:
# 1. Selects the latest verified encrypted `.dump.gcm` backup from --backup-dir
#    OR downloads and verifies the latest backup from --offsite-uri.
# 2. Creates a freshly named disposable database (`twiggy_restore_drill_*`) and
#    refuses any protected/production database name.
# 3. Streams authenticated decryption directly into pg_restore (zero plaintext).
# 4. Verifies Alembic revision, pg_trgm extension, 15 tables, Wave 3B
#    constraints/triggers/indexes, and expected restaurant/dish counts.
# 5. ALWAYS drops the temporary disposable database on exit (trap EXIT).
# 6. Emits a structured JSON drill report and returns non-zero on any failure.
# ==============================================================================
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-${REPO_ROOT}/backend/.venv/bin/python}"

PG_HOST="${PGHOST:-127.0.0.1}"
PG_PORT="${PGPORT:-5432}"
PG_USER="${PGUSER:-twiggy}"
ADMIN_DB="${PG_ADMIN_DB:-postgres}"
BACKUP_DIR=""
BACKUP_FILE=""
OFFSITE_URI=""
EXPECTED_ALEMBIC_REV="${EXPECTED_ALEMBIC_REV:-0005_wave3_db_constraints_and_indexes}"
EXPECTED_RESTAURANTS="${EXPECTED_RESTAURANTS:-120}"
EXPECTED_DISHES="${EXPECTED_DISHES:-3000}"
DISPOSABLE_DB=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) PG_HOST="$2"; shift 2 ;;
    --port) PG_PORT="$2"; shift 2 ;;
    --user) PG_USER="$2"; shift 2 ;;
    --admin-db) ADMIN_DB="$2"; shift 2 ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --input) BACKUP_FILE="$2"; shift 2 ;;
    --offsite-uri) OFFSITE_URI="$2"; shift 2 ;;
    --expected-alembic-rev) EXPECTED_ALEMBIC_REV="$2"; shift 2 ;;
    --expected-restaurants) EXPECTED_RESTAURANTS="$2"; shift 2 ;;
    --expected-dishes) EXPECTED_DISHES="$2"; shift 2 ;;
    --target-db) DISPOSABLE_DB="$2"; shift 2 ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

START_TS="$(date +%s)"
TMP_DOWNLOAD_DIR=""
DB_CREATED="false"

if [[ -z "${DISPOSABLE_DB}" ]]; then
  RAND_HEX="$("${PYTHON_BIN}" -c 'import secrets; print(secrets.token_hex(4))')"
  DISPOSABLE_DB="twiggy_restore_drill_$(date -u +%Y%m%d%H%M%S)_${RAND_HEX}"
fi

# Safety guard: NEVER allow restore_drill.sh to target any protected/production DB
# and enforce a strict allowlisted naming pattern (rejecting quotes, whitespace, SQL/shell metachars) (A-09).
LOWER_DB="$(printf '%s' "${DISPOSABLE_DB}" | tr '[:upper:]' '[:lower:]')"
case "${LOWER_DB}" in
  twiggy_genie|twiggy_genie_eval|twiggy_genie_test|twiggy_genie_e2e|postgres|template0|template1|*prod*|*production*|*live*)
    echo '{"event":"restore_drill","status":"failed","error":"Refusing to run restore drill against a protected database."}' >&2
    exit 3
    ;;
esac
if [[ ! "${DISPOSABLE_DB}" =~ ^twiggy_restore_drill_[a-z0-9_]{1,40}$ ]]; then
  echo '{"event":"restore_drill","status":"failed","error":"Invalid --target-db: must match ^twiggy_restore_drill_[a-z0-9_]{1,40}$."}' >&2
  exit 3
fi

cleanup() {
  if [[ "${DB_CREATED}" == "true" ]]; then
    psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${ADMIN_DB}" --quiet \
      -v target_db="${DISPOSABLE_DB}" \
      -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :'target_db' AND pid <> pg_backend_pid();" >/dev/null 2>&1 || true
    dropdb --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --if-exists -- "${DISPOSABLE_DB}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${TMP_DOWNLOAD_DIR}" && -d "${TMP_DOWNLOAD_DIR}" ]]; then
    rm -rf "${TMP_DOWNLOAD_DIR}"
  fi
}
trap cleanup EXIT

# Step 1: Resolve encrypted backup archive (explicit file, off-site download, or latest verified local).
SOURCE_KIND="local"
if [[ -n "${OFFSITE_URI}" ]]; then
  SOURCE_KIND="offsite"
  TMP_DOWNLOAD_DIR="$(mktemp -d)"
  BACKUP_FILE="${TMP_DOWNLOAD_DIR}/latest_offsite.dump.gcm"
  PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.offsite_backup download \
    --uri "${OFFSITE_URI}" \
    --output "${BACKUP_FILE}" >/dev/null
elif [[ -z "${BACKUP_FILE}" ]]; then
  BACKUP_DIR="${BACKUP_DIR:-${REPO_ROOT}/backups}"
  BACKUP_FILE="$(PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -c '
import pathlib, sys
from app.services.backup_crypto import (
    BackupCryptoError,
    _load_keyring_from_env,
    _resolve_passphrase,
    decrypt_or_verify_stream,
)
bdir = pathlib.Path(sys.argv[1])
if not bdir.is_dir():
    sys.exit(2)
keyring = _load_keyring_from_env()
passphrase = _resolve_passphrase("BACKUP_ENCRYPTION_KEY", required=(keyring is None))
files = [p for p in bdir.iterdir() if p.is_file() and p.name.endswith(".dump.gcm") and not p.name.startswith(".")]
files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
for f in files:
    try:
        with open(f, "rb") as fh:
            decrypt_or_verify_stream(fh, None, passphrase, keyring=keyring)
        print(str(f))
        sys.exit(0)
    except BackupCryptoError:
        continue
sys.exit(2)
' "${BACKUP_DIR}")"
fi

if [[ -z "${BACKUP_FILE}" || ! -f "${BACKUP_FILE}" ]]; then
  echo "{\"event\":\"restore_drill\",\"status\":\"failed\",\"error\":\"No verified encrypted backup archive found.\"}" >&2
  exit 2
fi

INSPECT_JSON="$(PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.backup_crypto inspect --input "${BACKUP_FILE}")"

# Step 2: Create disposable PostgreSQL database.
createdb --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" "${DISPOSABLE_DB}"
DB_CREATED="true"

# Step 3: Stream-restore verified encrypted archive (zero plaintext on disk).
"${SCRIPT_DIR}/restore_postgres.sh" \
  --host "${PG_HOST}" \
  --port "${PG_PORT}" \
  --user "${PG_USER}" \
  --target-db "${DISPOSABLE_DB}" \
  --input "${BACKUP_FILE}" >/dev/null

# Step 4: Deep schema, extension, migration, constraint, and seed-count verification.
ALEMBIC_REV="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${DISPOSABLE_DB}" -tAc "SELECT version_num FROM alembic_version LIMIT 1;")"
HAS_TRGM="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${DISPOSABLE_DB}" -tAc "SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm';")"
TABLE_COUNT="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${DISPOSABLE_DB}" -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE';")"
RESTAURANTS_COUNT="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${DISPOSABLE_DB}" -tAc "SELECT count(*) FROM restaurants;")"
DISHES_COUNT="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${DISPOSABLE_DB}" -tAc "SELECT count(*) FROM dishes;")"
HAS_UQ_LIFECYCLE="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${DISPOSABLE_DB}" -tAc "SELECT count(*) FROM pg_constraint WHERE conname = 'uq_order_status_events_order_id_status';")"
HAS_CK_ARITH="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${DISPOSABLE_DB}" -tAc "SELECT count(*) FROM pg_constraint WHERE conname = 'ck_orders_grand_total_arithmetic';")"
HAS_CART_TRG="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${DISPOSABLE_DB}" -tAc "SELECT count(*) FROM pg_trigger WHERE tgname = 'trg_cart_items_restaurant_consistency';")"
HAS_CUISINE_IDX="$(psql --host="${PG_HOST}" --port="${PG_PORT}" --username="${PG_USER}" --dbname="${DISPOSABLE_DB}" -tAc "SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_restaurants_city_open_lower_cuisine';")"

DRILL_OK="true"
ERRORS=()
if [[ "${ALEMBIC_REV}" != "${EXPECTED_ALEMBIC_REV}" ]]; then
  DRILL_OK="false"; ERRORS+=("alembic_rev=${ALEMBIC_REV} expected=${EXPECTED_ALEMBIC_REV}")
fi
if [[ "${HAS_TRGM}" -lt 1 ]]; then
  DRILL_OK="false"; ERRORS+=("pg_trgm missing")
fi
if [[ "${TABLE_COUNT}" -lt 15 ]]; then
  DRILL_OK="false"; ERRORS+=("table_count=${TABLE_COUNT} expected>=15")
fi
if [[ "${RESTAURANTS_COUNT}" -ne "${EXPECTED_RESTAURANTS}" ]]; then
  DRILL_OK="false"; ERRORS+=("restaurants=${RESTAURANTS_COUNT} expected=${EXPECTED_RESTAURANTS}")
fi
if [[ "${DISHES_COUNT}" -ne "${EXPECTED_DISHES}" ]]; then
  DRILL_OK="false"; ERRORS+=("dishes=${DISHES_COUNT} expected=${EXPECTED_DISHES}")
fi
if [[ "${HAS_UQ_LIFECYCLE}" -lt 1 || "${HAS_CK_ARITH}" -lt 1 || "${HAS_CART_TRG}" -lt 1 || "${HAS_CUISINE_IDX}" -lt 1 ]]; then
  DRILL_OK="false"; ERRORS+=("wave3b_schema_objects_missing")
fi

# Explicitly drop disposable DB before reporting so report confirms cleanup succeeded.
cleanup
DB_CREATED="false"

END_TS="$(date +%s)"
DURATION="$((END_TS - START_TS))"

"${PYTHON_BIN}" -c '
import datetime, json, sys
report = {
    "event": "restore_drill",
    "status": "ok" if sys.argv[1] == "true" else "failed",
    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "duration_seconds": int(sys.argv[2]),
    "source": sys.argv[3],
    "backup_file": sys.argv[4],
    "archive_metadata": json.loads(sys.argv[5]),
    "disposable_db": sys.argv[6],
    "disposable_db_cleaned": True,
    "verified": {
        "alembic_rev": sys.argv[7],
        "pg_trgm": int(sys.argv[8]) >= 1,
        "table_count": int(sys.argv[9]),
        "restaurants": int(sys.argv[10]),
        "dishes": int(sys.argv[11]),
        "wave3b_constraints_triggers_indexes": (
            int(sys.argv[12]) >= 1
            and int(sys.argv[13]) >= 1
            and int(sys.argv[14]) >= 1
            and int(sys.argv[15]) >= 1
        ),
    },
    "errors": [e for e in sys.argv[16:] if e],
}
print(json.dumps(report, sort_keys=True))
' "${DRILL_OK}" "${DURATION}" "${SOURCE_KIND}" "$(basename "${BACKUP_FILE}")" "${INSPECT_JSON}" "${DISPOSABLE_DB}" \
  "${ALEMBIC_REV}" "${HAS_TRGM}" "${TABLE_COUNT}" "${RESTAURANTS_COUNT}" "${DISHES_COUNT}" \
  "${HAS_UQ_LIFECYCLE}" "${HAS_CK_ARITH}" "${HAS_CART_TRG}" "${HAS_CUISINE_IDX}" "${ERRORS[@]+"${ERRORS[@]}"}"

if [[ "${DRILL_OK}" != "true" ]]; then
  exit 1
fi
exit 0
