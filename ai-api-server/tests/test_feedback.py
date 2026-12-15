"""Tests for /api/feedback demand validation hook and ACL boundaries."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_feedback_submit_and_summary(tmp_path, monkeypatch):
    log_file = tmp_path / "feedback.jsonl"
    monkeypatch.setenv("AISB_FEEDBACK_LOG_PATH", str(log_file))
    monkeypatch.setenv("AISB_API_ACL_ENABLED", "false")

    client = TestClient(app)

    r1 = client.post(
        "/api/feedback",
        json={"event_type": "click", "page": "/", "target": "open_erp_demo"},
    )
    assert r1.status_code == 200
    assert r1.json() == {"ok": True}

    r2 = client.post(
        "/api/feedback",
        json={
            "event_type": "feedback",
            "page": "/",
            "target": "landing_feedback_form",
            "choice": "閉域網・ローカルLLM対応が必要",
            "comment": "オンプレOllama連携を試したい",
        },
    )
    assert r2.status_code == 200

    summary = client.get("/api/feedback/summary")
    assert summary.status_code == 200
    data = summary.json()
    assert data["total"] == 2
    assert data["by_event_type"] == {"click": 1, "feedback": 1}
    assert data["by_target"]["open_erp_demo"] == 1
    assert data["by_choice"]["閉域網・ローカルLLM対応が必要"] == 1
    assert len(data["recent_feedback"]) == 1
    assert data["recent_feedback"][0]["comment"] == "オンプレOllama連携を試したい"


def test_feedback_acl_allows_anonymous_post_but_protects_summary(tmp_path, monkeypatch):
    log_file = tmp_path / "feedback_acl.jsonl"
    monkeypatch.setenv("AISB_FEEDBACK_LOG_PATH", str(log_file))
    monkeypatch.setenv("AISB_API_ACL_ENABLED", "true")
    monkeypatch.setenv("AISB_API_ACL_MODE", "trusted_header")

    client = TestClient(app)

    # 匿名でのフィードバック投稿は許可される
    post_res = client.post(
        "/api/feedback",
        json={"event_type": "click", "page": "/", "target": "arch_banner"},
    )
    assert post_res.status_code == 200

    # 集計閲覧は匿名不可 (401)
    anon_summary = client.get("/api/feedback/summary")
    assert anon_summary.status_code == 401

    # 一般ロール(sales)は不可 (403)
    sales_summary = client.get(
        "/api/feedback/summary",
        headers={"X-AISB-User": "u1", "X-AISB-Roles": "sales"},
    )
    assert sales_summary.status_code == 403

    # admin は閲覧可能 (200)
    admin_summary = client.get(
        "/api/feedback/summary",
        headers={"X-AISB-User": "admin1", "X-AISB-Roles": "admin"},
    )
    assert admin_summary.status_code == 200
    assert admin_summary.json()["total"] == 1


def test_feedback_sends_email_when_smtp_configured(tmp_path, monkeypatch):
    log_file = tmp_path / "feedback_mail.jsonl"
    monkeypatch.setenv("AISB_FEEDBACK_LOG_PATH", str(log_file))
    monkeypatch.setenv("AISB_API_ACL_ENABLED", "false")
    monkeypatch.setenv("AISB_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("AISB_SMTP_PORT", "587")
    monkeypatch.setenv("AISB_SMTP_USER", "bot@example.com")
    monkeypatch.setenv("AISB_SMTP_PASS", "secret")

    sent_messages = []

    class DummySMTP:
        def __init__(self, host, port, timeout=10):
            self.host = host
            self.port = port
            self.logged_in = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def ehlo(self):
            pass

        def has_extn(self, name):
            return name == "starttls"

        def starttls(self):
            pass

        def login(self, user, password):
            self.logged_in = (user == "bot@example.com" and password == "secret")

        def send_message(self, msg):
            sent_messages.append(msg)

    import app.routers.feedback as feedback_mod

    monkeypatch.setattr(feedback_mod.smtplib, "SMTP", DummySMTP)

    client = TestClient(app)

    # click 事件默认不发邮件
    r_click = client.post(
        "/api/feedback",
        json={"event_type": "click", "page": "/", "target": "cta"},
    )
    assert r_click.status_code == 200
    assert len(sent_messages) == 0

    # feedback 事件触发发邮件，默认收件人 oneriang@gmail.com
    r_fb = client.post(
        "/api/feedback",
        json={
            "event_type": "feedback",
            "page": "/",
            "target": "landing_feedback_form",
            "choice": "導入を検討したい",
            "comment": "テスト送信",
        },
    )
    assert r_fb.status_code == 200
    assert len(sent_messages) == 1
    assert sent_messages[0]["To"] == "oneriang@gmail.com"
    assert "導入を検討したい" in sent_messages[0].get_content()
    assert "テスト送信" in sent_messages[0].get_content()
