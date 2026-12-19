"""Deep AI Decision & A2A Ask module for the ERP/CRM/Logistics Demo Simulator.

Designed to be token-frugal:
- Runs only on scheduled AI hours (default: 11:00 and 17:00 JST) or when --ai-deep is passed.
- Uses the local ai-api-server (/api/chat and /api/bridge/demo/ask), reusing its configured
  LLM provider without duplicating API keys.
- Performs at most 1 compact JSON decision call + 1 grounded A2A ask call per AI tick.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import re
import sqlite3
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any


ERP_A2A_API = os.getenv("AISB_SIM_ERP_API", "http://127.0.0.1:5041")
CRM_API = os.getenv("AISB_SIM_CRM_API", "http://127.0.0.1:5021")
LOGI_API = os.getenv("AISB_SIM_LOGI_API", "http://127.0.0.1:5031")
AI_TIMEOUT = float(os.getenv("AISB_SIM_AI_TIMEOUT", "35"))


def _post_json(url: str, payload: dict[str, Any], timeout: float = AI_TIMEOUT) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_json(text: str) -> dict[str, Any] | None:
    text = text.strip()
    # Strip markdown code fences if present
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if m:
        text = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _db_load_all(db_path: Path, table: str) -> list[dict[str, Any]]:
    with sqlite3.connect(str(db_path), timeout=15) as conn:
        rows = conn.execute(f"SELECT value FROM {table} ORDER BY id").fetchall()
    return [json.loads(r[0]) for r in rows]


def _db_upsert(db_path: Path, table: str, record: dict[str, Any]) -> None:
    with sqlite3.connect(str(db_path), timeout=15) as conn:
        conn.execute(
            f"INSERT OR REPLACE INTO {table} (id, value) VALUES (?, ?)",
            (record["Id"], json.dumps(record, ensure_ascii=False)),
        )
        conn.commit()


def run_ai_decision_agent(
    erp_url: str,
    crm_db: Path,
    logi_db: Path,
    log: list[str],
) -> dict[str, str] | None:
    """Ask LLM to inspect live exceptions across CRM/Logistics and execute 1 real action.

    Returns a context dict (e.g., order_id, customer) useful for the subsequent A2A Ask.
    """
    shipments = _db_load_all(logi_db, "shipments")
    tickets = _db_load_all(crm_db, "tickets")

    held_shipments = [s for s in shipments if s.get("Status") == "出荷保留"][-3:]
    open_tickets = [t for t in tickets if t.get("Status") in ("Open", "InProgress")][-3:]

    if not held_shipments and not open_tickets:
        log.append("[AI Decision] skipped (no open tickets or held shipments)")
        return None

    # Compact snapshot to keep input tokens minimal (< 250 tokens)
    snapshot = {
        "held_shipments": [
            {
                "id": s["Id"],
                "order_id": s.get("OrderId"),
                "carrier": s.get("Carrier"),
                "eta": s.get("Eta"),
                "reason": (s.get("DelayReason") or "")[:40],
            }
            for s in held_shipments
        ],
        "open_tickets": [
            {
                "id": t["Id"],
                "order_id": t.get("OrderId"),
                "customer": t.get("CustomerName"),
                "priority": t.get("Priority"),
                "status": t.get("Status"),
            }
            for t in open_tickets
        ],
    }

    prompt = (
        "あなたはERP/CRM/物流の運用AIエージェントです。以下の未解決案件から最も優先すべき1件を選び、"
        "次のJSON形式のみで回答してください（説明文不要）。\n"
        '{"action":"expedite_shipment"|"escalate_ticket"|"noop","target_id":"ID","reason":"35文字以内の日本語理由"}\n'
        f"現状:{json.dumps(snapshot, ensure_ascii=False)}"
    )

    try:
        res = _post_json(
            f"{ERP_A2A_API}/api/chat",
            {
                "session_id": f"sim-ai-{uuid.uuid4().hex[:8]}",
                "message": prompt,
                "grounded": False,
            },
        )
    except Exception as exc:
        log.append(f"[AI Decision] LLM call failed: {exc}")
        return None

    provider = res.get("provider", "llm")
    reply = (res.get("reply") or "").strip()
    decision = _extract_json(reply)
    if not decision:
        log.append(f"[AI Decision] ({provider}) unparseable reply: {reply[:90]}")
        return None

    action = str(decision.get("action", "noop")).strip()
    target_id = str(decision.get("target_id", "")).strip()
    reason = str(decision.get("reason", "AI運用判断により対応")).strip()[:80]
    today_str = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)).strftime("%m/%d %H:%M")

    # Execute the AI's decision against the real SQLite DBs
    if action == "expedite_shipment":
        target = next((s for s in shipments if s["Id"] == target_id), None)
        if target:
            target["Status"] = "ピッキング中"
            target["DelayReason"] = f"[AI判断 {today_str}] 優先解除: {reason}"
            _db_upsert(logi_db, "shipments", target)
            log.append(
                f"[AI Decision] ({provider}) expedite_shipment {target['Id']} "
                f"(Order {target.get('OrderId')}) 出荷保留→ピッキング中 | 理由: {reason}"
            )
            return {"order_id": target.get("OrderId", ""), "target_id": target["Id"], "kind": "shipment"}

    if action == "escalate_ticket":
        target = next((t for t in tickets if t["Id"] == target_id), None)
        if target:
            target["Priority"] = "High"
            target["Status"] = "InProgress"
            prev = target.get("Summary") or ""
            target["Summary"] = f"[AI判断 {today_str}] 優先度Highへ引上げ: {reason} / {prev}"[:260]
            _db_upsert(crm_db, "tickets", target)
            log.append(
                f"[AI Decision] ({provider}) escalate_ticket {target['Id']} "
                f"({target.get('CustomerName')} / {target.get('OrderId')}) Priority→High | 理由: {reason}"
            )
            return {
                "order_id": target.get("OrderId", ""),
                "customer": target.get("CustomerName", ""),
                "target_id": target["Id"],
                "kind": "ticket",
            }

    log.append(f"[AI Decision] ({provider}) action={action} target={target_id or '-'} | 理由: {reason}")
    return None


def run_a2a_ask_agent(
    focus: dict[str, str] | None,
    log: list[str],
) -> None:
    """Execute 1 real grounded A2A /api/bridge/demo/ask query so RAG + audit trail stay alive."""
    order_id = (focus or {}).get("order_id") or ""
    customer = (focus or {}).get("customer") or ""

    candidates: list[tuple[str, str, str, str]] = []
    if order_id:
        candidates.append((
            "erp-a2a",
            ERP_A2A_API,
            "sales",
            f"受注 {order_id} の最新状況と関連する出荷・問い合わせ状況を簡潔に要約してください。",
        ))
        candidates.append((
            "logistics",
            LOGI_API,
            "ops",
            f"受注 {order_id} の出荷ステータスと配送予定・遅延理由を確認してください。",
        ))
    if customer:
        candidates.append((
            "crm",
            CRM_API,
            "support",
            f"{customer} の未解決チケットと最近の対応状況を簡潔に教えてください。",
        ))

    if not candidates:
        candidates = [
            ("erp-a2a", ERP_A2A_API, "sales", "直近の受注と請求状況のハイライトを簡潔に教えてください。"),
            ("crm", CRM_API, "support", "現在対応中（Open/InProgress）の主要チケットを簡潔に要約してください。"),
            ("logistics", LOGI_API, "ops", "出荷保留中または直近の出荷案件の状況を簡潔に教えてください。"),
        ]

    sys_name, base_url, persona, question = random.choice(candidates)
    try:
        res = _post_json(
            f"{base_url}/api/bridge/demo/ask",
            {"persona": persona, "question": question},
            timeout=45.0,
        )
        ans = (res.get("answer") or "").replace("\n", " ").strip()
        citations = res.get("citations") or []
        short_ans = ans[:120] + ("…" if len(ans) > 120 else "")
        log.append(
            f"[A2A Ask:{sys_name}/{persona}] Q: {question} -> A: {short_ans} (citations={len(citations)})"
        )
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")[:100]
        log.append(f"[A2A Ask:{sys_name}/{persona}] HTTP {exc.code}: {body}")
    except Exception as exc:
        log.append(f"[A2A Ask:{sys_name}/{persona}] failed: {exc}")
