"""What the reply job reads from the inbox, and what it does when it cannot read it."""
import json
from email.message import EmailMessage

import pytest

import pipeline
from modules import reply_handler as rh


def mail(sender="asha@clinic.example", subject="Re: school project", body="Sounds good", **headers):
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"] = sender, subject, "Thu, 31 Dec 2026 10:00:00 +0530"
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return m


@pytest.fixture
def boxes(monkeypatch):
    """{address: [EmailMessage] or None for a login that fails}"""
    state = {"me@gmail.example": []}

    class FakeIMAP:
        def __init__(self, *a): pass
        def login(self, user, pw):
            self.msgs = state[user]
            if self.msgs is None:
                raise rh.imaplib.IMAP4.error("AUTHENTICATIONFAILED")
        def select(self, *a): pass
        def search(self, *a): return "OK", [b" ".join(str(i).encode() for i in range(len(self.msgs)))]
        def fetch(self, mid, _): return "OK", [(b"", self.msgs[int(mid)].as_bytes())]
        def logout(self): pass

    monkeypatch.setattr(rh.imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(rh, "GMAIL_ADDRESS", "me@gmail.example")
    monkeypatch.setattr(rh, "GMAIL_APP_PASSWORD", "pw")
    monkeypatch.delenv("GMAIL_ACCOUNTS", raising=False)
    return state


@pytest.fixture
def desk(monkeypatch):
    """The sheet and Shaurya's handoff notices, faked."""
    state = {"leads": [], "notices": [], "updates": {}}
    put = lambda slug, **f: state["updates"].setdefault(slug, {}).update(f)
    monkeypatch.setattr(rh.sheets_writer, "get_all_leads", lambda: state["leads"])
    monkeypatch.setattr(rh.sheets_writer, "update_field", lambda s, f, v: put(s, **{f: v}))
    monkeypatch.setattr(rh.sheets_writer, "update_reply",
                        lambda s, r, c, o="": put(s, reply_status=r, conversation_stage=c))
    monkeypatch.setattr(rh, "_classify_reply", lambda t: {"category": "neutral"})
    monkeypatch.setattr(rh, "_generate_response", lambda *a, **k: "draft")
    monkeypatch.setattr(rh, "_notify_handoff", lambda lead, msg, *a, **k: state["notices"].append(msg))
    return state


def lead(**kw):
    return {"slug": "asha", "company_name": "Asha Dental Clinic", "email": "asha@clinic.example",
            "conversation_stage": "initial", "opted_out": "no", "email_sent": "TRUE",
            "message_id": "<first@mail.example>", **kw}


# ── an unread inbox must not look like an empty one ──────────────────────────
def test_no_follow_ups_go_out_when_the_inbox_could_not_be_read(boxes, desk, monkeypatch):
    boxes["me@gmail.example"] = None
    calls, written = [], {}
    monkeypatch.setattr(rh, "send_follow_ups", lambda **k: calls.append(1) or 0)
    monkeypatch.setattr(pipeline.whatsapp, "process_whatsapp_replies", lambda **k: 0)
    monkeypatch.setattr(pipeline.run_metrics, "write", lambda **k: written.update(k))
    monkeypatch.setattr(pipeline.run_metrics, "write_desk", lambda: None)
    pipeline.run_reply_handler()
    assert calls == [] and written["status"] == "error"


def test_replies_to_every_sending_account_are_read(boxes, desk, monkeypatch):
    boxes["second@gmail.example"] = [mail()]
    monkeypatch.setenv("GMAIL_ACCOUNTS", json.dumps([
        {"address": "me@gmail.example", "password": "a"},
        {"address": "second@gmail.example", "password": "b"},
        {"address": "me@own-domain.example", "password": "c", "smtp_host": "smtp-relay.brevo.com"}]))
    desk["leads"] = [lead()]
    assert rh.run()["handoffs"] == 1
