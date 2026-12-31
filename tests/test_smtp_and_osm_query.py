"""Domain-mailbox SMTP target + contact-only OSM query (2026-12-11)."""
import smtplib
import pytest
from modules import email_sender as es, osm_scraper as o


def test_gmail_default():
    assert es._smtp_target({"address": "a@gmail.com"}) == ("smtp.gmail.com", 587, "a@gmail.com")


def test_brevo_account_uses_its_login():
    acct = {"address": "s@x.in", "smtp_host": "SMTP-RELAY.BREVO.COM", "smtp_port": "587", "login": "u@brevo"}
    assert es._smtp_target(acct) == ("smtp-relay.brevo.com", 587, "u@brevo")


@pytest.mark.parametrize("acct", [{"address": "a@x", "smtp_host": "evil.example.com"},
                                  {"address": "a@x", "smtp_port": 465}])
def test_unknown_relay_or_port_refused(acct):
    with pytest.raises(smtplib.SMTPException):
        es._smtp_target(acct)


def test_osm_query_only_asks_for_contactable_elements():
    q = o._build_query("Jaipur, Rajasthan", o.OSM_NICHE_FILTERS[0][1])
    lines = [l for l in q.splitlines() if l.strip().startswith("nwr[")]
    assert lines and all(o._CONTACT_FILTER + "(area.a);" in l for l in lines)
    assert f"out center tags {o._MAX_PER_NICHE};" in q


def test_osm_mobile_tag_counts_as_phone():
    lead = o._to_lead({"tags": {"name": "Smile Dental", "amenity": "dentist", "mobile": "+91 98"}},
                      "Jaipur, Rajasthan", "dental")
    assert lead and lead["phone"] == "+91 98"


def test_follow_up_from_a_relay_account_goes_through_that_relay(monkeypatch):
    """The first email left through Brevo; the follow-up used to log in to Gmail with Brevo's key."""
    import json
    from modules import reply_handler as rh, sending_control
    seen = {}

    class FakeSMTP:
        def __init__(self, host, port, **k): seen["to"] = (host, port)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): seen["login"] = a
        def send_message(self, m): seen["from"] = m["From"]
    monkeypatch.setenv("GMAIL_ACCOUNTS", json.dumps([
        {"address": "s@x.in", "password": "key", "smtp_host": "smtp-relay.brevo.com", "login": "u@brevo"}]))
    monkeypatch.setattr(rh.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(sending_control, "is_paused", lambda: False)
    monkeypatch.setattr("modules.security_utils.AuditLog.append", lambda *a, **k: None, raising=False)
    assert rh._send_reply("dr@clinic.example", "hi", "Just checking this reached you, no worries.",
                          sender_account="s@x.in", kind="followup")
    assert seen == {"to": ("smtp-relay.brevo.com", 587), "login": ("u@brevo", "key"), "from": "s@x.in"}
