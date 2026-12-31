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
