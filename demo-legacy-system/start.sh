#!/bin/bash
# レガシーERPデモ(0.0.0.0:5010)を起動する。
# 旧システム本体(main.py・demo_roles.py・テンプレート)は無改造。AI サイドバーは起動コマンドの
# 差し替えだけで外付けする(aisb_embed.host が main:app を読み込み、外側から包む)。
# 素の旧システムとして動かすなら: .venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port "${AISB_ERP_DEMO_PORT:-5010}"
cd "$(dirname "$0")"
export PYTHONPATH="$(cd .. && pwd)/packages/aisb-core/src:${PYTHONPATH:-}"
# 同一ドメインに複数版を並べる配備では、画面ごとに Bridge の接続先を教える(aisb_embed/profile.py)
if [ -n "${AISB_ERP_EMBED_API_BASE_MAP:-}" ]; then export AISB_EMBED_API_BASE_MAP="$AISB_ERP_EMBED_API_BASE_MAP"; fi
export AISB_LEGACY_APP=main:app
export AISB_PROFILE_DIR="$PWD/aisb_profile"
exec .venv/bin/python -m uvicorn --factory aisb_embed.host:create_app --host 0.0.0.0 --port "${AISB_ERP_DEMO_PORT:-5010}"
