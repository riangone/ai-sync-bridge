"""
公開デモ向けの軽量「需要検証フック」（クリック計測・1行フィードバック収集）。

- POST /api/feedback         : 匿名ユーザーからのクリックイベント・1行フィードバックを JSONL に追記
- GET  /api/feedback/summary : 集計サマリー（イベント別・選択肢別カウント + 直近コメント）を返す
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
from collections import Counter
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/feedback", tags=["feedback"])

_DEFAULT_LOG_PATH = Path(__file__).resolve().parents[2] / "data" / "demo_feedback.jsonl"
_DEFAULT_NOTIFY_TO = "oneriang@gmail.com"
_DEFAULT_NOTIFY_EVENTS = "feedback,poll"


def get_feedback_log_path() -> Path:
    custom = os.getenv("AISB_FEEDBACK_LOG_PATH", "").strip()
    if custom:
        return Path(custom)
    return _DEFAULT_LOG_PATH


def _should_notify(event_type: str) -> bool:
    raw = os.getenv("AISB_FEEDBACK_NOTIFY_EVENTS", _DEFAULT_NOTIFY_EVENTS).strip().lower()
    if not raw:
        return False
    allowed = {item.strip() for item in raw.split(",") if item.strip()}
    return "all" in allowed or event_type.lower() in allowed


def _send_feedback_email(record: dict) -> None:
    to_addr = os.getenv("AISB_FEEDBACK_NOTIFY_TO", _DEFAULT_NOTIFY_TO).strip()
    smtp_host = os.getenv("AISB_SMTP_HOST", "").strip()
    if not to_addr or not smtp_host:
        return

    smtp_port = int(os.getenv("AISB_SMTP_PORT", "587").strip() or "587")
    smtp_user = os.getenv("AISB_SMTP_USER", "").strip()
    smtp_pass = os.getenv("AISB_SMTP_PASS", "").strip()
    from_addr = os.getenv("AISB_SMTP_FROM", "").strip() or smtp_user or "noreply@aisync.0101.click"
    use_ssl = os.getenv("AISB_SMTP_SSL", "").strip().lower() in ("1", "true", "yes") or smtp_port == 465

    msg = EmailMessage()
    msg["Subject"] = f"[AI-Sync Feedback] {record['event_type']} ({record['page']})"
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(
        "\n".join(
            [
                f"Time (UTC): {record['ts']}",
                f"Event:      {record['event_type']}",
                f"Page:       {record['page']}",
                f"Target:     {record['target']}",
                f"Choice:     {record['choice']}",
                f"Comment:    {record['comment']}",
            ]
        )
    )

    try:
        if use_ssl:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10) as server:
                if smtp_user and smtp_pass:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                server.ehlo()
                if server.has_extn("starttls"):
                    server.starttls()
                    server.ehlo()
                if smtp_user and smtp_pass:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
    except Exception:
        logger.exception("Failed to send feedback notification email to %s", to_addr)


class FeedbackPayload(BaseModel):
    event_type: Literal["feedback", "click", "poll"] = "feedback"
    page: str = Field(default="/", max_length=120)
    target: str = Field(default="", max_length=120)
    choice: str = Field(default="", max_length=120)
    comment: str = Field(default="", max_length=500)


@router.post("")
def submit_feedback(payload: FeedbackPayload, background_tasks: BackgroundTasks):
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event_type": payload.event_type,
        "page": payload.page.strip()[:120],
        "target": payload.target.strip()[:120],
        "choice": payload.choice.strip()[:120],
        "comment": payload.comment.strip()[:500],
    }
    log_path = get_feedback_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    if _should_notify(record["event_type"]):
        background_tasks.add_task(_send_feedback_email, record)
    return {"ok": True}


@router.get("/summary")
def feedback_summary(limit: int = 20):
    log_path = get_feedback_log_path()
    if not log_path.exists():
        return {
            "total": 0,
            "by_event_type": {},
            "by_target": {},
            "by_choice": {},
            "recent_feedback": [],
        }

    by_event: Counter[str] = Counter()
    by_target: Counter[str] = Counter()
    by_choice: Counter[str] = Counter()
    recent: list[dict] = []
    total = 0

    with log_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            total += 1
            if row.get("event_type"):
                by_event[row["event_type"]] += 1
            if row.get("target"):
                by_target[row["target"]] += 1
            if row.get("choice"):
                by_choice[row["choice"]] += 1
            if row.get("event_type") in ("feedback", "poll") and (row.get("choice") or row.get("comment")):
                recent.append(row)

    safe_limit = max(1, min(limit, 100))
    return {
        "total": total,
        "by_event_type": dict(by_event),
        "by_target": dict(by_target),
        "by_choice": dict(by_choice),
        "recent_feedback": list(reversed(recent[-safe_limit:])),
    }
