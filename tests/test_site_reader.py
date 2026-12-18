from modules import personalizer, researcher, site_reader, site_signals


class _Resp:
    def __init__(self, body="", status=200, ctype="text/html; charset=utf-8", location=None):
        self.status_code, self._body = status, body.encode()
        self.headers = {"Content-Type": ctype}
        self.encoding = "utf-8"
        self.is_redirect = location is not None
        if location:
            self.headers["Location"] = location

    def __enter__(self): return self
    def __exit__(self, *a): return False
    def iter_content(self, n): yield self._body


def _serve(monkeypatch, pages, seen=None):
    def get(url, **kw):
        if seen is not None:
            seen.append(url)
        return pages.get(url) or _Resp(status=404)
    monkeypatch.setattr(site_reader.requests, "get", get)
    monkeypatch.setattr(site_reader, "is_public_url", lambda u: "169.254" not in u)


FILLER = "We treat families with care and patience. " * 15
HOME = f'<script>var x="3pm to 9pm"</script><p>{FILLER}</p><a href="/contact-us">Find us</a>'
CONTACT = '<p>Mon - Sat: 10:00 AM - 2:00 PM, 5:00 PM - 8:00 PM</p><a href="mailto:asha@smile.in">Mail</a>'


def test_reads_home_and_contact_page(monkeypatch):
    _serve(monkeypatch, {"https://smile.in": _Resp(HOME), "https://smile.in/contact-us": _Resp(CONTACT)})
    site = site_reader.read("smile.in")
    assert site.pages == 2 and site.readable
    assert "var x" not in site.text and "asha@smile.in" in site.html


def test_redirect_to_a_private_address_is_never_fetched(monkeypatch):
    seen = []
    _serve(monkeypatch, {"https://evil.in": _Resp(location="http://169.254.169.254/latest")}, seen)
    assert site_reader.read("https://evil.in") is None
    assert not any("169.254" in u for u in seen)


def test_private_and_odd_urls_are_refused():
    for url in ("http://127.0.0.1/", "http://10.0.0.5/", "http://[::1]/", "file:///etc/passwd",
                "http://127.0.0.1:8080/"):
        assert not site_reader.is_public_url(url)


def test_bot_challenge_is_not_a_page(monkeypatch):
    _serve(monkeypatch, {"https://x.in": _Resp("<title>Just a moment...</title>" + FILLER)})
    assert site_reader.read("https://x.in") is None


def test_split_hours_states_only_what_is_listed():
    fact = site_signals.best_fact("Mon - Sat: 10:00 AM - 2:00 PM, 5:00 PM - 8:00 PM")
    assert fact == ("Their website lists 10am to 2pm and 5pm to 8pm, "
                    "with no hours listed between 2pm and 5pm.")
    assert "closed" not in fact


def test_hours_that_are_ambiguous_give_no_fact():
    assert site_signals.best_fact("Open Mon 10am to 6pm. Branch two open Tue 9am to 8pm.") == ""
    assert site_signals.best_fact("Evening open 3pm to 8pm") == ""
    assert site_signals.best_fact("Our camp ran from 10am to 5pm in the city park") == ""
    assert site_signals.best_fact("") == ""


def test_sunday_hours_do_not_hide_weekday_hours():
    assert "10am to 8pm" in site_signals.best_fact("Mon to Sat 10am to 8pm. Sunday: 10am to 1pm")


def test_hiring_the_front_desk_beats_hours():
    assert "hiring" in site_signals.best_fact("We are hiring a receptionist. Open Mon 10am to 8pm")


def test_research_never_touches_firecrawl_when_the_site_reads(monkeypatch):
    _serve(monkeypatch, {"https://smile.in": _Resp(HOME), "https://smile.in/contact-us": _Resp(CONTACT)})
    monkeypatch.setattr(researcher, "FIRECRAWL_API_KEY", "k")
    monkeypatch.setattr(researcher, "FirecrawlApp", lambda **k: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(researcher, "_is_valid_email_domain", lambda e: True)
    out = researcher.run({"company_name": "Smile Dental", "company_website": "smile.in"})
    assert out["email"] == "asha@smile.in" and "split" not in out["site_fact"] and out["site_fact"]


def test_firecrawl_is_asked_once_after_credits_run_out(monkeypatch):
    calls = []

    class Broke:
        def __init__(self, **k): pass
        def scrape(self, *a, **k):
            calls.append(1)
            raise RuntimeError("Payment Required: Insufficient credits to perform this request")

    monkeypatch.setattr(site_reader, "read", lambda w: None)
    monkeypatch.setattr(researcher, "FIRECRAWL_API_KEY", "k")
    monkeypatch.setattr(researcher, "_firecrawl_spent", False)
    monkeypatch.setattr(researcher, "FirecrawlApp", Broke)
    monkeypatch.setattr("modules.email_finder.find_personal_email", lambda **k: None)
    for _ in range(3):
        researcher.run({"company_name": "A", "company_website": "a.in"})
    assert len(calls) == 1


def test_site_fact_is_the_fallback_hook_only(monkeypatch):
    lead = {"company_name": "A", "site_fact": "Their website lists X."}
    monkeypatch.setattr(personalizer, "_search_company_news", lambda *a: "")
    monkeypatch.setattr(personalizer, "_extract_hooks", lambda *a: {"person_hook": "", "company_hook": ""})
    assert personalizer.run(lead)["company_hook"] == "Their website lists X."
    monkeypatch.setattr(personalizer, "_extract_hooks", lambda *a: {"person_hook": "P", "company_hook": ""})
    assert personalizer.run(lead)["company_hook"] == ""


LINE = "Your website lists 10am to 2pm and 5pm to 8pm, with no hours listed between 2pm and 5pm."


def test_model_never_gets_to_reword_their_hours():
    from modules import generator
    head = ("I'm Shaurya, a student at DPS RKP.\n\nYou close at 2pm daily.\n"
            "Nobody tells you about missed calls.\nI built a voice agent that picks up.")
    out = generator.pin_site_line(head, LINE)
    assert "2pm daily" not in out and out.count("2pm") == LINE.count("2pm")
    assert out.index("student") < out.index(LINE) < out.index("missed calls")
    assert generator.pin_site_line(head, "") == head
    assert generator.pin_site_line("It answers the phone.", LINE).startswith(LINE)


def test_opener_speaks_to_the_clinic():
    assert site_signals.as_opener("Their website says they are hiring for the front desk.") == (
        "Your website says you are hiring for the front desk.")
    assert site_signals.as_opener("") == ""


def test_short_name_keeps_the_distinctive_word_after_the():
    from modules.names import short_name
    assert short_name("The Dental White Clinic") == "The Dental White"
    assert short_name("Citadel Dental clinic-an oral cancer centre") == "Citadel Dental"
