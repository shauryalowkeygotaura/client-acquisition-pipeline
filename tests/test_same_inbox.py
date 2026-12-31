"""One inbox gets one first email, however many sheet rows carry the address."""

import pytest

import pipeline
from tests.test_send_deferred import lead, world  # noqa: F401  (fixture)

SHARED = "asha.demo@gmail.com"


def test_two_queued_branches_sharing_an_inbox_get_one_email(world):
    world["leads"] = [lead("north", "8", email=SHARED), lead("south", "6", email=SHARED.upper())]
    assert pipeline.send_deferred() == 1
    assert world["sent"] == ["north"]


@pytest.mark.parametrize("past", [
    {"email_sent": "TRUE", "sent_at": "2026-12-01T05:00:00+00:00"},
    {"opted_out": "yes"},
    {"status": "bounced"},
    {"conversation_stage": "dead"},
])
def test_an_inbox_already_used_under_another_name_is_left_alone(world, past):
    world["leads"] = [lead("old", **{"status": "sent", "email": SHARED, **past}), lead("new", email=SHARED)]
    assert pipeline.send_deferred() == 0
    assert world["fields"]["new"]["status"] == "duplicate_email"


@pytest.fixture
def scrape(monkeypatch):
    """pipeline.run() with every outside call faked. Two clinics, one inbox."""
    sent = []
    jobs = [{"company_name": f"{n} Dental Clinic", "slug": n, "location": "Pune", "phone": "",
             "company_website": f"https://{n}.example", "domain": f"{n}.example"} for n in ("north", "south")]
    monkeypatch.setattr(pipeline, "LEAD_SOURCE", "osm")
    monkeypatch.setattr(pipeline, "CITIES", ["Pune"])
    monkeypatch.setattr(pipeline, "_in_send_window", lambda loc: True)
    monkeypatch.setattr(pipeline.osm_scraper, "run", lambda city: jobs)
    monkeypatch.setattr(pipeline.tapline_scraper, "run", lambda city: [])
    monkeypatch.setattr(pipeline.tapline_scraper, "enabled", lambda: False)
    monkeypatch.setattr(pipeline.researcher, "run", lambda j: {**j, "email": SHARED})
    monkeypatch.setattr(pipeline.enricher, "run", lambda d: {**d, "niche": "dental"})
    monkeypatch.setattr(pipeline.scorer, "run", lambda d: {**d, "lead_score": 5})
    monkeypatch.setattr(pipeline.personalizer, "run", lambda d: d)
    monkeypatch.setattr(pipeline.generator, "run", lambda d: {**d, "email_subject": "s", "email_body": "b"})
    monkeypatch.setattr(pipeline.sheets_writer, "save", lambda d, e: True)
    for name in ("mark_sent", "update_field", "log_error"):
        monkeypatch.setattr(pipeline.sheets_writer, name, lambda *a, **k: None)
    monkeypatch.setattr(pipeline.audit, "append", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.learning, "load", lambda: {})
    monkeypatch.setattr(pipeline.learning, "run", lambda: None)
    for name in ("write", "write_leads", "write_desk"):
        monkeypatch.setattr(pipeline.run_metrics, name, lambda *a, **k: None)
    from modules import linkedin_daily, people_daily
    monkeypatch.setattr(linkedin_daily, "queue", lambda: 0)
    monkeypatch.setattr(people_daily, "queue", lambda: 0)
    monkeypatch.setattr(pipeline.email_sender, "send",
                        lambda d: sent.append(d["slug"]) or (True, "<id>", "me"))
    return sent


def test_scrape_run_emails_a_shared_inbox_once(scrape, monkeypatch):
    monkeypatch.setattr(pipeline.sheets_writer, "get_all_leads", lambda: [])
    pipeline.run()
    assert scrape == ["north"]


def test_scrape_run_skips_an_inbox_that_opted_out(scrape, monkeypatch):
    monkeypatch.setattr(pipeline.sheets_writer, "get_all_leads",
                        lambda: [{"slug": "old", "domain": "", "email": SHARED, "opted_out": "yes"}])
    pipeline.run()
    assert scrape == []
