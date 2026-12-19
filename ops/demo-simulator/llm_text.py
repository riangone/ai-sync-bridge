"""Lightweight Japanese business text generator for the demo simulator.

Uses a short, low-token LLM call when configured (AISB_SIM_LLM_URL or local
ai-api-server /api/chat) and falls back deterministically to curated Japanese
business templates so the simulator never fails or burns excessive tokens.
"""
from __future__ import annotations

import json
import os
import random
import urllib.error
import urllib.request
from typing import Any


LLM_URL = os.getenv("AISB_SIM_LLM_URL", "").strip()
LLM_API_KEY = os.getenv("AISB_SIM_LLM_API_KEY", "").strip()
LLM_MODEL = os.getenv("AISB_SIM_LLM_MODEL", "gpt-4o-mini").strip()
LLM_TIMEOUT = float(os.getenv("AISB_SIM_LLM_TIMEOUT", "8"))


_TEMPLATES: dict[str, list[str]] = {
    "order_note": [
        "{customer}様より定期補充の追加発注。{product}を優先手配。",
        "{customer}様 拠点増設に伴うスポット受注。納期厳守で手配済み。",
        "{customer}様 保守交換用ロット。検品書同梱のうえ出荷手配。",
        "{customer}様 今期フレーム契約に基づく分納手配（{product}）。",
    ],
    "estimate_note": [
        "{customer}様 次期更新案件向け概算見積。納期は受注後10営業日想定。",
        "{customer}様 ライン増設検討に伴う参考見積（{product}）。",
        "{customer}様 保守部品一括更新の見積提示。ボリュームディスカウント適用。",
    ],
    "delay_reason": [
        "同梱部材「{product}」の検品再実施により出荷を1営業日保留。代替ロット確保済み。",
        "運送会社（{carrier}）の幹線便混雑により集荷枠を調整中。翌営業日出荷予定。",
        "{warehouse}での棚卸調整に伴いピッキング一時保留。{eta}到着見込みで再手配済み。",
    ],
    "ticket_open_subject": [
        "受注 {order_id} の納期確認および出荷予定の照会",
        "受注 {order_id}（{product}）の優先出荷依頼",
        "受注 {order_id} の納品書・検収書類の事前送付依頼",
    ],
    "ticket_open_summary": [
        "{customer}様より受注 {order_id} の最短出荷日と配送便（{carrier}）の確認依頼。ERP・物流側と連携して回答予定。",
        "{customer}様より {order_id} について現場工程の都合上、納期前倒しの可否を照会。倉庫引当状況を確認中。",
        "{customer}様より {order_id} の出荷予定連絡と受領書フォーマット事前共有の要望を受領。",
    ],
    "ticket_delay_update": [
        "物流システムより {order_id} の出荷保留を確認（{delay_reason}）。{customer}様へ代替日程（ETA {eta}）を一次連絡済み。",
    ],
    "ticket_resolved_summary": [
        "物流側にて {order_id} の{ship_status}を確認。{customer}様へ送り状番号と納品予定を案内し、了承を得たためクローズ。",
    ],
    "invoice_note": [
        "受注 {order_id} 納品完了に伴う月次請求書発行（{customer}様）。",
        "受注 {order_id} 検収確認済み。標準支払サイト（翌月末）にて請求計上。",
    ],
    "po_note": [
        "安全在庫維持のため {product} の補充発注を実施。",
        "直近の受注増に伴い {product} の先行手配を発注。",
    ],
}


def _call_openai_compat(prompt: str) -> str | None:
    if not LLM_URL:
        return None
    payload = {
        "model": LLM_MODEL,
        "messages": [
            {
                "role": "system",
                "content": "日本企業のERP/CRM/物流システム向け業務メモを1文（50文字以内、敬語不要・簡潔な日本語）で生成してください。余計な前置きや引用符は不要です。",
            },
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 80,
        "temperature": 0.7,
    }
    headers = {"Content-Type": "application/json"}
    if LLM_API_KEY:
        headers["Authorization"] = f"Bearer {LLM_API_KEY}"
    req = urllib.request.Request(
        LLM_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = (
            data.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
            .strip("「」\"'")
        )
        return text[:140] if text else None
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, OSError):
        return None


def generate_text(kind: str, ctx: dict[str, Any], use_llm: bool = True) -> str:
    """Generate a concise Japanese business note using lightweight LLM + template fallback."""
    if use_llm and LLM_URL:
        prompt = f"種別: {kind}\n情報: {json.dumps(ctx, ensure_ascii=False)}"
        llm_out = _call_openai_compat(prompt)
        if llm_out:
            return llm_out

    templates = _TEMPLATES.get(kind) or ["{customer}様 関連業務処理を実施。"]
    tmpl = random.choice(templates)
    safe_ctx = {k: ("" if v is None else v) for k, v in ctx.items()}
    try:
        return tmpl.format(**safe_ctx)
    except KeyError:
        return tmpl
