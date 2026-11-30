"""ウォーターマーク差分同期での物理削除の検出(主キー突き合わせ)の回帰テスト。"""
import asyncio
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.bridge.acl import Principal  # noqa: E402
from app.bridge.runtime import BridgeRuntime  # noqa: E402
from app.services.ai_client import MockProvider  # noqa: E402

CALLS = []


async def embed(text):
    CALLS.append(text)
    return await MockProvider().embed(text)


def _env(tmp, **opts):
    db = os.path.join(tmp, "legacy.db")
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE emp (id TEXT, name TEXT, upd INTEGER)")
    c.executemany("INSERT INTO emp VALUES (?,?,?)", [("E1", "山田", 1), ("E2", "佐藤", 2), ("E3", "鈴木", 3)])
    c.commit()
    c.close()
    profile = {"store": {"path": os.path.join(tmp, "b.db")},
               "retrieval": {"min_matched_terms": 1, "min_score_ratio": 0, "vector_only_hits": True},
               "sources": [{"name": "db", "type": "sql", "config": {"dsn": f"sqlite:///{db}"}, "entities": [
                   {"name": "Emp", "pk": "id", "title": "name", "text": ["name"],
                    "options": {"table": "emp", "watermark": "upd", **opts}}]}]}
    rt = BridgeRuntime(profile, embed=embed, embedder_id="ngram-hash-64",
                       default_store_path=profile["store"]["path"])
    return rt, db


def _exec(db, *sql):
    c = sqlite3.connect(db)
    for s in sql:
        c.execute(s)
    c.commit()
    c.close()


def test_physical_delete_is_detected_on_incremental_sync():
    with tempfile.TemporaryDirectory() as tmp:
        rt, db = _env(tmp)
        assert asyncio.run(rt.sync("t"))["upserted"] == 3
        _exec(db, "DELETE FROM emp WHERE id='E2'", "INSERT INTO emp VALUES ('E4','高橋',4)")
        CALLS.clear()
        s = asyncio.run(rt.sync("t"))
        assert s["deleted"] == 1 and s["upserted"] == 1, s
        assert CALLS == ["高橋 name:高橋"], "差分取得のまま(全件の再埋め込みはしない)"
        assert {d.pk for d in rt.store.all_docs()} == {"E1", "E3", "E4"}
        hits = asyncio.run(rt.search(Principal("anonymous"), "佐藤"))["results"]
        assert all(h["pk"] != "E2" for h in hits), "削除された行は検索にも出ない"
        dels = rt.audit.query(kind="sync.delete", limit=10)
        assert [d["ref"] for d in dels] == ["E2"]


def test_reconcile_can_be_disabled_for_huge_tables():
    with tempfile.TemporaryDirectory() as tmp:
        rt, db = _env(tmp, reconcile_deletes=False)
        asyncio.run(rt.sync("t"))
        _exec(db, "DELETE FROM emp WHERE id='E2'")
        assert asyncio.run(rt.sync("t"))["deleted"] == 0, "無効化した場合は従来どおり(full_every で補う)"
        assert "E2" in {d.pk for d in rt.store.all_docs()}


def test_empty_table_deletes_everything():
    with tempfile.TemporaryDirectory() as tmp:
        rt, db = _env(tmp)
        asyncio.run(rt.sync("t"))
        _exec(db, "DELETE FROM emp")
        assert asyncio.run(rt.sync("t"))["deleted"] == 3
        assert rt.retriever.size() == 0
