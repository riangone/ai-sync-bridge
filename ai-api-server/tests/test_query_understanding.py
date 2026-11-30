"""用語集展開・エンティティ推定(app/bridge/query_understanding.py)の回帰テスト。"""
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.bridge.acl import Principal, can_read  # noqa: E402
from app.bridge.models import DocAcl  # noqa: E402
from app.bridge.query_understanding import QueryUnderstanding  # noqa: E402
from app.bridge.runtime import BridgeRuntime  # noqa: E402
from app.services.ai_client import MockProvider  # noqa: E402

GLOSSARY = [["キャンセル", "取り消し", "中止"], ["受注", "注文", "オーダー"], ["出荷済", "出荷完了"]]


def test_alias_adds_only_canonical_term():
    qu = QueryUnderstanding(GLOSSARY, {"Order": ["受注"]})
    p = qu.plan("中止になったオーダー")
    assert p.expansions == ["キャンセル", "受注"]
    assert "取り消し" not in p.expanded, "別名同士は足さない(断片が他の値に当たるため)"
    assert p.entity_hints == {"Order"}, "同義語で足した語もエンティティ推定に使う"


def test_canonical_already_present_is_not_duplicated():
    p = QueryUnderstanding(GLOSSARY).plan("キャンセルの件")
    assert p.expansions == [] and p.expanded == "キャンセルの件"


def test_label_words_are_removed_from_content_query():
    qu = QueryUnderstanding([], {"Invoice": ["請求", "請求書"], "Supplier": ["仕入先"]})
    p = qu.plan("加藤商会への請求書")
    assert p.entity_hints == {"Invoice"}
    assert "請求" not in p.content_query and "加藤商会" in p.content_query


def test_dict_and_string_group_forms():
    qu = QueryUnderstanding([{"terms": ["延滞", "滞納"]}, "製造中 造っている", ["単独"]])
    assert qu.describe()["glossary_groups"] == 2, "1 語だけのグループは無視"
    assert qu.plan("造っている注文").expansions == ["製造中"]


def _runtime(tmp: str) -> BridgeRuntime:
    profile = {
        "store": {"path": os.path.join(tmp, "b.db")},
        "glossary": [["キャンセル", "取り消し"]],
        "sources": [{"name": "s", "type": "file", "config": {"base_dir": tmp, "encoding": "utf-8"}, "entities": [
            {"name": "Order", "pk": "id", "title": "id", "label": "受注", "text": ["cust", "status"],
             "acl": {"tenant": "t", "roles": ["sales"]}, "options": {"path": "o.csv", "format": "csv"}},
            {"name": "Invoice", "pk": "id", "title": "id", "label": "請求", "text": ["cust", "status"],
             "acl": {"tenant": "t", "roles": ["accounting"]}, "options": {"path": "i.csv", "format": "csv"}},
        ]}],
    }
    with open(os.path.join(tmp, "o.csv"), "w", encoding="utf-8") as f:
        f.write("id,cust,status\nO1,加藤商会,キャンセル\nO2,山田商事,製造中\nO3,加藤商会,製造中\n")
    with open(os.path.join(tmp, "i.csv"), "w", encoding="utf-8") as f:
        f.write("id,cust,status\nI1,加藤商会,未払い\nI2,山田商事,延滞\n")
    return BridgeRuntime(profile, embed=MockProvider().embed, embedder_id="ngram-hash-64",
                         default_store_path=profile["store"]["path"])


def test_runtime_glossary_finds_paraphrase_and_keeps_acl():
    with tempfile.TemporaryDirectory() as tmp:
        rt = _runtime(tmp)
        asyncio.run(rt.sync("test"))
        sales = Principal("u", "t", ("sales",))
        res = asyncio.run(rt.search(sales, "取り消しになった受注"))
        assert res["results"] and res["results"][0]["pk"] == "O1", res
        assert "glossary" in res["strategy"]
        # 請求を指す質問でも、閲覧できない請求は出ない(エンティティ推定は順位だけを変える)
        res = asyncio.run(rt.search(sales, "加藤商会への請求"))
        assert all(r["entity"] == "Order" for r in res["results"]), res
        acct = Principal("a", "t", ("accounting",))
        res = asyncio.run(rt.search(acct, "加藤商会への請求"))
        assert res["results"][0]["pk"] == "I1" and "entity-hint" in res["strategy"], res
        docs = {d.pk: d for d in rt.store.all_docs()}
        for r in res["results"]:
            assert can_read(acct, docs[r["pk"]].acl)


def test_entity_hint_needs_a_content_match():
    """label 語だけ一致した文書(「請求」とだけ一致)は持ち上げない。"""
    with tempfile.TemporaryDirectory() as tmp:
        rt = _runtime(tmp)
        asyncio.run(rt.sync("test"))
        acct = Principal("a", "t", ("accounting", "sales"))
        res = asyncio.run(rt.search(acct, "山田商事の請求"))
        assert res["results"][0]["pk"] == "I2", res
        assert DocAcl  # noqa: B018 (import 確認)
