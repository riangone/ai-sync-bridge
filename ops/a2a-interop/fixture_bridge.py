"""相互接続テスト用の Bridge(CRM 相当)。アプリ本体の venv で動かす(秘密情報・外部 LLM 不要)。

  python fixture_bridge.py PORT STORE_DIR [SDK_PEER_URL]
Bearer キー:  interop-client-key(運用者)  /  sdk-peer-key(SDK_PEER_URL 側へ委譲するときに送るキー)
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ai-api-server"))

import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from app.bridge.models import DocAcl  # noqa: E402
from app.bridge.runtime import BridgeRuntime  # noqa: E402
from app.routers import a2a as a2a_router  # noqa: E402


def _vec(text: str) -> list[float]:
    h = sum(ord(c) for c in text)
    return [((h + i * 17) % 97) / 97.0 for i in range(8)]


async def embed(text: str) -> list[float]:
    return _vec(text)


async def complete(prompt: str, history=None) -> str:
    return "[FIXTURE-LLM] 山田商事の ORD1015 は納期遅延クレーム対応中です [1]"


def build(port: int, store_dir: str, peer_url: str | None = None) -> tuple[FastAPI, BridgeRuntime]:
    peers = [{"name": "sdk", "url": peer_url, "api_key": "sdk-peer-key"}] if peer_url else []
    profile = {
        "auth": {"mode": "api_key", "api_keys": [
            {"key": "interop-client-key", "user_id": "support01", "tenant": "acme",
             "roles": ["crm_support", "crm_sales"]},
        ]},
        "a2a": {"enabled": True, "name": "CRM Support & Sales Agent", "url": f"http://127.0.0.1:{port}",
                "peers": peers},
    }
    rt = BridgeRuntime(profile, embed=embed, embedder_id="ngram-hash-test",
                       default_store_path=os.path.join(store_dir, "crm.db"), complete=complete)
    body = "山田商事 VIP顧客 受注 ORD1015 納期遅延クレーム 最短補填出荷日を確認要求"
    rt.store.upsert_doc("legacy_crm_api", "Ticket", "TCK-1", "ORD1015 納期遅延クレーム", body, "h1",
                        DocAcl(tenant="acme", roles=("crm_support",)), "ngram-hash-test", _vec(body))
    rt.retriever.load(rt.store.all_docs())
    app = FastAPI()
    app.include_router(a2a_router.router)
    app.dependency_overrides[a2a_router.get_bridge] = lambda: rt
    return app, rt


if __name__ == "__main__":
    port = int(sys.argv[1])
    app, _ = build(port, sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
