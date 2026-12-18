import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import after_hours_check as ahc  # noqa: E402


def test_call_state_reads_answered_over_ringing(monkeypatch):
    dump = ("Phone Id=0\n mPreciseCallState=Ringing call state: 0, Foreground call state: 4, Background\n"
            "Phone Id=1\n mPreciseCallState=Ringing call state: 0, Foreground call state: 1, Background\n")
    monkeypatch.setattr(ahc, "_adb", lambda *a, **k: dump)
    assert ahc.call_state() == 1


def test_call_state_none_when_hidden(monkeypatch):
    monkeypatch.setattr(ahc, "_adb", lambda *a, **k: "Permission Denial")
    assert ahc.call_state() is None


def test_unanswered_call_is_hung_up(monkeypatch):
    hung = []
    monkeypatch.setattr(ahc, "call_state", lambda: 4)
    monkeypatch.setattr(ahc, "hang_up", lambda: hung.append(1))
    monkeypatch.setattr(ahc.time, "sleep", lambda s: None)
    t = iter(range(0, 1000, 2))
    monkeypatch.setattr(ahc.time, "time", lambda: next(t))
    assert ahc.ring_or_answer(10) is False and hung == [1]


def test_answered_call_is_never_hung_up(monkeypatch):
    states = iter([4, 1, 1, 0])
    hung = []
    monkeypatch.setattr(ahc, "call_state", lambda: next(states))
    monkeypatch.setattr(ahc, "hang_up", lambda: hung.append(1))
    monkeypatch.setattr(ahc.time, "sleep", lambda s: None)
    assert ahc.ring_or_answer(30) is True and hung == []


def test_plan_takes_only_high_scores_best_first(monkeypatch, tmp_path):
    from modules import sheets_writer
    rows = [{"slug": s, "company_name": s, "status": ahc.AWAITING, "phone": "+919812345678",
             "lead_score": sc, "rating": r} for s, sc, r in
            [("low", "5", "4.9"), ("mid", "7", "4.1"), ("top", "9", "4.0"), ("top2", "9", "4.8")]]
    monkeypatch.setattr(sheets_writer, "get_all_leads", lambda: rows)
    monkeypatch.setattr(ahc, "PLAN_FILE", tmp_path / "plan.json")
    ahc.cmd_plan(argparse.Namespace(n=2, window="00:00-23:59", auto=True))
    picked = [s["slug"] for s in ahc.load_plan()["slots"]]
    assert sorted(picked) == ["top", "top2"]
