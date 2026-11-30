"""OpenAI 互換プロバイダ(vLLM / Ollama / LM Studio 等)の回帰テスト。

偽の OpenAI 互換サーバーを実ポートで立て、HTTP の往復まで確認する(外部ネットワーク不要)。
"""
import asyncio
import os
import socket
import sys
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import Settings  # noqa: E402
from app.services.ai_client import (  # noqa: E402
    AIProviderError, MockProvider, OpenAICompatProvider, build_ai_provider)

SEEN: list[dict] = []


def _fake_server() -> FastAPI:
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat(req: Request):
        body = await req.json()
        SEEN.append({"path": "chat", "auth": req.headers.get("authorization"), "body": body})
        if body["model"] == "broken":
            return {"error": "boom"}  # choices 無し → 例外になるべき
        last = body["messages"][-1]["content"]
        text = last if isinstance(last, str) else last[0]["text"]
        return {"choices": [{"message": {"role": "assistant", "content": f"echo:{text}"}}]}

    @app.post("/v1/embeddings")
    async def emb(req: Request):
        body = await req.json()
        SEEN.append({"path": "emb", "auth": req.headers.get("authorization"), "body": body})
        if body["model"] == "down":
            from fastapi.responses import JSONResponse
            return JSONResponse({"error": "unavailable"}, status_code=503)
        return {"data": [{"embedding": [0.1, 0.2, 0.3, 0.4]}]}

    return app


@pytest.fixture(scope="module")
def base_url():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(_fake_server(), host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/v1"
    server.should_exit = True
    th.join(timeout=5)


def test_chat_roundtrip_without_api_key(base_url):
    SEEN.clear()
    p = OpenAICompatProvider(base_url, "qwen2.5:7b", name="ollama")
    out = asyncio.run(p.complete("在庫は？", history=[{"role": "user", "content": "前の質問"}]))
    assert out == "echo:在庫は？"
    req = SEEN[-1]
    assert req["auth"] is None, "キー未設定なら Authorization を送らない(Ollama/vLLM 既定)"
    msgs = req["body"]["messages"]
    assert msgs[0]["role"] == "system", "安全ガードの system が先頭"
    assert msgs[1]["content"] == "前の質問" and req["body"]["model"] == "qwen2.5:7b"


def test_api_key_is_sent_when_configured(base_url):
    SEEN.clear()
    p = OpenAICompatProvider(base_url, "m", api_key="sk-local")
    asyncio.run(p.complete("hi"))
    assert SEEN[-1]["auth"] == "Bearer sk-local"


def test_chat_error_is_loud(base_url):
    p = OpenAICompatProvider(base_url, "broken")
    with pytest.raises(AIProviderError):
        asyncio.run(p.complete("x"))


def test_embedding_model_sets_embedder_id(base_url):
    p = OpenAICompatProvider(base_url, "m", embed_model="bge-m3", name="vllm")
    assert p.embedder_id == "vllm:bge-m3"
    assert asyncio.run(p.embed("部品")) == [0.1, 0.2, 0.3, 0.4]


def test_embedding_failure_does_not_fall_back_silently(base_url):
    """実モデルの embedder_id のまま擬似ベクトルが混ざると検索が静かに壊れるので、例外にする。"""
    p = OpenAICompatProvider(base_url, "m", embed_model="down")
    with pytest.raises(AIProviderError):
        asyncio.run(p.embed("x"))


def test_no_embedding_model_uses_pseudo_embedding():
    p = OpenAICompatProvider("http://127.0.0.1:9/v1", "m")
    assert p.embedder_id == MockProvider.embedder_id
    assert asyncio.run(p.embed("abc")) == asyncio.run(MockProvider().embed("abc"))


def test_vision_requires_vision_model(base_url):
    with pytest.raises(NotImplementedError):
        asyncio.run(OpenAICompatProvider(base_url, "m").complete_vision("p", b"x", "image/png"))
    p = OpenAICompatProvider(base_url, "m", vision_model="llava")
    assert p.supports_vision
    assert asyncio.run(p.complete_vision("読んで", b"\x89PNG", "image/png")) == "echo:読んで"


def test_builder_selects_local_provider(base_url):
    s = Settings(ai_provider="vllm", llm_base_url=base_url, llm_model="Qwen2.5-7B",
                 llm_embed_model="bge-m3")
    p = build_ai_provider(s)
    assert isinstance(p, OpenAICompatProvider) and p.name == "vllm" and p.embedder_id == "vllm:bge-m3"


def test_builder_rejects_incomplete_local_config():
    with pytest.raises(ValueError):
        build_ai_provider(Settings(ai_provider="ollama", llm_base_url=None, llm_model=None))
