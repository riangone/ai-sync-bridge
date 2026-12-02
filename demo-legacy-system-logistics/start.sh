#!/bin/bash
# レガシー物流・倉庫管理デモ(127.0.0.1:5030)を起動する。
# 旧システム本体(main.py)は無改造。AI サイドバーは起動コマンドの差し替えだけで外付けする
# (aisb_embed.host が main:app を読み込み、外側から aisb_embed.mount() する)。
# 素の旧システムとして動かすなら: uvicorn main:app --host 127.0.0.1 --port "${AISB_LOGI_DEMO_PORT:-5030}"
# この画面プロセスは A2A キーも Bridge への接続先も持たない(サイドバーはブラウザから Bridge を呼ぶ)。
cd "$(dirname "$0")"
export PYTHONPATH="$(cd .. && pwd)/packages/aisb-core/src:${PYTHONPATH:-}"
export AISB_LEGACY_APP=main:app
export AISB_PROFILE_DIR="$PWD/aisb_profile"
exec ../demo-legacy-system/.venv/bin/python -m uvicorn --factory aisb_embed.host:create_app --host 127.0.0.1 --port "${AISB_LOGI_DEMO_PORT:-5030}"
