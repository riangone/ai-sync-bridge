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


# ---- 4. コア強化の回帰テスト -------------------------------------------------

def test_redact_output_masks_bearer_and_jwt():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    text = f"Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456 token={jwt}"
    out = redact_output(text)
    assert "abcdefghijklmnopqrstuvwxyz123456" not in out
    assert jwt not in out


def test_openai_embed_fails_loud_instead_of_mock_fallback():
    from app.services.ai_client import OpenAIProvider

    fake = _FakeLocalLLM(fail=True)
    p = OpenAIProvider(api_key="sk-test-key")
    try:
        _run_with_fake_local(fake, lambda: p.embed("test text"))
        raise AssertionError("OpenAIProvider.embed が失敗時に AIProviderError を送出しなかった")
    except AIProviderError:
        pass


def test_api_acl_invalid_mode_is_not_swallowed_as_401(monkeypatch):
    _set_env(monkeypatch, AISB_API_ACL_ENABLED="true", AISB_API_ACL_MODE="bogus")
    client = TestClient(app, raise_server_exceptions=False)
    res = client.get("/api/orders")
    assert res.status_code == 500


def test_opencode_outbound_pii_redaction(monkeypatch):
    from app.services.ai_client import OpenCodeProvider

    _set_env(monkeypatch, AISB_PII_REDACT_OUTBOUND="true")
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/session":
            return httpx.Response(200, json={"data": {"id": "ses_1"}})
        if request.url.path.endswith("/prompt"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"data": {"ok": True}})
        if request.url.path.endswith("/wait"):
            return httpx.Response(200, json={"data": {"ok": True}})
        if request.url.path.endswith("/message"):
            return httpx.Response(200, json={"data": [{"content": [{"type": "text", "text": "ok"}]}]})
        return httpx.Response(404)

    orig = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return orig(*args, **kwargs)

    ai_client.httpx.AsyncClient = patched
    try:
        p = OpenCodeProvider("http://oc", "opencode", "big-pickle", None, "aisync-demo")
        out = asyncio.run(
            p.complete(
                "電話は 090-1111-2222",
                history=[{"role": "user", "content": "mail: a@example.com"}],
            )
        )
    finally:
        ai_client.httpx.AsyncClient = orig

    assert out == "ok"
    sent = captured["body"]["text"]
    assert "090-1111-2222" not in sent and "[PHONE]" in sent
    assert "a@example.com" not in sent and "[EMAIL]" in sent


def test_file_connector_blocks_path_traversal(tmp_path):
    from app.bridge.connectors.file import FileConnector
    from app.bridge.models import EntitySpec

    base = tmp_path / "exports"
    base.mkdir()
    secret = tmp_path / "secret.csv"
    secret.write_text("id,name\n1,secret\n", encoding="utf-8")

    conn = FileConnector("files", {"base_dir": str(base), "encoding": "utf-8"})
    spec = EntitySpec(name="Item", pk="id", text_fields=("name",), options={"path": "../secret.csv"})
    try:
        asyncio.run(conn.fetch(spec, None))
        raise AssertionError("base_dir 外へのパストラバーサルが許可された")
    except ValueError:
        pass


def test_bridge_apply_to_index_uses_targeted_lookup():
    from app.bridge.models import DocAcl
    from app.bridge.runtime import BridgeRuntime
    from app.bridge.sync_engine import EntitySyncStats

    async def dummy_embed(text: str) -> list[float]:
        return [1.0, 0.0]

    rt = BridgeRuntime({}, embed=dummy_embed, embedder_id="test-emb", default_store_path=":memory:")
    doc_id = rt.store.upsert_doc("s", "E", "1", "title", "body", "h1", DocAcl(), "test-emb", [1.0, 0.0])

    def fail_all_docs():
        raise AssertionError("all_docs() は差分反映では呼ばないこと")

    rt.store.all_docs = fail_all_docs
    st = EntitySyncStats(source="s", entity="E", upserted_doc_ids=[doc_id])
    rt._apply_to_index(st)
    assert rt.retriever.size() == 1


def test_eval_bridge_uses_embed_query_when_present():
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace

    from app.bridge.acl import DocAcl
    from app.bridge.retriever import Retriever
    from app.bridge.store import DocRecord

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "eval_bridge.py"
    spec = importlib.util.spec_from_file_location("eval_bridge_mod", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    called = []

    async def embed_doc(text: str):
        called.append(("doc", text))
        return [1.0, 0.0]

    async def embed_query(text: str):
        called.append(("query", text))
        return [1.0, 0.0]

    r = Retriever("brute-force", hybrid=False)
    r.load([DocRecord(1, "s", "E", "1", "t", "b", "h", DocAcl(tenant="acme", roles=("sales",)), "g", [1.0, 0.0])])
    rt = SimpleNamespace(_embed=embed_doc, _embed_query=embed_query, retriever=r)
    report = asyncio.run(mod.run_eval(rt, [{"q": "テスト", "who": "sales_mgr", "relevant": [["s", "E", "1"]]}], 5))
    assert called == [("query", "テスト")]
    assert report["recall_at_k"] == 1.0
