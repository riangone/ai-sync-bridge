"""実 IdP(Keycloak)での OIDC 端到端テスト。

単体テスト(test_hardening_p0.py)は手作りの JWT/JWKS で検証している。ここでは本物の Keycloak が発行した
トークンで「discovery → JWKS 取得 → RS256/ES256 検証 → claims 写像(入れ子の realm_access.roles 含む)
→ 管理者ゲート → 文書 ACL → 監査の actor」までを HTTP 経由で通し、鍵ローテーションも実際に起こす。

AISB_KEYCLOAK_TEST_URL が無ければ skip(CI では ops/keycloak/run-test-idp.sh で起動して実行)。
  ops/keycloak/run-test-idp.sh            # 127.0.0.1:18080 に realm "aisb" を import して起動
  AISB_KEYCLOAK_TEST_URL=http://127.0.0.1:18080 pytest tests/test_oidc_keycloak_live.py
realm の中身: ops/keycloak/realm-aisb-test.json(テスト専用の固定パスワード。本番では使わない)
"""
from __future__ import annotations

import base64
import json
import os
import uuid

import pytest

KC = os.environ.get("AISB_KEYCLOAK_TEST_URL", "").rstrip("/")
if not KC:
    pytest.skip("AISB_KEYCLOAK_TEST_URL not set", allow_module_level=True)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.bridge.acl import Principal, PrincipalResolver, can_read  # noqa: E402
from app.bridge.models import DocAcl  # noqa: E402
from app.deps import get_bridge  # noqa: E402
from app.main import app  # noqa: E402

REALM = os.environ.get("AISB_KEYCLOAK_TEST_REALM", "aisb")
ISSUER = f"{KC}/realms/{REALM}"
AUD = "aisb-api"
OIDC_CFG = {
    "issuer": ISSUER,  # jwks_uri は discovery から解決させる(実運用と同じ経路)
    "audience": AUD,
    "algorithms": ["RS256", "ES256"],
    "user_claim": "preferred_username",
    "tenant_claim": "tenant",
    "roles_claim": "realm_access.roles",  # Keycloak の入れ子 claim
    "depts_claim": "depts",
    "jwks_min_refresh_sec": 0,  # ローテーション試験で即時再取得させる
}


def _token(user: str, client_id: str = "aisb-cli") -> str:
    r = httpx.post(f"{ISSUER}/protocol/openid-connect/token", data={
        "grant_type": "password", "client_id": client_id, "username": user, "password": f"{user}-pw",
        "scope": "openid"}, timeout=10)
    r.raise_for_status()
    return r.json()["access_token"]


def _header(tok: str) -> dict:
    h = tok.split(".")[0]
    return json.loads(base64.urlsafe_b64decode(h + "=" * (-len(h) % 4)))


def _auth(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def client(monkeypatch):
    bridge = get_bridge()
    monkeypatch.setattr(bridge, "resolver", PrincipalResolver({"mode": "oidc", "oidc": OIDC_CFG}))
    return TestClient(app)


def _whoami(client, tok) -> dict:
    r = client.get("/api/bridge/whoami", headers=_auth(tok))
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------ claims mapping
def test_rs256_token_maps_to_principal(client):
    tok = _token("alice")
    assert _header(tok)["alg"] == "RS256"
    body = _whoami(client, tok)
    assert body["auth_mode"] == "oidc"
    p = body["principal"]
    assert p["user_id"] == "alice" and p["tenant"] == "acme"
    assert set(p["roles"]) >= {"bridge_admin", "sales"} and p["depts"] == ["sales"]
    assert body["is_admin"] is True


def test_es256_client_token_accepted(client):
    tok = _token("bob", "aisb-cli-es256")
    assert _header(tok)["alg"] == "ES256"
    p = _whoami(client, tok)["principal"]
    assert p["user_id"] == "bob" and "support" in p["roles"] and p["depts"] == ["support"]


def test_no_token_is_anonymous(client):
    r = client.get("/api/bridge/whoami")
    assert r.status_code == 200 and r.json()["principal"]["user_id"] == "anonymous"


# ------------------------------------------------------------ admin gate / ACL
def test_admin_gate_follows_idp_roles(client):
    assert client.get("/api/bridge/status", headers=_auth(_token("alice"))).status_code == 200
    assert client.get("/api/bridge/status", headers=_auth(_token("bob"))).status_code == 403
    assert client.get("/api/bridge/status").status_code == 403


def test_document_acl_with_idp_principals(client):
    alice, bob, mallory = (_principal(client, u) for u in ("alice", "bob", "mallory"))
    acme_sales = DocAcl(tenant="acme", depts=("sales",))
    acme_support_role = DocAcl(tenant="acme", roles=("support",))
    assert can_read(alice, acme_sales) and not can_read(bob, acme_sales)
    assert not can_read(mallory, acme_sales)  # 部署は同じでもテナント違い
    assert can_read(bob, acme_support_role) and not can_read(alice, acme_support_role)


def _principal(client, user) -> Principal:
    p = _whoami(client, _token(user))["principal"]
    return Principal(p["user_id"], p["tenant"], tuple(p["roles"]), tuple(p["depts"]))


def test_audit_records_idp_subject(client):
    tag = "kc-e2e-" + uuid.uuid4().hex[:8]
    r = client.post("/api/bridge/search", json={"query": tag, "top_k": 1}, headers=_auth(_token("bob")))
    assert r.status_code == 200, r.text
    audit_id = r.json()["audit_id"]
    items = client.get("/api/bridge/audit", params={"kind": "retrieval", "limit": 200},
                       headers=_auth(_token("alice"))).json()["items"]
    mine = [e for e in items if e.get("hash") == audit_id or e.get("id") == audit_id]
    assert mine and mine[0]["actor"] == "bob"


# ------------------------------------------------------------ rejections
def test_wrong_audience_rejected(client):
    # audience mapper の無いクライアント: Keycloak は aud を付けない(または account 等の別 aud)。どちらも拒否
    r = client.get("/api/bridge/whoami", headers=_auth(_token("alice", "aisb-other")))
    assert r.status_code == 401 and r.json()["detail"] in ("invalid token audience", "missing required claim: aud")


def test_tampered_token_rejected(client):
    h, p, s = _token("bob").split(".")
    claims = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
    claims["realm_access"] = {"roles": ["bridge_admin"]}  # 権限昇格の試み
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    r = client.get("/api/bridge/status", headers=_auth(f"{h}.{forged}.{s}"))
    assert r.status_code == 401


def test_wrong_issuer_config_rejects_real_tokens(monkeypatch):
    bridge = get_bridge()
    cfg = {**OIDC_CFG, "issuer": ISSUER + "-other", "jwks_uri": f"{ISSUER}/protocol/openid-connect/certs"}
    monkeypatch.setattr(bridge, "resolver", PrincipalResolver({"mode": "oidc", "oidc": cfg}))
    r = TestClient(app).get("/api/bridge/whoami", headers=_auth(_token("alice")))
    assert r.status_code == 401 and "issuer" in r.json()["detail"]


# ------------------------------------------------------------ key rotation
def _admin_token() -> str:
    r = httpx.post(f"{KC}/realms/master/protocol/openid-connect/token", data={
        "grant_type": "password", "client_id": "admin-cli",
        "username": os.environ.get("AISB_KEYCLOAK_ADMIN", "admin"),
        "password": os.environ.get("AISB_KEYCLOAK_ADMIN_PASSWORD", "admin")}, timeout=10)
    r.raise_for_status()
    return r.json()["access_token"]


def test_key_rotation_is_picked_up_without_restart(client):
    old = _token("alice")
    assert _whoami(client, old)["principal"]["user_id"] == "alice"  # 旧鍵で JWKS をキャッシュさせる
    old_kid = _header(old)["kid"]

    adm = {"Authorization": f"Bearer {_admin_token()}"}
    realm_id = httpx.get(f"{KC}/admin/realms/{REALM}", headers=adm, timeout=10).json()["id"]
    r = httpx.post(f"{KC}/admin/realms/{REALM}/components", headers=adm, timeout=10, json={
        "name": "rotated-" + uuid.uuid4().hex[:6], "providerId": "rsa-generated",
        "providerType": "org.keycloak.keys.KeyProvider", "parentId": realm_id,
        "config": {"priority": ["1000"], "enabled": ["true"], "active": ["true"], "keySize": ["2048"],
                   "algorithm": ["RS256"]}})
    assert r.status_code == 201, r.text
    comp_url = r.headers["location"]
    try:
        new = _token("alice")
        assert _header(new)["kid"] != old_kid, "Keycloak が新しい鍵で署名していない"
        # 未知 kid → JWKS 再取得 → 受理(プロセス再起動なし)
        assert _whoami(client, new)["principal"]["user_id"] == "alice"
        # 旧鍵もまだ JWKS に載っているので、発行済みトークンは期限まで有効
        assert _whoami(client, old)["principal"]["user_id"] == "alice"
    finally:
        httpx.delete(comp_url, headers=adm, timeout=10)
