"""
覆盖三大演进方向的端到端单元测试:
  1. Streamable HTTP MCP 端点 (/mcp) + 统一 ACL 与 AuditLog
  2. PII 可逆脱敏 / OIDC HS256 JWT 认证 / pgvector 自动降级
  3. A2A 主动巡检与 HITL 审批草稿流 (PatrolEngine)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.bridge.a2a_patrol import PatrolEngine
from app.bridge.acl import Principal, PrincipalResolver
from app.bridge.answerer import GroundedAnswerer
from app.bridge.audit import AuditLog
from app.bridge.models import DocAcl
from app.bridge.pii import PiiMasker
from app.bridge.store import BridgeStore, DocRecord
from app.main import app
from app.services.vector_index import build_vector_backend


def _make_hs256_jwt(payload: dict, secret: str) -> str:
    def _b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    h = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    p = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64(hmac.new(secret.encode(), f"{h}.{p}".encode("ascii"), hashlib.sha256).digest())
    return f"{h}.{p}.{sig}"


def test_http_mcp_endpoint_lifecycle():
    client = TestClient(app)
    info = client.get("/mcp")
    assert info.status_code == 200
    assert info.json()["transport"] == "streamable-http"
    assert "bridge_search" in info.json()["tools"]

    init_r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_r.status_code == 200
    assert init_r.json()["result"]["serverInfo"]["name"] == "aisb-bridge"

    notif_r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notif_r.status_code == 202

    list_r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert list_r.status_code == 200
    names = [t["name"] for t in list_r.json()["result"]["tools"]]
    assert set(names) == {"bridge_search", "bridge_ask", "list_queries", "run_query"}

    call_r = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_queries", "arguments": {}}},
    )
    assert call_r.status_code == 200
    assert call_r.json()["result"]["isError"] is False


def test_pii_reversible_masking_in_answerer():
    async def _run():
        masker = PiiMasker()
        raw = "連絡先: taro@example.co.jp / 090-1234-5678 / 1234-5678-9012"
        masked = masker.mask(raw)
        assert "taro@example.co.jp" not in masked
        assert "090-1234-5678" not in masked
        assert masker.masked_count >= 2
        assert masker.unmask(masked) == raw

        captured_prompts: list[str] = []

        async def fake_complete(prompt: str, history=None) -> str:
            captured_prompts.append(prompt)
            return "担当者のメールは [PII_EMAIL_1]、電話は [PII_PHONE_1] です [1]。"

        store = BridgeStore(":memory:")
        audit = AuditLog(store)
        ans = GroundedAnswerer(fake_complete, mask_pii=True)
        doc = DocRecord(
            doc_id=1, source="crm", entity="customer", pk="C01", title="顧客情報",
            body="担当: 山田 taro@example.co.jp 電話 090-1234-5678", content_hash="h1",
            acl=DocAcl(), embedder="test", vector=[0.1, 0.2],
        )
        out = await ans.answer(
            principal=Principal("u1", tenant="t1"),
            question="連絡先は？",
            session_id="s1",
            docs=[doc],
            retrieval_audit_id="ret1",
            audit=audit,
            store_query_text=True,
        )
        assert "taro@example.co.jp" not in captured_prompts[0]
        assert "090-1234-5678" not in captured_prompts[0]
        assert "taro@example.co.jp" in out["answer"]
        assert "090-1234-5678" in out["answer"]
        logs = audit.query(kind="rag.answer")
        assert logs[0]["detail"]["pii_masked_count"] == 2

    asyncio.run(_run())


def test_oidc_jwt_principal_resolver():
    secret = "test-oidc-secret-key"
    resolver = PrincipalResolver({
        "mode": "oidc",
        "oidc": {"hs256_secret": secret, "issuer": "https://idp.example.com", "audience": "aisb"},
    })
    tok = _make_hs256_jwt(
        {
            "sub": "alice",
            "tenant": "acme",
            "roles": ["sales", "bridge_admin"],
            "depts": ["east"],
            "iss": "https://idp.example.com",
            "aud": "aisb",
            "exp": time.time() + 300,
        },
        secret,
    )
    req = SimpleNamespace(headers={"authorization": f"Bearer {tok}"})
    p = resolver.resolve(req)  # type: ignore[arg-type]
    assert p.user_id == "alice"
    assert p.tenant == "acme"
    assert p.is_admin is True
    assert p.depts == ("east",)

    bad_req = SimpleNamespace(headers={"authorization": "Bearer bad.token.here"})
    with pytest.raises(HTTPException) as exc:
        resolver.resolve(bad_req)  # type: ignore[arg-type]
    assert exc.value.status_code == 401


def test_pgvector_graceful_fallback(monkeypatch):
    monkeypatch.delenv("AISB_PGVECTOR_DSN", raising=False)
    backend, name = build_vector_backend("pgvector")
    assert name in ("sqlite-vec", "ann", "brute-force")
    backend.index(1, [1.0, 0.0])
    assert backend.search([1.0, 0.0], 1)[0][0] == 1


def test_a2a_patrol_engine_hitl_flow():
    async def _run():
        store = BridgeStore(":memory:")
        audit = AuditLog(store)

        class _FakeBridge:
            def __init__(self):
                self.audit = audit
                self.a2a = SimpleNamespace(enabled=False)

            async def run_query(self, p, query_id, args):
                return {"count": 2, "rows": [{"id": "INV-1", "days": 45}, {"id": "INV-2", "days": 30}]}

        engine = PatrolEngine()
        admin = Principal("admin", roles=("bridge_admin",))
        bridge = _FakeBridge()

        no_trigger = await engine.run_patrol(bridge, admin, query_id="overdue_ar", threshold_rows=5)  # type: ignore[arg-type]
        assert no_trigger["triggered"] is False

        triggered = await engine.run_patrol(
            bridge, admin, query_id="overdue_ar", threshold_rows=1,
            peer="crm", proposed_action="create_followup", proposed_params={"priority": "high"},
        )  # type: ignore[arg-type]
        assert triggered["triggered"] is True
        draft_id = triggered["draft"]["draft_id"]
        assert len(engine.list_drafts(status="pending")) == 1

        decided = engine.decide_draft(bridge, admin, draft_id, "approve", note="確認済み")  # type: ignore[arg-type]
        assert decided is not None
        assert decided.status == "approved"
        assert audit.verify()["ok"] is True

    asyncio.run(_run())
