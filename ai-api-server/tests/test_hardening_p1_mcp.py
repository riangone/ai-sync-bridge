"""
P1: HTTP /mcp の Streamable HTTP トランスポート仕様 (MCP 2025-06-18) 適合テスト。
  - Origin 検査 (DNS リバインディング対策)
  - MCP-Protocol-Version ヘッダ / initialize での版交渉
  - Mcp-Session-Id の発行・検証・終了
  - GET (SSE 要求) は 405、notification のみは 202、JSON-RPC 形式違反は -32600
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.bridge.acl import Principal
from app.config import get_settings
from app.main import app
from app.mcp_server import PROTOCOL_VERSION, SUPPORTED_VERSIONS, negotiate_version
from app.routers import mcp as mcp_router


@pytest.fixture
def client():
    return TestClient(app)


def _init(client, ver=PROTOCOL_VERSION, headers=None):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": ver}},
        headers=headers or {},
    )


def _list(client, headers):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=headers)


# --------------------------------------------------------------- version ----
def test_negotiate_version():
    assert negotiate_version("2025-03-26") == "2025-03-26"
    assert negotiate_version("2024-11-05") == "2024-11-05"
    # 未対応(古すぎる・未来・ゴミ)は最新版を返す。旧実装は文字列比較で "2000-01-01" を素通ししていた
    assert negotiate_version("2000-01-01") == PROTOCOL_VERSION
    assert negotiate_version("2099-01-01") == PROTOCOL_VERSION
    assert negotiate_version(None) == PROTOCOL_VERSION
    assert negotiate_version(123) == PROTOCOL_VERSION


def test_initialize_negotiates_and_issues_session(client):
    r = _init(client, "2025-03-26")
    assert r.status_code == 200
    assert r.json()["result"]["protocolVersion"] == "2025-03-26"
    assert r.headers["MCP-Protocol-Version"] == "2025-03-26"
    sid = r.headers["Mcp-Session-Id"]
    # 仕様: 可視 ASCII (0x21-0x7E) のみ
    assert sid and all(0x21 <= ord(c) <= 0x7E for c in sid)


def test_unsupported_protocol_version_header_is_400(client):
    r = _list(client, {"MCP-Protocol-Version": "1999-01-01"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == -32000


@pytest.mark.parametrize("ver", SUPPORTED_VERSIONS)
def test_supported_protocol_version_header_ok(client, ver):
    assert _list(client, {"MCP-Protocol-Version": ver}).status_code == 200


# ---------------------------------------------------------------- origin ----
def test_foreign_origin_rejected(client):
    r = _list(client, {"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert client.get("/mcp", headers={"Origin": "https://evil.example"}).status_code == 403


def test_allowed_origin_and_no_origin_accepted(client):
    allowed = next(iter(get_settings().mcp_allowed_origins or get_settings().cors_origins))
    assert _list(client, {"Origin": allowed}).status_code == 200
    assert _list(client, {}).status_code == 200  # IDE / CLI は Origin を送らない


def test_mcp_allowed_origins_overrides_cors(client, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "mcp_allowed_origins", ["https://ide.example"])
    assert _list(client, {"Origin": "https://ide.example"}).status_code == 200
    assert _list(client, {"Origin": s.cors_origins[0]}).status_code == 403


# --------------------------------------------------------------- session ----
def test_session_roundtrip_and_tamper(client):
    sid = _init(client).headers["Mcp-Session-Id"]
    r = _list(client, {"Mcp-Session-Id": sid})
    assert r.status_code == 200
    assert r.headers["Mcp-Session-Id"] == sid

    tampered = sid[:-2] + ("AA" if not sid.endswith("AA") else "BB")
    assert _list(client, {"Mcp-Session-Id": tampered}).status_code == 404
    assert _list(client, {"Mcp-Session-Id": "garbage"}).status_code == 404


def test_session_expired_is_404(client, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "mcp_session_ttl_seconds", -10)
    sid = _init(client).headers["Mcp-Session-Id"]
    assert _list(client, {"Mcp-Session-Id": sid}).status_code == 404


def test_session_bound_to_principal():
    a = Principal(user_id="alice", roles=("viewer",), tenant="t1")
    b = Principal(user_id="bob", roles=("viewer",), tenant="t1")
    c = Principal(user_id="alice", roles=("viewer",), tenant="t2")
    sid = mcp_router.issue_session(a, PROTOCOL_VERSION)
    assert mcp_router.verify_session(sid, a)
    assert not mcp_router.verify_session(sid, b)
    assert not mcp_router.verify_session(sid, c)


def test_require_session_mode(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_require_session", True)
    assert _list(client, {}).status_code == 400
    sid = _init(client).headers["Mcp-Session-Id"]  # initialize は ID 無しで通る
    assert _list(client, {"Mcp-Session-Id": sid}).status_code == 200


def test_delete_session(client):
    sid = _init(client).headers["Mcp-Session-Id"]
    assert client.delete("/mcp", headers={"Mcp-Session-Id": sid}).status_code == 204
    assert client.delete("/mcp").status_code == 400
    assert client.delete("/mcp", headers={"Mcp-Session-Id": "x.y.z.w"}).status_code == 404


# ------------------------------------------------------------- transport ----
def test_get_with_sse_accept_is_405(client):
    r = client.get("/mcp", headers={"Accept": "text/event-stream"})
    assert r.status_code == 405
    # 人間/ブラウザ向けのメタデータは残す
    info = client.get("/mcp").json()
    assert info["transport"] == "streamable-http"
    assert info["supportedVersions"] == list(SUPPORTED_VERSIONS)


def test_notifications_and_responses_only_are_202(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r.status_code == 202
    # クライアントからの JSON-RPC response (サーバ発 request への返答) も 202
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 99, "result": {}})
    assert r.status_code == 202


def test_invalid_jsonrpc_rejected(client):
    r = client.post("/mcp", json={"id": 1, "method": "tools/list"})  # jsonrpc 欠落
    assert r.json()["error"]["code"] == -32600
    r = client.post("/mcp", content=b"{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["code"] == -32700
    assert client.post("/mcp", json=[]).status_code == 400


def test_initialize_must_not_be_batched(client):
    r = client.post(
        "/mcp",
        json=[
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ],
    )
    assert r.status_code == 400


def test_full_client_flow(client):
    """実クライアントと同じ順序: initialize → initialized → tools/list → tools/call → DELETE"""
    r = _init(client)
    sid, ver = r.headers["Mcp-Session-Id"], r.json()["result"]["protocolVersion"]
    h = {"Mcp-Session-Id": sid, "MCP-Protocol-Version": ver, "Accept": "application/json, text/event-stream"}
    assert client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=h).status_code == 202
    assert len(_list(client, h).json()["result"]["tools"]) == 4
    r = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_queries", "arguments": {}}},
        headers=h,
    )
    assert r.status_code == 200 and r.json()["result"]["isError"] is False
    assert client.delete("/mcp", headers=h).status_code == 204


# ------------------------------------------------- deploy: PoC page path ----
def test_poc_demo_erp_link_follows_deploy_path(client, monkeypatch):
    assert 'href="/erp/ai-panel"' in client.get("/poc-demo").text
    monkeypatch.setattr(get_settings(), "erp_ui_path", "/a2a-erp")
    html = client.get("/poc-demo").text
    assert 'href="/a2a-erp/ai-panel"' in html and 'href="/erp/' not in html
