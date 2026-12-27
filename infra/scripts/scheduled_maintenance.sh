#!/usr/bin/env bash
# ==============================================================================
# Twiggy Genie — Overlap-Protected Scheduled Maintenance Cleanup (O-8)
#
# Runs expired order_confirmations, expired revoked_tokens, and expired
# evaluation-user cleanup with exclusive flock overlap protection and structured
# JSON telemetry (no secrets logged).
# ==============================================================================
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-${REPO_ROOT}/backend/.venv/bin/python}"

LOCK_FILE="${MAINTENANCE_LOCK_FILE:-/tmp/twiggy-maintenance.lock}"
EVAL_MAX_AGE_MINUTES="${EVAL_MAX_AGE_MINUTES:-120}"
BATCH_SIZE="${MAINTENANCE_BATCH_SIZE:-500}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --lock-file) LOCK_FILE="$2"; shift 2 ;;
    --eval-max-age-minutes) EVAL_MAX_AGE_MINUTES="$2"; shift 2 ;;
    --batch-size) BATCH_SIZE="$2"; shift 2 ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

exec env PYTHONPATH="${REPO_ROOT}/backend" "${PYTHON_BIN}" -m app.services.maintenance_service \
  --lock-file "${LOCK_FILE}" \
  --eval-max-age-minutes "${EVAL_MAX_AGE_MINUTES}" \
  --batch-size "${BATCH_SIZE}"
