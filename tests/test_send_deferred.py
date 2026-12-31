from datetime import datetime, timedelta, timezone

import pytest

import pipeline


def lead(slug, score="5", **kw):
    return {"slug": slug, "company_name": f"{slug} Dental Clinic", "email": f"dr@{slug}.in", "niche": "dental",
            "status": pipeline.AWAITING_WINDOW, "lead_score": score, "email_sent": "FALSE",
            "opted_out": "no", "location": "Pune", **kw}


@pytest.fixture
def world(monkeypatch):
    state = {"leads": [], "sent": [], "fields": {}, "open": True, "ok": True}
    monkeypatch.setattr(pipeline.sheets_writer, "get_all_leads", lambda: state["leads"])
    monkeypatch.setattr(pipeline.sheets_writer, "update_fields",
                        lambda s, f: state["fields"].setdefault(s, {}).update(f))
    monkeypatch.setattr(pipeline.audit, "append", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_in_send_window", lambda loc: state["open"])
    monkeypatch.setattr(pipeline, "SEND_DAILY_MAX", 3)
    monkeypatch.setattr("modules.sending_control.is_paused", lambda: False)  # the repo's own flag is set

    def send(data):
        state["sent"].append(data["slug"])
        return (True, "<id>", "me") if state["ok"] else (False, "", "")
    monkeypatch.setattr(pipeline.email_sender, "send", send)
    return state


def test_sends_best_scores_first_and_marks_them(world):
    world["leads"] = [lead("a", "4"), lead("b", "8"), lead("c", "6")]
    assert pipeline.send_deferred() == 3
    assert world["sent"] == ["b", "c", "a"]
    assert world["fields"]["b"]["email_sent"] == "TRUE" and world["fields"]["b"]["status"] == "sent"


def test_daily_cap_counts_emails_already_sent_today(world):
    now = datetime.now(timezone.utc)
    done = {"email_sent": "TRUE", "status": "sent"}
    world["leads"] = [lead("old", **done, sent_at=(now - timedelta(days=3)).isoformat()),
                      lead("x", **done, sent_at=now.isoformat()),
                      lead("y", **done, sent_at=now.isoformat()),
                      lead("a"), lead("b")]
    assert pipeline.send_deferred() == 1


def test_nothing_goes_out_outside_office_hours(world):
    world["leads"], world["open"] = [lead("a")], False
    assert pipeline.send_deferred() == 0 and world["sent"] == []


def test_skips_opted_out_sent_emailless_and_unqueued(world):
    world["leads"] = [lead("a", opted_out="yes"), lead("b", email_sent="TRUE", sent_at=""),
                      lead("c", email=""), lead("d", status="")]
    assert pipeline.send_deferred() == 0 and world["sent"] == []


def test_off_target_is_retired_not_sent(world):
    world["leads"] = [lead("a", company_name="City Medical College")]
    assert pipeline.send_deferred() == 0
    assert world["sent"] == [] and world["fields"]["a"]["status"] == "off_target"


def test_a_failed_send_stays_queued(world):
    world["leads"], world["ok"] = [lead("a")], False
    assert pipeline.send_deferred() == 0
    assert world["fields"].get("a", {}).get("status", pipeline.AWAITING_WINDOW) == pipeline.AWAITING_WINDOW


@pytest.mark.parametrize("sender", ["send_deferred", "send_checked"])
def test_a_lost_sent_mark_does_not_email_the_clinic_again(world, monkeypatch, sender):
    """The sheet refuses the write after the email has left; the next hourly run must not repeat it."""
    monkeypatch.setattr(pipeline.generator, "run", lambda d: d)
    row = lead("a") if sender == "send_deferred" else lead(
        "a", status=pipeline.AWAITING_CHECK, call_check_at="2026-12-19T15:10:00+00:00")
    world["leads"] = [row]

    def write(slug, fields):
        if "email_sent" in fields:
            raise RuntimeError("Sheets API 503")
        row.update(fields)
    monkeypatch.setattr(pipeline.sheets_writer, "update_fields", write)
    for _ in range(2):
        try:
            getattr(pipeline, sender)()
        except RuntimeError:
            pass
    assert world["sent"] == ["a"]


# ── after-hours call check (send_checked + the hold release) ────────────────
def checked(slug, **kw):
    return lead(slug, status=pipeline.AWAITING_CHECK, call_check_at="2026-12-19T15:10:00+00:00",
                call_check="I called them at 8:40pm. It rang out.", **kw)


@pytest.fixture
def no_llm(monkeypatch):
    monkeypatch.setattr(pipeline.generator, "run", lambda d: {**d, "email_subject": "s", "email_body": "b"})


def test_checked_leads_respect_the_daily_cap(world, no_llm):
    now = datetime.now(timezone.utc).isoformat()
    done = {"email_sent": "TRUE", "status": "sent", "sent_at": now}
    world["leads"] = [lead("x", **done), lead("y", **done), checked("a"), checked("b")]
    assert pipeline.send_checked() == 1


def test_unchecked_holds_are_not_sent_by_send_checked(world, no_llm):
    world["leads"] = [lead("a", status=pipeline.AWAITING_CHECK)]
    assert pipeline.send_checked() == 0 and world["sent"] == []


def test_holds_stay_held_while_call_check_is_on(world, monkeypatch):
    monkeypatch.setattr(pipeline, "CALL_CHECK_FIRST", True)
    world["leads"] = [lead("a", status=pipeline.AWAITING_CHECK)]
    assert pipeline.send_deferred() == 0


def test_holds_drain_into_the_queue_when_call_check_is_off(world, monkeypatch):
    monkeypatch.setattr(pipeline, "CALL_CHECK_FIRST", False)
    world["leads"] = [lead("a", status=pipeline.AWAITING_CHECK)]
    assert pipeline.send_deferred() == 1 and world["sent"] == ["a"]
