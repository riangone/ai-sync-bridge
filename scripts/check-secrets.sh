#!/usr/bin/env bash
# 追跡対象(git index)に秘密が入っていないかを検査する。CI と scripts/test-all.sh から呼ぶ。
#   1) 秘密置き場(ops/secrets/ 等)のパスが追跡されている
#   2) *_KEY / *_SECRET / *_TOKEN / *_PASSWORD に「値が入った」代入が追跡ファイルにある
#      (空値・${VAR} 参照・<placeholder>・changeme 等の明示ダミーは許容)
#   3) 秘密鍵ブロック(-----BEGIN ... PRIVATE KEY-----)
# 例外はテスト用の固定ダミーのみ: 行末に `# check-secrets: allow` を付ける。
set -euo pipefail
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
fail=0

bad_paths=$(git ls-files -- 'ops/secrets' 'ops/secrets/*' '*.pem' '*.key' 'id_rsa*' '*.env.local' || true)
if [ -n "$bad_paths" ]; then
  echo "check-secrets: 秘密ファイルが追跡されています:"; echo "$bad_paths" | sed 's/^/  /'; fail=1
fi

# 代入行: NAME=value / NAME: value / "NAME": "value"
assign_re='[A-Z0-9_]*(_KEY|_SECRET|_TOKEN|_PASSWORD|_PASSWD)["]?[[:space:]]*[:=][[:space:]]*["'\'']?[A-Za-z0-9+/_.-]{20,}'
hits=$(git grep -n -I -E "$assign_re" -- . ':!*.md' ':!*.lock' ':!**/package-lock.json' ':!scripts/check-secrets.sh' \
        | grep -v -E 'check-secrets: allow|\$\{|<[^>]*>|changeme|example|dummy|test-only|xxxx' || true)
if [ -n "$hits" ]; then
  echo "check-secrets: 秘密らしき値の代入が追跡ファイルにあります(値は表示しない):"
  # file:line:content から「file:line 変数名」だけを出す。値はログに残さない
  echo "$hits" | awk -F: '{ match($0, /[A-Z0-9_]*(_KEY|_SECRET|_TOKEN|_PASSWORD|_PASSWD)/); print "  " $1 ":" $2 "  " substr($0, RSTART, RLENGTH) }'
  fail=1
fi

pk=$(git grep -l -I -E -- '-----BEGIN ([A-Z]+ )?PRIVATE KEY-----' -- . ':!scripts/check-secrets.sh' | xargs -r grep -L 'check-secrets: allow' || true)
if [ -n "$pk" ]; then
  echo "check-secrets: 秘密鍵が追跡されています:"; echo "$pk" | sed 's/^/  /'; fail=1
fi

[ $fail -eq 0 ] && echo "check-secrets: OK"
exit $fail
