"""全API共通ACL・基礎PII脱敏・ローカルOpenAI互換LLMプロバイダの単体テスト。"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services import ai_client  # noqa: E402
from app.services.ai_client import AIProviderError, LocalOpenAICompatProvider, build_ai_provider  # noqa: E402
from app.services.ai_guard import GUARDRAIL_SYSTEM_PROMPT, redact_output  # noqa: E402
from app.services.pii_redactor import redact_pii, redact_pii_in_messages  # noqa: E402


def _set_env(monkeypatch, **kwargs):
    for k, v in kwargs.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)


# ---- 1. 全API共通 ACL テスト ------------------------------------------------

def test_api_acl_trusted_header_enforces_roles(monkeypatch):
    _set_env(monkeypatch, AISB_API_ACL_ENABLED="true", AISB_API_ACL_MODE="trusted_header")
    client = TestClient(app)

    # /api/health は常に免除
    assert client.get("/api/health").status_code == 200

    # 匿名は 401
    assert client.get("/api/orders").status_code == 401
    assert client.post("/api/profit-report/report").status_code == 401

    # sales ロール: /api/orders は許可、/api/profit-report と /api/ar-ap は 403
    sales_headers = {"x-aisb-user": "tanaka", "x-aisb-roles": "sales"}
    assert client.get("/api/orders", headers=sales_headers).status_code == 200
    assert client.post("/api/profit-report/report", headers=sales_headers).status_code == 403
    assert client.get("/api/ar-ap", headers=sales_headers).status_code == 403

    # finance ロール: /api/profit-report は許可、/api/orders は 403
    fin_headers = {"x-aisb-user": "sato", "x-aisb-roles": "finance"}
    assert client.post("/api/profit-report/report", headers=fin_headers).status_code == 200
    assert client.get("/api/orders", headers=fin_headers).status_code == 403

    # admin ロール: 全エンドポイント許可
    admin_headers = {"x-aisb-user": "root", "x-aisb-roles": "admin"}
    assert client.get("/api/orders", headers=admin_headers).status_code == 200
    assert client.post("/api/profit-report/report", headers=admin_headers).status_code == 200


def test_api_acl_api_key_mode(monkeypatch):
    _set_env(
        monkeypatch,
        AISB_API_ACL_ENABLED="true",
        AISB_API_ACL_MODE="api_key",
        AISB_API_ACL_KEYS="k-sales:u1:sales;k-admin:u2:admin",
    )
    client = TestClient(app)

    assert client.get("/api/orders").status_code == 401
    assert client.get("/api/orders", headers={"x-aisb-key": "wrong"}).status_code == 401
    assert client.get("/api/orders", headers={"x-aisb-key": "k-sales"}).status_code == 200
    assert client.post("/api/profit-report/report", headers={"Authorization": "Bearer k-sales"}).status_code == 403
    assert client.post("/api/profit-report/report", headers={"Authorization": "Bearer k-admin"}).status_code == 200


# ---- 2. 基礎 PII 脱敏テスト --------------------------------------------------

def test_redact_pii_masks_sensitive_entities_and_preserves_business_text():
    raw = (
        "連絡先: yamada@example.co.jp / 携帯 090-1234-5678 / 固定 03-5555-1234 / "
        "マイナンバー: 1234-5678-9012 / カード 4532-0151-1283-0366"
    )
    masked = redact_pii(raw)
    assert "[EMAIL]" in masked and "yamada@example.co.jp" not in masked
    assert masked.count("[PHONE]") == 2 and "090-1234-5678" not in masked and "03-5555-1234" not in masked
    assert "[MYNUMBER]" in masked and "1234-5678-9012" not in masked
    assert "[CREDIT_CARD]" in masked and "4532-0151-1283-0366" not in masked

    # 業務テキスト・非Luhn番号は壊さない
    keep = "見積 1,200,000円 / v1.19.4 / https://aisync.0101.click/orders/12 / 2026-12-06 / ID 1234567890123456"
    assert redact_pii(keep) == keep
    assert redact_output(keep) == keep


def test_redact_pii_in_messages():
    msgs = [{"role": "user", "content": "メールは test@example.com です"}]
    out = redact_pii_in_messages(msgs)
    assert out[0]["content"] == "メールは [EMAIL] です"
    # 元のオブジェクトは破壊しない
    assert msgs[0]["content"] == "メールは test@example.com です"


# ---- 3. ローカル OpenAI 互換 LLM プロバイダテスト ----------------------------

class _FakeLocalLLM:
    def __init__(self, reply="ローカルLLMからの回答", embed_vec=None, fail=False):
        self.reply = reply
        self.embed_vec = embed_vec or [3.0, 4.0]
        self.fail = fail
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}") if request.content else None
        self.requests.append((request.method, request.url.path, dict(request.headers), body))
        if self.fail:
            return httpx.Response(503, json={"error": "model loading"})
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": self.reply}}]})
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": self.embed_vec}]})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "qwen2.5:7b"}]})
        return httpx.Response(404)


def _run_with_fake_local(fake: _FakeLocalLLM, coro_factory):
    orig = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(fake.handler)
        return orig(*args, **kwargs)

    ai_client.httpx.AsyncClient = patched
    try:
        return asyncio.run(coro_factory())
    finally:
        ai_client.httpx.AsyncClient = orig


def test_local_llm_complete_and_outbound_pii_redaction(monkeypatch):
    _set_env(monkeypatch, AISB_PII_REDACT_OUTBOUND="true")
    fake = _FakeLocalLLM(reply="担当者のメールは reply@example.com です")
    p = LocalOpenAICompatProvider(base_url="http://127.0.0.1:11434/v1", model="qwen2.5:7b")

    out = _run_with_fake_local(
        fake,
        lambda: p.complete("連絡先 090-1234-5678", history=[{"role": "user", "content": "user@example.com"}]),
    )
    assert "[EMAIL]" in out and "reply@example.com" not in out

    method, path, headers, body = fake.requests[0]
    assert method == "POST" and path == "/v1/chat/completions"
    assert "authorization" not in {k.lower() for k in headers}
    assert body["model"] == "qwen2.5:7b"
    assert body["messages"][0] == {"role": "system", "content": GUARDRAIL_SYSTEM_PROMPT}
    assert body["messages"][1]["content"] == "[EMAIL]"
    assert body["messages"][2]["content"] == "連絡先 [PHONE]"


def test_local_llm_embed_and_health_check():
    fake = _FakeLocalLLM(embed_vec=[3.0, 4.0])
    p = LocalOpenAICompatProvider(
        base_url="http://127.0.0.1:8000/v1",
        model="Qwen/Qwen2.5-7B-Instruct",
        embed_model="bge-m3",
        api_key="local-secret",
    )
    assert p.embedder_id == "local-llm:bge-m3"

    vec = _run_with_fake_local(fake, lambda: p.embed("在庫照会"))
    assert abs(vec[0] - 0.6) < 1e-6 and abs(vec[1] - 0.8) < 1e-6
    assert fake.requests[0][2].get("authorization") == "Bearer local-secret"

    hc = _run_with_fake_local(fake, lambda: p.health_check())
    assert hc["ok"] is True and hc["available_models"] == ["qwen2.5:7b"]


def test_local_llm_fail_loud_and_factory():
    fake = _FakeLocalLLM(fail=True)
    p = LocalOpenAICompatProvider(base_url="http://127.0.0.1:11434/v1", model="qwen2.5:7b")
    try:
        _run_with_fake_local(fake, lambda: p.complete("test"))
        raise AssertionError("AIProviderError が発生しなかった")
    except AIProviderError:
        pass

    for alias in ("local-llm", "ollama", "vllm", "openai-compatible"):
        built = build_ai_provider(Settings(ai_provider=alias))
        assert isinstance(built, LocalOpenAICompatProvider)
