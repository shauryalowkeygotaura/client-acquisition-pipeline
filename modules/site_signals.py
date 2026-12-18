"""One true, specific line about a clinic, taken from its own website.

The opener is the reply-rate lever (reply-rate-plan-2026-11-20, step 3), and
until now a lead with no LinkedIn profile and no news got a generic category
line. Opening hours fit this offer best: an after-hours receptionist matters
exactly when the site says nobody is there.

Precision over recall. Every fact is something the page states. Nothing is
inferred from something being absent, and contradictory hours produce no fact:
a wrong observation in a cold email is worse than none.
"""
from __future__ import annotations

import re

_T = r"(\d{1,2})(?:[:.]([0-5]\d))?\s*([ap])\.?\s?m\b\.?"
_RANGE = re.compile(_T + r"\s*(?:-|–|—|to|till|until)\s*" + _T, re.I)
_HOURS_CONTEXT = re.compile(
    r"\b(?:mon|tue|wed|thu|fri|sat)[a-z]*\b|timing|\bhours\b|\bopen\b|morning|evening", re.I)
_SUNDAY_ONLY = re.compile(r"\bsun(?:day)?s?\b[^a-z]*$", re.I)
_ROLE = r"(?:receptionist|front[- ]?(?:desk|office)(?: executive)?|telecaller|patient coordinator)"
_HIRING = re.compile(
    rf"(?:hiring|vacanc(?:y|ies)|job opening|we are looking for|wanted)[^.!?]{{0,60}}\b{_ROLE}\b"
    rf"|\b{_ROLE}\b[^.!?]{{0,30}}(?:wanted|required|vacancy)", re.I)
_CALL_TO_BOOK = re.compile(
    r"\bcall (?:us |now |today )?(?:to|for) (?:book |schedule |fix |make )?(?:an? |your )?appointments?\b", re.I)


def _minutes(h: str, m: str | None, ap: str) -> int | None:
    hour = int(h)
    if not 1 <= hour <= 12:
        return None
    return (hour % 12 + (12 if ap.lower() == "p" else 0)) * 60 + int(m or 0)


def _clock(mins: int) -> str:
    h, m = divmod(mins, 60)
    return f"{h % 12 or 12}{f':{m:02d}' if m else ''}{'am' if h < 12 else 'pm'}"


def opening_ranges(text: str) -> list[tuple[int, int]]:
    """Distinct same-day opening ranges the page states, Sunday-only ones dropped."""
    found: set[tuple[int, int]] = set()
    for m in _RANGE.finditer(text):
        before = text[max(0, m.start() - 70):m.start()]
        # The second half of "10am-2pm, 5pm-8pm" has the first as its context.
        if not (_HOURS_CONTEXT.search(before) or _RANGE.search(before)):
            continue
        if _SUNDAY_ONLY.search(before):
            continue
        start, end = _minutes(*m.group(1, 2, 3)), _minutes(*m.group(4, 5, 6))
        if start is not None and end is not None and end - start >= 60:
            found.add((start, end))
    return sorted(found)


def hours_fact(text: str) -> str:
    ranges = opening_ranges(text)
    if len(ranges) == 1:
        start, end = ranges[0]
        # A lone afternoon range means we missed the morning one: say nothing.
        if end - start >= 4 * 60 and start <= 11 * 60 + 30:
            return f"Their website lists opening hours of {_clock(start)} to {_clock(end)}."
    if len(ranges) == 2:
        (a, b), (c, d) = ranges
        if c - b >= 60:
            return (f"Their website lists {_clock(a)} to {_clock(b)} and {_clock(c)} to "
                    f"{_clock(d)}, with no hours listed between {_clock(b)} and {_clock(c)}.")
    return ""


def best_fact(text: str) -> str:
    """The strongest fact for an after-hours receptionist offer, or ""."""
    if not text:
        return ""
    if _HIRING.search(text):
        return "Their website says they are hiring for the front desk."
    hours = hours_fact(text)
    if hours:
        return hours
    if _CALL_TO_BOOK.search(text):
        return "Their website asks patients to call to book an appointment."
    return ""


def as_opener(fact: str) -> str:
    """The fact said to the clinic: "Your website lists 10am to 2pm and ..."."""
    return re.sub(r"\b[Tt]hey are\b", "you are", fact).replace("Their website", "Your website", 1)
