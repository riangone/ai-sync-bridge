"""データ辞書の下書き生成(app/bridge/data_dictionary.py)の回帰テスト。ネットワーク不要。"""
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.bridge.data_dictionary import (  # noqa: E402
    build_dictionary, glossary_yaml, profile_rows, scan_source, to_markdown)
from app.bridge.runtime import BridgeRuntime  # noqa: E402
from app.services.ai_client import MockProvider  # noqa: E402

ROWS = [
    {"Id": f"ORD{1000 + i}", "CustomerId": f"C{i % 4:04d}", "Status": s, "Amount": str(100 * i),
     "OrderDate": f"2026-07-{i + 1:02d}", "ContactName": f"山田花子{i}", "Notes": ""}
    for i, s in enumerate(["製造中", "製造中", "キャンセル", "出荷済", "出荷済", "出荷済", "製造中", "キャンセル"])
]


def _col(cols, name):
    return next(c for c in cols if c.name == name)


def test_column_profiling_heuristics():
    cols = profile_rows(ROWS, text_fields=("Status", "ContactName"), acl={"depts": "$Status"})
    st = _col(cols, "Status")
    assert st.code_values == [("出荷済", 3), ("製造中", 3), ("キャンセル", 2)]
    assert st.in_text and st.acl_ref
    assert _col(cols, "Amount").inferred_type == "number" and _col(cols, "Amount").min == "0"
    assert _col(cols, "OrderDate").inferred_type == "date"
    cid = _col(cols, "CustomerId")
    assert cid.identifier and cid.code_values is None, "外部キーはコード値扱いしない"
    name = _col(cols, "ContactName")
    assert name.sensitive and name.examples == [] and name.code_values is None, "個人名は値を載せない"
    assert _col(cols, "Notes").null_rate == 1.0


def test_scan_source_reads_cp932_and_respects_cobol_names():
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "A.cbl"), "wb") as f:
            f.write("       PROGRAM-ID. X.\n       MOVE 'キャンセル' TO Status.\n".encode("cp932"))
        with open(os.path.join(d, "skip.bin"), "wb") as f:
            f.write(b"Status")
        hits = scan_source(d, ["Id", "Status", "キャンセル"])
        assert hits["Id"] == [], "PROGRAM-ID の ID には一致させない"
        assert hits["Status"] and hits["Status"][0].startswith("A.cbl:2:")
        assert hits["キャンセル"], "cp932 のソースも読める"


def _runtime(tmp):
    with open(os.path.join(tmp, "o.csv"), "w", encoding="utf-8") as f:
        f.write("Id,Status,Owner\n" + "".join(f"{r['Id']},{r['Status']},{r['ContactName']}\n" for r in ROWS))
    profile = {"store": {"path": os.path.join(tmp, "b.db")}, "sources": [
        {"name": "files", "type": "file", "config": {"base_dir": tmp, "encoding": "utf-8"}, "entities": [
            {"name": "Order", "pk": "Id", "label": "受注", "text": ["Status"],
             "options": {"path": "o.csv"}},
            {"name": "Missing", "pk": "Id", "text": ["X"], "options": {"path": "nope.csv"}}]}]}
    return BridgeRuntime(profile, embed=MockProvider().embed, embedder_id="ngram-hash-64",
                         default_store_path=profile["store"]["path"])


def test_build_dictionary_with_llm_sends_only_code_values():
    sent = []

    async def fake_complete(prompt, history=None, tools=None):
        sent.append(prompt)
        return 'はい。{"キャンセル": ["取り消し", "キャンセル"], "製造中": ["製造途中"], "存在しない値": ["x"]}'

    with tempfile.TemporaryDirectory() as tmp:
        rt = _runtime(tmp)
        d = asyncio.run(build_dictionary(rt, complete=fake_complete))
        assert rt.store.all_docs() == [], "辞書作成は索引に書き込まない"
        order, missing = d["entities"]
        assert order["rows"] == 8 and missing["error"], "取得失敗はエンティティ単位で記録"
        assert len(sent) == 1 and "山田花子" not in sent[0] and "ORD1000" not in sent[0], \
            "LLM にはコード値だけを送る(行データ・個人名は送らない)"
        g = {x["value"]: x for x in d["glossary_draft"]}
        assert g["キャンセル"]["aliases"] == ["取り消し"], "値自身は別名から除く"
        assert g["製造中"]["proposed_by"] == "llm" and g["出荷済"]["aliases"] == []
        assert "存在しない値" not in g
        y = glossary_yaml(d["glossary_draft"])
        assert "# - [キャンセル, 取り消し]" in y and "要確認" in y
        md = to_markdown(d)
        assert "Status のコード値" in md and "取得失敗" in md


def test_build_dictionary_survives_llm_failure():
    async def boom(prompt, history=None, tools=None):
        raise RuntimeError("down")

    with tempfile.TemporaryDirectory() as tmp:
        d = asyncio.run(build_dictionary(_runtime(tmp), complete=boom))
        assert all(x["aliases"] == [] for x in d["glossary_draft"])
