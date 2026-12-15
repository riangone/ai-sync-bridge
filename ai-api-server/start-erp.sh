#!/bin/bash
# ai-api-server を「ERP版(demo-legacy-system, port 5010)向けインスタンス」として起動する。
# AISB_INSTANCE=erp が無いと既定値"erp"にフォールバックするため実害は無いが、
# start-dealer.sh と対で明示しておくことで「envを設定し忘れて2インスタンスが
# 同じSQLiteファイルを取り合う」事故を構造的に防ぐ。
cd "$(dirname "$0")"
export AISB_INSTANCE=erp
export AISB_LEGACY_BASE_URL="${AISB_LEGACY_BASE_URL:-http://localhost:5010}"
export AISB_BRIDGE_PROFILE="${AISB_BRIDGE_PROFILE:-../demo-legacy-system/aisb_profile/bridge.yaml}"
source ./ai-provider.sh
if [ -f /home/ubuntu/ws/ops/.env ]; then
  while IFS='=' read -r k v; do
    case "$k" in
      SMTP_HOST) export AISB_SMTP_HOST="${AISB_SMTP_HOST:-$v}" ;;
      SMTP_PORT) export AISB_SMTP_PORT="${AISB_SMTP_PORT:-$v}" ;;
      SMTP_USER) export AISB_SMTP_USER="${AISB_SMTP_USER:-$v}" ;;
      SMTP_PASS) export AISB_SMTP_PASS="${AISB_SMTP_PASS:-$v}" ;;
      SMTP_FROM) export AISB_SMTP_FROM="${AISB_SMTP_FROM:-$v}" ;;
    esac
  done < /home/ubuntu/ws/ops/.env
fi
exec .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 5011
