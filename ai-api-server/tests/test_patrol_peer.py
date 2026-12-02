"""巡検ドラフトの「Peer への裏付け問い合わせ」を実際の A2A(ERP → CRM)で通す。

以前は A2AAdapter に ask_peer が無く、例外が握りつぶされて peer_context が
{"error": "'A2AAdapter' object has no attribute 'ask_peer'"} になっていた。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_a2a import _build_pair  # noqa: E402

from app.bridge.a2a import A2AGateError  # noqa: E402
from app.bridge.acl import Principal  # noqa: E402

SALES = Principal("sales01", tenant="acme", roles=("sales",))


def _setup(tmp_path):
    erp_rt, crm_rt, _erp_app, crm_app = _build_pair(str(tmp_path))
    erp_rt.a2a.transport = httpx.ASGITransport(app=crm_app)

    async def run_query(p, query_id, args):
        return {"count": 2, "rows": [{"order": "ORD1001"}, {"order": "ORD1002"}]}

    erp_rt.run_query = run_query
    return erp_rt, crm_rt


def test_patrol_draft_gets_peer_context_from_crm(tmp_path):
    erp_rt, crm_rt = _setup(tmp_path)
    r = asyncio.run(erp_rt.patrol.run_patrol(erp_rt, SALES, query_id="late_orders", peer="crm",
                                             peer_question="山田商事 ORD1001 クレーム"))
    ctx = r["draft"]["peer_context"]
    assert ctx["status"] == "completed", ctx
    assert "error" not in ctx
    assert "Ticket" in ctx["cited_entities"]          # CRM 側の ACL 範囲で根拠を返した
    assert "Contract" not in ctx["cited_entities"]    # 法務限定の契約は Peer に見えない
    # 送信側に監査が残る(問い合わせ本文はハッシュのみ)
    rec, = erp_rt.audit.by_ref(ctx["trace_id"])
    assert rec["kind"] == "a2a.delegated" and rec["detail"]["kind"] == "ask"
    assert rec["detail"]["peer_statuses"] == {"crm": "completed"}
    assert "山田商事" not in str(rec["detail"])


def test_ask_peer_respects_delegation_ceiling_and_unknown_peer(tmp_path):
    erp_rt, _ = _setup(tmp_path)
    hr = Principal("hr01", tenant="acme", roles=("hr",))
    assert asyncio.run(erp_rt.a2a.ask_peer(hr, "crm", "x"))["status"] == "forbidden"   # 委譲上限は sales のみ
    assert asyncio.run(erp_rt.a2a.ask_peer(SALES, "nope", "x"))["status"] == "unknown_peer"


def test_peer_key_principal_cannot_originate_ask_peer(tmp_path):
    erp_rt, _ = _setup(tmp_path)
    erp_rt.a2a.peers["crm"].inbound_user_id = "a2a_crm_agent"  # CRM のキーで来た主体 = Peer
    peer_principal = Principal("a2a_crm_agent", tenant="acme", roles=("sales",))
    with pytest.raises(A2AGateError):
        asyncio.run(erp_rt.a2a.ask_peer(peer_principal, "crm", "x"))
