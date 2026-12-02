"""公開デモの「デモの流れ」(landing/proposal.html の場面 2〜5)が、同梱プロファイルだけで成り立つことを確かめる。

場面 4 は ERP の Playbook `delay_recovery` が CRM・物流へ書き込みを起案し、各部署の承認者が承認する。
どれか 1 つでも設定が欠けると、公開デモの「承認待ち」が空になる(以前はそうなっていた)。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import yaml

from app.bridge.a2a_actions import ActionRegistry
from app.bridge.runtime import _ENV_PAT

ROOT = Path(__file__).resolve().parents[2]
PROFILES = {
    "erp": ROOT / "demo-legacy-system/aisb_profile/bridge.yaml",
    "crm": ROOT / "demo-legacy-system-crm/aisb_profile/bridge.yaml",
    "logistics": ROOT / "demo-legacy-system-logistics/aisb_profile/bridge.yaml",
}


def _load(path: Path) -> dict:
    text = _ENV_PAT.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), path.read_text(encoding="utf-8"))
    return yaml.safe_load(text)


def test_delay_recovery_playbook_is_wired_end_to_end():
    cfg = {name: _load(p) for name, p in PROFILES.items()}
    erp = cfg["erp"]["a2a"]
    pb = {p["id"]: p for p in erp.get("playbooks") or []}["delay_recovery"]
    assert re.fullmatch(pb["inputs"]["order_id"]["pattern"], pb["inputs"]["order_id"]["default"])
    erp_peers = {p["name"]: p for p in erp["peers"]}
    persona_roles = {p["id"]: set(p["roles"]) for p in cfg["erp"]["demo"]["personas"]}
    # 起案するペルソナ(営業)が相手へ委譲できること
    sales_roles = persona_roles[pb["persona"]]

    actions = [st["action"] for st in pb["steps"] if "action" in st]
    assert {a["peer"] for a in actions} == {"crm", "logistics"}
    for st in pb["steps"]:
        peer = (st.get("ask") or st.get("action"))["peer"]
        assert set(erp_peers[peer]["allowed_roles"]) & sales_roles, peer

    for a in actions:
        target = cfg[a["peer"]]
        a2a = target["a2a"]
        reg = ActionRegistry(a2a.get("actions"))
        spec = reg.specs[a["action"]]
        # 相手は ERP からのこの起案を受け付ける
        from_erp = next(p for p in a2a["peers"] if p["name"] == "erp")
        assert a["action"] in (from_erp.get("allowed_actions") or [])
        # 固定値(テンプレートでない値)は相手の入力規則を満たす
        for k, v in a["params"].items():
            ps = spec.params[k]
            if "{" in str(v):
                continue
            if ps.enum:
                assert v in ps.enum, (k, v)
            if ps.pattern:
                assert re.fullmatch(ps.pattern, str(v)), (k, v)
        # 承認者になれるデモ用ペルソナがいる(いないと承認ボタンを押せる人がいない)
        approvers = [p for p in target["demo"]["personas"] if set(p["roles"]) & set(spec.approver_roles)]
        assert approvers, f"{a['peer']}: no demo persona can approve {a['action']}"
        # 書き込み先は旧システム自身の DB(既定パス)
        assert Path(ROOT / "ai-api-server" / reg.writers[a["action"]].db).name.endswith(".db")


def test_logistics_expedite_target_exists_for_default_order():
    """再手配の対象 SHP-L-<注文番号> が物流の初期データにある(ORD1015 → SHP-L-1015)。"""
    src = (ROOT / "demo-legacy-system-logistics/main.py").read_text(encoding="utf-8")
    assert '"Id": "SHP-L-1015", "OrderId": "ORD1015"' in src
