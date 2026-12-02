"""
Vector Index (Singleton) - 仕様8.3: 3層ベクトル検索
sqlite-vec(最速・要ネイティブ拡張) -> RandomProjectionIndex(自前ANN) -> ブルートフォース(常に確実)
の順に自動フォールバックし、出力形式 (id, score) のリストは全バックエンドで統一する。

DIライフサイクル注意点: 埋め込みキャッシュとインデックス本体はプロセス内で使い回す
Singleton でなければならない。SearchService(Scoped) が毎リクエストで作り直すと、
インデックス構築のたびに全顧客を再埋め込みすることになり検索が線形に遅くなる。
"""
from __future__ import annotations

import asyncio
import json
import math
import random
from abc import ABC, abstractmethod
from typing import Any

from app.services.ai_client import AiProvider
from app.services.demo_data import DemoDataStore


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1e-9
    nb = math.sqrt(sum(y * y for y in b)) or 1e-9
    return dot / (na * nb)


class VectorBackend(ABC):
    name: str

    @abstractmethod
    def index(self, id_: int, vector: list[float]) -> None: ...

    @abstractmethod
    def remove(self, id_: int) -> None: ...

    @abstractmethod
    def search(self, query: list[float], top_k: int) -> list[tuple[int, float]]: ...


class BruteForceBackend(VectorBackend):
    """常に利用可能な確実層。全件コサイン類似度スキャン。"""
    name = "brute-force"

    def __init__(self) -> None:
        self._vectors: dict[int, list[float]] = {}

    def index(self, id_: int, vector: list[float]) -> None:
        self._vectors[id_] = vector

    def remove(self, id_: int) -> None:
        self._vectors.pop(id_, None)

    def search(self, query: list[float], top_k: int) -> list[tuple[int, float]]:
        scored = [(cid, _cosine(query, v)) for cid, v in self._vectors.items()]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]


class RandomProjectionBackend(VectorBackend):
    """
    自前実装 ANN: ランダム超平面 LSH。
    n_planes 本の乱数超平面に対する内積の符号でビット署名を作り、同一/近傍バケットのみを
    候補に絞ることで全件スキャンを回避する。候補が不足する場合は精度優先で全件へフォールバックする。
    """
    name = "ann"

    def __init__(self, n_planes: int = 10, seed: int = 42) -> None:
        self.n_planes = n_planes
        self._rng = random.Random(seed)
        self._planes: list[list[float]] | None = None
        self._vectors: dict[int, list[float]] = {}
        self._sig: dict[int, str] = {}
        self._buckets: dict[str, set[int]] = {}

    def _ensure_planes(self, dim: int) -> None:
        if self._planes is not None:
            return
        self._planes = [[self._rng.gauss(0, 1) for _ in range(dim)] for _ in range(self.n_planes)]

    def _signature(self, vec: list[float]) -> str:
        return "".join(
            "1" if sum(v * p for v, p in zip(vec, plane)) >= 0 else "0"
            for plane in self._planes  # type: ignore[union-attr]
        )

    def index(self, id_: int, vector: list[float]) -> None:
        self._ensure_planes(len(vector))
        self.remove(id_)
        sig = self._signature(vector)
        self._vectors[id_] = vector
        self._sig[id_] = sig
        self._buckets.setdefault(sig, set()).add(id_)

    def remove(self, id_: int) -> None:
        old_sig = self._sig.pop(id_, None)
        self._vectors.pop(id_, None)
        if old_sig is not None:
            bucket = self._buckets.get(old_sig)
            if bucket:
                bucket.discard(id_)
                if not bucket:
                    del self._buckets[old_sig]

    def search(self, query: list[float], top_k: int) -> list[tuple[int, float]]:
        if not self._vectors:
            return []
        self._ensure_planes(len(query))
        q_sig = self._signature(query)
        candidates: set[int] = set(self._buckets.get(q_sig, set()))
        # リコール確保のためハミング距離1のバケットも候補に含める
        for i in range(len(q_sig)):
            flipped = q_sig[:i] + ("0" if q_sig[i] == "1" else "1") + q_sig[i + 1:]
            candidates |= self._buckets.get(flipped, set())
        if len(candidates) < top_k:
            candidates = set(self._vectors.keys())
        scored = [(cid, _cosine(query, self._vectors[cid])) for cid in candidates]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]


class SqliteVecBackend(VectorBackend):
    """
    最速層: sqlite-vec 拡張(vec0仮想テーブル)によるベクトル検索。
    パッケージ未インストール/拡張ロード失敗時は __init__ で例外を送出し、
    呼び出し元(build_vector_backend)が ann 層へフォールバックする。
    """
    name = "sqlite-vec"

    def __init__(self) -> None:
        import sqlite3

        import sqlite_vec  # 未インストールなら ImportError -> 上位でフォールバック

        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.enable_load_extension(True)
        sqlite_vec.load(self._conn)
        self._conn.enable_load_extension(False)
        self._dim: int | None = None
        self._ids: set[int] = set()

    def _ensure_table(self, dim: int) -> None:
        if self._dim is not None:
            return
        self._dim = dim
        self._conn.execute(f"CREATE VIRTUAL TABLE vec_items USING vec0(embedding float[{dim}])")

    def index(self, id_: int, vector: list[float]) -> None:
        self._ensure_table(len(vector))
        if len(vector) != self._dim:
            raise ValueError(f"embedding dimension mismatch: expected {self._dim}, got {len(vector)}")
        self.remove(id_)
        self._conn.execute(
            "INSERT INTO vec_items(rowid, embedding) VALUES (?, ?)", (id_, json.dumps(vector))
        )
        self._ids.add(id_)

    def remove(self, id_: int) -> None:
        if id_ in self._ids:
            self._conn.execute("DELETE FROM vec_items WHERE rowid = ?", (id_,))
            self._ids.discard(id_)

    def search(self, query: list[float], top_k: int) -> list[tuple[int, float]]:
        if self._dim is None or not self._ids:
            return []
        rows = self._conn.execute(
            "SELECT rowid, distance FROM vec_items WHERE embedding MATCH ? AND k = ? ORDER BY distance",
            (json.dumps(list(query)), min(top_k, len(self._ids))),
        ).fetchall()
        # vec0 は L2距離を返すため、近さの目安として 0-1 のスコアへ変換する
        return [(rid, 1.0 / (1.0 + dist)) for rid, dist in rows]


class PgVectorBackend(VectorBackend):
    """
    PostgreSQL + pgvector 永続化バックエンド (1万件超の大規模導入向け)。
    環境変数 AISB_PGVECTOR_DSN (または明示 dsn) と psycopg / psycopg2 が利用可能な場合のみ有効。
    未設定・未導入時は初期化で例外を投げ、build_vector_backend() が sqlite-vec/ann/brute-force へ自動降格する。

    - namespace: 同じ DSN を共有する複数 Bridge(ERP/CRM/物流)の doc_id 衝突を防ぐ区画。
    - 次元ごとに別テーブル ({table}_d{dim})。埋め込みモデルを替えても既存テーブルと衝突しない。
    - HNSW(cosine) 索引を作成する。無いと「1万件超」でも毎回全件走査になる。
    - 再起動後も既存テーブルの次元を DB から読み戻すので search/remove が効く。
    """
    name = "pgvector"

    def __init__(self, dsn: str | None = None, table: str | None = None, namespace: str = "default") -> None:
        import os

        self._dsn = dsn or os.environ.get("AISB_PGVECTOR_DSN", "").strip()
        if not self._dsn:
            raise RuntimeError("AISB_PGVECTOR_DSN is not configured")
        table = table or os.environ.get("AISB_PGVECTOR_TABLE", "").strip() or "aisb_vectors"
        if not table.replace("_", "").isalnum() or not table[0].isalpha():
            raise ValueError(f"invalid pgvector table name: {table}")
        self._base = table.lower()
        self._ns = str(namespace or "default")
        self._dim: int | None = None
        try:
            import psycopg  # type: ignore
            self._conn = psycopg.connect(self._dsn, autocommit=True)
        except ImportError:
            import psycopg2  # type: ignore
            self._conn = psycopg2.connect(self._dsn)
            self._conn.autocommit = True
        with self._conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
        self._dim = self._existing_dim()

    def _table(self, dim: int | None = None) -> str:
        return f"{self._base}_d{int(dim if dim is not None else self._dim)}"

    def _existing_dim(self) -> int | None:
        """この namespace が既に書き込まれている次元テーブルを探す(再起動後の復元)。"""
        with self._conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name LIKE %s",
                (self._base + "\\_d%",),
            )
            names = [r[0] for r in cur.fetchall()]
        for name in sorted(names):
            suffix = name[len(self._base) + 2:]
            if not suffix.isdigit():
                continue
            with self._conn.cursor() as cur:
                cur.execute(f"SELECT 1 FROM {name} WHERE ns = %s LIMIT 1", (self._ns,))
                if cur.fetchone():
                    return int(suffix)
        return None

    def _ensure_table(self, dim: int) -> None:
        if self._dim == dim:
            return
        t = self._table(dim)
        with self._conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS {t} "
                f"(ns TEXT NOT NULL, id BIGINT NOT NULL, embedding vector({int(dim)}) NOT NULL, "
                f"PRIMARY KEY (ns, id))"
            )
            # pgvector の HNSW は 2000 次元まで
            if dim <= 2000:
                cur.execute(f"CREATE INDEX IF NOT EXISTS {t}_hnsw ON {t} USING hnsw (embedding vector_cosine_ops)")
            if self._dim is not None:
                # 埋め込みモデル変更: 旧次元に残ったこの namespace の行は検索不能なので消す
                cur.execute(f"DELETE FROM {self._table()} WHERE ns = %s", (self._ns,))
        self._dim = dim

    @staticmethod
    def _vec_literal(vector: list[float]) -> str:
        return "[" + ",".join(repr(float(x)) for x in vector) + "]"

    def reset(self) -> None:
        """この namespace の全ベクトルを消す(Retriever.load で全件再投入する前に呼ぶ)。"""
        if self._dim is None:
            return
        with self._conn.cursor() as cur:
            cur.execute(f"DELETE FROM {self._table()} WHERE ns = %s", (self._ns,))
        # 次の index() で次元を決め直す(埋め込みモデルを替えた直後の全件再投入に備える)
        self._dim = None

    def index(self, id_: int, vector: list[float]) -> None:
        if not vector:
            raise ValueError("empty embedding")
        if self._dim is not None and len(vector) != self._dim:
            raise ValueError(f"embedding dimension mismatch: expected {self._dim}, got {len(vector)}")
        self._ensure_table(len(vector))
        with self._conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {self._table()} (ns, id, embedding) VALUES (%s, %s, %s::vector) "
                f"ON CONFLICT (ns, id) DO UPDATE SET embedding = EXCLUDED.embedding",
                (self._ns, id_, self._vec_literal(vector)),
            )

    def remove(self, id_: int) -> None:
        if self._dim is None:
            return
        with self._conn.cursor() as cur:
            cur.execute(f"DELETE FROM {self._table()} WHERE ns = %s AND id = %s", (self._ns, id_))

    def search(self, query: list[float], top_k: int) -> list[tuple[int, float]]:
        if self._dim is None or len(query) != self._dim or top_k <= 0:
            return []
        lit = self._vec_literal(query)
        with self._conn.cursor() as cur:
            cur.execute(
                f"SELECT id, 1.0 - (embedding <=> %s::vector) AS score FROM {self._table()} "
                f"WHERE ns = %s ORDER BY embedding <=> %s::vector LIMIT %s",
                (lit, self._ns, lit, int(top_k)),
            )
            return [(int(rid), float(score)) for rid, score in cur.fetchall()]

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass


def build_vector_backend(preferred: str, namespace: str = "default") -> tuple[VectorBackend, str]:
    """希望バックエンドから開始し、初期化に失敗した層は自動的に読み飛ばす。
    namespace は共有ストア(pgvector)上で Bridge ごとの区画を分けるために使う。"""
    order = ["pgvector", "sqlite-vec", "ann", "brute-force"]
    start = order.index(preferred) if preferred in order else 1
    for name in order[start:]:
        try:
            if name == "pgvector":
                return PgVectorBackend(namespace=namespace), "pgvector"
            if name == "sqlite-vec":
                return SqliteVecBackend(), "sqlite-vec"
            if name == "ann":
                return RandomProjectionBackend(), "ann"
            return BruteForceBackend(), "brute-force"
        except Exception:
            continue
    return BruteForceBackend(), "brute-force"  # 最終安全網


class VectorIndexManager:
    """
    Singleton オーケストレータ。DemoDataStore の顧客レコードと差分同期しつつ埋め込みをキャッシュする。
    updated_at が変化していないレコードは再埋め込みしない（AI呼び出しコスト削減）。
    """

    def __init__(self, preferred_backend: str) -> None:
        self.backend, self.backend_name = build_vector_backend(preferred_backend)
        self._synced_versions: dict[int, Any] = {}
        self._lock = asyncio.Lock()

    async def sync(self, store: DemoDataStore, ai: AiProvider) -> None:
        async with self._lock:
            current = {c["id"]: c for c in store.list_customers()}
            for cid in list(self._synced_versions.keys()):
                if cid not in current:
                    self.backend.remove(cid)
                    del self._synced_versions[cid]
            for cid, c in current.items():
                version = c.get("updated_at")
                if cid in self._synced_versions and self._synced_versions[cid] == version:
                    continue
                haystack = f"{c['name']} {c.get('company') or ''} {c.get('notes') or ''}"
                vector = await ai.embed(haystack)
                self.backend.index(cid, vector)
                self._synced_versions[cid] = version

    async def search(self, query_vec: list[float], top_k: int) -> list[tuple[int, float]]:
        return self.backend.search(query_vec, top_k)

    def size(self) -> int:
        return len(self._synced_versions)
