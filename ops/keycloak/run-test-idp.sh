#!/usr/bin/env bash
# OIDC 結合テスト用の Keycloak を起動する(テスト専用: start-dev・固定パスワード・127.0.0.1 のみ)。
#   ops/keycloak/run-test-idp.sh          起動して realm "aisb" の discovery が応答するまで待つ
#   ops/keycloak/run-test-idp.sh --stop   停止・削除
# 環境変数: KC_PORT(既定 18080) KC_IMAGE(既定 quay.io/keycloak/keycloak:26.0) KC_NAME(既定 aisb-kc-test)
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
NAME="${KC_NAME:-aisb-kc-test}"; PORT="${KC_PORT:-18080}"; IMAGE="${KC_IMAGE:-quay.io/keycloak/keycloak:26.0}"
if [ "${1:-}" = "--stop" ]; then docker rm -f "$NAME" >/dev/null 2>&1 || true; echo "stopped $NAME"; exit 0; fi
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" -p "127.0.0.1:${PORT}:8080" \
  -e KC_BOOTSTRAP_ADMIN_USERNAME=admin -e KC_BOOTSTRAP_ADMIN_PASSWORD=admin \
  -v "$DIR/realm-aisb-test.json:/opt/keycloak/data/import/realm-aisb-test.json:ro" \
  "$IMAGE" start-dev --import-realm >/dev/null
for _ in $(seq 1 90); do
  if curl -sf "http://127.0.0.1:${PORT}/realms/aisb/.well-known/openid-configuration" >/dev/null; then
    echo "ok: AISB_KEYCLOAK_TEST_URL=http://127.0.0.1:${PORT}"; exit 0
  fi
  sleep 2
done
docker logs --tail 50 "$NAME"; echo "keycloak did not become ready" >&2; exit 1
