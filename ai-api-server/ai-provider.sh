# 全 API インスタンス共通の AI プロバイダ選択。start-*.sh から読み込む。
# 切り替え後は `pm2 restart aisync-api-erp aisync-api-dealer aisync-api-realestate aisync-api-koseki aisync-api-nenkin`。
if [ -r /etc/aisync-opencode.env ]; then
  set -a
  # shellcheck disable=SC1091
  . /etc/aisync-opencode.env
  set +a
fi
export AISB_AI_PROVIDER="${AISB_AI_PROVIDER:-opencode-cli}"
