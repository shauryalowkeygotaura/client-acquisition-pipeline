"""Tests for modules.analytics."""

import pytest

from modules import analytics


def test_safe_div():
    assert analytics._safe_div(3, 4) == pytest.approx(0.75)
    assert analytics._safe_div(5, 0) == 0.0
    assert analytics._safe_div(0, 0) == 0.0


def test_run_aggregates_ranks_and_persists(monkeypatch):
    leads = [
        # Unsent leads must be ignored completely
        {
            "niche": "dental",
            "email_sent": "FALSE",
            "linkedin_sent": "FALSE",
            "reply_status": "positive",
            "booked_call": "yes",
            "closed_client": "yes",
        },
        # dental: 2 sent (1 email, 1 linkedin), 1 reply, 1 booked, 1 closed -> booked_call_rate = 0.5
        {
            "niche": "dental",
            "email_sent": "TRUE",
            "linkedin_sent": "FALSE",
            "reply_status": "Interested",
            "booked_call": "YES",
            "closed_client": "Yes",
        },
        {
            "niche": "dental",
            "email_sent": "FALSE",
            "linkedin_sent": "TRUE",
            "reply_status": "no_reply",
            "booked_call": "no",
            "closed_client": "",
        },
        # school: 1 sent, 1 reply, 1 booked, 0 closed -> booked_call_rate = 1.0 (ranks first)
        {
            "niche": "school",
            "email_sent": "TRUE",
            "reply_status": "replied",
            "booked_call": "yes",
            "closed_client": "no",
        },
        # missing niche defaults to "unknown"; "none" reply_status is not counted
        {
            "niche": "",
            "email_sent": "TRUE",
            "reply_status": "NONE",
            "booked_call": "",
            "closed_client": "",
        },
    ]

    persisted = []
    monkeypatch.setattr(analytics.sheets_writer, "get_all_leads", lambda: leads)
    monkeypatch.setattr(
        analytics.sheets_writer,
        "upsert_niche_analytics",
        lambda rows: persisted.append(rows),
    )

    rows = analytics.run()

    assert [r["niche"] for r in rows] == ["school", "dental", "unknown"]
    assert persisted == [rows]

    school, dental, unknown = rows
    assert school["total_sent"] == 1
    assert school["total_replies"] == 1
    assert school["total_booked_calls"] == 1
    assert school["total_clients"] == 0
    assert school["reply_rate"] == pytest.approx(1.0)
    assert school["booked_call_rate"] == pytest.approx(1.0)
    assert school["conversion_rate"] == pytest.approx(0.0)

    assert dental["total_sent"] == 2
    assert dental["total_replies"] == 1
    assert dental["total_booked_calls"] == 1
    assert dental["total_clients"] == 1
    assert dental["reply_rate"] == pytest.approx(0.5)
    assert dental["booked_call_rate"] == pytest.approx(0.5)
    assert dental["conversion_rate"] == pytest.approx(0.5)

    assert unknown["total_sent"] == 1
    assert unknown["total_replies"] == 0
    assert unknown["total_booked_calls"] == 0
    assert unknown["total_clients"] == 0


def test_run_returns_empty_on_read_failure(monkeypatch):
    def boom():
        raise RuntimeError("sheet unavailable")

    upsert_called = False

    def fake_upsert(_rows):
        nonlocal upsert_called
        upsert_called = True

    monkeypatch.setattr(analytics.sheets_writer, "get_all_leads", boom)
    monkeypatch.setattr(analytics.sheets_writer, "upsert_niche_analytics", fake_upsert)

    assert analytics.run() == []
    assert upsert_called is False


def test_run_returns_rows_even_if_upsert_fails(monkeypatch):
    leads = [{"niche": "physio", "email_sent": "TRUE", "booked_call": "yes"}]

    def fail_upsert(_rows):
        raise RuntimeError("write quota exceeded")

    monkeypatch.setattr(analytics.sheets_writer, "get_all_leads", lambda: leads)
    monkeypatch.setattr(analytics.sheets_writer, "upsert_niche_analytics", fail_upsert)

    rows = analytics.run()
    assert len(rows) == 1
    assert rows[0]["niche"] == "physio"
    assert rows[0]["booked_call_rate"] == pytest.approx(1.0)


def test_top_and_bottom_niches_respect_min_sent(monkeypatch):
    sample_rows = [
        {"niche": "dental", "total_sent": 10, "booked_call_rate": 0.4},
        {"niche": "school", "total_sent": 8, "booked_call_rate": 0.3},
        {"niche": "physio", "total_sent": 6, "booked_call_rate": 0.2},
        {"niche": "optometry", "total_sent": 5, "booked_call_rate": 0.1},
        {"niche": "tiny_niche", "total_sent": 2, "booked_call_rate": 0.0},
    ]
    monkeypatch.setattr(analytics, "run", lambda: sample_rows)

    assert analytics.top_niches(min_sent=5) == ["dental", "school", "physio", "optometry"]
    assert analytics.bottom_niches(min_sent=5) == ["physio", "optometry"]


def test_bottom_niches_empty_and_single_qualified(monkeypatch):
    monkeypatch.setattr(
        analytics,
        "run",
        lambda: [{"niche": "dental", "total_sent": 2, "booked_call_rate": 0.5}],
    )
    assert analytics.bottom_niches(min_sent=5) == []

    monkeypatch.setattr(
        analytics,
        "run",
        lambda: [{"niche": "dental", "total_sent": 5, "booked_call_rate": 0.5}],
    )
    assert analytics.bottom_niches(min_sent=5) == ["dental"]
