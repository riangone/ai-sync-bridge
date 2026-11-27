#!/usr/bin/env bash
# =============================================================================
# AI-Sync Bridge — Customer On-Premise Deployment Verification Script
# Zero external dependencies: bash + curl + python3 only.
# =============================================================================
set -uo pipefail

BASE_URL="${AISB_BASE_URL:-http://127.0.0.1:${AISB_BRIDGE_PORT:-5011}}"
ADMIN_KEY="${AISB_ADMIN_KEY:-${AISB_BRIDGE_ADMIN_KEY:-}}"
ENV_FILE=""

usage() {
  cat <<'EOF'
Usage: verify-deployment.sh [OPTIONS]

Options:
  --url <base_url>      Bridge base URL (default: http://127.0.0.1:5011)
  --admin-key <key>     Admin API key (or set AISB_ADMIN_KEY / AISB_BRIDGE_ADMIN_KEY)
  --env-file <path>     Load AISB_BRIDGE_PORT / AISB_ADMIN_KEY from .env file
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --url)
      BASE_URL="${2:?missing --url value}"
      shift 2
      ;;
    --admin-key)
      ADMIN_KEY="${2:?missing --admin-key value}"
      shift 2
      ;;
    --env-file)
      ENV_FILE="${2:?missing --env-file value}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

# Safely parse simple KEY=VALUE pairs from .env without executing shell code
if [[ -z "${ENV_FILE}" ]]; then
  if [[ -f "./.env" ]]; then
    ENV_FILE="./.env"
  elif [[ -f "./deploy/.env" ]]; then
    ENV_FILE="./deploy/.env"
  fi
fi

if [[ -n "${ENV_FILE}" && -f "${ENV_FILE}" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
    if [[ "$line" =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]]; then
      k="${BASH_REMATCH[1]}"
      v="${BASH_REMATCH[2]}"
      v="${v#\"}" ; v="${v%\"}"
      v="${v#\'}" ; v="${v%\'}"
      if [[ -z "${ADMIN_KEY}" && ( "$k" == "AISB_ADMIN_KEY" || "$k" == "AISB_BRIDGE_ADMIN_KEY" ) && -n "$v" ]]; then
        ADMIN_KEY="$v"
      fi
      if [[ "$k" == "AISB_BRIDGE_PORT" && -n "$v" && "${AISB_BASE_URL:-}" == "" ]]; then
        BASE_URL="http://127.0.0.1:${v}"
      fi
    fi
  done < "${ENV_FILE}"
fi

BASE_URL="${BASE_URL%/}"

for cmd in curl python3; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "[ERROR] Required command '$cmd' not found." >&2
    exit 2
  fi
done

PASS_COUNT=0
FAIL_COUNT=0
SKIP_COUNT=0

record_pass() {
  PASS_COUNT=$((PASS_COUNT + 1))
  printf '  [PASS] %s\n' "$1"
}

record_fail() {
  FAIL_COUNT=$((FAIL_COUNT + 1))
  printf '  [FAIL] %s\n' "$1"
}

record_skip() {
  SKIP_COUNT=$((SKIP_COUNT + 1))
  printf '  [SKIP] %s\n' "$1"
}

echo "====================================================================="
echo " AI-Sync Bridge On-Premise Verification"
echo " Target: ${BASE_URL}"
echo "====================================================================="

# -----------------------------------------------------------------------------
# Step 1: Health Check (GET /api/health)
# -----------------------------------------------------------------------------
echo "[Step 1/4] Checking service health (GET /api/health)..."
health_tmp="$(mktemp)"
health_code="$(curl -sS -o "${health_tmp}" -w '%{http_code}' --max-time 5 "${BASE_URL}/api/health" || echo "000")"
if [[ "${health_code}" == "200" ]] && python3 - "$health_tmp" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
assert data.get("status") == "ok", f"unexpected status: {data}"
print(f"    status={data.get('status')} demo_mode={data.get('demo_mode')}")
PY
then
  record_pass "GET /api/health returned HTTP 200 (status=ok)"
else
  record_fail "GET /api/health failed (HTTP ${health_code})"
fi
rm -f "${health_tmp}"

# -----------------------------------------------------------------------------
# Step 2: Bridge Status Check (GET /api/bridge/status)
# -----------------------------------------------------------------------------
echo "[Step 2/4] Checking Bridge status (GET /api/bridge/status)..."
status_tmp="$(mktemp)"
if [[ -n "${ADMIN_KEY}" ]]; then
  status_code="$(curl -sS -o "${status_tmp}" -w '%{http_code}' --max-time 10 \
    -H "X-AISB-Key: ${ADMIN_KEY}" "${BASE_URL}/api/bridge/status" || echo "000")"
else
  status_code="$(curl -sS -o "${status_tmp}" -w '%{http_code}' --max-time 10 \
    "${BASE_URL}/api/bridge/status" || echo "000")"
fi

if [[ "${status_code}" == "200" ]]; then
  if python3 - "$status_tmp" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
sources = data.get("sources") or []
docs = data.get("indexed_docs", 0)
auth_mode = data.get("auth_mode", "unknown")
src_names = [s.get("name", "?") for s in sources]
print(f"    auth_mode={auth_mode} sources={len(sources)} ({', '.join(src_names) or 'none'}) indexed_docs={docs}")
PY
  then
    record_pass "GET /api/bridge/status succeeded (HTTP 200)"
  else
    record_fail "GET /api/bridge/status returned invalid JSON"
  fi
elif [[ -z "${ADMIN_KEY}" && ( "${status_code}" == "401" || "${status_code}" == "403" ) ]]; then
  record_skip "GET /api/bridge/status returned HTTP ${status_code} (protected; provide AISB_ADMIN_KEY to inspect sources)"
else
  record_fail "GET /api/bridge/status failed (HTTP ${status_code})"
fi
rm -f "${status_tmp}"

# -----------------------------------------------------------------------------
# Step 3: Security Boundary Probe (Unauthenticated POST /api/bridge/sync)
# -----------------------------------------------------------------------------
echo "[Step 3/4] Probing security boundary (unauthenticated POST /api/bridge/sync)..."
probe_tmp="$(mktemp)"
probe_code="$(curl -sS -o "${probe_tmp}" -w '%{http_code}' --max-time 5 \
  -X POST -H "Content-Type: application/json" -d '{}' \
  "${BASE_URL}/api/bridge/sync" || echo "000")"
if [[ "${probe_code}" == "401" || "${probe_code}" == "403" ]]; then
  record_pass "Unauthenticated POST /api/bridge/sync rejected (HTTP ${probe_code})"
else
  record_fail "Security boundary breach or unexpected response on POST /api/bridge/sync (HTTP ${probe_code}, expected 401/403)"
fi
rm -f "${probe_tmp}"

# -----------------------------------------------------------------------------
# Step 4: Audit Hash Chain Verification (GET /api/bridge/audit/verify)
# -----------------------------------------------------------------------------
echo "[Step 4/4] Verifying audit hash chain (GET /api/bridge/audit/verify)..."
if [[ -n "${ADMIN_KEY}" ]]; then
  audit_tmp="$(mktemp)"
  audit_code="$(curl -sS -o "${audit_tmp}" -w '%{http_code}' --max-time 10 \
    -H "X-AISB-Key: ${ADMIN_KEY}" "${BASE_URL}/api/bridge/audit/verify" || echo "000")"
  if [[ "${audit_code}" == "200" ]] && python3 - "$audit_tmp" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
assert data.get("ok") is True, f"audit chain broken: {data}"
print(f"    audit_ok=True checked_records={data.get('checked', 0)} head={str(data.get('head', ''))[:16]}...")
PY
  then
    record_pass "Audit hash chain verified intact (HTTP 200)"
  else
    record_fail "Audit hash chain verification failed (HTTP ${audit_code})"
  fi
  rm -f "${audit_tmp}"
else
  record_skip "Audit hash chain check skipped (AISB_ADMIN_KEY not provided)"
fi

# -----------------------------------------------------------------------------
# Step 5: Summary
# -----------------------------------------------------------------------------
echo "====================================================================="
printf ' Summary: PASS=%d  FAIL=%d  SKIP=%d\n' "${PASS_COUNT}" "${FAIL_COUNT}" "${SKIP_COUNT}"
echo "====================================================================="

if [[ "${FAIL_COUNT}" -gt 0 ]]; then
  echo "RESULT: FAIL"
  exit 1
fi
echo "RESULT: PASS"
exit 0
