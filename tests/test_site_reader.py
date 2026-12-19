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


class _Page:
    def __init__(self, html): self.html, self.markdown = html, site_reader.parse(html)[0]


def _firecrawl(monkeypatch, scrape):
    class App:
        def __init__(self, **k): pass
        def scrape(self, url, **k): return scrape(url)
    monkeypatch.setattr(researcher, "FIRECRAWL_API_KEY", "k")
    monkeypatch.setattr(researcher, "_firecrawl_spent", False)
    monkeypatch.setattr(researcher, "FirecrawlApp", App)
    monkeypatch.setattr(researcher, "_is_valid_email_domain", lambda e: True)
    monkeypatch.setattr("modules.email_finder.find_personal_email", lambda **k: None)


def test_firecrawl_goes_first_and_follows_the_contact_link(monkeypatch):
    seen = []
    pages = {"smile.in": HOME, "https://smile.in/contact-us": CONTACT}
    _firecrawl(monkeypatch, lambda u: seen.append(u) or _Page(pages[u]))
    monkeypatch.setattr(site_reader, "read", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    out = researcher.run({"company_name": "Smile Dental", "company_website": "smile.in"})
    assert seen == list(pages) and out["email"] == "asha@smile.in" and out["site_fact"]


def test_free_reader_takes_over_when_credits_run_out(monkeypatch):
    calls = []

    def broke(url):
        calls.append(url)
        raise RuntimeError("Payment Required: Insufficient credits to perform this request")

    _firecrawl(monkeypatch, broke)
    _serve(monkeypatch, {"https://smile.in": _Resp(HOME), "https://smile.in/contact-us": _Resp(CONTACT)})
    for _ in range(3):
        out = researcher.run({"company_name": "Smile Dental", "company_website": "smile.in"})
        assert out["email"] == "asha@smile.in" and out["website_text"]
    assert len(calls) == 1


def test_one_failed_page_does_not_turn_firecrawl_off(monkeypatch):
    calls = []

    def limited(url):
        calls.append(url)
        raise RuntimeError("Rate limit exceeded")

    _firecrawl(monkeypatch, limited)
    _serve(monkeypatch, {"https://smile.in": _Resp(HOME)})
    for _ in range(2):
        assert researcher.run({"company_name": "S", "company_website": "smile.in"})["website_text"]
    assert len(calls) == 2


def test_documents_never_cost_credits(monkeypatch):
    _firecrawl(monkeypatch, lambda u: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(site_reader, "read", lambda *a, **k: None)
    researcher.run({"company_name": "S", "company_website": "https://x.in/list.pdf"})
    assert not site_reader.is_page_url("https://x.in/list.PDF") and site_reader.is_page_url("smile.in")


def test_only_javascript_pages_are_rendered(monkeypatch):
    drawn = []
    monkeypatch.setattr(site_reader, "_render", lambda u: drawn.append(u) or (u, HOME if "contact" not in u else CONTACT))
    _serve(monkeypatch, {"https://plain.in": _Resp(HOME), "https://js.in": _Resp("<div id=root></div>")})
    assert site_reader.read("plain.in", render=True).readable and drawn == []
    assert not site_reader.read("js.in").readable and drawn == []
    assert site_reader.read("js.in", render=True).pages == 2 and len(drawn) == 2
    assert site_reader.read("gone.in", render=True) is None and len(drawn) == 2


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
