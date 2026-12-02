"""pgvector バックエンドを実 PostgreSQL で検証する結合テスト。

AISB_PGVECTOR_TEST_DSN が無い / psycopg が無い環境では skip する(CI では pgvector サービスで実行)。
  docker run -d -e POSTGRES_PASSWORD=aisb -p 127.0.0.1:55432:5432 pgvector/pgvector:pg16
  AISB_PGVECTOR_TEST_DSN=postgresql://postgres:aisb@127.0.0.1:55432/postgres pytest tests/test_pgvector_live.py
"""
from __future__ import annotations

import os
import uuid

import pytest

DSN = os.environ.get("AISB_PGVECTOR_TEST_DSN", "").strip()
if not DSN:
    pytest.skip("AISB_PGVECTOR_TEST_DSN not set", allow_module_level=True)
try:
    import psycopg  # noqa: F401
except ImportError:
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        pytest.skip("psycopg / psycopg2 not installed", allow_module_level=True)

from app.bridge.acl import Principal
from app.bridge.models import DocAcl
from app.bridge.retriever import Retriever
from app.bridge.store import DocRecord
from app.services.vector_index import PgVectorBackend, build_vector_backend


@pytest.fixture
def table():
    """テストごとに独立したテーブル接頭辞。終了時に作った次元テーブルを消す。"""
    base = "t_" + uuid.uuid4().hex[:10]
    yield base
    b = PgVectorBackend(dsn=DSN, table=base)
    with b._conn.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_name LIKE %s", (base + "%",))
        for (name,) in cur.fetchall():
            cur.execute(f"DROP TABLE IF EXISTS {name}")
    b.close()


def _pg(table, ns="default"):
    return PgVectorBackend(dsn=DSN, table=table, namespace=ns)


def test_namespaces_do_not_overwrite_each_other(table):
    erp, crm = _pg(table, "erp"), _pg(table, "crm")
    erp.index(1, [1.0, 0.0, 0.0])
    crm.index(1, [0.0, 1.0, 0.0])
    (rid, score), = erp.search([1.0, 0.0, 0.0], 5)
    assert rid == 1 and score == pytest.approx(1.0, abs=1e-6)
    (rid, score), = crm.search([0.0, 1.0, 0.0], 5)
    assert rid == 1 and score == pytest.approx(1.0, abs=1e-6)


def test_survives_restart_search_and_remove(table):
    a = _pg(table, "erp")
    a.index(7, [0.0, 0.0, 1.0])
    a.index(8, [0.0, 1.0, 0.0])
    a.close()
    b = _pg(table, "erp")  # 再起動相当: 次元を DB から復元する
    assert [i for i, _ in b.search([0.0, 0.0, 1.0], 1)] == [7]
    b.remove(7)
    assert 7 not in [i for i, _ in b.search([0.0, 0.0, 1.0], 5)]


def test_dimension_change_is_isolated_and_recoverable(table):
    a = _pg(table, "erp")
    a.index(1, [1.0, 0.0, 0.0])
    with pytest.raises(ValueError):  # Retriever._put が握れる例外型であること(DB 例外ではない)
        a.index(2, [1.0, 0.0, 0.0, 0.0])
    a.reset()  # 埋め込みモデル変更後の全件再投入
    a.index(2, [0.0, 1.0, 0.0, 0.0])
    assert [i for i, _ in a.search([0.0, 1.0, 0.0, 0.0], 5)] == [2]
    assert a.search([1.0, 0.0, 0.0], 5) == []  # 次元違いの問い合わせは空(例外にしない)


def test_hnsw_index_is_created(table):
    a = _pg(table)
    a.index(1, [0.1, 0.2, 0.3])
    with a._conn.cursor() as cur:
        cur.execute("SELECT indexdef FROM pg_indexes WHERE tablename = %s", (f"{table}_d3",))
        defs = " ".join(r[0] for r in cur.fetchall())
    assert "hnsw" in defs and "vector_cosine_ops" in defs


def _doc(i, vec, tenant="acme"):
    return DocRecord(doc_id=i, source="erp", entity="Order", pk=str(i), title=f"doc{i}", body=f"body {i}",
                     content_hash=str(i), acl=DocAcl(tenant=tenant), embedder="test", vector=vec)


def test_retriever_uses_pgvector_and_reload_drops_stale_rows(table, monkeypatch):
    monkeypatch.setenv("AISB_PGVECTOR_DSN", DSN)
    monkeypatch.setenv("AISB_PGVECTOR_TABLE", table)
    r = Retriever("pgvector", exact_threshold=0, oversample=2, hybrid=False, namespace="erp")
    assert r.backend_name == "pgvector"
    docs = [_doc(i, [1.0, i / 10, 0.0]) for i in range(1, 6)] + [_doc(99, [1.0, 0.0, 0.0], tenant="other")]
    r.load(docs)
    p = Principal(user_id="u", tenant="acme")
    hits, filtered, strategy = r.search(p, [1.0, 0.0, 0.0], 2)
    assert strategy == "pgvector+acl-postfilter"
    assert [d.doc_id for d, _ in hits] == [1, 2]  # 他テナントの 99 は ACL で落ちる
    assert filtered == 1
    # 文書 1 が消えた状態で再起動 → 旧行は残らない
    r2 = Retriever("pgvector", exact_threshold=0, oversample=2, hybrid=False, namespace="erp")
    r2.load(docs[1:])
    raw = [i for i, _ in r2.backend.search([1.0, 0.0, 0.0], 10)]
    assert 1 not in raw and sorted(raw) == [2, 3, 4, 5, 99]


def test_builder_falls_back_when_database_unreachable(monkeypatch):
    monkeypatch.setenv("AISB_PGVECTOR_DSN", "postgresql://x:y@127.0.0.1:1/none?connect_timeout=1")
    _, name = build_vector_backend("pgvector", "erp")
    assert name != "pgvector"
