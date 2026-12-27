#!/usr/bin/env bash
# ==============================================================================
# Twiggy Genie — Overlap-Protected Scheduled Backup & Off-Site Upload (O-3, O-4)
#
# Guarantees:
# 1. Non-blocking exclusive flock prevents overlapping backup runs (exit 4 on lock).
# 2. Streams pg_dump directly into authenticated TWIGGYGCM2 encryption (zero plaintext).
# 3. Optional off-site upload (s3://, gs://, file://) with post-upload SHA-256 + GCM verification.
# 4. Retention pruning NEVER deletes the last 3 verified backups and NEVER prunes
#    local backups when an enabled off-site upload failed.
# 5. Emits structured JSON telemetry (no secrets) and returns non-zero on any failure.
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
BACKUP_DIR="${BACKUP_DIR:-${REPO_ROOT}/backups}"
LOCK_FILE="${BACKUP_LOCK_FILE:-${BACKUP_DIR}/.twiggy-backup.lock}"
KEY_ID="${BACKUP_KEY_ID:-default}"
OFFSITE_URI="${OFFSITE_BACKUP_URI:-}"
LOCAL_KEEP="${BACKUP_LOCAL_KEEP:-7}"
OFFSITE_KEEP="${BACKUP_OFFSITE_KEEP:-14}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) PG_HOST="$2"; shift 2 ;;
    --port) PG_PORT="$2"; shift 2 ;;
    --user) PG_USER="$2"; shift 2 ;;
    --database) PG_DATABASE="$2"; shift 2 ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --lock-file) LOCK_FILE="$2"; shift 2 ;;
    --key-id) KEY_ID="$2"; shift 2 ;;
    --offsite-uri) OFFSITE_URI="$2"; shift 2 ;;
    --local-keep) LOCAL_KEEP="$2"; shift 2 ;;
    --offsite-keep) OFFSITE_KEEP="$2"; shift 2 ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

mkdir -p "${BACKUP_DIR}" "$(dirname "${LOCK_FILE}")"

# Portable non-blocking exclusive flock via Python fcntl (works identically on Linux & macOS).
if [[ "${_TWIGGY_BACKUP_LOCKED:-0}" != "1" ]]; then
  exec "${PYTHON_BIN}" -c '
import datetime, fcntl, json, os, subprocess, sys, time
lock_path = sys.argv[1]
cmd = sys.argv[2:]
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
fh = os.fdopen(fd, "a+")
try:
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print(json.dumps({
        "event": "scheduled_backup",
        "status": "locked",
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "error": "Overlapping backup run blocked by lock file.",
    }, sort_keys=True))
    sys.exit(4)
env = os.environ.copy()
env["_TWIGGY_BACKUP_LOCKED"] = "1"
try:
    proc = subprocess.run(cmd, env=env)
    sys.exit(proc.returncode)
finally:
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    fh.close()
' "${LOCK_FILE}" "$0" \
    --host "${PG_HOST}" \
    --port "${PG_PORT}" \
    --user "${PG_USER}" \
    --database "${PG_DATABASE}" \
    --backup-dir "${BACKUP_DIR}" \
    --lock-file "${LOCK_FILE}" \
    --key-id "${KEY_ID}" \
    --offsite-uri "${OFFSITE_URI}" \
    --local-keep "${LOCAL_KEEP}" \
    --offsite-keep "${OFFSITE_KEEP}"
fi

START_TS="$(date +%s)"
ARCHIVE_PATH="${BACKUP_DIR}/${PG_DATABASE}_$(date -u +%Y%m%dT%H%M%SZ)_$$.dump.gcm"

emit_telemetry() {
  local status_val="$1"
  local err_msg="${2:-}"
  local offsite_uploaded="${3:-false}"
  local offsite_uri_val="${4:-}"
  local inspect_json="${5:-}"
  local prune_local_json="${6:-}"
  local prune_offsite_json="${7:-}"
  local end_ts
  end_ts="$(date +%s)"
  local duration="$((end_ts - START_TS))"

  "${PYTHON_BIN}" -c '
import datetime, json, sys
def _loads(s):
    try:
        return json.loads(s)
    except Exception:
        return {}
payload = {
    "event": "scheduled_backup",
    "status": sys.argv[1],
    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "duration_seconds": int(sys.argv[2]),
    "database": sys.argv[3],
    "archive_path": sys.argv[4],
    "offsite_uploaded": sys.argv[5] == "true",
    "offsite_uri": sys.argv[6] or None,
    "archive_metadata": _loads(sys.argv[7]),
    "local_retention": _loads(sys.argv[8]),
    "offsite_retention": _loads(sys.argv[9]),
}
if sys.argv[10]:
    payload["error"] = sys.argv[10]
print(json.dumps(payload, sort_keys=True))
' "${status_val}" "${duration}" "${PG_DATABASE}" "${ARCHIVE_PATH}" "${offsite_uploaded}" "${offsite_uri_val}" "${inspect_json}" "${prune_local_json}" "${prune_offsite_json}" "${err_msg}"
}

# Step 1: Run authenticated streaming encrypted backup.
if ! "${SCRIPT_DIR}/backup_postgres.sh" \
    --host "${PG_HOST}" \
    --port "${PG_PORT}" \
    --user "${PG_USER}" \
    --database "${PG_DATABASE}" \
    --key-id "${KEY_ID}" \
    --output "${ARCHIVE_PATH}" >/dev/null; then
  emit_telemetry "failed" "Local encrypted backup failed." "false" "${OFFSITE_URI}"
  exit 1
fi

INSPECT_JSON="$(PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.backup_crypto inspect --input "${ARCHIVE_PATH}")"

# Step 2: Optional off-site upload + post-upload SHA-256 & GCM verification.
OFFSITE_UPLOADED="false"
PRUNE_OFFSITE_JSON="{}"
if [[ -n "${OFFSITE_URI}" ]]; then
  if ! OFFSITE_RESULT="$(PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.offsite_backup upload \
      --input "${ARCHIVE_PATH}" \
      --uri "${OFFSITE_URI}")"; then
    # Critical O-4 safety invariant: NEVER prune local backups when off-site upload failed!
    PRUNE_LOCAL_JSON="$(PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.offsite_backup prune-local \
      --dir "${BACKUP_DIR}" \
      --keep "${LOCAL_KEEP}" \
      --offsite-required \
      --offsite-failed)"
    emit_telemetry "failed" "Off-site backup upload or verification failed; local retention pruning skipped." "false" "${OFFSITE_URI}" "${INSPECT_JSON}" "${PRUNE_LOCAL_JSON}" "{}"
    exit 1
  fi
  OFFSITE_UPLOADED="true"
  PRUNE_OFFSITE_JSON="$(PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.offsite_backup prune-offsite \
    --uri "${OFFSITE_URI}" \
    --keep "${OFFSITE_KEEP}")"
fi

# Step 3: Safe local retention pruning (always retains >= 3 verified backups).
PRUNE_LOCAL_JSON="$(PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.offsite_backup prune-local \
  --dir "${BACKUP_DIR}" \
  --keep "${LOCAL_KEEP}")"

emit_telemetry "ok" "" "${OFFSITE_UPLOADED}" "${OFFSITE_URI}" "${INSPECT_JSON}" "${PRUNE_LOCAL_JSON}" "${PRUNE_OFFSITE_JSON}"
exit 0
