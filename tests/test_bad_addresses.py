from modules import researcher


def test_mailto_with_an_encoded_space_gives_a_clean_address(monkeypatch):
    monkeypatch.setattr(researcher, "_is_valid_email_domain", lambda e: True)
    html = '<a href="mailto:%20asha@clinic.example?subject=Hi">mail</a>'
    assert researcher.extract_emails_from_html(html) == ["asha@clinic.example"]


def test_template_filler_addresses_are_not_contacts(monkeypatch):
    monkeypatch.setattr(researcher, "_is_valid_email_domain", lambda e: True)
    text = "yourname@gmail.com user@domain.com asha@clinic.example"
    assert researcher.extract_email_from_text(text) == ["asha@clinic.example"]


def test_null_mx_means_the_domain_takes_no_mail(monkeypatch):
    class NullMX:
        exchange, preference = ".", 0
    monkeypatch.setattr(researcher, "_mx_cache", {})
    monkeypatch.setattr(researcher.dns.resolver, "resolve", lambda *a, **k: [NullMX()])
    assert researcher._is_valid_email_domain("asha@parked-clinic.com") is False


def _snov(monkeypatch, *emails, probe=False):
    from types import SimpleNamespace
    from modules import email_finder as ef
    monkeypatch.setattr(ef, "_snov_token_get", lambda: "t")
    monkeypatch.setattr(ef.requests, "get",
                        lambda *a, **k: SimpleNamespace(ok=True, json=lambda: {"emails": list(emails)}))
    monkeypatch.setattr(ef, "smtp_probe", lambda e, **k: probe)
    return ef._snov_lookup("clinic.example", None)


def test_snov_address_that_nobody_verified_is_not_used(monkeypatch):
    guess = {"email": "a@clinic.example", "type": "personal", "status": "notVerified"}
    checked = {"email": "b@clinic.example", "type": "prospect", "status": "verified"}
    assert _snov(monkeypatch, guess) is None
    assert _snov(monkeypatch, {"email": "c@clinic.example"}) is None
    assert _snov(monkeypatch, guess, checked) == "b@clinic.example"
    assert _snov(monkeypatch, guess, probe=True) == "a@clinic.example"
