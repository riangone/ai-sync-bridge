#!/usr/bin/env bash
# 公式 a2a-sdk(Python)と Bridge の A2A 1.0 相互接続を、双方向で確認する。
#
#   ops/a2a-interop/run.sh --fixture
#       秘密情報不要。fixture Bridge と公式 SDK サーバをローカルに立てて
#       ① SDK クライアント → Bridge  ② Bridge → SDK サーバ  の両方向を検証する(CI もこれ)。
#   ops/a2a-interop/run.sh [Bridge URL] [secrets の変数名]
#       稼働中の Bridge に対して ① だけを実行する。
#       既定: http://127.0.0.1:5021(CRM Bridge)、AISB_CRM_ADMIN_KEY(Peer ではない運用キー)
#
# a2a-sdk は httpx/pydantic の新しい版を要求し本体の固定版と同居できないため、別 venv で動かす。
#   A2A_INTEROP_VENV  公式 SDK 側 venv(既定 /tmp/a2a-interop/venv。無ければ作る)
#   PYTHON            Bridge 側 python(既定 ai-api-server/.venv/bin/python)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
SDK_VERSION="${A2A_SDK_VERSION:-1.3.1}"
VENV="${A2A_INTEROP_VENV:-/tmp/a2a-interop/venv}"
APP_PY="${PYTHON:-$ROOT/ai-api-server/.venv/bin/python}"

[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/python" -I -c "import a2a, uvicorn" 2>/dev/null \
  || "$VENV/bin/pip" install -q "a2a-sdk[http-server]==$SDK_VERSION" uvicorn
echo "a2a-sdk $("$VENV/bin/python" -I -c "import importlib.metadata as m; print(m.version('a2a-sdk'))")"

if [ "${1:-}" != "--fixture" ]; then
  URL="${1:-http://127.0.0.1:5021}"
  VAR="${2:-AISB_CRM_ADMIN_KEY}"
  set -a; . "$ROOT/ops/secrets/a2a.env"; set +a
  KEY="${!VAR}" "$VENV/bin/python" -I "$HERE/interop.py" "$URL"
  exit 0
fi

free_port() { python3 -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); print(s.getsockname()[1])"; }
wait_http() {  # wait_http URL
  for _ in $(seq 1 100); do
    curl -s -o /dev/null "$1" && return 0
    sleep 0.1
  done
  echo "起動しませんでした: $1" >&2; return 1
}

TMP="$(mktemp -d)"
PIDS=()
cleanup() { for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null || true; done; rm -rf "$TMP"; }
trap cleanup EXIT

BP="$(free_port)"; SP="$(free_port)"
(cd "$HERE" && "$APP_PY" fixture_bridge.py "$BP" "$TMP") & PIDS+=($!)
"$VENV/bin/python" -I "$HERE/sdk_server.py" "$SP" sdk-peer-key & PIDS+=($!)
wait_http "http://127.0.0.1:$BP/.well-known/agent-card.json"
wait_http "http://127.0.0.1:$SP/.well-known/agent-card.json"

echo "== ① 公式 SDK クライアント → Bridge =="
KEY=interop-client-key "$VENV/bin/python" -I "$HERE/interop.py" "http://127.0.0.1:$BP"
echo "== ② Bridge → 公式 SDK サーバ =="
(cd "$HERE" && "$APP_PY" reverse.py "http://127.0.0.1:$SP" "$TMP")
echo "-- a2a interop: OK"
