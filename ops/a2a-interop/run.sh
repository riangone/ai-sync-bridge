#!/usr/bin/env bash
# 公式 a2a-sdk(Python)クライアントで、稼働中の Bridge と A2A 1.0 の相互接続を確認する。
#   使い方: ops/a2a-interop/run.sh [Bridge URL] [secrets の変数名]
#   既定: http://127.0.0.1:5021(CRM Bridge)、AISB_CRM_ADMIN_KEY(Peer ではない運用キー)
set -euo pipefail
cd "$(dirname "$0")"
URL="${1:-http://127.0.0.1:5021}"
VAR="${2:-AISB_CRM_ADMIN_KEY}"
VENV="${A2A_INTEROP_VENV:-/tmp/a2a-interop/venv}"
[ -x "$VENV/bin/python" ] || { python3 -m venv "$VENV"; "$VENV/bin/pip" install -q "a2a-sdk[http-server]"; }
set -a; . ../secrets/a2a.env; set +a
echo "a2a-sdk $("$VENV/bin/python" -I -c "import importlib.metadata as m; print(m.version('a2a-sdk'))")"
KEY="${!VAR}" "$VENV/bin/python" -I "$PWD/interop.py" "$URL"
