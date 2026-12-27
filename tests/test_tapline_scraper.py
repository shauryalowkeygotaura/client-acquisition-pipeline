from datetime import date, timedelta

import pytest

from modules import researcher
from modules import tapline_scraper as t

ITEM = {
    "name": "Bright Smile Dental", "address": "1 MG Road, Delhi", "rating": 4.8, "review_count": 120,
    "url": "https://maps.google.com/?cid=1", "categories": ["Dental clinic"], "is_operating_business": True,
    "website": {"url": "https://brightsmile.in/", "domain": "brightsmile.in"},
    "phone": {"e164": "+919310000000", "number": "093100 00000"},
    "contacts": {"emails": ["info@brightsmile.in", "drmehta@brightsmile.in"],
                 "social_profiles": {"instagram": ["https://www.instagram.com/brightsmile/"]}},
}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setenv("TAPLINE_API_KEY", "k")
    monkeypatch.delenv("TAPLINE_RUN_CREDITS", raising=False)
    monkeypatch.setattr(t, "spent", 0)
    monkeypatch.setattr(t, "_stopped", "")
    monkeypatch.setattr(t, "EXPIRES", date.today() + timedelta(days=1))


class Reply:
    def __init__(self, status=200, body=None, cost="172"):
        self.status_code, self._body, self.headers = status, body, {"x-credits-charged": cost}

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


def test_lead_shape_and_shared_mailbox_is_skipped():
    lead = t._to_lead(ITEM, "Delhi, Delhi", "dental")
    assert lead["phone"] == "+919310000000" and lead["source"] == "tapline"
    assert lead["email"] == "drmehta@brightsmile.in"
    assert lead["instagram_handle"] == "brightsmile"


def test_sparse_item_does_not_crash():
    assert t._to_lead({"name": "Solo Dental", "website": None, "phone": None, "contacts": None,
                       "categories": []}, "Delhi, Delhi", "dental")["phone"] == ""
    assert t._to_lead({"name": None}, "x", "y") is None


def test_off_without_key_or_after_expiry(monkeypatch):
    monkeypatch.setattr(t.requests, "get", lambda *a, **k: pytest.fail("must not call"))
    monkeypatch.setattr(t, "EXPIRES", date(2020, 1, 1))
    assert all(t.run(c) == [] for c in t.CITIES)
    monkeypatch.setattr(t, "EXPIRES", date.max)
    monkeypatch.delenv("TAPLINE_API_KEY")
    assert t.run(t.CITIES[0]) == []


def test_run_stays_inside_the_budget(monkeypatch):
    calls = []
    monkeypatch.setattr(t.requests, "get", lambda *a, **k: calls.append(1) or Reply(body={"results": [ITEM]}))
    assert sum(len(t.run(c)) for c in t.CITIES) >= 1
    assert len(calls) == t._budget() // t.PAGE_COST and t.spent <= t._budget()


@pytest.mark.parametrize("status", [401, 402, 403, 429])
def test_auth_or_credit_error_stops_the_run(monkeypatch, status):
    calls = []
    monkeypatch.setattr(t.requests, "get", lambda *a, **k: calls.append(1) or Reply(status, {}, "0"))
    assert all(t.run(c) == [] for c in t.CITIES) and len(calls) == 1


def test_bad_json_is_empty_not_a_crash(monkeypatch):
    monkeypatch.setattr(t.requests, "get", lambda *a, **k: Reply())
    assert all(t.run(c) == [] for c in t.CITIES)


def test_weekday_runs_cover_every_pair_once():
    day, seen = date(2026, 12, 28), []
    while len(seen) < len(t.CITIES) * len(t.QUERIES):
        if day.weekday() < 5:
            seen += t.plan(day)
        day += timedelta(days=1)
    assert len(set(seen)) == len(t.CITIES) * len(t.QUERIES)


def test_known_contact_details_survive_a_silent_website(monkeypatch):
    monkeypatch.setattr(researcher, "find_company_website", lambda *a, **k: None)
    monkeypatch.setattr(researcher, "find_linkedin_url", lambda *a, **k: None)
    monkeypatch.setattr(researcher, "_is_valid_email_domain", lambda e: True)
    job = {"company_name": "X Dental", "phone": "+91931", "email": "dr@x.in", "job_description_text": ""}
    out = researcher.run(job)
    assert out["phone"] == "+91931" and out["email"] == "dr@x.in"
    assert researcher.run({**job, "email": "info@x.in"})["email"] is None
