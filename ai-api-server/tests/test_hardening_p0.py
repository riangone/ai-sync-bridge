"""
P0 加固: OIDC(JWKS/非対称鍵)・巡回の永続化と定期実行・PII 検出の拡充と出口マスク。
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.bridge.a2a_patrol import PatrolEngine
from app.bridge.acl import ANONYMOUS, Principal, PrincipalResolver
from app.bridge.audit import AuditLog
from app.bridge.oidc import OidcVerifier
from app.bridge.pii import PiiMasker, PiiPolicy, mynumber_ok
from app.bridge.store import BridgeStore

ISS = "https://idp.example.com/realms/acme"
AUD = "aisb"


# ---------------------------------------------------------------- OIDC
def _rsa():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(priv, kid: str, alg: str) -> dict:
    d = json.loads(jwt.algorithms.get_default_algorithms()[alg].to_jwk(priv.public_key()))
    d.update({"kid": kid, "use": "sig", "alg": alg})
    return d


def _token(priv, kid: str, alg: str = "RS256", **claims) -> str:
    now = int(time.time())
    payload = {"iss": ISS, "aud": AUD, "sub": "u1", "iat": now, "exp": now + 300, **claims}
    return jwt.encode(payload, priv, algorithm=alg, headers={"kid": kid})


def _req(token: str | None):
    headers = {"authorization": f"Bearer {token}"} if token else {}
    return SimpleNamespace(headers=headers)


def _resolver(jwks: dict, **extra) -> PrincipalResolver:
    return PrincipalResolver({"mode": "oidc", "oidc": {"issuer": ISS, "audience": AUD, "jwks": jwks, **extra}})


def test_oidc_rs256_and_es256_with_claim_mapping():
    rk, ek = _rsa(), ec.generate_private_key(ec.SECP256R1())
    r = _resolver({"keys": [_jwk(rk, "r1", "RS256"), _jwk(ek, "e1", "ES256")]},
                  roles_claim="realm_access.roles", tenant_claim="org")
    p = r.resolve(_req(_token(rk, "r1", sub="alice", org="acme", realm_access={"roles": ["bridge_admin", "sales"]})))
    assert p == Principal("alice", "acme", ("bridge_admin", "sales"), ())
    p2 = r.resolve(_req(_token(ek, "e1", "ES256", sub="bob")))
    assert p2.user_id == "bob"
    assert r.resolve(_req(None)) is ANONYMOUS


@pytest.mark.parametrize("mutate,detail", [
    (lambda k: _token(k, "r1", exp=int(time.time()) - 600), "expired"),
    (lambda k: _token(k, "r1", aud="other"), "audience"),
    (lambda k: _token(k, "r1", iss="https://evil.example.com"), "issuer"),
    (lambda k: _token(_rsa(), "r1"), "signature"),
    (lambda k: _token(k, "zz"), "unknown token signing key"),
])
def test_oidc_rejects_bad_tokens(mutate, detail):
    k = _rsa()
    r = _resolver({"keys": [_jwk(k, "r1", "RS256")]})
    with pytest.raises(HTTPException) as e:
        r.resolve(_req(mutate(k)))
    assert e.value.status_code == 401 and detail in e.value.detail


def test_oidc_requires_exp():
    k = _rsa()
    r = _resolver({"keys": [_jwk(k, "r1", "RS256")]})
    tok = jwt.encode({"iss": ISS, "aud": AUD, "sub": "u"}, k, algorithm="RS256", headers={"kid": "r1"})
    with pytest.raises(HTTPException) as e:
        r.resolve(_req(tok))
    assert "exp" in e.value.detail


def test_oidc_blocks_alg_none_and_algorithm_confusion():
    k = _rsa()
    r = _resolver({"keys": [_jwk(k, "r1", "RS256")]})
    none_tok = jwt.encode({"sub": "x", "exp": int(time.time()) + 60}, None, algorithm="none", headers={"kid": "r1"})
    with pytest.raises(HTTPException):
        r.resolve(_req(none_tok))
    # 公開鍵 PEM を HMAC 秘密鍵に見立てた偽造トークン(古典的なアルゴリズム混同攻撃)
    import base64
    import hashlib
    import hmac

    pem = k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    h = b64(json.dumps({"alg": "HS256", "kid": "r1"}).encode())
    pl = b64(json.dumps({"iss": ISS, "aud": AUD, "sub": "attacker", "exp": int(time.time()) + 60}).encode())
    sig = b64(hmac.new(pem, f"{h}.{pl}".encode(), hashlib.sha256).digest())
    with pytest.raises(HTTPException) as e:
        r.resolve(_req(f"{h}.{pl}.{sig}"))
    assert "unsupported jwt alg" in e.value.detail


def test_oidc_rejects_alg_mismatch_with_pinned_jwk():
    k = _rsa()
    jwk = _jwk(k, "r1", "RS256")
    jwk["alg"] = "PS256"  # IdP がこの鍵は PS256 専用と宣言
    r = _resolver({"keys": [jwk]}, algorithms=["RS256", "PS256", "ES256"])
    with pytest.raises(HTTPException) as e:
        r.resolve(_req(_token(k, "r1", "RS256")))
    assert "does not match" in e.value.detail


def test_oidc_discovery_and_key_rotation_with_refresh_throttle():
    k1, k2 = _rsa(), _rsa()
    jwks = {"keys": [_jwk(k1, "k1", "RS256")]}
    calls: list[str] = []

    def fetch(url: str) -> dict:
        calls.append(url)
        if url.endswith("/.well-known/openid-configuration"):
            return {"jwks_uri": "https://idp.example.com/jwks"}
        return jwks

    v = OidcVerifier({"issuer": ISS, "audience": AUD, "jwks_min_refresh_sec": 30}, fetch=fetch)
    assert v.verify(_token(k1, "k1"))["sub"] == "u1"
    assert calls == [ISS + "/.well-known/openid-configuration", "https://idp.example.com/jwks"]

    # IdP が鍵をローテーション: 直後は取り直しが抑制されるので未知 kid は拒否
    jwks = {"keys": [_jwk(k1, "k1", "RS256"), _jwk(k2, "k2", "RS256")]}
    with pytest.raises(HTTPException):
        v.verify(_token(k2, "k2"))
    n = len(calls)
    with pytest.raises(HTTPException):  # 偽 kid の連打でも IdP へは行かない
        v.verify(_token(k2, "bogus"))
    assert len(calls) == n
    # 抑制時間が過ぎれば取り直して新しい鍵で通る
    v._jwks._loaded_at -= 31
    assert v.verify(_token(k2, "k2"))["sub"] == "u1"


def test_oidc_keeps_cached_keys_when_idp_down():
    k = _rsa()
    state = {"down": False}

    def fetch(url: str) -> dict:
        if state["down"]:
            raise RuntimeError("idp down")
        return {"keys": [_jwk(k, "k1", "RS256")]}

    v = OidcVerifier({"issuer": ISS, "audience": AUD, "jwks_uri": "https://idp/jwks", "jwks_cache_sec": 1}, fetch=fetch)
    assert v.verify(_token(k, "k1"))
    state["down"] = True
    v._jwks._loaded_at -= 10  # TTL 切れ
    assert v.verify(_token(k, "k1"))  # 手持ちの鍵で継続


def test_oidc_config_validation():
    with pytest.raises(ValueError):
        PrincipalResolver({"mode": "oidc", "oidc": {"algorithms": ["none"], "jwks": {"keys": []}}})
    with pytest.raises(ValueError):
        PrincipalResolver({"mode": "oidc", "oidc": {"algorithms": ["RS256"]}})  # 鍵の出所なし
    with pytest.raises(ValueError):
        PrincipalResolver({"mode": "oidc", "oidc": {"algorithms": ["HS256"]}})  # 秘密鍵なし


# ---------------------------------------------------------------- Patrol
class _FakeBridge:
    def __init__(self, audit, rows=2, fail=False):
        self.audit = audit
        self.a2a = SimpleNamespace(enabled=False)
        self.rows = rows
        self.fail = fail
        self.calls = 0

    async def run_query(self, p, query_id, args):
        self.calls += 1
        if self.fail:
            raise RuntimeError("legacy db down")
        return {"count": self.rows, "rows": [{"id": f"INV-{i}"} for i in range(self.rows)]}


ADMIN = Principal("admin", roles=("bridge_admin",))
SCHED = {"schedules": [{"id": "ar", "query_id": "overdue_ar", "interval_sec": 3600, "threshold_rows": 1,
                        "proposed_action": "create_followup", "run_as": {"user_id": "system:patrol", "tenant": "acme"}}]}


def test_patrol_drafts_survive_restart_and_dedupe(tmp_path):
    path = str(tmp_path / "bridge.db")
    store = BridgeStore(path)
    bridge = _FakeBridge(AuditLog(store))

    async def run():
        e1 = PatrolEngine(store)
        r1 = await e1.run_patrol(bridge, ADMIN, query_id="overdue_ar", proposed_action="x")
        bridge.rows = 5
        r2 = await e1.run_patrol(bridge, ADMIN, query_id="overdue_ar", proposed_action="x")
        assert r2["deduplicated"] and r2["draft"]["draft_id"] == r1["draft"]["draft_id"]
        assert r2["draft"]["occurrences"] == 2 and r2["draft"]["anomaly_count"] == 5
        r3 = await e1.run_patrol(bridge, ADMIN, query_id="overdue_ar", proposed_action="y")
        assert not r3["deduplicated"]
        return r1["draft"]["draft_id"]

    draft_id = asyncio.run(run())
    # 別プロセス相当: 新しい接続・新しいエンジンから見える
    e2 = PatrolEngine(BridgeStore(path))
    assert len(e2.list_drafts("pending")) == 2
    assert e2.get_draft(draft_id).anomaly_count == 5


def test_patrol_decision_is_atomic_across_workers(tmp_path):
    path = str(tmp_path / "bridge.db")
    s1, s2 = BridgeStore(path), BridgeStore(path)
    b = _FakeBridge(AuditLog(s1))
    e1, e2 = PatrolEngine(s1), PatrolEngine(s2)
    did = asyncio.run(e1.run_patrol(b, ADMIN, query_id="q"))["draft"]["draft_id"]
    assert e1.decide_draft(b, ADMIN, did, "approve").status == "approved"
    assert e2.decide_draft(b, ADMIN, did, "reject") is None
    assert e2.get_draft(did).status == "approved"
    # 承認済みの後は同じ異常で新しい pending が作られる(承認済みを上書きしない)
    r = asyncio.run(e1.run_patrol(b, ADMIN, query_id="q"))
    assert r["draft"]["draft_id"] != did and not r["deduplicated"]


def test_patrol_scheduler_runs_once_across_workers_and_respects_interval(tmp_path):
    path = str(tmp_path / "bridge.db")
    s1, s2 = BridgeStore(path), BridgeStore(path)
    b = _FakeBridge(AuditLog(s1))
    e1, e2 = PatrolEngine(s1, SCHED), PatrolEngine(s2, SCHED)
    t0 = time.time()

    async def run():
        return await asyncio.gather(e1.tick(b, t0), e2.tick(b, t0))

    r1, r2 = asyncio.run(run())
    assert len(r1) + len(r2) == 1 and b.calls == 1
    ran = (r1 or r2)[0]
    assert ran["triggered"] and ran["draft"]["created_by"] == "system:patrol"
    assert ran["draft"]["schedule_id"] == "ar"
    # 間隔内は誰も実行しない、間隔後は再実行(同じ異常なのでドラフトは増えない)
    assert asyncio.run(e2.tick(b, t0 + 600)) == []
    again = asyncio.run(e2.tick(b, t0 + 3601))
    assert again[0]["deduplicated"] and b.calls == 2
    assert len(e1.list_drafts("pending")) == 1
    st = e1.schedule_status()[0]
    assert st["id"] == "ar" and st["last_run_at"] == pytest.approx(t0 + 3601)


def test_patrol_scheduler_audits_failures_and_validates_cfg(tmp_path):
    store = BridgeStore(":memory:")
    audit = AuditLog(store)
    b = _FakeBridge(audit, fail=True)
    e = PatrolEngine(store, SCHED)
    res = asyncio.run(e.tick(b))
    assert "legacy db down" in res[0]["error"]
    assert audit.verify()["ok"] is True
    with pytest.raises(ValueError):
        PatrolEngine(None, {"schedules": [{"id": "x", "query_id": "q", "interval_sec": 5}]})
    with pytest.raises(ValueError):
        PatrolEngine(None, {"schedules": [{"id": "x", "query_id": "q", "interval_sec": 60}] * 2})


# ---------------------------------------------------------------- PII
def _valid_mynumber(body11: str) -> str:
    t = sum(int(body11[11 - n]) * (n + 1 if n <= 6 else n - 5) for n in range(1, 12))
    r = t % 11
    return body11 + str(0 if r <= 1 else 11 - r)


@pytest.mark.parametrize("text,kind", [
    ("tel 090-1234-5678", "PHONE"),
    ("TEL：０３－１２３４－５６７８", "PHONE"),
    ("+81-90-1234-5678", "PHONE"),
    ("カード 4111 1111 1111 1111", "CARD"),
    (f"番号 {_valid_mynumber('12345678901')}", "MYNUMBER"),
    ("個人番号: 1111-2222-3333", "MYNUMBER"),
    ("〒100-0005", "POSTAL"),
    ("東京都千代田区丸の内1-1-1", "ADDRESS"),
    ("住所: 横浜市中区山下町1番地", "ADDRESS"),
    ("氏名: 山田 太郎", "NAME"),
    ("田中様よりご連絡", "NAME"),
    ("mail: a.b@example.co.jp", "EMAIL"),
])
def test_pii_detects(text, kind):
    m = PiiMasker()
    out = m.mask(text)
    assert f"[PII_{kind}_1]" in out, out
    assert m.unmask(out) == text


@pytest.mark.parametrize("text", [
    "注文番号 1234-5678-9012-3456",      # Luhn 不成立
    "受注 202401150001",                  # マイナンバー検査数字不成立
    "日付 2024-01-15 数量 12",
    "東京都内の売上は前年比120%",          # 市区町村なし
    "顧客様と皆様へ",                      # 敬称前の一般語
    "audit a0312345678b",                 # 16進 ID の一部
])
def test_pii_no_false_positive(text):
    assert PiiMasker().mask(text) == text


def test_pii_mask_obj_fields_and_id_keys():
    m = PiiPolicy.from_cfg({"fields": ["Customer_Name"]}).masker()
    out = m.mask_obj({"audit_id": "0312345678aa0312345678", "customer_name": "株式会社ABC",
                      "rows": [{"memo": "090-1234-5678", "customer_name": "X"}], "n": 3})
    assert out["audit_id"] == "0312345678aa0312345678"
    assert out["customer_name"] == "[PII_FIELD_1]" and out["rows"][0]["customer_name"] == "[PII_FIELD_2]"
    assert out["rows"][0]["memo"] == "[PII_PHONE_1]" and out["n"] == 3
    assert mynumber_ok(_valid_mynumber("98765432109"))


def test_pii_policy_legacy_flag():
    assert PiiPolicy.from_cfg(None, legacy_mask_llm=True).mask_llm is True
    assert PiiPolicy.from_cfg({"mask_llm": False}, legacy_mask_llm=True).mask_llm is False


def test_mcp_tools_call_masks_pii_when_enabled(monkeypatch):
    from app.deps import get_bridge
    from app.main import app

    bridge = get_bridge()
    monkeypatch.setattr(bridge, "list_queries", lambda: [{"id": "q", "description": "担当 090-1234-5678"}])
    client = TestClient(app)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_queries", "arguments": {}}}

    monkeypatch.setattr(bridge, "pii", PiiPolicy(mask_mcp=False))
    assert "090-1234-5678" in client.post("/mcp", json=body).json()["result"]["content"][0]["text"]

    monkeypatch.setattr(bridge, "pii", PiiPolicy(mask_mcp=True))
    text = client.post("/mcp", json=body).json()["result"]["content"][0]["text"]
    assert "090-1234-5678" not in text and "[PII_PHONE_1]" in text
    last = max(bridge.audit.query("mcp.tool_call", limit=50), key=lambda e: e["seq"])
    detail = last["detail"] if isinstance(last["detail"], dict) else json.loads(last["detail"])
    assert detail["pii_masked_count"] == 1


def test_a2a_peer_response_masks_pii_when_enabled(tmp_path):
    import httpx

    from app.bridge.models import DocAcl
    from tests.test_a2a import _build_pair, _seed_doc

    erp_rt, _crm_rt, erp_app, _ = _build_pair(str(tmp_path))
    _seed_doc(erp_rt, "legacy_api", "Customer", "C900", "山田商事 連絡先",
              "受注 ORD1001 山田商事 担当 090-1234-5678 mail yamada@example.co.jp",
              DocAcl(tenant="acme", roles=("sales",)))
    hdr = {"Authorization": "Bearer crm-to-erp-key", "A2A-Version": "1.0"}

    def body(rid: str) -> dict:
        return {"jsonrpc": "2.0", "id": rid, "method": "SendMessage", "params": {
            "message": {"messageId": f"m-{rid}", "role": "ROLE_USER", "parts": [{"text": "山田商事 連絡先 ORD1001"}]}}}

    async def ask(rid: str) -> str:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=erp_app), base_url="http://erp.local") as c:
            r = await c.post("/a2a", headers=hdr, json=body(rid))
            assert r.status_code == 200, r.text
            return json.dumps(r.json(), ensure_ascii=False)

    raw = asyncio.run(ask("1"))
    assert "090-1234-5678" in raw
    erp_rt.pii = PiiPolicy(mask_a2a=True)
    masked = asyncio.run(ask("2"))
    assert "090-1234-5678" not in masked and "yamada@example.co.jp" not in masked
    assert "[PII_PHONE_1]" in masked and '"pii_masked_count"' in masked
