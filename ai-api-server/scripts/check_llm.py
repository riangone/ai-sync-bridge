"""導入先の LLM 疎通確認(FDE 現地作業用)。

環境変数(AISB_AI_PROVIDER / AISB_LLM_* 等)から実際に使うプロバイダを組み立て、
チャット 1 回と埋め込み 1 回を実行して、応答・ベクトル次元・所要時間を表示する。
サーバーを起動する前に「閉域の vLLM / Ollama に本当に届くか」を確かめるためのもの。

    AISB_AI_PROVIDER=ollama AISB_LLM_BASE_URL=http://127.0.0.1:11434/v1 \\
    AISB_LLM_MODEL=qwen2.5:7b AISB_LLM_EMBED_MODEL=bge-m3 \\
    .venv/bin/python scripts/check_llm.py

終了コード: 0 = 両方成功 / 1 = どちらか失敗
"""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import Settings  # noqa: E402
from app.services.ai_client import build_ai_provider  # noqa: E402


async def main() -> int:
    p = build_ai_provider(Settings())
    report: dict = {"provider": p.name, "embedder_id": p.embedder_id,
                    "base_url": getattr(p, "base_url", None), "model": getattr(p, "model", None)}
    ok = True
    t0 = time.monotonic()
    try:
        out = await p.complete("「接続確認」とだけ日本語で返してください。")
        report["chat"] = {"ok": True, "ms": int((time.monotonic() - t0) * 1000), "reply": out[:120]}
    except Exception as e:  # noqa: BLE001
        ok = False
        report["chat"] = {"ok": False, "error": str(e)[:300]}
    t0 = time.monotonic()
    try:
        vec = await p.embed("受注 キャンセル 出荷")
        report["embed"] = {"ok": True, "ms": int((time.monotonic() - t0) * 1000), "dim": len(vec),
                           "pseudo": p.embedder_id.startswith("ngram-hash")}
    except Exception as e:  # noqa: BLE001
        ok = False
        report["embed"] = {"ok": False, "error": str(e)[:300]}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
