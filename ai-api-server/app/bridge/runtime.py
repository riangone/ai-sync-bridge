"""
BridgeRuntime (Singleton): プロファイル(YAML)から Connector/EntitySpec/認証設定を組み立て、
同期・検索・監査の入口を提供する。

プロファイルは導入先ごとの設定であり、コア(このパッケージ)には業種知識を一切書かない。
既定の置き場所は各デモの aisb_profile/bridge.yaml(環境変数 AISB_BRIDGE_PROFILE で指定)。

    store:   {path: ...}                         # 省略時 data/bridge_<instance>.db
    auth:    {mode: api_key, api_keys: [...]}    # acl.py 参照
    audit:   {store_query_text: true,            # 検索クエリ本文を監査ログに残すか(既定 true)
              store_answer_text: true}           # AI回答本文を監査ログに残すか(既定 true)
    answer:  {top_k: 5, max_doc_chars: 1200}     # /api/bridge/ask(権限付きRAG)の既定値
    retrieval: {min_matched_terms: 2,            # 関連度の足切り(retriever.py 参照)。既定は擬似埋め込みのときだけ有効
                min_score_ratio: 0.5,
                vector_only_hits: false}
    demo:    {personas: [...]}                   # 公開デモ用の入口(demo.py 参照。省略時は無効)
    glossary: [[キャンセル, 取り消し, 中止], ...]   # 同義語グループ(query_understanding.py 参照)
    queries: [{id, title, source, entity, params, where, sort, ...}]  # 定型クエリ(query_catalog.py 参照)
    sync:    {interval_sec: 0}                   # >0 で起動時から定期同期
    sources:
      - name: legacy_erp
        type: http_list | sql | file
        config: {...}                            # コネクタ設定(${ENV:-default} 展開可)
        entities:
          - name: Customer
            pk: Id
            title: Name
            label: 顧客 取引先                   # 利用者の呼び方(検索とAIの文脈に使う)
            text: [Name, Industry, Notes]
            acl: {tenant: acme, depts: $Department, roles: [sales]}
            options: {...}                       # コネクタ固有
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from dataclasses import dataclass

import yaml

from app.bridge.a2a_patrol import PatrolEngine
from app.bridge.pii import PiiPolicy
from app.bridge.a2a import A2AAdapter
from app.bridge.acl import Principal, PrincipalResolver
from app.bridge.answerer import GroundedAnswerer
from app.bridge.audit import AuditLog
from app.bridge.maintenance import Maintenance
from app.bridge.quota import UsageGovernor
from app.bridge.connectors import Connector, build_connector
from app.bridge.demo import DemoGateway
from app.bridge.models import EntitySpec
from app.bridge.query_catalog import parse_catalog, route_question, run_query
from app.bridge.query_understanding import QueryUnderstanding
from app.bridge.retriever import Retriever
from app.bridge.store import BridgeStore
from app.bridge.sync_engine import EntitySyncStats, SyncEngine

PSEUDO_EMBEDDER_PREFIX = "ngram-hash"
PSEUDO_EMBEDDING_VECTOR_WEIGHT = 0.1

_ENV_PAT = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def _expand_env(obj):
    if isinstance(obj, str):
        return _ENV_PAT.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), obj)
    if isinstance(obj, list):
        return [_expand_env(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _expand_env(v) for k, v in obj.items()}
    return obj


@dataclass
class Source:
    connector: Connector
    entities: list[EntitySpec]


def _default_vector_weight(embedder_id: str) -> float:
    # n-gram ハッシュの順位はほぼノイズなので、BM25 と同じ重みで融合すると無関係な文書が
    # 上位に入る(ERP デモの再現率 top5: 重み 1.0 で 9/20、0.1 で 16/20)。実モデルでは対等に扱う。
    return PSEUDO_EMBEDDING_VECTOR_WEIGHT if _is_pseudo_embedder(embedder_id) else 1.0


def _is_pseudo_embedder(embedder_id: str) -> bool:
    return embedder_id.startswith(PSEUDO_EMBEDDER_PREFIX)


def _entity_from_cfg(e: dict) -> EntitySpec:
    text = e.get("text") or []
    if isinstance(text, str):
        text = [text]
    if not e.get("name") or not e.get("pk") or not text:
        raise ValueError(f"entity 定義には name/pk/text が必須です: {e}")
    return EntitySpec(
        name=e["name"], pk=e["pk"], text_fields=tuple(text), title_field=e.get("title"),
        acl=dict(e.get("acl") or {}), options=dict(e.get("options") or {}), label=e.get("label"),
    )


def _vector_namespace(store_path: str) -> str:
    """共有ベクトルストア上の区画名。Bridge ごとに BridgeStore のパスは別なので、それから決める。"""
    return "store-" + hashlib.sha256(os.path.abspath(store_path).encode()).hexdigest()[:16]


class BridgeRuntime:
    def __init__(self, profile: dict, *, embed, embedder_id: str, default_store_path: str,
                 vector_backend: str = "brute-force", profile_path: str | None = None,
                 complete=None, embed_query=None):
        profile = _expand_env(profile or {})
        self.profile_path = profile_path
        store_path = (profile.get("store") or {}).get("path") or default_store_path
        self.store = BridgeStore(store_path)
        self.audit = AuditLog(self.store)
        # 定期バックアップ(復元検証つき)と監査チェーンの定期検証(maintenance.py)
        self.ops = Maintenance(self.store, self.audit, profile.get("ops"))
        self.resolver = PrincipalResolver(profile.get("auth"))
        self.demo = DemoGateway(profile["demo"]) if profile.get("demo") else None
        acfg = profile.get("audit") or {}
        self.store_query_text = bool(acfg.get("store_query_text", True))
        anscfg = profile.get("answer") or {}
        # PII マスク方針(pii.py)。answer.mask_pii は旧設定名
        self.pii = PiiPolicy.from_cfg(profile.get("pii"), legacy_mask_llm=bool(anscfg.get("mask_pii", False)))
        self.answer_top_k = int(anscfg.get("top_k", 5))
        self.answerer = GroundedAnswerer(
            complete,
            max_doc_chars=int(anscfg.get("max_doc_chars", 1200)),
            store_answer_text=bool(acfg.get("store_answer_text", True)),
            mask_pii=self.pii.mask_llm,
        )
        self.sync_interval = float((profile.get("sync") or {}).get("interval_sec", 0) or 0)
        self._embed = embed
        # 検索語用の埋め込み。非対称埋め込み(Gemini Embedding 2 等)だけ embed_query を持つ。
        # 既定を embed にすると、同期側の embed が "doc" 体裁で全文書を埋めた後、検索語も
        # "doc" 体裁になり非対称の利点が消える。embed_query が無い場合(擬似埋め込み等)のみ
        # 文書と同じ処理を使う。
        if embed_query is None and hasattr(embed, "__self__") and hasattr(getattr(embed, "__self__", None), "embed_query"):
            embed_query = embed.__self__.embed_query
        self._embed_query = embed_query or embed
        self.engine = SyncEngine(self.store, self.audit, embed, embedder_id)
        rcfg = profile.get("retrieval") or {}
        pseudo = _is_pseudo_embedder(embedder_id)
        self.retriever = Retriever(
            vector_backend,
            hybrid=bool(rcfg.get("hybrid", True)),
            vector_weight=float(rcfg.get("vector_weight", _default_vector_weight(embedder_id))),
            lexical_weight=float(rcfg.get("lexical_weight", 1.0)),
            # 足切りの既定は擬似埋め込みのときだけ有効(語の一致が唯一の関連度の手がかりのため)
            min_matched_terms=int(rcfg.get("min_matched_terms", 2 if pseudo else 1)),
            min_score_ratio=float(rcfg.get("min_score_ratio", 0.5 if pseudo else 0.0)),
            vector_only_hits=bool(rcfg.get("vector_only_hits", not pseudo)),
            namespace=str(rcfg.get("namespace") or _vector_namespace(store_path)),
        )
        self.sources: dict[str, Source] = {}
        for s in profile.get("sources") or []:
            conn = build_connector(s["name"], s["type"], s.get("config") or {})
            self.sources[s["name"]] = Source(conn, [_entity_from_cfg(e) for e in s.get("entities") or []])
        self.glossary = profile.get("glossary") or []
        self._rebuild_query_understanding()
        # 定型クエリ(query_catalog.py)。宣言の誤りは起動時に止める
        self.queries = parse_catalog(profile.get("queries"), self.sources)
        self._complete = complete
        self.retriever.load(self.store.all_docs())
        self._sync_lock = asyncio.Lock()
        self.last_sync: dict | None = None
        self.a2a = A2AAdapter(self, profile.get("a2a"))
        self.patrol = PatrolEngine(self.store, profile.get("patrol"))
        # /mcp・/a2a の呼び出し上限(テナント・Peer 単位の毎分レートと 1日クォータ)
        self.limits = UsageGovernor(self.store, profile.get("limits"))

    def _rebuild_query_understanding(self) -> None:
        labels = {e.name: (e.label or "").split() for src in self.sources.values() for e in src.entities}
        self.qu = QueryUnderstanding(self.glossary, labels)

    @classmethod
    def from_file(cls, path: str | None, **kw) -> "BridgeRuntime":
        profile = {}
        if path:
            with open(path, encoding="utf-8") as f:
                profile = yaml.safe_load(f) or {}
        return cls(profile, profile_path=path, **kw)

    async def reload_sources(self, profile: dict, *, actor: str = "system:reload") -> dict:
        """プロファイルから sources と sync 設定を安全にホットリロードする。"""
        expanded = _expand_env(profile or {})
        new_sources: dict[str, Source] = {}
        for s in expanded.get("sources") or []:
            conn = build_connector(s["name"], s["type"], s.get("config") or {})
            new_sources[s["name"]] = Source(conn, [_entity_from_cfg(e) for e in s.get("entities") or []])
        new_queries = parse_catalog(expanded.get("queries"), new_sources)
        if "limits" in expanded:
            self.limits.configure(expanded.get("limits"))  # 不正な設定はここで例外 → 何も切り替えない
        async with self._sync_lock:
            self.sources = new_sources
            self.queries = new_queries
            if "glossary" in expanded:
                self.glossary = expanded.get("glossary") or []
            self._rebuild_query_understanding()
            self.sync_interval = float((expanded.get("sync") or {}).get("interval_sec", 0) or 0)
            self.audit.append(
                "config.reload",
                actor,
                detail={
                    "sources": [
                        {"name": n, "type": src.connector.type_name, "entities": [e.name for e in src.entities]}
                        for n, src in self.sources.items()
                    ]
                },
            )
        return self.status()

    # ---------------- sync ----------------
    async def sync(self, actor: str, source: str | None = None, entity: str | None = None) -> dict:
        if source and source not in self.sources:
            raise KeyError(f"unknown source: {source}")
        async with self._sync_lock:  # 同時同期でカーソル/インデックスが競合しないよう直列化
            t0 = time.monotonic()
            results: list[EntitySyncStats] = []
            for name, src in self.sources.items():
                if source and name != source:
                    continue
                for spec in src.entities:
                    if entity and spec.name != entity:
                        continue
                    st = await self.engine.sync_entity(src.connector, spec, actor)
                    results.append(st)
                    self._apply_to_index(st)
            summary = {
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
                "upserted": sum(r.upserted for r in results),
                "deleted": sum(r.deleted for r in results),
                "unchanged": sum(r.unchanged for r in results),
                "errors": sum(1 for r in results if r.error),
                "entities": [r.summary() for r in results],
            }
            self.audit.append("sync.run", actor, source=source, entity=entity,
                              detail={k: v for k, v in summary.items() if k != "entities"}
                              | {"failed": [f"{r.source}/{r.entity}: {r.error}" for r in results if r.error]})
            self.last_sync = {"at": time.time(), **summary}
            return summary

    def _apply_to_index(self, st: EntitySyncStats) -> None:
        for doc_id in st.deleted_doc_ids:
            self.retriever.remove(doc_id)
        if st.upserted_doc_ids:
            ids = set(st.upserted_doc_ids)
            for d in self.store.all_docs():  # 件数が多い導入先では doc_id 指定の取得に置き換える
                if d.doc_id in ids:
                    self.retriever.upsert(d)

    async def run_periodic(self) -> None:
        while True:
            await asyncio.sleep(self.sync_interval)
            try:
                await self.sync(actor="system:scheduler")
            except Exception:
                pass  # 個別エラーは sync.run 監査に残る

    # ---------------- search ----------------
    async def _retrieve(self, principal: Principal, query: str, top_k: int,
                        entities: list[str] | None, purpose: str):
        """ACL 前置フィルタ付き検索 + retrieval 監査。返す文書はすべて principal が閲覧可能。"""
        # 検索語の埋め込み。非対称埋め込み(Gemini Embedding 2 等)では文書と体裁を変えるため、
        # 別の関数を渡せるようにしている。省略時は文書と同じ(擬似埋め込み等はこれで十分)。
        qvec = await self._embed_query(query)
        plan = self.qu.plan(query)
        hits, filtered, strategy = self.retriever.search(
            principal, qvec, top_k, set(entities) if entities else None, query=query, plan=plan)
        detail = {
            "query_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest(),
            "top_k": top_k, "entities": entities, "strategy": strategy, "purpose": purpose,
            "acl_filtered": filtered,
            "returned": [{"ref": f"{d.source}/{d.entity}/{d.pk}", "hash": d.content_hash} for d, _ in hits],
            "principal": principal.to_json(),
        }
        if plan.entity_hints:
            detail["entity_hints"] = sorted(plan.entity_hints)
        if self.store_query_text:
            detail["query"] = query
            if plan.expansions:
                detail["glossary_expansions"] = plan.expansions
        audit_hash = self.audit.append("retrieval", principal.user_id, detail=detail)
        return hits, filtered, strategy, audit_hash

    async def search(self, principal: Principal, query: str, top_k: int = 5,
                     entities: list[str] | None = None) -> dict:
        hits, filtered, strategy, audit_hash = await self._retrieve(principal, query, top_k, entities, "search")
        results = [
            {"source": d.source, "entity": d.entity, "pk": d.pk, "title": d.title,
             "snippet": d.body[:200], "score": round(s, 4), "content_hash": d.content_hash}
            for d, s in hits
        ]
        return {"query": query, "strategy": strategy, "backend": self.retriever.backend_name,
                "acl_filtered": filtered, "audit_id": audit_hash, "results": results}

    # ---------------- grounded answer (RAG) ----------------
    async def ask(self, principal: Principal, question: str, session_id: str = "default",
                  top_k: int | None = None, entities: list[str] | None = None) -> dict:
        """権限付き検索 → 閲覧可能文書だけを根拠に回答 → rag.answer 監査。"""
        if not self.answerer.enabled:
            raise RuntimeError("LLM が設定されていないため回答生成は利用できません")
        hits, filtered, strategy, retrieval_id = await self._retrieve(
            principal, question, top_k or self.answer_top_k, entities, "answer")
        res = await self.answerer.answer(
            principal=principal, question=question, session_id=session_id,
            docs=[d for d, _ in hits], retrieval_audit_id=retrieval_id,
            audit=self.audit, store_query_text=self.store_query_text)
        return {"question": question, "session_id": session_id, "strategy": strategy,
                "acl_filtered": filtered, **res}

    # ---------------- query catalog(定型クエリ)----------------
    def list_queries(self) -> list[dict]:
        return [q.to_json() for q in self.queries.values()]

    async def run_query(self, principal: Principal, query_id: str, args: dict | None = None, **kw) -> dict:
        return await run_query(self, principal, query_id, args, **kw)

    async def ask_structured(self, principal: Principal, question: str, *, use_llm: bool = True, **kw) -> dict:
        """質問 → 定型クエリの選択 → 実行。該当なしなら matched=False(呼び出し側は RAG に回す)。"""
        route = await route_question(self, question, complete=self._complete if use_llm else None, **kw)
        if not route.get("query_id"):
            self.audit.append("query.route", principal.user_id,
                              detail={"matched": False, "router": route.get("router"),
                                      "principal": principal.to_json()})
            return {"matched": False, "route": route}
        res = await run_query(self, principal, route["query_id"], route.get("args"), purpose="ask", **kw)
        return {"matched": True, "route": route, **res}

    def reset_conversation(self, principal: Principal, session_id: str) -> None:
        self.answerer.history.clear(self.answerer.history.key(principal, session_id))

    # ---------------- embedder migration ----------------
    async def reembed_stale(self, *, concurrency: int = 4, abort_after: int = 3) -> dict:
        """埋め込みモデルを切り替えた後の追いつき(バックフィル)。

        前のモデルのベクトルが混ざった索引は、エラーにならず「それらしいが外れる」検索になる。
        内容ハッシュが同じでも embedder_id が違う行を再埋め込みして索引を作り直す。
        失敗した文書は書き換えない(古いベクトルのまま残し、次回起動で再試行)。
        連続 abort_after 件失敗したら打ち切る(キー不正・モデル退役などで全件呼ばない)。
        """
        stale = self.store.docs_with_other_embedder(self.engine.embedder_id)
        if not stale:
            return {"stale": 0, "upserted": 0, "errors": 0, "aborted": False}
        sem = asyncio.Semaphore(max(1, concurrency))
        stop = asyncio.Event()
        stats = {"upserted": 0, "errors": 0}
        lock = asyncio.Lock()
        consecutive = 0

        async def one(d):
            nonlocal consecutive
            async with sem:
                if stop.is_set():
                    return
                try:
                    vec = await self.engine._embed(f"{d.title} {d.body}")  # engine 側の実体を呼ぶ
                except Exception:
                    async with lock:
                        stats["errors"] += 1
                        consecutive += 1
                        if consecutive >= abort_after:
                            stop.set()
                    return
                async with lock:
                    consecutive = 0
                self.store.update_vector(d.doc_id, self.engine.embedder_id, vec)
                self.retriever.upsert(self.store.get_doc(d.doc_id))
                async with lock:
                    stats["upserted"] += 1

        await asyncio.gather(*(one(d) for d in stale))
        remaining = len(self.store.docs_with_other_embedder(self.engine.embedder_id))
        self.audit.append("embedder.backfill", "system:startup",
                          detail={"embedder": self.engine.embedder_id, "stale": len(stale),
                                  "upserted": stats["upserted"], "errors": stats["errors"],
                                  "remaining": remaining})
        return {"stale": len(stale), "remaining": remaining, "aborted": stop.is_set(), **stats}

    # ---------------- status ----------------
    def status(self) -> dict:
        return {
            "profile": self.profile_path,
            "auth_mode": self.resolver.mode,
            "embedder": self.engine.embedder_id,
            "embedder_mixed": self.store.count_other_embedder(self.engine.embedder_id),
            "answer_enabled": self.answerer.enabled,
            "vector_backend": self.retriever.backend_name,
            "query_understanding": self.qu.describe(),
            "queries": sorted(self.queries),
            "indexed_docs": self.retriever.size(),
            # 運用の実感: 導入先の DB がどれだけ育つか・再埋め込みが何件残っているか
            "store_bytes": self.store.size_bytes(),
            "vector_bytes": self.store.vector_bytes(),
            "docs_by_entity": self.store.count_docs(),
            "sync_interval_sec": self.sync_interval,
            "last_sync": {k: v for k, v in (self.last_sync or {}).items() if k != "entities"} or None,
            "sources": [
                {**src.connector.describe(), "entities": [e.name for e in src.entities],
                 "cursors": {e.name: self.store.get_cursor(name, e.name) for e in src.entities}}
                for name, src in self.sources.items()
            ],
        }
