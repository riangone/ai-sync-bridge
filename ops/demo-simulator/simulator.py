#!/usr/bin/env python3
"""Multi-Agent Business Simulator for ERP + CRM + Logistics (AI-Sync Bridge).

Rule-based state machine + lightweight LLM business text generation:
  1. Sales Agent (ERP <-> CRM): creates new Estimates / Orders in ERP, updates
     CRM Account notes, and opens follow-up CRM Tickets for VIP / urgent orders.
  2. Logistics Agent (ERP <-> Logistics): creates Shipments for new ERP Orders,
     updates Warehouse Stock allocations, and advances Shipment states
     (出荷保留 -> ピッキング中 -> 出荷済 -> 配達完了).
  3. Support Agent (Logistics -> CRM): syncs Shipment delays or completions into
     open CRM Tickets and resolves completed ones.
  4. Accounting & Procurement Agent (ERP): issues Invoices for delivered Orders
     and raises PurchaseOrders for low-stock Products.
  5. Bridge Sync: triggers /api/bridge/demo/sync across ERP, CRM, Logistics
     (and optionally standalone ERP) so RAG & A2A immediately reflect live data.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from llm_text import generate_text
from ai_agent import run_a2a_ask_agent, run_ai_decision_agent


# Default endpoints (A2A trio + optional standalone ERP)
ERP_A2A_URL = os.getenv("AISB_SIM_ERP_URL", "http://127.0.0.1:5040")
ERP_A2A_API = os.getenv("AISB_SIM_ERP_API", "http://127.0.0.1:5041")
CRM_API = os.getenv("AISB_SIM_CRM_API", "http://127.0.0.1:5021")
LOGI_API = os.getenv("AISB_SIM_LOGI_API", "http://127.0.0.1:5031")
ERP_LEGACY_URL = os.getenv("AISB_SIM_ERP_LEGACY_URL", "http://127.0.0.1:5010")
ERP_LEGACY_API = os.getenv("AISB_SIM_ERP_LEGACY_API", "http://127.0.0.1:5011")

A2A_ROOT = Path(os.getenv("AISB_A2A_ROOT", "/home/ubuntu/ws/ai-sync-bridge-a2a"))
CRM_DB = Path(os.getenv("AISB_SIM_CRM_DB", str(A2A_ROOT / "demo-legacy-system-crm/crm.db")))
LOGI_DB = Path(os.getenv("AISB_SIM_LOGI_DB", str(A2A_ROOT / "demo-legacy-system-logistics/logistics.db")))

CARRIERS = ["西濃運輸", "ヤマト運輸", "佐川急便", "日本通運"]
DESTINATIONS = {
    "C0001": "山田商事 本社工場(大阪府東大阪市)",
    "C0002": "佐藤工業 名古屋第二工場",
    "C0003": "鈴木商店 東京物流センター",
    "C0004": "高橋物産 東日本物流センター",
}
SEED_TICKET_IDS = {"TCK-2026-001", "TCK-2026-002", "TCK-2026-003"}
SEED_SHIPMENT_IDS = {"SHP-L-1015", "SHP-L-1032", "SHP-L-1025"}
MAX_AUTO_TICKETS = 25
MAX_AUTO_SHIPMENTS = 30


def today_jst() -> dt.date:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)).date()


def http_get_json(url: str, timeout: float = 10.0) -> dict[str, Any]:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_form(url: str, fields: list[tuple[str, str]], timeout: float = 10.0) -> int:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    # FastAPI form endpoints return 303 redirect; urllib follows redirects automatically
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


def http_post_json(url: str, timeout: float = 60.0) -> dict[str, Any]:
    req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def db_load_all(db_path: Path, table: str) -> list[dict[str, Any]]:
    with sqlite3.connect(str(db_path), timeout=15) as conn:
        rows = conn.execute(f"SELECT value FROM {table} ORDER BY id").fetchall()
    return [json.loads(r[0]) for r in rows]


def db_upsert(db_path: Path, table: str, record: dict[str, Any]) -> None:
    with sqlite3.connect(str(db_path), timeout=15) as conn:
        conn.execute(
            f"INSERT OR REPLACE INTO {table} (id, value) VALUES (?, ?)",
            (record["Id"], json.dumps(record, ensure_ascii=False)),
        )
        conn.commit()


def db_prune(db_path: Path, table: str, seed_ids: set[str], max_auto: int, done_field: str, done_val: str) -> int:
    rows = db_load_all(db_path, table)
    auto_rows = [r for r in rows if r["Id"] not in seed_ids]
    if len(auto_rows) <= max_auto:
        return 0
    done_rows = [r for r in auto_rows if r.get(done_field) == done_val]
    to_remove = done_rows[: max(0, len(auto_rows) - max_auto)]
    if not to_remove:
        return 0
    with sqlite3.connect(str(db_path), timeout=15) as conn:
        conn.executemany(f"DELETE FROM {table} WHERE id = ?", [(r["Id"],) for r in to_remove])
        conn.commit()
    return len(to_remove)


def next_seq_id(existing_ids: list[str], prefix: str, width: int = 3) -> str:
    nums = []
    for i in existing_ids:
        if i.startswith(prefix):
            tail = i[len(prefix) :]
            if tail.isdigit():
                nums.append(int(tail))
    nxt = (max(nums) + 1) if nums else 1
    return f"{prefix}{nxt:0{width}d}"


def run_sales_agent(erp_url: str, use_llm: bool, log: list[str], mirror_legacy: bool = True) -> dict[str, Any] | None:
    """Sales Agent: create an Order (and occasionally an Estimate) in ERP, update CRM."""
    today = today_jst()
    products = http_get_json(f"{erp_url}/api/Product/list?limit=100")["rows"]
    accounts = db_load_all(CRM_DB, "accounts")
    if not products or not accounts:
        return None

    acc = random.choice(accounts)
    prod = random.choice(products[:8])  # focus on core industrial products
    qty = random.randint(2, 15)
    delivery = today + dt.timedelta(days=random.randint(5, 18))

    ctx = {
        "customer": acc["CustomerName"],
        "product": prod["Name"],
        "qty": qty,
        "delivery": delivery.isoformat(),
    }
    note = generate_text("order_note", ctx, use_llm=use_llm)

    before_orders = {r["Id"] for r in http_get_json(f"{erp_url}/api/Order/list?limit=1000")["rows"]}
    form = [
        ("customerId", acc["CustomerId"]),
        ("orderDate", today.isoformat()),
        ("deliveryDate", delivery.isoformat()),
        ("notes", note),
        ("productId", prod["Id"]),
        ("quantity", str(qty)),
    ]
    http_post_form(f"{erp_url}/Order/Entry", form)
    if mirror_legacy and ERP_LEGACY_URL and ERP_LEGACY_URL != erp_url:
        try:
            http_post_form(f"{ERP_LEGACY_URL}/Order/Entry", form)
        except Exception:
            pass

    after_orders = http_get_json(f"{erp_url}/api/Order/list?limit=1000")["rows"]
    new_orders = [r for r in after_orders if r["Id"] not in before_orders]
    new_order = new_orders[-1] if new_orders else after_orders[-1]
    log.append(f"[Sales] Created ERP Order {new_order['Id']} ({acc['CustomerName']}, {prod['Name']} x{qty})")

    # Occasionally also create an Estimate
    if random.random() < 0.45:
        est_prod = random.choice(products[:8])
        est_note = generate_text("estimate_note", {"customer": acc["CustomerName"], "product": est_prod["Name"]}, use_llm=use_llm)
        est_form = [
            ("customerId", acc["CustomerId"]),
            ("estimateDate", today.isoformat()),
            ("validUntil", (today + dt.timedelta(days=30)).isoformat()),
            ("notes", est_note),
            ("productId", est_prod["Id"]),
            ("quantity", str(random.randint(3, 20))),
        ]
        try:
            http_post_form(f"{erp_url}/Estimate/Entry", est_form)
            log.append(f"[Sales] Created ERP Estimate for {acc['CustomerName']} ({est_prod['Name']})")
        except Exception as exc:
            log.append(f"[Sales] Estimate skipped: {exc}")

    # Update CRM Account notes with latest order activity
    base_note = acc.get("Notes", "").split(" / 最新:")[0]
    acc["Notes"] = f"{base_note} / 最新: {today.isoformat()} 受注{new_order['Id']}({prod['Name']}×{qty})"
    db_upsert(CRM_DB, "accounts", acc)

    # Open a CRM Ticket for VIP customers or with 50% probability
    if acc.get("Tier") == "VIP" or random.random() < 0.5:
        tickets = db_load_all(CRM_DB, "tickets")
        tid = next_seq_id([t["Id"] for t in tickets], f"TCK-{today.year}-", width=3)
        carrier = random.choice(CARRIERS)
        t_ctx = {
            "customer": acc["CustomerName"],
            "order_id": new_order["Id"],
            "product": prod["Name"],
            "carrier": carrier,
        }
        ticket = {
            "Id": tid,
            "CustomerId": acc["CustomerId"],
            "CustomerName": acc["CustomerName"],
            "OrderId": new_order["Id"],
            "Severity": "High" if acc.get("Tier") == "VIP" else "Medium",
            "Status": "Open",
            "Subject": generate_text("ticket_open_subject", t_ctx, use_llm=use_llm),
            "Summary": generate_text("ticket_open_summary", t_ctx, use_llm=use_llm),
            "CreatedAt": today.isoformat(),
        }
        db_upsert(CRM_DB, "tickets", ticket)
        log.append(f"[Sales->CRM] Opened Ticket {tid} linked to {new_order['Id']}")

    return {"order": new_order, "product": prod, "qty": qty}


def run_logistics_agent(erp_url: str, new_order_info: dict[str, Any] | None, use_llm: bool, log: list[str]) -> None:
    """Logistics Agent: create Shipment for new Order & advance existing Shipments."""
    today = today_jst()
    shipments = db_load_all(LOGI_DB, "shipments")
    stocks = db_load_all(LOGI_DB, "stocks")
    shipped_order_ids = {s.get("OrderId") for s in shipments}

    # 1. Create Shipment for the newly created Order
    if new_order_info:
        order = new_order_info["order"]
        prod = new_order_info["product"]
        qty = new_order_info["qty"]
        if order["Id"] not in shipped_order_ids:
            shp_id = f"SHP-L-{order['Id'].replace('ORD', '')}"
            carrier = random.choice(CARRIERS)
            is_delayed = random.random() < 0.28
            eta = today + dt.timedelta(days=random.randint(3, 8))
            status = "出荷保留" if is_delayed else "ピッキング中"
            delay_reason = ""
            if is_delayed:
                delay_reason = generate_text(
                    "delay_reason",
                    {
                        "product": prod["Name"],
                        "carrier": carrier,
                        "warehouse": "厚木第1倉庫",
                        "eta": eta.isoformat(),
                    },
                    use_llm=use_llm,
                )
            shipment = {
                "Id": shp_id,
                "OrderId": order["Id"],
                "CustomerId": order["CustomerId"],
                "CustomerName": order["CustomerName"],
                "Carrier": carrier,
                "Status": status,
                "ShipDate": "" if is_delayed else today.isoformat(),
                "ETA": eta.isoformat(),
                "Destination": DESTINATIONS.get(order["CustomerId"], f"{order['CustomerName']} 指定納品先"),
                "DelayReason": delay_reason,
            }
            db_upsert(LOGI_DB, "shipments", shipment)
            log.append(f"[Logistics] Created Shipment {shp_id} for {order['Id']} ({status})")

            # Update matching warehouse stock allocation if present
            for stk in stocks:
                if stk.get("ProductId") == prod["Id"]:
                    stk["Allocated"] = min(stk.get("OnHand", 0), stk.get("Allocated", 0) + qty)
                    stk["AllocatedOrderId"] = order["Id"]
                    db_upsert(LOGI_DB, "stocks", stk)
                    break

    # 2. Advance 1-2 existing non-delivered auto Shipments along the state machine
    transitions = {
        "出荷保留": "ピッキング中",
        "ピッキング中": "出荷済",
        "出荷済": "配達完了",
    }
    candidates = [
        s for s in shipments
        if s["Id"] not in SEED_SHIPMENT_IDS and s.get("Status") in transitions
    ]
    random.shuffle(candidates)
    for shp in candidates[:2]:
        old_st = shp["Status"]
        new_st = transitions[old_st]
        shp["Status"] = new_st
        if new_st in ("ピッキング中", "出荷済"):
            shp["ShipDate"] = shp.get("ShipDate") or today.isoformat()
            shp["DelayReason"] = ""
        elif new_st == "配達完了":
            shp["ShipDate"] = shp.get("ShipDate") or (today - dt.timedelta(days=1)).isoformat()
            shp["ETA"] = today.isoformat()
            shp["DelayReason"] = ""
        db_upsert(LOGI_DB, "shipments", shp)
        log.append(f"[Logistics] Advanced {shp['Id']} ({shp['OrderId']}): {old_st} -> {new_st}")


def run_support_agent(use_llm: bool, log: list[str]) -> None:
    """CRM Support Agent: sync Logistics status back to open CRM Tickets."""
    shipments_by_order = {s["OrderId"]: s for s in db_load_all(LOGI_DB, "shipments") if s.get("OrderId")}
    tickets = db_load_all(CRM_DB, "tickets")

    for t in tickets:
        if t["Id"] in SEED_TICKET_IDS or t.get("Status") == "Resolved":
            continue
        shp = shipments_by_order.get(t.get("OrderId", ""))
        if not shp:
            continue
        st = shp.get("Status")
        if st == "出荷保留" and t.get("Status") == "Open":
            t["Status"] = "InProgress"
            t["Severity"] = "High"
            t["Summary"] = generate_text(
                "ticket_delay_update",
                {
                    "order_id": t["OrderId"],
                    "customer": t["CustomerName"],
                    "delay_reason": shp.get("DelayReason", "物流調整中"),
                    "eta": shp.get("ETA", ""),
                },
                use_llm=use_llm,
            )
            db_upsert(CRM_DB, "tickets", t)
            log.append(f"[CRM Support] Updated delayed Ticket {t['Id']} -> InProgress")
        elif st in ("出荷済", "配達完了"):
            t["Status"] = "Resolved"
            t["Summary"] = generate_text(
                "ticket_resolved_summary",
                {
                    "order_id": t["OrderId"],
                    "customer": t["CustomerName"],
                    "ship_status": st,
                },
                use_llm=use_llm,
            )
            db_upsert(CRM_DB, "tickets", t)
            log.append(f"[CRM Support] Resolved Ticket {t['Id']} ({t['OrderId']} {st})")


def run_accounting_agent(erp_url: str, use_llm: bool, log: list[str]) -> None:
    """Accounting Agent: create ERP Invoices for delivered Orders without an Invoice."""
    today = today_jst()
    shipments = db_load_all(LOGI_DB, "shipments")
    delivered_order_ids = {s["OrderId"] for s in shipments if s.get("Status") == "配達完了"}
    if not delivered_order_ids:
        return

    invoices = http_get_json(f"{erp_url}/api/Invoice/list?limit=1000")["rows"]
    invoiced_orders = {inv.get("OrderId") for inv in invoices if inv.get("OrderId")}
    orders = http_get_json(f"{erp_url}/api/Order/list?limit=1000")["rows"]

    created = 0
    for o in orders:
        if o["Id"] in delivered_order_ids and o["Id"] not in invoiced_orders:
            due = today + dt.timedelta(days=30)
            note = generate_text(
                "invoice_note",
                {"order_id": o["Id"], "customer": o["CustomerName"]},
                use_llm=use_llm,
            )
            form = [
                ("CustomerId", o["CustomerId"]),
                ("OrderId", o["Id"]),
                ("InvoiceDate", today.isoformat()),
                ("DueDate", due.isoformat()),
                ("TotalAmount", str(int(o.get("TotalAmount") or 0))),
                ("Notes", note),
            ]
            http_post_form(f"{erp_url}/Invoice/Entry", form)
            log.append(f"[Accounting] Created ERP Invoice for delivered Order {o['Id']} (¥{o.get('TotalAmount', 0):,})")
            created += 1
            if created >= 2:
                break


def sync_bridges(apis: list[tuple[str, str]], log: list[str]) -> None:
    for name, base in apis:
        try:
            res = http_post_json(f"{base}/api/bridge/demo/sync", timeout=90.0)
            if res.get("cached"):
                log.append(f"[Bridge:{name}] skipped (cooldown cached)")
            else:
                log.append(
                    f"[Bridge:{name}] synced upserted={res.get('upserted', 0)} unchanged={res.get('unchanged', 0)}"
                )
        except Exception as exc:
            log.append(f"[Bridge:{name}] sync failed: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-Agent ERP/CRM/Logistics Demo Simulator")
    parser.add_argument("--no-llm", action="store_true", help="Disable LLM calls and use templates only")
    parser.add_argument("--no-sync", action="store_true", help="Skip Bridge sync after simulation")
    parser.add_argument("--no-legacy-mirror", action="store_true", help="Do not mirror orders to standalone ERP (5010)")
    parser.add_argument("--ai-deep", action="store_true", help="Force AI decision + A2A ask on this tick")
    parser.add_argument("--no-ai-deep", action="store_true", help="Disable AI decision + A2A ask on this tick")
    args = parser.parse_args()

    use_llm = not args.no_llm
    now_jst = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)
    ai_hours_raw = os.getenv("AISB_SIM_AI_HOURS", "11,17")
    ai_hours = {int(h.strip()) for h in ai_hours_raw.split(",") if h.strip().isdigit()}
    run_ai_deep = args.ai_deep or (not args.no_ai_deep and now_jst.hour in ai_hours)

    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log: list[str] = [f"=== Simulator tick {ts} ==="]

    try:
        new_order_info = run_sales_agent(
            ERP_A2A_URL, use_llm=use_llm, log=log, mirror_legacy=not args.no_legacy_mirror
        )
        run_logistics_agent(ERP_A2A_URL, new_order_info, use_llm=use_llm, log=log)
        run_support_agent(use_llm=use_llm, log=log)
        run_accounting_agent(ERP_A2A_URL, use_llm=use_llm, log=log)

        ai_focus: dict[str, str] | None = None
        if run_ai_deep:
            ai_focus = run_ai_decision_agent(ERP_A2A_URL, CRM_DB, LOGI_DB, log)

        pruned_t = db_prune(CRM_DB, "tickets", SEED_TICKET_IDS, MAX_AUTO_TICKETS, "Status", "Resolved")
        pruned_s = db_prune(LOGI_DB, "shipments", SEED_SHIPMENT_IDS, MAX_AUTO_SHIPMENTS, "Status", "配達完了")
        if pruned_t or pruned_s:
            log.append(f"[Retention] pruned tickets={pruned_t}, shipments={pruned_s}")

        if not args.no_sync:
            apis = [("erp-a2a", ERP_A2A_API), ("crm", CRM_API), ("logistics", LOGI_API)]
            if not args.no_legacy_mirror:
                apis.append(("erp", ERP_LEGACY_API))
            sync_bridges(apis, log)

        if run_ai_deep:
            run_a2a_ask_agent(ai_focus, log)
    except Exception as exc:
        log.append(f"[ERROR] {exc}")
        print("\n".join(log), file=sys.stderr)
        return 1

    print("\n".join(log))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
