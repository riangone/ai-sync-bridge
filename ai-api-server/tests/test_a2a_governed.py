"""
A2A の P0/P1 強化分のテスト(実ネットワークなし。3つの Bridge を ASGI で直結する)。

  G1 認証   : OAuth2 client_credentials の短命トークン / 固定キー廃止 / 改ざん・他 Agent 宛て・失効
  G2 永続化 : 再起動(同じ DB で作り直し)後もタスク・Peer 状態・招待が残る
  G3 追跡   : 1つの trace_id が3システムの監査に残り、受領証の突き合わせで改ざんが分かる
  G4 書き込み: 提案 → 承認待ち(AUTH_REQUIRED) → 承認 → 旧システムの DB に反映 → Push で提案元へ → 取り消し
  G5 方針   : 変更申請は別の人しか承認できない(四つの目)・競合検知・デモ層の遮断は委譲に効く
  G6 逐次通知: 多段委譲の途中経過(中継先の完了)が SSE で届く
  G7 Playbook: 物流へ照会 → CRM 起票 + 物流再手配 の提案を一続きで
  G8 集計   : 監査ログからのメトリクス

Run:
    cd ai-api-server && .venv/bin/python tests/test_a2a_governed.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import httpx
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app.bridge.a2a import A2AGateError  # noqa: E402
from app.bridge.acl import Principal  # noqa: E402
from app.bridge.models import DocAcl  # noqa: E402
from app.bridge.runtime import BridgeRuntime  # noqa: E402
from app.routers import a2a as a2a_router  # noqa: E402
from test_a2a import _fake_complete, _fake_embed, _seed_doc  # noqa: E402


def _legacy_db(path: str) -> None:
    c = sqlite3.connect(path)
    for t in ("tickets", "accounts", "shipments"):
        c.execute(f"CREATE TABLE IF NOT EXISTS {t} (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
    c.execute("INSERT INTO accounts VALUES (?,?)", ("ACC-001", json.dumps({"Id": "ACC-001", "CustomerId": "C0001",
                                                                          "CustomerName": "山田商事"})))
    c.execute("INSERT INTO shipments VALUES (?,?)", ("SHP-L-1015", json.dumps(
        {"Id": "SHP-L-1015", "OrderId": "ORD1015", "Carrier": "西濃運輸", "Status": "出荷保留", "ETA": "2026-12-03"},
        ensure_ascii=False)))
    c.commit()
    c.close()


def _profiles(tmp: str) -> dict:
    legacy = os.path.join(tmp, "legacy.db")
    _legacy_db(legacy)
    strict = {"accept_static_keys": False}
    erp = {
        "auth": {"mode": "api_key", "api_keys": [
            {"key": "crm-to-erp", "user_id": "a2a_crm_agent", "tenant": "acme", "roles": ["sales"]},
            {"key": "logi-to-erp", "user_id": "a2a_logistics_agent", "tenant": "acme", "roles": ["sales"]},
            {"key": "erp-admin-a", "user_id": "admin_a", "tenant": "acme", "roles": ["bridge_admin", "sales"]},
            {"key": "erp-admin-b", "user_id": "admin_b", "tenant": "acme", "roles": ["bridge_admin", "sales"]},
        ]},
        "a2a": {"enabled": True, "id": "erp", "name": "ERP Agent", "max_hops": 2, "url": "http://erp.local",
                "auth": strict, "peers": [
                    {"name": "crm", "url": "http://crm.local", "api_key": "erp-to-crm", "allowed_roles": ["sales"],
                     "inbound_user_id": "a2a_crm_agent", "relay_to": ["logistics"], "auth": "oauth2",
                     "client_id": "a2a_erp_agent"},
                    {"name": "logistics", "url": "http://logi.local", "api_key": "erp-to-logi",
                     "allowed_roles": ["sales"], "inbound_user_id": "a2a_logistics_agent", "auth": "oauth2"},
                ],
                "playbooks": [{
                    "id": "delay_recovery", "name": "納期遅延リカバリー",
                    "inputs": {"order_id": {"pattern": r"^ORD\d{4}$", "default": "ORD1015"}},
                    "derive": {"order_num": {"from": "order_id", "regex": r"(\d+)$"}},
                    "lookups": {"customer_id": {"entity": "Order", "pk": "{order_id}", "field": "CustomerId"}},
                    "steps": [
                        {"id": "status", "ask": {"peer": "logistics", "question": "{order_id} 出荷保留 配送状況"}},
                        {"id": "complaint", "action": {"peer": "crm", "action": "register_complaint",
                                                       "summary": "{order_id} 遅延フォロー",
                                                       "params": {"CustomerId": "{customer_id}", "OrderId": "{order_id}",
                                                                  "Severity": "High", "Subject": "{order_id} 納期遅延",
                                                                  "Summary": "{steps.status.answer}"}}},
                        {"id": "expedite", "action": {"peer": "logistics", "action": "expedite_shipment",
                                                      "summary": "再手配",
                                                      "params": {"ShipmentId": "SHP-L-{order_num}",
                                                                 "Carrier": "佐川急便(チャーター便)"}}},
                    ]}]},
        "demo": {"ask_per_ip_per_hour": 100, "personas": [
            {"id": "sales", "label": "営業", "user_id": "sales01", "tenant": "acme", "roles": ["sales"]},
        ]},
    }
    crm = {
        "auth": {"mode": "api_key", "api_keys": [
            {"key": "erp-to-crm", "user_id": "a2a_erp_agent", "tenant": "acme", "roles": ["a2a_erp_peer"]},
        ]},
        "a2a": {"enabled": True, "id": "crm", "name": "CRM Agent", "url": "http://crm.local", "auth": strict,
                "peers": [{"name": "erp", "url": "http://erp.local", "api_key": "crm-to-erp",
                           "inbound_user_id": "a2a_erp_agent", "allowed_actions": ["register_complaint"],
                           "auth": "oauth2"}],
                "actions": [{
                    "id": "register_complaint", "name": "クレーム起票",
                    "connector": {"type": "sqlite_json", "db": legacy, "table": "tickets", "mode": "insert",
                                  "id_prefix": "TCK-A2A-", "stamp": {"CreatedAt": "date"},
                                  "lookups": {"CustomerName": {"table": "accounts", "match": "CustomerId"}}},
                    "params": {"CustomerId": {"required": True, "pattern": r"^C\d{4}$"},
                               "OrderId": {"pattern": r"^ORD\d{4}$"},
                               "Severity": {"enum": ["High", "Medium", "Low"]},
                               "Subject": {"max_len": 80}, "Summary": {"max_len": 400}},
                    "fixed": {"Status": "Open"},
                    "approval": {"required": True, "approver_roles": ["crm_supervisor"]},
                    "undo_window_sec": 600}]},
        "demo": {"personas": [
            {"id": "supervisor", "label": "SV", "user_id": "sv01", "tenant": "acme", "roles": ["crm_supervisor"]},
            {"id": "support", "label": "サポート", "user_id": "support01", "tenant": "acme", "roles": ["crm_support"]},
        ]},
    }
    logi = {
        "auth": {"mode": "api_key", "api_keys": [
            {"key": "erp-to-logi", "user_id": "a2a_erp_agent", "tenant": "acme", "roles": ["a2a_erp_peer"]},
        ]},
        "a2a": {"enabled": True, "id": "logistics", "name": "Logistics Agent", "max_hops": 2, "url": "http://logi.local",
                "auth": strict, "peers": [
                    {"name": "erp", "url": "http://erp.local", "api_key": "logi-to-erp", "inbound_user_id": "a2a_erp_agent",
                     "relay_roles": ["a2a_relay_view"], "allowed_actions": ["expedite_shipment"], "auth": "oauth2"}],
                "actions": [{
                    "id": "expedite_shipment", "name": "出荷の再手配",
                    "connector": {"type": "sqlite_json", "db": legacy, "table": "shipments", "mode": "update",
                                  "key_param": "ShipmentId"},
                    "params": {"ShipmentId": {"required": True, "pattern": r"^SHP-L-\d{4}$"},
                               "Carrier": {"enum": ["佐川急便(チャーター便)", "ヤマト運輸"]}},
                    "fixed": {"Status": "再手配済"},
                    "approval": {"required": True, "approver_roles": ["logi_ops"]}}]},
        "demo": {"personas": [
            {"id": "ops", "label": "配送", "user_id": "ops01", "tenant": "acme", "roles": ["logi_ops"]},
        ]},
    }
    return {"erp": erp, "crm": crm, "logi": logi, "_legacy": legacy}


def _build(tmp: str, profiles: dict | None = None):
    profiles = profiles or _profiles(tmp)
    rts = {}
    for name in ("erp", "crm", "logi"):
        rts[name] = BridgeRuntime(profiles[name], embed=_fake_embed, embedder_id="ngram-hash-test",
                                  default_store_path=os.path.join(tmp, f"{name}.db"), complete=_fake_complete)
    apps = {}
    for name, rt in rts.items():
        app = FastAPI()
        app.include_router(a2a_router.router)
        app.dependency_overrides[a2a_router.get_bridge] = (lambda r: (lambda: r))(rt)
        apps[name] = app
    hosts = {"erp.local": apps["erp"], "crm.local": apps["crm"], "logi.local": apps["logi"]}

    class Router(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return await httpx.ASGITransport(app=hosts[request.url.host]).handle_async_request(request)

    for rt in rts.values():
        rt.a2a.transport = Router()
    return rts, apps, profiles


def _seed(rts):
    _seed_doc(rts["erp"], "legacy_api", "Order", "ORD1015", "ORD1015 山田商事",
              "Type:受注 CustomerId:C0001 CustomerName:山田商事 ORD1015 Status:確認中", DocAcl(tenant="acme", roles=("sales",)))
    _seed_doc(rts["crm"], "legacy_crm_api", "Ticket", "TCK-1", "ORD1015 納期遅延クレーム",
              "山田商事 ORD1015 納期遅延クレーム VIP", DocAcl(tenant="acme", roles=("a2a_erp_peer",)))
    _seed_doc(rts["logi"], "legacy_logi_api", "Shipment", "SHP-1015", "ORD1015 出荷保留",
              "山田商事 ORD1015 出荷保留 到着予定 2026-12-03 配送状況", DocAcl(tenant="acme", roles=("a2a_erp_peer", "a2a_relay_view")))


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        rts, apps, profiles = _build(tmp)
        _seed(rts)
        erp, crm, logi = rts["erp"], rts["crm"], rts["logi"]
        sales = Principal(user_id="sales01", tenant="acme", roles=("sales",))

        def client(name):
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=apps[name]), base_url=f"http://{name}.local")

        async with client("erp") as erp_c, client("crm") as crm_c:
            get = {"jsonrpc": "2.0", "id": "1", "method": "GetTask", "params": {"id": "nope"}}
            # ---- G1 認証 ----
            r = await erp_c.post("/a2a", headers={"Authorization": "Bearer crm-to-erp"}, json=get)
            assert r.status_code == 401 and "oauth/token" in r.json()["detail"], r.text
            r = await erp_c.post("/a2a/oauth/token", data={"grant_type": "client_credentials",
                                                           "client_id": "a2a_crm_agent", "client_secret": "crm-to-erp"})
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
            tok = r.json()
            assert tok["token_type"] == "Bearer" and tok["expires_in"] == 300 and tok["scope"] == "a2a"
            r = await erp_c.post("/a2a", headers={"Authorization": f"Bearer {tok['access_token']}", "A2A-Version": "1.0"},
                                 json=get)
            assert r.status_code == 200 and r.json()["error"]["code"] == -32001, r.text
            # client_id 詐称・不正な秘密・Peer でない主体(運用者キー)にはトークンを出さない
            for form in ({"client_id": "a2a_logistics_agent", "client_secret": "crm-to-erp"},
                         {"client_id": "a2a_crm_agent", "client_secret": "wrong"},
                         {"client_id": "admin_a", "client_secret": "erp-admin-a"}):
                r = await erp_c.post("/a2a/oauth/token", data={"grant_type": "client_credentials", **form})
                assert r.status_code == 401 and r.json()["error"] == "invalid_client", (form, r.text)
            r = await erp_c.post("/a2a/oauth/token", data={"grant_type": "password", "client_secret": "crm-to-erp"})
            assert r.status_code == 400
            # 改ざん(署名・クレーム)と他 Agent 宛てのトークンは使えない
            h, c, sgn = tok["access_token"].split(".")
            forged = h + "." + c[:-2] + ("AA" if c[-2:] != "AA" else "BB") + "." + sgn
            r = await erp_c.post("/a2a", headers={"Authorization": f"Bearer {forged}"}, json=get)
            assert r.status_code == 401
            crm_tok = crm.a2a.tokens.issue("a2a_crm_agent", peer="crm")["access_token"]
            r = await erp_c.post("/a2a", headers={"Authorization": f"Bearer {crm_tok}"}, json=get)
            assert r.status_code == 401, r.text
            # 同じ鍵を持っていても宛先(aud)が違えば通らない
            erp.a2a.tokens.keys.append(crm.a2a.tokens.keys[0])
            r = await erp_c.post("/a2a", headers={"Authorization": f"Bearer {crm_tok}"}, json=get)
            assert r.status_code == 401 and "not issued for this agent" in r.json()["detail"], r.text
            erp.a2a.tokens.keys.pop()
            import base64 as b64
            none_hdr = b64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT","kid":"x"}').rstrip(b"=").decode()
            r = await erp_c.post("/a2a", headers={"Authorization": f"Bearer {none_hdr}.{c}."}, json=get)
            assert r.status_code == 401
            # トークンは /a2a 専用(Bridge の検索などでは使えない)
            from app.routers import bridge as bridge_router
            bapp = FastAPI()
            bapp.include_router(bridge_router.router)
            bapp.dependency_overrides[bridge_router.get_bridge] = lambda: erp
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bapp), base_url="http://erp.local") as bc:
                r = await bc.post("/api/bridge/search", headers={"Authorization": f"Bearer {tok['access_token']}"},
                                  json={"query": "ORD1015"})
                assert r.status_code == 401, r.text
            # キーの失効(expires_at)で発行済みトークンも次の検証から無効
            erp.resolver._keys["crm-to-erp"] = (erp.resolver._keys["crm-to-erp"][0], None, time.time() - 1)
            r = await erp_c.post("/a2a", headers={"Authorization": f"Bearer {tok['access_token']}"}, json=get)
            assert r.status_code == 401
            erp.resolver._keys["crm-to-erp"] = (erp.resolver._keys["crm-to-erp"][0], None, None)
            # AgentCard は固定キーを載せない
            card = (await erp_c.get("/.well-known/agent-card.json")).json()
            assert set(card["securitySchemes"]) == {"oauth2"}
            # 認証テスト(公開デモ): valid はトークン交換、static は 401
            v = await erp.a2a.verify_peer_auth("crm", "valid")
            assert v["authenticated"] and v["steps"][0]["token_claims"]["aud"] == "urn:aisb:a2a:crm", v
            v = await erp.a2a.verify_peer_auth("crm", "static")
            assert v["http_status"] == 401 and not v["authenticated"], v

            # ---- G3 追跡(と G6 逐次通知): CRM → ERP → 物流 ----
            events = []
            fed = await crm.a2a.federated_ask(Principal(user_id="s", tenant="acme", roles=("crm_support",)),
                                              "山田商事 ORD1015 出荷 配送状況", on_event=events.append)
            tid = fed["trace_id"]
            assert fed["peers"]["erp"]["status"] == "completed", fed["peers"]["erp"]
            relay_done = [e for e in events if e.get("type") == "hop" and e.get("agent") == "logistics"]
            assert relay_done and relay_done[-1]["state"] == "completed" and relay_done[-1]["via"] == "erp", events
            assert relay_done[-1]["attenuated"] is True
            for rt in (crm, erp, logi):
                assert rt.audit.by_ref(tid), f"{rt.a2a.agent_id} has no record for trace"
            tr = await crm.a2a.collect_trace(tid)
            agents = {s["agent"] for s in tr["systems"]}
            assert agents == {"crm", "erp", "logistics"}, tr["systems"]
            assert all(s["chain_ok"] for s in tr["systems"])
            assert tr["anchors"] and all(a["verified"] for a in tr["anchors"]), tr["anchors"]
            assert {a["about"] for a in tr["anchors"]} == {"erp", "logistics"}
            # 物流の記録を書き換えると、自分のチェーン検証と相手が持つ受領証の両方で分かる
            seq = next(r["seq"] for r in logi.audit.by_ref(tid) if r["kind"] == "a2a.task.received")
            with logi.store.lock:
                logi.store.conn.execute("UPDATE audit SET hash=? WHERE seq=?", ("f" * 64, seq))
            tr2 = await crm.a2a.collect_trace(tid)
            assert next(s for s in tr2["systems"] if s["agent"] == "logistics")["chain_ok"] is False
            assert any(a["about"] == "logistics" and a["verified"] is False for a in tr2["anchors"]), tr2["anchors"]

            # ---- G4 書き込み提案 → 承認 → 実行 → Push → 取り消し ----
            rec = await erp.a2a.propose_action("crm", "register_complaint",
                                               {"CustomerId": "C0001", "OrderId": "ORD1015", "Severity": "High",
                                                "Subject": "<b>遅延</b>", "Summary": "出荷保留"},
                                               principal=sales, summary="起票")
            assert rec["state"] == "auth-required", rec
            pending = crm.a2a.list_actions(status="pending")
            assert len(pending) == 1 and pending[0]["preview"]["after"]["CustomerName"] == "山田商事", pending
            assert "<" not in pending[0]["params"]["Subject"]  # 山括弧は落とす
            aid = pending[0]["id"]
            # 承認ロールのない人・提案元の利用者本人は承認できない
            for who in (Principal(user_id="support01", tenant="acme", roles=("crm_support",)),
                        Principal(user_id="sales01", tenant="acme", roles=("crm_supervisor",))):
                try:
                    await crm.a2a.decide_action(aid, "approve", who)
                    raise AssertionError("must not approve")
                except PermissionError:
                    pass
            sv = Principal(user_id="sv01", tenant="acme", roles=("crm_supervisor",))
            out = await crm.a2a.decide_action(aid, "approve", sv)
            assert out["task_state"] == "completed" and out["pushed"] is True, out
            legacy = sqlite3.connect(profiles["_legacy"])
            rows = [json.loads(v) for (v,) in legacy.execute("SELECT value FROM tickets")]
            assert len(rows) == 1 and rows[0]["Status"] == "Open" and rows[0]["CustomerName"] == "山田商事", rows
            ob = erp.a2a.list_outbound()[0]
            assert ob["state"] == "completed" and ob["execution_receipt"]["agent"] == "crm", ob
            assert "push_token" not in ob
            # 二重承認は不可、取り消しで行が消え、提案元にも届く
            try:
                await crm.a2a.decide_action(aid, "approve", sv)
                raise AssertionError("double approve")
            except ValueError:
                pass
            u = await crm.a2a.undo_action(aid, sv)
            assert u["action"]["status"] == "undone" and u["pushed"] is True
            assert legacy.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0
            # 偽の Push(token 不一致)は受けない
            r = await erp_c.post("/a2a/oauth/token", data={"grant_type": "client_credentials",
                                                           "client_secret": "crm-to-erp"})
            crm_on_erp = r.json()["access_token"]
            r = await erp_c.post("/a2a/push", headers={"Authorization": f"Bearer {crm_on_erp}",
                                                       "X-A2A-Notification-Token": "forged"},
                                 json={"task": {"id": ob["task_id"], "status": {"state": "TASK_STATE_COMPLETED"}}})
            assert r.status_code == 404

            # 更新系(物流): 実行 → 旧システム側で同じ行が変わったら取り消さない
            rec2 = await erp.a2a.propose_action("logistics", "expedite_shipment",
                                                {"ShipmentId": "SHP-L-1015", "Carrier": "ヤマト運輸"},
                                                principal=sales, summary="再手配")
            assert rec2["state"] == "auth-required", rec2
            a2 = logi.a2a.list_actions(status="pending")[0]
            assert a2["preview"]["before"]["Carrier"] == "西濃運輸" and a2["preview"]["after"]["Carrier"] == "ヤマト運輸"
            ops = Principal(user_id="ops01", tenant="acme", roles=("logi_ops",))
            await logi.a2a.decide_action(a2["id"], "approve", ops)
            row = json.loads(legacy.execute("SELECT value FROM shipments").fetchone()[0])
            assert row["Carrier"] == "ヤマト運輸" and row["Status"] == "再手配済", row
            legacy.execute("UPDATE shipments SET value=? WHERE id='SHP-L-1015'",
                           (json.dumps({**row, "ETA": "2026-12-01"}, ensure_ascii=False),))
            legacy.commit()
            from app.bridge.a2a_actions import ActionError
            try:
                await logi.a2a.undo_action(a2["id"], ops)
                raise AssertionError("undo after external change must fail")
            except ActionError as e:
                assert e.code == "conflict"
            # 却下 → REJECTED が Push で届く
            rec3 = await erp.a2a.propose_action("crm", "register_complaint", {"CustomerId": "C0001"},
                                                principal=sales, summary="x")
            a3 = crm.a2a.list_actions(status="pending")[0]
            await crm.a2a.decide_action(a3["id"], "reject", sv)
            assert next(o for o in erp.a2a.list_outbound() if o["id"] == rec3["id"])["state"] == "rejected"
            # 許可されていない操作・入力形式違反・未宣言の項目は実行前に断る
            bad = await erp.a2a.propose_action("crm", "expedite_shipment", {"ShipmentId": "SHP-L-1015"},
                                               principal=sales, summary="x")
            assert bad["state"] == "rejected" and "not allowed" in bad["rejection_reason"], bad
            bad = await erp.a2a.propose_action("crm", "register_complaint", {"CustomerId": "X'; DROP"},
                                               principal=sales, summary="x")
            assert bad["state"] == "rejected" and "invalid format" in bad["rejection_reason"], bad
            bad = await erp.a2a.propose_action("crm", "register_complaint", {"CustomerId": "C0001", "Status": "Closed"},
                                               principal=sales, summary="x")
            assert bad["state"] == "rejected" and "unexpected" in bad["rejection_reason"], bad
            # 委譲上限: 営業以外は提案すらできない
            hr = await erp.a2a.propose_action("crm", "register_complaint", {"CustomerId": "C0001"},
                                              principal=Principal(user_id="hr", tenant="acme", roles=("hr",)), summary="x")
            assert hr["state"] == "forbidden"
            # 中継された書き込みは受けない(ERP が CRM の名で物流に書かせることはできない)
            logi_tok = (await logi.a2a._auth_headers(logi.a2a.peers["erp"]))  # noqa: F841 (トークン取得の疎通)
            erp_tok = (await erp.a2a._auth_headers(erp.a2a.peers["logistics"]))["Authorization"]
            async with client("logi") as logi_c:
                r = await logi_c.post("/a2a", headers={"Authorization": erp_tok, "A2A-Version": "1.0"}, json={
                    "jsonrpc": "2.0", "id": "x", "method": "SendMessage", "params": {
                        "message": {"messageId": "m", "role": "ROLE_USER",
                                    "parts": [{"text": "x"}, {"data": {"action": "expedite_shipment",
                                                                         "params": {"ShipmentId": "SHP-L-1015"}}}]},
                        "metadata": {"a2a_chain": ["crm"]}}})
                t = r.json()["result"]["task"]
                assert t["status"]["state"] == "TASK_STATE_REJECTED" and "relay" in t["metadata"]["rejection_reason"]
            # 承認待ちを取り消す(CancelTask)と承認画面からも消える
            rec4 = await erp.a2a.propose_action("crm", "register_complaint", {"CustomerId": "C0001"},
                                                principal=sales, summary="x")
            hdr = await crm.a2a._auth_headers(crm.a2a.peers["erp"])  # noqa: F841
            erp_on_crm = (await erp.a2a._auth_headers(erp.a2a.peers["crm"]))["Authorization"]
            r = await crm_c.post("/a2a", headers={"Authorization": erp_on_crm, "A2A-Version": "1.0"},
                                 json={"jsonrpc": "2.0", "id": "c", "method": "CancelTask",
                                       "params": {"id": rec4["task_id"]}})
            assert r.json()["result"]["status"]["state"] == "TASK_STATE_CANCELED", r.text
            assert not crm.a2a.list_actions(status="pending")

            # ---- G5 方針の変更(四つの目) ----
            ch = erp.a2a.propose_policy_change("live", "crm", "allowed_roles", ["sales", "accounting"], "経理も", "admin_a")
            try:
                erp.a2a.decide_policy_change(ch.id, "approve", "admin_a")
                raise AssertionError("self approval")
            except Exception as e:
                assert getattr(e, "status", None) == 403
            ch = erp.a2a.decide_policy_change(ch.id, "approve", "admin_b")
            assert ch.status == "applied" and erp.a2a.peers["crm"].allowed_roles == frozenset({"sales", "accounting"})
            # 競合: 申請後に同じ項目が変わったら適用しない
            c1 = erp.a2a.propose_policy_change("live", "logistics", "rate_per_min", 10, "絞る", "admin_a")
            erp.a2a._peer_rows.setdefault("logistics", {}).setdefault("policy", {})["rate_per_min"] = 20
            erp.a2a._apply_policy(erp.a2a.peers["logistics"], {"rate_per_min": 20})
            erp.a2a._save_peer(erp.a2a.peers["logistics"])
            assert erp.a2a.decide_policy_change(c1.id, "approve", "admin_b").status == "conflict"
            # 運用 API: Peer キー・非管理者は使えず、管理者2人で申請→承認
            r = await erp_c.post("/api/a2a/admin/policy/changes", headers={"Authorization": "Bearer erp-admin-a"},
                                 json={"actor": "-", "peer": "crm", "field": "status", "value": "blocked", "reason": "検証"})
            assert r.status_code == 200, r.text
            cid = r.json()["change"]["id"]
            r = await erp_c.post(f"/api/a2a/admin/policy/changes/{cid}/decide",
                                 headers={"Authorization": "Bearer erp-admin-a"}, json={"actor": "-", "decision": "approve"})
            assert r.status_code == 403
            r = await erp_c.post(f"/api/a2a/admin/policy/changes/{cid}/decide",
                                 headers={"Authorization": "Bearer erp-admin-b"}, json={"actor": "-", "decision": "approve"})
            assert r.status_code == 200 and r.json()["change"]["status"] == "applied"
            assert erp.a2a.peers["crm"].status == "blocked"
            # 承認済みの遮断は公開デモの TTL リセットでは戻らない
            erp.a2a.reset_governance_demo()
            assert erp.a2a.peers["crm"].status == "blocked"
            r = await erp_c.post("/a2a/oauth/token", data={"grant_type": "client_credentials", "client_secret": "crm-to-erp"})
            assert r.status_code == 403
            # デモ層: 遮断は公開デモの委譲にだけ効く
            erp.a2a.decide_policy_change(erp.a2a.propose_policy_change("live", "crm", "status", "active", "戻す", "admin_b").id,
                                         "approve", "admin_a")
            d = erp.a2a.propose_policy_change("demo", "logistics", "status", "blocked", "デモ", "requester")
            erp.a2a.decide_policy_change(d.id, "approve", "approver")
            fed_demo = await erp.a2a.federated_ask(sales, "ORD1015", overlay=erp.a2a.demo_overlay())
            assert fed_demo["peers"]["logistics"]["status"] == "blocked"
            assert erp.a2a.peers["logistics"].status == "active"  # 実際の連携は変えない
            erp.a2a.reset_governance_demo()
            assert erp.a2a.demo_overlay()["logistics"]["status"] == "active"

            # ---- G7 Playbook ----
            evs = []
            pb = await erp.a2a.run_playbook("delay_recovery", {"order_id": "ORD1015"}, principal=sales,
                                            on_event=evs.append)
            kinds = [(s["step"], s["state"]) for s in pb["steps"]]
            assert kinds == [("status", "completed"), ("complaint", "auth-required"), ("expedite", "auth-required")], kinds
            assert pb["vars"]["customer_id"] == "C0001" and pb["vars"]["order_num"] == "1015"
            pend = crm.a2a.list_actions(status="pending")[0]
            assert pend["trace_id"] == pb["trace_id"] and pend["params"]["Summary"], pend
            try:
                await erp.a2a.run_playbook("delay_recovery", {"order_id": "1; drop"}, principal=sales)
                raise AssertionError("invalid input")
            except ValueError:
                pass

            # ---- G2 永続化: 同じ DB で作り直しても残る ----
            tasks_before = len(crm.a2a._tasks)
            erp.a2a.peers["logistics"].status = "invited"
            rts2, apps2, _ = _build(tmp, profiles)
            assert len(rts2["crm"].a2a._tasks) == tasks_before > 0
            assert rts2["erp"].a2a.peers["logistics"].status == "invited"
            assert rts2["erp"].a2a.peers["crm"].allowed_roles == frozenset({"sales", "accounting"})  # 承認済み方針
            assert rts2["crm"].a2a.list_actions(status="pending"), "pending approvals must survive restart"
            # 別プロセス相当(同じ DB の別インスタンス)の変更が入口で反映される
            rts2["erp"].a2a.peers["logistics"].status = "active"
            erp.a2a.refresh_peers()
            assert erp.a2a.peers["logistics"].status == "active"

            # ---- G8 メトリクス ----
            m = erp.a2a.metrics()
            assert m["outbound"]["federated"] >= 1 and m["auth"]["static_keys_accepted"] is False
            assert m["actions"]["sent"] >= 3 and m["policy"]["applied"] >= 2, m
            mc = crm.a2a.metrics()
            assert mc["actions"]["executed"] >= 1 and mc["actions"]["undone"] >= 1 and mc["auth"]["tokens_issued"] >= 1
            assert erp.audit.verify()["ok"] and crm.audit.verify()["ok"]

            # 公開デモの経路(承認・方針)
            r = await crm_c.get("/api/a2a/demo/approvals")
            assert r.status_code == 200 and r.json()["approvers"][0]["id"] == "supervisor", r.text
            r = await crm_c.post(f"/api/a2a/demo/approvals/{pend['id']}/decide",
                                 json={"persona": "support", "decision": "approve"})
            assert r.status_code == 403
            r = await crm_c.post(f"/api/a2a/demo/approvals/{pend['id']}/decide",
                                 json={"persona": "supervisor", "decision": "approve"})
            assert r.status_code == 200 and r.json()["task_state"] == "completed", r.text
            r = await erp_c.post("/api/a2a/demo/policy/changes", json={"actor": "requester", "peer": "crm",
                                                                        "field": "status", "value": "blocked"})
            cid = r.json()["change"]["id"]
            r = await erp_c.post(f"/api/a2a/demo/policy/changes/{cid}/decide", json={"actor": "requester",
                                                                                       "decision": "approve"})
            assert r.status_code == 403
            r = await erp_c.post(f"/api/a2a/demo/policy/changes/{cid}/decide", json={"actor": "approver",
                                                                                       "decision": "approve"})
            assert r.status_code == 200 and r.json()["effective"]["crm"]["status"] == "blocked"
            r = await erp_c.get(f"/api/a2a/demo/trace/{tid}")
            assert r.status_code == 200 and r.json()["trace_id"] == tid
            assert (await erp_c.get("/api/a2a/demo/trace/not-a-trace")).status_code == 404
            r = await erp_c.post("/api/a2a/demo/federated-ask/stream", json={"persona": "sales", "question": "ORD1015"})
            evs = [json.loads(l[5:]) for l in r.text.splitlines() if l.startswith("data:")]
            assert evs[0]["type"] == "start" and evs[-1]["type"] == "result", evs[-1]
            assert any(e.get("agent") == "crm" and e.get("state") == "blocked" for e in evs)  # デモ層の遮断

    print("ALL GOVERNED A2A TESTS PASSED!")


# pytest からも収集されるようにする(以前はスクリプト実行専用で、pytest では 0 件だった)
def test_governed_a2a():
    asyncio.run(main())


if __name__ == "__main__":
    asyncio.run(main())
