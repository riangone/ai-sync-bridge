# 全 API インスタンス共通の AI プロバイダ選択。start-*.sh から読み込む。
# 切り替え後は `pm2 restart aisync-api-erp aisync-api-dealer aisync-api-realestate aisync-api-koseki aisync-api-nenkin`。
# /a2a 環境では `pm2 restart aisync-api-erp-a2a aisync-api-crm aisync-api-logistics`。
if [ -r /etc/aisync-opencode.env ]; then
  set -a
  # shellcheck disable=SC1091
  . /etc/aisync-opencode.env
  set +a
fi
# opencode 無料枠の枯渇が続くため antigravity に切替。モデルは `antigravity models` で最安の Gemini 4 Neon (Low)。
# opencode に戻す場合: AISB_AI_PROVIDER=opencode-cli を環境変数で指定する。
export AISB_AI_PROVIDER="${AISB_AI_PROVIDER:-antigravity}"
export ANTIGRAVITY_MODEL="${ANTIGRAVITY_MODEL:-gemini-4-neon-low}"
