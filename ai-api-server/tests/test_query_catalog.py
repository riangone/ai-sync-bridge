"""定型クエリ(app/bridge/query_catalog.py)の回帰テスト。ネットワーク不要。"""
import asyncio
import datetime as dt
import os
import sys
import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import deps  # noqa: E402
from app.bridge.acl import Principal  # noqa: E402
from app.bridge.query_catalog import QueryError  # noqa: E402
from app.bridge.runtime import BridgeRuntime  # noqa: E402
from app.routers import bridge as bridge_router  # noqa: E402
from app.services.ai_client import MockProvider  # noqa: E402

TODAY = dt.date(2026, 7, 25)
INVOICES = [  # id, cust, due, amount, status, dept
    ("I1", "加藤商会", "2026-07-01", "1000", "未払い", "東"),
    ("I2", "加藤商会", "2026/07/20", "500", "延滞", "東"),
    ("I3", "山田商事", "2026-08-30", "300", "未払い", "東"),
    ("I4", "山田商事", "2026-06-01", "9999", "入金済", "東"),
    ("I5", "秘密商事", "2026-06-01", "70000", "延滞", "西"),   # 西の担当者だけが見える
]
QUERIES = [
    {"id": "overdue", "title": "期日超過", "keywords": ["期日", "過ぎ"], "source": "f", "entity": "Invoice",
     "params": [{"name": "as_of", "type": "date", "default": "today"},
                {"name": "customer", "type": "text"}],
     "where": [{"field": "Status", "op": "in", "value": ["未払い", "延滞"]},
               {"field": "Due", "op": "lt", "param": "as_of"},
               {"field": "Cust", "op": "contains", "param": "customer"}],
     "sort": [{"field": "Due"}], "columns": ["Id", "Cust", "Due"]},
    {"id": "by_customer", "title": "顧客別残高", "keywords": ["顧客別", "残高"], "source": "f", "entity": "Invoice",
     "where": [{"field": "Status", "op": "ne", "value": "入金済"}],
     "aggregate": {"group_by": "Cust", "sum": ["Amount"]}},
    {"id": "by_status", "title": "状態別", "keywords": ["一覧"], "source": "f", "entity": "Invoice",
     "params": [{"name": "status", "type": "enum", "required": True, "choices": ["未払い", "延滞", "入金済"]},
                {"name": "min", "type": "number"}],
     "where": [{"field": "Status", "op": "eq", "param": "status"},
               {"field": "Amount", "op": "ge", "param": "min"}],
     "sort": [{"field": "Amount", "dir": "desc"}], "limit": 1},
]


def _rt(tmp, queries=None, complete=None):
    with open(os.path.join(tmp, "inv.csv"), "w", encoding="utf-8") as f:
        f.write("Id,Cust,Due,Amount,Status,Dept\n" + "".join(",".join(r) + "\n" for r in INVOICES))
    profile = {
        "store": {"path": os.path.join(tmp, "b.db")},
        "glossary": [["延滞", "滞納"]],
        "auth": {"mode": "api_key", "api_keys": [
            {"key": "k-east", "user_id": "east", "tenant": "t", "roles": ["acc"], "depts": ["東"]},
            {"key": "k-none", "user_id": "none", "tenant": "t", "roles": ["sales"]}]},
        "sources": [{"name": "f", "type": "file", "config": {"base_dir": tmp, "encoding": "utf-8"}, "entities": [
            {"name": "Invoice", "pk": "Id", "text": ["Cust", "Status"],
             "acl": {"tenant": "t", "roles": ["acc"], "depts": "$Dept"}, "options": {"path": "inv.csv"}}]}],
        "queries": QUERIES if queries is None else queries,
    }
    return BridgeRuntime(profile, embed=MockProvider().embed, embedder_id="ngram-hash-64",
                         default_store_path=profile["store"]["path"], complete=complete)


EAST = Principal("east", "t", ("acc",), ("東",))
WEST = Principal("west", "t", ("acc",), ("西",))
SALES = Principal("s", "t", ("sales",))


def run(coro):
    return asyncio.run(coro)


def test_filters_dates_sort_and_projection():
    with tempfile.TemporaryDirectory() as tmp:
        rt = _rt(tmp)
        r = run(rt.run_query(EAST, "overdue", {}, today=TODAY))
        assert [x["Id"] for x in r["rows"]] == ["I1", "I2"], "日付の表記ゆれ(2026/07/20)も比較できる"
        assert r["columns"] == ["Id", "Cust", "Due"] and set(r["rows"][0]) == {"Id", "Cust", "Due"}
        r = run(rt.run_query(EAST, "overdue", {"as_of": "2026-09-01", "customer": "山田"}, today=TODAY))
        assert [x["Id"] for x in r["rows"]] == ["I3"]
        r = run(rt.run_query(EAST, "by_status", {"status": "未払い", "min": "100"}, today=TODAY))
        assert r["total"] == 2 and [x["Id"] for x in r["rows"]] == ["I1"] and r["truncated"]


def test_acl_applies_before_filter_and_aggregate():
    with tempfile.TemporaryDirectory() as tmp:
        rt = _rt(tmp)
        east = run(rt.run_query(EAST, "by_customer", {}))
        keys = {g["key"]: g for g in east["groups"]}
        assert "秘密商事" not in keys and east["acl_filtered"] == 1, "見えない行は集計にも入らない"
        assert keys["加藤商会"]["sum_Amount"] == 1500 and keys["加藤商会"]["count"] == 2
        assert east["groups"][0]["key"] == "加藤商会"
        west = run(rt.run_query(WEST, "by_customer", {}))
        assert [g["key"] for g in west["groups"]] == ["秘密商事"]
        assert run(rt.run_query(SALES, "overdue", {}, today=TODAY))["total"] == 0


def test_every_run_is_audited():
    with tempfile.TemporaryDirectory() as tmp:
        rt = _rt(tmp)
        run(rt.run_query(EAST, "overdue", {"customer": "加藤"}, today=TODAY))
        items = rt.audit.query(kind="query.run", limit=5)
        assert items and items[0]["detail"]["query_id"] == "overdue"
        assert items[0]["detail"]["returned"] == ["I1", "I2"]
        assert rt.audit.verify()["ok"]


@pytest.mark.parametrize("args,msg", [
    ({"status": "存在しない"}, "いずれか"),
    ({}, "必須"),
    ({"status": "未払い", "min": "abc"}, "数値"),
    ({"status": "未払い", "evil": "1"}, "未宣言"),
])
def test_argument_validation(args, msg):
    with tempfile.TemporaryDirectory() as tmp:
        with pytest.raises(QueryError, match=msg):
            run(_rt(tmp).run_query(EAST, "by_status", args))


@pytest.mark.parametrize("bad,msg", [
    ([{"id": "Bad-Id", "source": "f", "entity": "Invoice"}], "id"),
    ([{"id": "x", "source": "nope", "entity": "Invoice"}], "source"),
    ([{"id": "x", "source": "f", "entity": "Nope"}], "entity"),
    ([{"id": "x", "source": "f", "entity": "Invoice", "where": [{"field": "A", "op": "like"}]}], "演算子"),
    ([{"id": "x", "source": "f", "entity": "Invoice", "where": [{"field": "A", "op": "eq", "param": "p"}]}], "未宣言"),
    ([{"id": "x", "source": "f", "entity": "Invoice", "params": [{"name": "e", "type": "enum"}]}], "choices"),
])
def test_bad_declarations_fail_at_startup(bad, msg):
    with tempfile.TemporaryDirectory() as tmp:
        with pytest.raises(QueryError, match=msg):
            _rt(tmp, queries=bad)


def test_keyword_routing_uses_glossary_and_fills_enum():
    with tempfile.TemporaryDirectory() as tmp:
        rt = _rt(tmp)
        r = run(rt.ask_structured(EAST, "滞納の一覧", use_llm=False))
        assert r["matched"] and r["query_id"] == "by_status" and r["args"]["status"] == "延滞"
        r = run(rt.ask_structured(EAST, "今日の天気", use_llm=False))
        assert r["matched"] is False


def test_llm_routing_is_validated():
    calls = []

    async def fake(prompt, history=None, tools=None):
        calls.append(prompt)
        if "残高" in prompt.split("質問:")[-1]:
            return '{"query_id": "by_customer", "args": {"injected": "x"}}'
        if "でたらめ" in prompt.split("質問:")[-1]:
            return '{"query_id": "drop_table", "args": {}}'
        return '{"query_id": null}'

    with tempfile.TemporaryDirectory() as tmp:
        rt = _rt(tmp, complete=fake)
        r = run(rt.ask_structured(EAST, "顧客ごとの残高"))
        assert r["route"]["router"] == "llm" and r["query_id"] == "by_customer" and r["args"] == {}, \
            "宣言に無い引数は捨てる"
        assert "加藤商会" not in calls[0] and "I1" not in calls[0], "LLM にはデータを渡さない(定義と質問だけ)"
        r = run(rt.ask_structured(EAST, "でたらめ 期日 過ぎ"))
        assert r["route"]["router"] == "keyword" and r["query_id"] == "overdue", "未知の id はキーワード選択に戻す"
        assert run(rt.ask_structured(EAST, "雑談"))["matched"] is False


def test_http_endpoints():
    with tempfile.TemporaryDirectory() as tmp:
        rt = _rt(tmp)
        app = FastAPI()
        app.include_router(bridge_router.router)
        app.dependency_overrides[deps.get_bridge] = lambda: rt
        cl = TestClient(app)
        h = {"X-AISB-Key": "k-east"}
        assert {q["id"] for q in cl.get("/api/bridge/queries", headers=h).json()["queries"]} == \
            {"overdue", "by_customer", "by_status"}
        r = cl.post("/api/bridge/queries/by_status", headers=h, json={"args": {"status": "延滞"}})
        assert r.status_code == 200 and r.json()["rows"][0]["Id"] == "I2"
        assert cl.post("/api/bridge/queries/by_status", headers=h, json={"args": {}}).status_code == 400
        assert cl.post("/api/bridge/queries/nope", headers=h, json={}).status_code == 404
        r = cl.post("/api/bridge/queries/route", headers=h, json={"question": "顧客別の残高", "use_llm": False})
        assert r.json()["matched"] and r.json()["groups"][0]["key"] == "加藤商会"
        r = cl.post("/api/bridge/queries/by_customer", headers={"X-AISB-Key": "k-none"}, json={})
        assert r.status_code == 200 and r.json()["total"] == 0
        assert cl.post("/api/bridge/queries/by_customer", json={}).status_code == 401, "匿名は不可"
        assert cl.post("/api/bridge/queries/route", json={"question": "x"}).status_code == 401
