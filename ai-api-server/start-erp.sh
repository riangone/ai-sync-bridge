#!/bin/bash
# ai-api-server を「ERP版(demo-legacy-system, port 5010)向けインスタンス」として起動する。
# AISB_INSTANCE=erp が無いと既定値"erp"にフォールバックするため実害は無いが、
# start-dealer.sh と対で明示しておくことで「envを設定し忘れて2インスタンスが
# 同じSQLiteファイルを取り合う」事故を構造的に防ぐ。
cd "$(dirname "$0")"
# 配備差分(ポート・インスタンス名)は ops/deploy/<profile>.env → ecosystem.config.js 経由で渡る。既定値は標準構成
# 同じチェックアウトの aisb-core を使う(複数の worktree を並べても互いの版を読まない)
export PYTHONPATH="$(cd .. && pwd)/packages/aisb-core/src:${PYTHONPATH:-}"
API_PORT="${AISB_ERP_API_PORT:-5011}"
export AISB_INSTANCE="${AISB_ERP_INSTANCE:-erp}"
export AISB_LEGACY_BASE_URL="${AISB_LEGACY_BASE_URL:-http://localhost:${AISB_ERP_DEMO_PORT:-5010}}"
export AISB_A2A_PUBLIC_URL="${AISB_ERP_A2A_PUBLIC_URL:-http://127.0.0.1:${API_PORT}}"
export AISB_BRIDGE_PROFILE="${AISB_BRIDGE_PROFILE:-../demo-legacy-system/aisb_profile/bridge.yaml}"
source ./ai-provider.sh
source ../ops/load-a2a-secrets.sh AISB_A2A_ERP_PEER_KEY AISB_A2A_CRM_PEER_KEY AISB_A2A_ERP_LOGI_KEY AISB_A2A_LOGI_ERP_KEY AISB_AGENT_GATEWAY_KEYS
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port "$API_PORT"
