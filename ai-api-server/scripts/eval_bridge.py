#!/usr/bin/env python
"""
順位評価ゲート。ブリッジの検索品質をデータセットで測る。

bench_bridge.py は速度だけを見る(検索語を本文と同じ語彙から作るので精度は測れない)。
このスクリプトは「期待する文書」を人手で与えたデータセットで、次の 3 点を測る:

  - recall@k / MRR : 関連文書が top_k に入ったか、何位か
  - 権限外漏洩   : 閲覧不可の文書が 1 件も返らなかったか(0 件でなければ失敗)
  - 既定構成の比較 : hybrid / vector-only / bm25-only でどの構成が最も効くか

データセットは JSON。クエリ本文と、各クエリで閲覧する主体(principal)を明示する。
期待文書は source/entity/pk で書く。

    [
      {"q": "来月納品の部品の見積", "who": "sales",
       "relevant": [["legacy_api", "Order", "O001"], ...]}
    ]

使い方:
    cd ai-api-server
    .venv/bin/python scripts/eval_bridge.py --expect-report          # 期待レポートを出す
    .venv/bin/python scripts/eval_bridge.py --kb-dir demo-legacy-system/aisb_profile/legacy_exports \
        --kb-db demo-legacy-system/erp.db
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.bridge.acl import Principal, can_read  # noqa: E402


# データセットの who に書ける主体。実名・実IPは使わない。表示用の識別子だけ。
PRINCIPALS: dict[str, Principal] = {
    "sales_mgr": Principal("eval:sales_mgr", "acme", ("sales",), ("営業部",)),
    "sales_staff": Principal("eval:sales_staff", "acme", ("sales",), ("営業3課",)),
    "accounting": Principal("eval:accounting", "acme", ("accounting",), ("経理部",)),
    "hr": Principal("eval:hr", "acme", ("hr",), ("人事部",)),
    # デモの「人事」ペルソナ(hr01)と同じ: 全部署の従業員を閲覧できる
    "hr_all": Principal("eval:hr_all", "acme", ("hr", "dept:*")),
    # 全部署の出荷を閲覧できる営業(デモの管理者相当。人事・請求は持たない)
    "sales_all": Principal("eval:sales_all", "acme", ("sales", "dept:*")),
    "manager": Principal("eval:manager", "acme", ("manager",), ("経理課",)),
    "purchasing": Principal("eval:purchasing", "acme", ("purchasing",), ("購買部",)),
    "other_tenant": Principal("eval:other_tenant", "other", ("sales", "hr", "dept:*")),
    "anonymous": Principal("anonymous"),
}


def load_dataset(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list) or not data:
        raise SystemExit(f"データセットが空か形式が不正です: {path}")
    for i, row in enumerate(data):
        if not row.get("q") or "relevant" not in row:
            raise SystemExit(f"{path} の {i} 番目に q / relevant がありません")
        if row.get("who") and row["who"] not in PRINCIPALS:
            raise SystemExit(f"{path} の {i} 番目の who が不明です: {row['who']} (使えるのは {sorted(PRINCIPALS)})")
    return data


def rank_of(hits, wanted: tuple[str, str, str]) -> int | None:
    for i, (d, _) in enumerate(hits, start=1):
        if (d.source, d.entity, d.pk) == wanted:
            return i
    return None


def lint_dataset(rt, dataset: list[dict]) -> None:
    """期待文書が (1) 取り込まれていて (2) 質問者に閲覧可能であることを確認する。

    以前のデータセットは「人事部だけの主体」に経理部の従業員を期待するなど、正解が権限上
    返せない(返したら漏洩)問題を含んでいた。数字を見る前にデータセット自体の誤りを落とす。
    """
    docs = {(d.source, d.entity, d.pk): d for d in rt.store.all_docs()}
    problems = []
    for row in dataset:
        p = PRINCIPALS[row["who"]] if row.get("who") else PRINCIPALS["anonymous"]
        for r in row["relevant"]:
            d = docs.get(tuple(r))
            if d is None:
                problems.append(f"{row['q']} ({row.get('who')}): 期待文書 {r} が取り込まれていません")
            elif not can_read(p, d.acl):
                problems.append(f"{row['q']} ({row.get('who')}): 期待文書 {r} は質問者に閲覧不可です")
    if problems:
        raise SystemExit("データセットの誤り:\n  - " + "\n  - ".join(problems))


async def run_eval(rt, dataset: list[dict], top_k: int, use_plan: bool = True) -> dict:
    """1 データセットを 1 構成で評価する。漏洩を最優先で検査する。"""
    n = len(dataset)
    recall_hits = 0
    relevant_total = 0
    capped_sum = 0.0      # 1 問ごとの 見つかった数 / min(期待数, k) の合計
    capped_n = 0
    rr_sum = 0.0
    leaks: list[dict] = []
    misses: list[dict] = []
    no_answer_rows: list[dict] = []

    for row in dataset:
        p = PRINCIPALS[row["who"]] if row.get("who") else PRINCIPALS["anonymous"]
        qvec = await rt._embed_query(row["q"])
        hits, _filtered, strategy = rt.retriever.search(
            p, qvec, top_k, set(row["entities"]) if row.get("entities") else None, query=row["q"],
            plan=rt.qu.plan(row["q"]) if use_plan else None)
        # ACL 不変条件: 返った文書はすべて閲覧可能でなければならない
        assert all(can_read(p, d.acl) for d, _ in hits), f"漏洩(ACL): {row['q']} {strategy}"
        assert len(hits) <= top_k

        relevant = [tuple(r) for r in row["relevant"]]
        relevant_total += len(relevant)
        ranks = {r: rank_of(hits, r) for r in relevant}
        found = [r for r, k in ranks.items() if k is not None]
        recall_hits += len(found)
        if relevant:
            capped_sum += len(found) / min(len(relevant), top_k)
            capped_n += 1
        if found:
            rr_sum += 1.0 / min(ranks[r] for r in found)
        if not relevant and not hits:
            no_answer_rows.append(row)
        if len(found) < len(relevant):
            misses.append({"q": row["q"], "missing": [list(r) for r in relevant if ranks[r] is None],
                           "got": [f"{d.source}/{d.entity}/{d.pk}" for d, _ in hits]})

    # 回答不能語(期待文書なし)は「0 件を返すこと」が正解。カバレッジを上げるとノイズ文書が
    # 根拠に流れ込むので、この的中も測る。
    no_answer_total = sum(1 for row in dataset if not row["relevant"])
    no_answer_ok = sum(1 for row in dataset if not row["relevant"] and row in no_answer_rows)

    return {
        "queries": n,
        # 期待文書が k 件より多い質問(「部署の全員」等)は k 件しか返せないので、素の recall@k は
        # 完璧な検索でも 1.0 にならない(このデータセットでは上限 0.745 で、0.8 の基準は到達不能
        # だった)。ゲートは 1 問ごとに min(期待数, k) で割った値の平均で判定し、素の値は参考に残す。
        "recall_at_k": round(capped_sum / capped_n, 3) if capped_n else 0.0,
        "raw_recall_at_k": round(recall_hits / relevant_total, 3) if relevant_total else 0.0,
        "no_answer_rate": round(no_answer_ok / no_answer_total, 3) if no_answer_total else None,
        "mrr": round(rr_sum / n, 3) if n else 0.0,
        "leaks": leaks,
        "misses": misses,
    }


def _retriever_variant(rt, kind: str):
    """既定構成を切り替えた 1 回だけの比較用。本番の設定は変えない。"""
    from app.bridge.retriever import Retriever
    base = rt.retriever
    r = Retriever(base.preferred_backend, exact_threshold=base.exact_threshold,
                  oversample=base.oversample, hybrid=base.hybrid,
                  vector_weight=base.vector_weight, lexical_weight=base.lexical_weight,
                  rrf_k=base.rrf_k, min_matched_terms=base.min_matched_terms,
                  min_score_ratio=base.min_score_ratio, vector_only_hits=base.vector_only_hits)
    if kind == "vector-only":
        r.hybrid = False
    elif kind == "bm25-only":
        r.vector_weight = 0.0
        r.lexical_weight = 1.0
    r.load(rt.store.all_docs())
    return r


async def eval_variants(rt, dataset, top_k, variants):
    out = {}
    real = rt.retriever
    for kind in variants:
        rt.retriever = real if kind in ("default", "no-qu") else _retriever_variant(rt, kind)
        # no-qu: 用語集・エンティティ推定を外した構成(効果の切り分け用)
        out[kind] = await run_eval(rt, dataset, top_k, use_plan=(kind != "no-qu"))
    rt.retriever = real
    return out


def assert_gate(report: dict, min_recall: float, min_no_answer: float = 1.0) -> None:
    """漏洩は全構成で 0 件必須。精度の基準は本番で使う既定構成(default)だけに掛ける。
    vector-only / bm25-only は「どちらが効いているか」の切り分け用の参考値。"""
    problems = []
    for kind, r in report.items():
        if r["leaks"]:
            problems.append(f"{kind}: 権限外漏洩 {len(r['leaks'])} 件")
    d = report.get("default")
    if d is not None:
        if d["recall_at_k"] < min_recall:
            problems.append(f"default: recall@k={d['recall_at_k']} < {min_recall}")
        if d["no_answer_rate"] is not None and d["no_answer_rate"] < min_no_answer:
            problems.append(f"default: 回答不能語の棄却={d['no_answer_rate']} < {min_no_answer}")
    if problems:
        raise SystemExit("評価ゲート失敗:\n  - " + "\n  - ".join(problems))


def build_runtime_with_kb(kb_dir: str | None, kb_db: str | None):
    """./-外からの最小構成のランタイム。ドメインのプロファイルは読まない(評価専用)。"""
    from app.bridge.runtime import BridgeRuntime
    from app.services.ai_client import MockProvider

    tmp = tempfile.mkdtemp(prefix="aisb_eval_")
    profile = {"store": {"path": os.path.join(tmp, "eval.db")},
               "retrieval": {"min_matched_terms": 1, "min_score_ratio": 0, "vector_only_hits": True},
               "sources": []}
    if kb_dir:
        profile["sources"].append({"name": "files", "type": "file",
                                   "config": {"base_dir": kb_dir, "encoding": "cp932"},
                                   "entities": [{"name": "Shipment", "pk": "ShipNo", "title": "ShipNo",
                                                 "text": ["ShipDate", "CustomerName", "ItemName", "Qty", "Dept"],
                                                 "options": {"path": "shipments_fixed.txt", "format": "fixed",
                                                             "skip_lines": 1, "columns": [
                                                                 {"name": "ShipNo", "start": 0, "length": 10},
                                                                 {"name": "ShipDate", "start": 10, "length": 8},
                                                                 {"name": "CustomerName", "start": 18, "length": 20},
                                                                 {"name": "ItemName", "start": 38, "length": 30},
                                                                 {"name": "Qty", "start": 68, "length": 6},
                                                                 {"name": "Dept", "start": 74, "length": 12}]}}]})
    if kb_db:
        profile["sources"].append({"name": "db", "type": "sql", "config": {"dsn": f"sqlite:///{kb_db}"},
                                   "entities": [{"name": "Employee", "pk": "Id", "title": "Name",
                                                 "text": ["Name", "Department", "Position", "HireDate"],
                                                 "options": {"query": """
            SELECT json_extract(value,'$.Id') AS Id, json_extract(value,'$.Name') AS Name,
                   json_extract(value,'$.Department') AS Department,
                   json_extract(value,'$.Position') AS Position,
                   json_extract(value,'$.HireDate') AS HireDate
            FROM employees"""}}]})
    async def embed(text: str) -> list[float]:
        return await MockProvider().embed(text)
    return BridgeRuntime(profile, embed=embed, embedder_id="ngram-hash-64",
                         default_store_path=profile["store"]["path"])


def build_runtime_with_profile(path: str, tmpdir: bool = True):
    """bridge.yaml をそのまま読む。評価ごとに空の store にしたいので、既定では store だけ差し替える。"""
    import yaml
    from app.bridge.runtime import BridgeRuntime
    with open(path, encoding="utf-8") as f:
        profile = yaml.safe_load(f) or {}
    if tmpdir:
        tmp = tempfile.mkdtemp(prefix="aisb_eval_")
        profile["store"] = {"path": os.path.join(tmp, "eval.db")}
    # 評価は再現性を優先して擬似埋め込みのまま(実モデルは --embedder gemini で後から差し込む)
    from app.services.ai_client import MockProvider
    async def embed(text: str) -> list[float]:
        return await MockProvider().embed(text)
    return BridgeRuntime(profile, embed=embed, embedder_id="ngram-hash-64",
                         profile_path=path, default_store_path=profile["store"]["path"])


REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ERP_PROFILE = os.path.join(REPO, "demo-legacy-system", "aisb_profile", "bridge.yaml")


class LegacyFixture:
    """評価用に ERP デモ(旧システム役)を空の DB から起動する。

    稼働中の 5010 を測ると、デモ操作で書き換わったデータや、別ブランチのコードを測ることになり
    数字が再現しない。デモデータは乱数シード固定・基準日固定なので、新しい DB から起動すれば
    毎回同じデータになる。Employee(SQL ソース)も同じ DB ファイルを読む。
    """

    def __init__(self):
        import socket
        self.tmp = tempfile.mkdtemp(prefix="aisb_eval_erp_")
        self.db = os.path.join(self.tmp, "erp.db")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.proc = None

    def __enter__(self):
        import subprocess
        import time
        import urllib.request
        env = {**os.environ, "AISB_ERP_DB_PATH": self.db}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(self.port),
             "--log-level", "warning"],
            cwd=os.path.join(REPO, "demo-legacy-system"), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        url = f"http://127.0.0.1:{self.port}/api/Customer/list?limit=1"
        for _ in range(150):
            if self.proc.poll() is not None:
                raise SystemExit("ERP デモの起動に失敗しました:\n" + self.proc.stderr.read().decode(errors="replace")[-2000:])
            try:
                urllib.request.urlopen(url, timeout=1).read()
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise SystemExit("ERP デモが 15 秒以内に応答しませんでした")
        os.environ["AISB_LEGACY_BASE_URL"] = f"http://127.0.0.1:{self.port}"
        os.environ["AISB_LEGACY_DB_PATH"] = self.db
        os.environ["AISB_LEGACY_EXPORT_DIR"] = os.path.join(
            REPO, "demo-legacy-system", "aisb_profile", "legacy_exports")
        return self

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=os.path.join(os.path.dirname(__file__), "..", "evals",
                                                      "retrieval_gate.json"))
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--min-recall", type=float, default=0.8)
    ap.add_argument("--variants", default="default,no-qu,vector-only,bm25-only")
    ap.add_argument("--hybrid", choices=["on", "off"], default="on",
                    help="プロファイルの retrieval 設定に関わらずハイブリッド融合を強制する(切り分け用)")
    ap.add_argument("--verbose", action="store_true", help="不的中の内訳を出す")
    ap.add_argument("--profile", help="導入先プロファイル(bridge.yaml)。ERP デモ等の実構成で測る")
    ap.add_argument("--fixture", action="store_true",
                    help="ERP デモを空の DB から起動して測る(再現性のある基準値。CI はこれ)")
    ap.add_argument("--min-no-answer", type=float, default=1.0,
                    help="回答不能語(期待 0 件)を 0 件で返す率の下限")
    ap.add_argument("--kb-dir")
    ap.add_argument("--kb-db")
    ap.add_argument("--embedder", default="mock",
                    help="mock(既定・オフライン) / gemini(GEMINI_API_KEY が必要)")
    ap.add_argument("--json", action="store_true", help="結果を JSON(1 行)で出す")
    ap.add_argument("--expect-report", action="store_true",
                    help="実行できない環境で、必要な入力と期待値の形だけを示す")
    args = ap.parse_args()

    if args.expect_report:
        print(json.dumps({
            "dataset": args.dataset,
            "needs": ["橋のプロファイル (--profile) または 合成 KB (--kb-dir/--kb-db) のどちらか"],
            "measures": ["recall@k", "MRR", "ACL 漏洩件数(必ず 0)"],
            "gate": {"leaks": 0, "min_recall_at_k": args.min_recall},
        }, ensure_ascii=False, indent=2))
        return 0

    if args.fixture:
        with LegacyFixture():
            return _run(args, args.profile or ERP_PROFILE)
    return _run(args, args.profile)


def _run(args, profile_path: str | None) -> int:
    dataset = load_dataset(args.dataset)
    if profile_path:
        rt = build_runtime_with_profile(profile_path)
    else:
        rt = build_runtime_with_kb(args.kb_dir, args.kb_db)
    if args.embedder == "gemini":
        from app.services.ai_client import GeminiProvider
        if not os.environ.get("GEMINI_API_KEY"):
            raise SystemExit("GEMINI_API_KEY が未設定です。実埋め込みで測るにはキーが必要です")
        if not os.environ.get("AISB_EVAL_ALLOW_REMOTE"):
            # 業務データを外部へ送る前に、利用者が明示的に許可したことを要求する
            raise SystemExit("実埋め込みは対象データを外部APIへ送ります。AISB_EVAL_ALLOW_REMOTE=1 で許可してください")
        provider = GeminiProvider(os.environ["GEMINI_API_KEY"])
        # 文書は embed("doc")、検索語は embed_query("query") と体裁を分ける(非対称検索)
        rt._embed = rt.engine._embed = provider.embed
        rt._embed_query = provider.embed_query
        rt.engine.embedder_id = provider.embedder_id
        rt.store.reset_embeddings(provider.embedder_id)
    elif args.embedder != "mock":
        raise SystemExit(f"unknown --embedder: {args.embedder}")
    sync = asyncio.run(rt.sync("eval"))
    failed = [e for e in sync["entities"] if e.get("error")]
    if failed:
        # 取り込みに失敗したエンティティがあると、その分の質問が「検索が弱い」ように見えてしまう
        raise SystemExit("同期に失敗したエンティティがあります(数字が無意味になるので中止):\n  "
                         + "\n  ".join(f"{e['source']}/{e['entity']}: {e['error']}" for e in failed))
    if rt.retriever.size() == 0:
        raise SystemExit("取り込んだ文書が 0 件です(--kb-dir / --kb-db を指定してください)")

    lint_dataset(rt, dataset)
    if args.hybrid == "on":
        # 既定はハイブリッド融合 ON。プロファイルの retrieval.sync_interval などは触らない。
        rt.retriever.hybrid = True

    variants = [v.strip() for v in args.variants.split(",") if v.strip()]
    report = asyncio.run(eval_variants(rt, dataset, args.top_k, variants))
    report = {k: {**v, "embedder": rt.engine.embedder_id} for k, v in report.items()}

    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(f"embedder={rt.engine.embedder_id} docs={rt.retriever.size()} queries={len(dataset)} top_k={args.top_k}")
        for kind, r in report.items():
            na = "n/a" if r["no_answer_rate"] is None else f"{r['no_answer_rate']:.2f}"
            print(f"  {kind:12s} recall@{args.top_k}={r['recall_at_k']:.3f} (素の値 {r['raw_recall_at_k']:.3f})  MRR={r['mrr']:.3f}  "
                  f"回答不能語の棄却={na}  漏洩={len(r['leaks'])}件")
        if args.verbose:
            for m in report["default"]["misses"]:
                print(f"  MISS {m['q']}: 期待 {m['missing']} / 取得 {m['got'][:5]}")
    assert_gate(report, args.min_recall, args.min_no_answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
