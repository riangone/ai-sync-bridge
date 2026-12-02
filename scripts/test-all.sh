#!/usr/bin/env bash
# リポジトリ内の全テストを 1 コマンドで流す(CI と手元で同じ入口)。
#   PYTHON=/path/to/python scripts/test-all.sh
# 既定は ai-api-server/.venv の python。pytest が無ければ入れてから実行する。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-$ROOT/ai-api-server/.venv/bin/python}"
"$PY" -c "import pytest" 2>/dev/null || { echo "pytest がありません: $PY -m pip install pytest"; exit 2; }

fail=0
# 秘密の誤コミット検査(最初に流す。値はログに出さない)
"$ROOT/scripts/check-secrets.sh" || fail=1

run() {  # run <label> <dir> [pytest args...]
  local label="$1" dir="$2"; shift 2
  echo "== $label =="
  if (cd "$dir" && PYTHONPATH="$ROOT/packages/aisb-core/src:${PYTHONPATH:-}" "$PY" -m pytest -q -p no:cacheprovider "$@"); then
    echo "-- $label: OK"
  else
    echo "-- $label: FAILED"; fail=1
  fi
}

run "ai-api-server"        "$ROOT/ai-api-server"
run "aisb-core"            "$ROOT/packages/aisb-core" tests
run "ops/deploy"           "$ROOT/ops/deploy" tests
# デモ ERP はモジュール読み込み時に DB を開く。作業ツリーの erp.db を汚さないよう一時ファイルにする
AISB_ERP_DB_PATH="$(mktemp -d)/erp.db" run "demo-legacy-system" "$ROOT/demo-legacy-system" tests

echo "== retrieval eval gate =="
if (cd "$ROOT/ai-api-server" && "$PY" scripts/eval_bridge.py --fixture \
      && "$PY" scripts/eval_bridge.py --fixture --dataset evals/retrieval_holdout.json \
      && "$PY" scripts/eval_queries.py --fixture); then
  echo "-- eval: OK"
else
  echo "-- eval: FAILED"; fail=1
fi
exit $fail
