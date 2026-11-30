#!/usr/bin/env python
"""定型クエリ(query catalog)の評価ゲート。LLM を使わない選択(キーワード + 用語集)で測る。

    cd ai-api-server
    .venv/bin/python scripts/eval_queries.py --fixture

測るもの: 振り分けの正解率(該当なしを含む)/ 引数 / 結果の行集合・件数・集計の先頭 / ACL。
基準日は 2026-07-25(デモデータの基準日)に固定する。1 問でも外れたら exit 1。
"""
import argparse
import asyncio
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from eval_bridge import ERP_PROFILE, PRINCIPALS, LegacyFixture, build_runtime_with_profile  # noqa: E402

TODAY = dt.date(2026, 7, 25)


async def run(rt, dataset):
    fails = []
    for row in dataset:
        p = PRINCIPALS[row["who"]]
        res = await rt.ask_structured(p, row["q"], use_llm=False, today=TODAY)
        got = res["route"]["query_id"]
        why = []
        if got != row["expect_query"]:
            why.append(f"query={got} (期待 {row['expect_query']})")
        if res.get("matched"):
            for k, v in (row.get("expect_args") or {}).items():
                if res["args"].get(k) != v:
                    why.append(f"args.{k}={res['args'].get(k)} (期待 {v})")
            ids = [r.get("Id") for r in res["rows"]]
            if "expect_ids" in row and set(ids) != set(row["expect_ids"]):
                why.append(f"ids 差分: 余分 {sorted(set(ids) - set(row['expect_ids']))} 不足 {sorted(set(row['expect_ids']) - set(ids))}")
            if "expect_first_id" in row and (ids[:1] != [row["expect_first_id"]]):
                why.append(f"先頭={ids[:1]} (期待 {row['expect_first_id']})")
            if "expect_total" in row and res["total"] != row["expect_total"]:
                why.append(f"total={res['total']} (期待 {row['expect_total']})")
            if "expect_top_group" in row and (not res.get("groups") or res["groups"][0]["key"] != row["expect_top_group"]):
                why.append(f"集計の先頭={res.get('groups', [{}])[:1]} (期待 {row['expect_top_group']})")
        status = "OK  " if not why else "FAIL"
        print(f"  {status} [{row['who']}] {row['q']} -> {got} {res.get('args', {}) if res.get('matched') else ''}"
              + ("" if not why else "\n        " + "; ".join(why)))
        if why:
            fails.append(row["q"])
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=os.path.join(os.path.dirname(__file__), "..", "evals", "structured_gate.json"))
    ap.add_argument("--profile", default=ERP_PROFILE)
    ap.add_argument("--fixture", action="store_true")
    args = ap.parse_args()
    with open(args.dataset, encoding="utf-8") as f:
        dataset = json.load(f)

    def go():
        rt = build_runtime_with_profile(args.profile)
        fails = asyncio.run(run(rt, dataset))
        print(f"structured: {len(dataset) - len(fails)}/{len(dataset)} 正解")
        assert rt.audit.verify()["ok"]
        return 1 if fails else 0

    if args.fixture:
        with LegacyFixture():
            return go()
    return go()


if __name__ == "__main__":
    raise SystemExit(main())
