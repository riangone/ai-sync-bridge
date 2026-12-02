"""
運用性: trace-id の伝播・/metrics(Prometheus)・SQLite バックアップと復元検証・監査チェーンの定期検証。
"""
from __future__ import annotations

import asyncio
import gzip
import logging
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.bridge import a2a_protocol as proto
from app.bridge.audit import AuditLog
from app.bridge.maintenance import Maintenance, _main, backup_db, restore_check, restore_to
from app.bridge.store import BridgeStore
from app.main import app
from app.observability import current_trace, trace_from_headers

TP = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
LOCAL = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.9", 50000)


def _client(peer=LOCAL):
    async def with_peer(scope, receive, send):
        if scope["type"] == "http":
            scope["client"] = peer
        await app(scope, receive, send)

    return TestClient(with_peer)


# ------------------------------------------------------------------ trace-id
def test_traceparent_is_adopted_and_echoed():
    r = _client().get("/api/bridge/whoami", headers={"traceparent": TP, "X-Request-ID": "req-42"})
    assert r.headers["x-trace-id"] == "0af7651916cd43dd8448eb211c80319c"
    tp = proto.parse_traceparent(r.headers["traceparent"])
    assert tp and tp[0] == "0af7651916cd43dd8448eb211c80319c" and tp[1] != "b7ad6b7169203331"  # 新しい span
    assert r.headers["x-request-id"] == "req-42"


@pytest.mark.parametrize("bad", [None, "garbage", "00-" + "0" * 32 + "-b7ad6b7169203331-01",
                                 "00-0af7651916cd43dd8448eb211c80319c-" + "0" * 16 + "-01"])
def test_invalid_traceparent_gets_fresh_random_trace(bad):
    a, b = trace_from_headers(bad), trace_from_headers(bad)
    assert len(a) == 32 and a != b and a != "0" * 32


def test_request_id_is_not_used_as_trace_and_is_validated():
    r = _client().get("/api/bridge/whoami", headers={"X-Request-ID": "bad value; drop"})
    assert "x-request-id" not in r.headers
    r = _client().get("/api/bridge/whoami", headers={"X-Request-ID": "abc"})
    assert r.headers["x-trace-id"] != "abc"


def test_audit_and_a2a_share_the_request_trace(monkeypatch):
    from app.deps import get_bridge

    bridge = get_bridge()
    r = _client().post("/api/bridge/search", json={"query": "trace test", "top_k": 1}, headers={"traceparent": TP})
    assert r.status_code == 200
    rec = next(e for e in bridge.audit.query("retrieval", limit=50) if e["hash"] == r.json()["audit_id"])
    assert rec["detail"]["trace_id"] == "0af7651916cd43dd8448eb211c80319c"
    # リクエスト外の new_trace_id は毎回新規、リクエスト内はその trace
    assert proto.new_trace_id() != proto.new_trace_id()
    tok = current_trace.set("f" * 32)
    try:
        assert proto.new_trace_id() == "f" * 32
    finally:
        current_trace.reset(tok)


def test_log_records_carry_trace(caplog):
    from app.observability import install_log_trace

    install_log_trace()
    tok = current_trace.set("a" * 32)
    try:
        with caplog.at_level(logging.INFO, logger="app.test"):
            logging.getLogger("app.test").info("hello")
    finally:
        current_trace.reset(tok)
    assert caplog.records[-1].getMessage().startswith("[trace=" + "a" * 32 + "]")
    with caplog.at_level(logging.INFO, logger="app.test"):
        logging.getLogger("app.test").info("outside")
    assert caplog.records[-1].trace_id == "-" and caplog.records[-1].getMessage() == "outside"


# ------------------------------------------------------------------ /metrics
def test_metrics_access_control(monkeypatch):
    assert _client(LOCAL).get("/metrics").status_code == 200
    assert _client(REMOTE).get("/metrics").status_code == 403
    # 同居 Caddy 経由(127.0.0.1 + X-Forwarded-For)は公開経路扱い
    assert _client(LOCAL).get("/metrics", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 403
    monkeypatch.setenv("AISB_METRICS_TOKEN", "m-token-for-tests")
    assert _client(REMOTE).get("/metrics", headers={"Authorization": "Bearer m-token-for-tests"}).status_code == 200
    assert _client(REMOTE).get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 403
    monkeypatch.setenv("AISB_API_ADMIN_KEY", "admin-key-for-tests")
    assert _client(REMOTE).get("/metrics", headers={"X-AISB-Admin-Key": "admin-key-for-tests"}).status_code == 200


def test_metrics_format_and_route_templates():
    parser = pytest.importorskip("prometheus_client.parser")
    c = _client()
    c.post("/api/bridge/queries/no-such-query-123", json={})  # 実パスではなくテンプレートで数える
    c.get("/api/bridge/whoami")
    text = c.get("/metrics").text
    fams = {f.name: f for f in parser.text_string_to_metric_families(text)}
    for name in ("aisb_http_requests", "aisb_http_request_duration_seconds", "aisb_audit_records",
                 "aisb_audit_events", "aisb_backup_enabled", "aisb_patrol_drafts"):
        assert name in fams, name
    routes = {s.labels.get("route") for s in fams["aisb_http_requests"].samples}
    assert "/api/bridge/queries/{query_id}" in routes and "/api/bridge/whoami" in routes
    assert not any("no-such-query-123" in (r or "") for r in routes)
    assert "/metrics" not in routes  # スクレイプ自身は数えない


# ------------------------------------------------------------------ backup / restore
def _store(tmp_path, name="bridge_t.db", n=5):
    store = BridgeStore(str(tmp_path / name))
    audit = AuditLog(store)
    for i in range(n):
        audit.append("test.event", f"u{i}", detail={"i": i})
    return store, audit


def test_backup_verifies_compresses_and_restores(tmp_path):
    store, audit = _store(tmp_path)
    res = backup_db(str(tmp_path / "bridge_t.db"), str(tmp_path / "bk"))
    assert res["path"].endswith(".db.gz") and os.path.exists(res["path"] + ".sha256")
    assert res["rows"]["audit"] == 5 and oct(os.stat(res["path"]).st_mode)[-3:] == "600"
    chk = restore_check(res["path"])
    assert chk["ok"] and chk["sha256_ok"] and chk["audit_chain"]["checked"] == 5
    target = str(tmp_path / "restored.db")
    restore_to(res["path"], target)
    with pytest.raises(FileExistsError):
        restore_to(res["path"], target)  # 既存ファイル(稼働 DB の取り違え)は上書きしない
    got = sqlite3.connect(target).execute("SELECT hash FROM audit ORDER BY seq").fetchall()
    want = store.conn.execute("SELECT hash FROM audit ORDER BY seq").fetchall()
    assert [tuple(r) for r in got] == [tuple(r) for r in want]


def test_backup_refuses_tampered_source_and_corrupt_archive_is_detected(tmp_path):
    store, audit = _store(tmp_path)
    good = backup_db(str(tmp_path / "bridge_t.db"), str(tmp_path / "bk"))
    store.conn.execute("UPDATE audit SET actor='mallory' WHERE seq=2")
    with pytest.raises(RuntimeError, match="検証に失敗"):
        backup_db(str(tmp_path / "bridge_t.db"), str(tmp_path / "bk"), now=1.0)
    assert len(list((tmp_path / "bk").glob("*.db.gz"))) == 1  # 壊れた複製は置かない
    # アーカイブの改変は sha256 で検出
    data = gzip.open(good["path"]).read()
    with gzip.open(good["path"], "wb") as f:
        f.write(data)  # 内容同じでも圧縮バイト列(mtime)が変わる
    assert restore_check(good["path"])["sha256_ok"] is False
    assert restore_check(good["path"])["ok"] is False


def test_backup_retention(tmp_path):
    _store(tmp_path)
    for i in range(5):
        backup_db(str(tmp_path / "bridge_t.db"), str(tmp_path / "bk"), keep=3, now=1_700_000_000 + i)
    left = sorted(p.name for p in (tmp_path / "bk").glob("*.db.gz"))
    assert len(left) == 3 and left[0].endswith("20231114T221322Z.db.gz")
    assert len(list((tmp_path / "bk").glob("*.sha256"))) == 3


def test_cli(tmp_path, capsys):
    _store(tmp_path)
    assert _main(["backup", "--db", str(tmp_path / "bridge_t.db"), "--dir", str(tmp_path / "bk")]) == 0
    gz = next((tmp_path / "bk").glob("*.db.gz"))
    assert _main(["restore-check", str(gz)]) == 0
    assert _main(["verify", "--db", str(tmp_path / "bridge_t.db")]) == 0
    sqlite3.connect(str(tmp_path / "bridge_t.db")).execute("UPDATE audit SET actor='x' WHERE seq=1").connection.commit()
    assert _main(["verify", "--db", str(tmp_path / "bridge_t.db")]) == 1


# ------------------------------------------------------------------ scheduled jobs
def test_scheduled_backup_records_state_and_audit(tmp_path):
    store, audit = _store(tmp_path)
    m = Maintenance(store, audit, {"backup": {"dir": str(tmp_path / "bk"), "interval_sec": 3600}})
    assert asyncio.run(m.tick()) == ["audit_verify", "backup"]
    assert asyncio.run(m.tick()) == []  # 間隔内は走らない
    rows = m.metric_rows()
    assert rows["aisb_backup_enabled"] == [((), 1)] and rows["aisb_backup_last_size_bytes"][0][1] > 0
    assert rows["aisb_audit_chain_ok"] == [((), 1)]
    kinds = [e["kind"] for e in audit.query("ops.*", limit=10)]
    assert "ops.backup.completed" in kinds
    rec = next(e for e in audit.query("ops.backup.completed", limit=1))
    assert len(rec["detail"]["trace_id"]) == 32  # ジョブ単位の trace


def test_failed_backup_is_counted_and_retried_sooner(tmp_path):
    store, audit = _store(tmp_path)
    (tmp_path / "blocker").write_text("not a dir")
    m = Maintenance(store, audit, {"backup": {"dir": str(tmp_path / "blocker"), "interval_sec": 86400},
                                   "audit_verify": {"interval_sec": 0}})
    assert asyncio.run(m.tick()) == []
    assert m.metric_rows()["aisb_backup_failures_total"] == [((), 1)]
    last = store.conn.execute("SELECT last_run_at FROM ops_leases WHERE job='backup'").fetchone()[0]
    import time as _t
    assert last < _t.time() - 86400 + 901  # 1 日待たず 15 分後に再試行


def test_jobs_run_once_across_workers(tmp_path):
    store, audit = _store(tmp_path)
    cfg = {"backup": {"dir": str(tmp_path / "bk"), "interval_sec": 3600}}
    a = Maintenance(store, audit, cfg)
    store2 = BridgeStore(str(tmp_path / "bridge_t.db"))  # 別ワーカー = 別接続
    b = Maintenance(store2, AuditLog(store2), cfg)

    async def both():
        return await asyncio.gather(a.tick(), b.tick())

    ra, rb = asyncio.run(both())
    assert sorted(ra + rb) == ["audit_verify", "backup"]
    assert len(list((tmp_path / "bk").glob("*.db.gz"))) == 1


def test_incremental_and_full_audit_verification(tmp_path):
    store, audit = _store(tmp_path)
    m = Maintenance(store, audit, {"audit_verify": {"interval_sec": 60, "full_every_sec": 86400}})
    first = m.verify_now()
    assert first["ok"] and first["mode"] == "full" and first["checked"] == 5
    audit.append("test.event", "later")
    inc = m.verify_now()
    assert inc["ok"] and inc["mode"] == "incremental" and inc["checked"] == 1
    # 検証済み範囲の過去行改ざんは差分では見えない → 定期の全件検証で検出
    store.conn.execute("UPDATE audit SET actor='mallory' WHERE seq=2")
    assert m.verify_now()["ok"] is True
    full = m.verify_now(full=True)
    assert full["ok"] is False and full["broken_at_seq"] == 2
    rows = m.metric_rows()
    assert rows["aisb_audit_chain_ok"] == [((), 0)] and rows["aisb_audit_verify_failures_total"] == [((), 1)]


def test_incremental_falls_back_to_full_after_legit_rebase(tmp_path):
    store, audit = _store(tmp_path)
    m = Maintenance(store, audit, {})
    assert m.verify_now()["ok"]
    audit.rebase_redacting(("i",), reason="right to erasure", actor="admin")
    res = m.verify_now()
    assert res["ok"] and res["mode"] == "full"


def test_config_validation(tmp_path):
    store = BridgeStore(str(tmp_path / "b.db"))
    with pytest.raises(ValueError):
        Maintenance(store, AuditLog(store), {"backup": {"dir": str(tmp_path), "interval_sec": 5}})
    assert Maintenance(store, AuditLog(store), {"audit_verify": {"interval_sec": 0}}).enabled is False
