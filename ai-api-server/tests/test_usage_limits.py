"""
②-3: /mcp・/a2a の呼び出し上限(テナント単位・Peer Agent 単位の毎分レート + 1日クォータ)。
"""
from __future__ import annotations

import asyncio
import datetime as dt
from dataclasses import replace
import os
import sys
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.bridge import quota as quota_mod
from app.bridge.quota import BUILTIN_DEFAULTS, Limit, Subject, UsageGovernor
from app.bridge.store import BridgeStore
from app.deps import get_bridge
from app.main import app
from app.observability import REGISTRY


LOCAL = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.9", 50000)


def _client(peer=LOCAL):
    async def with_peer(scope, receive, send):
        if scope["type"] == "http":
            scope["client"] = peer
        await app(scope, receive, send)

    return TestClient(with_peer)


def _gov(cfg=None, path=":memory:"):
    return UsageGovernor(BridgeStore(path), cfg)


# ------------------------------------------------------------------ unit
def test_builtin_defaults_apply_without_config():
    g = _gov()
    assert g.enabled
    assert g.limit_for("mcp", Subject("tenant", "x")) == BUILTIN_DEFAULTS[("mcp", "tenant")]
    assert g.limit_for("a2a", Subject("peer", "crm")) == BUILTIN_DEFAULTS[("a2a", "peer")]


def test_overrides_merge_per_field_and_bad_config_rejected():
    g = _gov({"defaults": {"mcp": {"tenant": {"per_min": 50, "per_day": 900}}},
              "tenants": {"acme": {"mcp": {"per_day": 10}}}})
    assert g.limit_for("mcp", Subject("tenant", "acme")) == Limit(50, 10)  # per_min は defaults を継承
    assert g.limit_for("mcp", Subject("tenant", "other")) == Limit(50, 900)
    for bad in ({"tenants": {"a": {"smtp": {}}}}, {"defaults": {"mcp": {"tenant": {"per_hour": 1}}}},
                {"defaults": {"mcp": {"tenant": {"per_min": -1}}}}, ["x"]):
        with pytest.raises(ValueError):
            _gov(bad)


def test_per_minute_window_and_retry_after():
    g = _gov({"defaults": {"mcp": {"tenant": {"per_min": 3, "per_day": 0}}}})
    s = g.subjects("acme")
    assert all(g.check("mcp", s, now=1000 + i).allowed for i in range(3))
    d = g.check("mcp", s, now=1010)
    assert not d.allowed and d.scope == "per_min" and d.kind == "tenant" and d.subject == "acme"
    assert d.retry_after == 50  # 最古(1000)が窓から抜けるまで
    assert d.headers()["Retry-After"] == "50"
    assert g.check("mcp", s, now=1060).allowed
    # 他テナントは別枠
    assert g.check("mcp", g.subjects("beta"), now=1010).allowed
    # 1 回で上限を超える件数(大きなバッチ)は拒否
    assert not g.check("mcp", g.subjects("gamma"), calls=4, now=1010).allowed


def test_daily_quota_counts_only_billable_calls():
    g = _gov({"defaults": {"mcp": {"tenant": {"per_min": 0, "per_day": 2}}}})
    s = g.subjects("acme")
    for _ in range(10):  # 課金対象外(tools/list 等)はいくら呼んでも減らない
        assert g.check("mcp", s, calls=1, billable=0).allowed
    assert g.check("mcp", s, billable=1).allowed
    assert g.check("mcp", s, billable=1).allowed
    d = g.check("mcp", s, billable=1)
    assert not d.allowed and d.scope == "per_day" and d.limit == 2 and d.retry_after > 0
    [row] = g.usage()
    assert (row["used"], row["rejected"], row["per_day"]) == (2, 1, 2)


def test_rejection_by_one_subject_consumes_nothing_from_others():
    g = _gov({"defaults": {"a2a": {"tenant": {"per_min": 100, "per_day": 100}, "peer": {"per_day": 0}}},
              "peers": {"crm": {"a2a": {"per_day": 1}}}})
    both = g.subjects("acme", "crm")
    assert g.check("a2a", both, billable=1, now=5000).allowed
    d = g.check("a2a", both, billable=1, now=5001)
    assert not d.allowed and d.kind == "peer" and d.subject == "crm"
    used = {(r["kind"], r["subject"]): r["used"] for r in g.usage(g.day(5001))}
    assert used == {("tenant", "acme"): 1, ("peer", "crm"): 1}  # 拒否分はテナント側にも数えない
    # 他の Peer は同じテナントでも通る
    assert g.check("a2a", g.subjects("acme", "logistics"), billable=1, now=5002).allowed


def test_daily_quota_shared_across_workers_and_restarts(tmp_path):
    db = str(tmp_path / "bridge.db")
    cfg = {"defaults": {"mcp": {"tenant": {"per_min": 0, "per_day": 3}}}}
    w1, w2 = _gov(cfg, db), _gov(cfg, db)
    s = w1.subjects("acme")
    assert w1.check("mcp", s, billable=2).allowed
    assert w2.check("mcp", s, billable=1).allowed
    assert not w1.check("mcp", s, billable=1).allowed
    assert not _gov(cfg, db).check("mcp", s, billable=1).allowed  # 再起動後も残る


def test_daily_quota_resets_at_configured_timezone_midnight():
    g = _gov({"day_tz": "Asia/Tokyo", "defaults": {"mcp": {"tenant": {"per_min": 0, "per_day": 1}}}})
    jst = dt.timezone(dt.timedelta(hours=9))
    before = dt.datetime(2026, 12, 2, 23, 59, 30, tzinfo=jst).timestamp()
    after = dt.datetime(2026, 12, 3, 0, 0, 1, tzinfo=jst).timestamp()
    s = g.subjects("acme")
    assert g.check("mcp", s, billable=1, now=before).allowed
    d = g.check("mcp", s, billable=1, now=before + 1)
    assert not d.allowed and d.retry_after == 29
    assert g.check("mcp", s, billable=1, now=after).allowed


def test_disabled_allows_everything():
    g = _gov({"enabled": False, "defaults": {"mcp": {"tenant": {"per_min": 1, "per_day": 1}}}})
    assert all(g.check("mcp", g.subjects("a"), billable=1).allowed for _ in range(5))


def test_reject_audit_is_throttled():
    g = _gov({"defaults": {"mcp": {"tenant": {"per_min": 1}}}})
    s = g.subjects("acme")
    g.check("mcp", s, now=0)
    d = g.check("mcp", s, now=1)
    assert g.should_audit_reject("mcp", d, now=1) is True
    assert g.should_audit_reject("mcp", d, now=30) is False
    assert g.should_audit_reject("mcp", d, now=62) is True


def test_metric_labels_are_bounded(monkeypatch):
    monkeypatch.setattr(quota_mod, "_MAX_LABEL_SUBJECTS", 2)
    g = _gov({"defaults": {"mcp": {"tenant": {"per_min": 0, "per_day": 100}}}})
    for t in ("a", "b", "c", "d"):
        g.check("mcp", g.subjects(t), billable=1)
    rows = dict(g.metric_rows()["aisb_quota_used_today"])
    assert rows[("mcp", "tenant", "a")] == 1 and rows[("mcp", "tenant", "_other")] == 2
    assert len(rows) == 3


def test_prune_drops_old_days():
    g = _gov({"defaults": {"mcp": {"tenant": {"per_day": 5}}}})
    old = dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc).timestamp()
    g.check("mcp", g.subjects("a"), billable=1, now=old)
    g.check("mcp", g.subjects("a"), billable=1)  # 日が変わったので自動で古い集計が消える
    assert [r["day"] for r in g.usage()] == [g.day()]
    assert g.usage("2020-01-01") == []
    g.check("mcp", g.subjects("a"), billable=1, now=old)
    assert g.prune(35) == 1  # 手動でも消せる


# ------------------------------------------------------------------ /mcp
@pytest.fixture
def mcp_limits(monkeypatch):
    bridge = get_bridge()
    gov = _gov({"defaults": {"mcp": {"tenant": {"per_min": 3, "per_day": 1}}}})
    monkeypatch.setattr(bridge, "limits", gov)
    return gov


def _rpc(i, method, params=None):
    return {"jsonrpc": "2.0", "id": i, "method": method, **({"params": params} if params else {})}


def test_mcp_per_minute_limit_returns_429_jsonrpc(mcp_limits):
    c = TestClient(app)
    assert c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    assert c.post("/mcp", json=[_rpc(1, "ping"), _rpc(2, "tools/list")]).status_code == 200
    assert c.post("/mcp", json=_rpc(3, "ping")).status_code == 200
    r = c.post("/mcp", json=_rpc(4, "ping"))
    assert r.status_code == 429
    body = r.json()
    assert body["id"] == 4 and body["error"]["code"] == -32029
    assert body["error"]["data"]["scope"] == "per_min" and body["error"]["data"]["kind"] == "tenant"
    assert int(r.headers["Retry-After"]) >= 1 and r.headers["X-RateLimit-Scope"] == "tenant;per_min"


def test_mcp_daily_quota_counts_tool_calls(mcp_limits):
    c = TestClient(app)
    call = {"name": "bridge_search", "arguments": {"query": "ORD1001"}}
    assert c.post("/mcp", json=_rpc(1, "tools/call", call)).status_code == 200
    r = c.post("/mcp", json=_rpc(2, "tools/call", call))
    assert r.status_code == 429 and r.json()["error"]["data"]["scope"] == "per_day"
    assert c.post("/mcp", json=_rpc(3, "tools/list")).status_code == 200  # 一覧は引き続き使える
    bridge = get_bridge()
    rejected = [e for e in bridge.store.conn.execute(
        "SELECT kind, detail FROM audit ORDER BY seq DESC LIMIT 5").fetchall() if e[0] == "limit.rejected"]
    assert rejected and '"protocol": "mcp"' in rejected[0][1]


def test_ops_limits_endpoint_and_metrics(mcp_limits):
    c = _client()
    c.post("/mcp", json=_rpc(1, "tools/call", {"name": "bridge_search", "arguments": {"query": "x"}}))
    assert _client(REMOTE).get("/api/ops/limits").status_code == 403
    assert c.get("/api/ops/limits", headers={"X-Forwarded-For": "203.0.113.5"}).status_code == 403  # 前段経由は外部
    body = c.get("/api/ops/limits").json()  # サーバー自身からの直接アクセス → 運用者
    assert body["day_tz"] == "Asia/Tokyo"
    assert body["defaults"]["mcp.tenant"] == {"per_min": 3, "per_day": 1}
    assert any(u["surface"] == "mcp" and u["used"] == 1 for u in body["usage"])
    assert c.get("/api/ops/limits?day=../etc").status_code == 422
    text = c.get("/metrics").text
    assert 'aisb_quota_used_today{surface="mcp",kind="tenant"' in text
    assert 'aisb_limit_decisions_total{surface="mcp",kind="tenant"' in text
    assert REGISTRY.get("aisb_quota_limit_per_day") is not None


# ------------------------------------------------------------------ /a2a
def test_a2a_peer_daily_quota_and_tenant_rate():
    from test_a2a import _build_pair

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            _, crm_rt, _, crm_app = _build_pair(tmp)
            # ERP のキー(a2a_erp_agent)を CRM 側の Peer "erp" に対応付ける
            crm_rt.a2a.peers["erp"] = replace(crm_rt.a2a.peers["erp"], inbound_user_id="a2a_erp_agent")
            crm_rt.limits.configure({"defaults": {"a2a": {"tenant": {"per_min": 5}}},
                                     "peers": {"erp": {"a2a": {"per_day": 2}}}})
            h = {"Authorization": "Bearer erp-to-crm-key"}

            def send(i):
                return {"jsonrpc": "2.0", "id": f"s{i}", "method": "message/send", "params": {"message": {
                    "kind": "message", "messageId": f"m{i}", "role": "user",
                    "parts": [{"kind": "text", "text": "山田商事 ORD1001"}]}}}

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=crm_app), base_url="http://crm.local") as c:
                assert (await c.post("/a2a", headers=h, json=send(1))).status_code == 200
                assert (await c.post("/a2a", headers=h, json=send(2))).status_code == 200
                r = await c.post("/a2a", headers=h, json=send(3))
                assert r.status_code == 429 and "daily quota" in r.json()["detail"]
                assert r.headers["X-RateLimit-Scope"] == "peer;per_day" and int(r.headers["Retry-After"]) > 0
                # 取得系はクォータを使わないが、テナントの毎分レート(5)にはかかる。
                # ここまでの消費は 2 件(拒否された 3 件目は数えない)なので、あと 3 件通る
                get = {"jsonrpc": "2.0", "id": "g", "method": "tasks/get", "params": {"id": "none"}}
                for _ in range(3):
                    assert (await c.post("/a2a", headers=h, json=get)).status_code == 200
                r = await c.post("/a2a", headers=h, json=get)
                assert r.status_code == 429 and r.headers["X-RateLimit-Scope"] == "tenant;per_min"

            usage = {(u["kind"], u["subject"]): u for u in crm_rt.limits.usage()}
            assert usage[("peer", "erp")]["used"] == 2 and usage[("peer", "erp")]["rejected"] == 1
            kinds = [r[0] for r in crm_rt.store.conn.execute("SELECT kind FROM audit").fetchall()]
            assert kinds.count("limit.rejected") == 2  # per_day と per_min で 1 件ずつ

    asyncio.run(run())


def test_reload_applies_new_limits_and_rejects_invalid(tmp_path):
    from test_a2a import _build_pair

    async def run():
        erp_rt, *_ = _build_pair(str(tmp_path))
        await erp_rt.reload_sources({"limits": {"peers": {"crm": {"a2a": {"per_day": 7}}}}})
        assert erp_rt.limits.limit_for("a2a", Subject("peer", "crm")).per_day == 7
        with pytest.raises(ValueError):
            await erp_rt.reload_sources({"limits": {"peers": {"crm": {"ftp": {}}}}})
        assert erp_rt.limits.limit_for("a2a", Subject("peer", "crm")).per_day == 7  # 不正なら変えない

    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([os.path.abspath(__file__), "-q"]))
