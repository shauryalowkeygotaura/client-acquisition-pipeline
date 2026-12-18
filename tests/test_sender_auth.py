import pytest

from modules import email_sender, sender_auth

GOOD = {
    "clinicmail.in": ["v=spf1 include:spf.brevo.com ~all"],
    "_dmarc.clinicmail.in": ["v=DMARC1; p=none; rua=mailto:x@clinicmail.in"],
    "brevo1._domainkey.clinicmail.in": ["k=rsa; p=MIGfMA0GCSq"],
}


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    zone = {}
    monkeypatch.setattr(sender_auth, "_txt", lambda name: zone.get(name, []))
    monkeypatch.setattr(sender_auth, "_cache", {})
    return zone


def test_gmail_needs_nothing(dns):
    assert sender_auth.problems("me@gmail.com") == []


def test_fully_set_up_domain_passes(dns):
    dns.update(GOOD)
    assert sender_auth.problems("s@clinicmail.in", "smtp-relay.brevo.com") == []


@pytest.mark.parametrize("missing, why", [
    ("clinicmail.in", "SPF"), ("_dmarc.clinicmail.in", "DMARC"), ("brevo1._domainkey.clinicmail.in", "DKIM")])
def test_each_missing_record_is_named(dns, missing, why):
    dns.update({k: v for k, v in GOOD.items() if k != missing})
    found = sender_auth.problems("s@clinicmail.in", "smtp-relay.brevo.com")
    assert len(found) == 1 and why in found[0]


def test_two_spf_records_fail(dns):
    dns.update(GOOD)
    dns["clinicmail.in"] = ["v=spf1 include:a ~all", "v=spf1 include:b ~all"]
    assert "SPF" in sender_auth.problems("s@clinicmail.in", "smtp-relay.brevo.com")[0]


def test_revoked_dkim_key_fails(dns):
    dns.update(GOOD)
    dns["brevo1._domainkey.clinicmail.in"] = ["k=rsa; p="]
    assert "DKIM" in sender_auth.problems("s@clinicmail.in", "smtp-relay.brevo.com")[0]


def test_unknown_relay_must_name_its_selector(dns):
    dns.update(GOOD)
    assert "dkim_selector" in sender_auth.problems("s@clinicmail.in", "smtp.gmail.com".replace("gmail", "x"))[0]
    assert sender_auth.problems("s@clinicmail.in", "", "brevo1") == []


def test_picker_never_chooses_an_unauthenticated_domain(dns, monkeypatch):
    monkeypatch.setattr(email_sender, "_send_counts", {})
    bad = {"address": "s@clinicmail.in", "password": "p", "smtp_host": "smtp-relay.brevo.com"}
    good = {"address": "me@gmail.com", "password": "p"}
    monkeypatch.setattr("modules.sender_warmup.daily_cap_for", lambda a: 50)
    assert email_sender._pick_account([bad, good]) is good
    assert email_sender._pick_account([bad]) is None
