from datetime import datetime, timedelta, timezone

import pytest

from modules import reply_handler as rh


def due(monkeypatch, sent_at, now, **kw):
    """Follow-ups sent at `now` to one lead first emailed at `sent_at`."""
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return now
    out = []
    row = {"slug": "asha", "company_name": "Asha Dental Clinic", "email": "asha@clinic.example",
           "sent_at": sent_at.isoformat(), "email_sent": "TRUE", "conversation_stage": "initial",
           "opted_out": "no", "email_subject": "school project", **kw}
    monkeypatch.setattr(rh, "datetime", Clock)
    monkeypatch.setattr(rh.sheets_writer, "get_all_leads", lambda: [row])
    monkeypatch.setattr(rh.sheets_writer, "update_fields", lambda *a: None)
    monkeypatch.setattr("modules.sending_control.is_paused", lambda: False)
    monkeypatch.setattr(rh, "_send_reply", lambda to, *a, **k: out.append(to) or True)
    rh.send_follow_ups()
    return out


@pytest.mark.parametrize("weekday", range(5))
def test_every_weekday_first_email_gets_its_follow_up(monkeypatch, weekday):
    """The job runs Mon-Fri. Day 4-5 after a Tuesday is a weekend, so it was never sent."""
    sent = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc) + timedelta(days=weekday)  # 7 Dec = Monday
    runs = [sent.replace(hour=9, minute=30) + timedelta(days=d) for d in range(1, 9)]
    assert [r for r in runs if r.weekday() < 5 and due(monkeypatch, sent, r)]


def test_no_follow_up_to_someone_who_never_got_the_first_email(monkeypatch):
    """A LinkedIn message also stamps sent_at."""
    sent = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc)
    assert due(monkeypatch, sent, sent + timedelta(days=4, hours=3), email_sent="FALSE") == []


def test_a_follow_up_is_not_repeated_when_the_sheet_refuses_the_count(monkeypatch):
    sent = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc)

    def refuse(*a, **k):
        raise RuntimeError("Sheets API 503")
    out = []
    for day in (4, 5):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None): return sent + timedelta(days=day, hours=3)
        monkeypatch.setattr(rh, "datetime", Clock)
        monkeypatch.setattr(rh.sheets_writer, "get_all_leads", lambda: [{
            "slug": "asha", "company_name": "Asha Dental", "email": "asha@clinic.example",
            "sent_at": sent.isoformat(), "email_sent": "TRUE", "email_subject": "hi"}])
        for name in ("update_fields", "increment_channel_followup", "increment_follow_up"):
            monkeypatch.setattr(rh.sheets_writer, name, refuse)
        monkeypatch.setattr("modules.sending_control.is_paused", lambda: False)
        monkeypatch.setattr(rh, "_send_reply", lambda to, *a, **k: out.append(to) or True)
        with pytest.raises(RuntimeError):
            rh.send_follow_ups()
    assert len(out) <= 1
