"""
modules/tapline_scraper.py: Google Maps leads through the Tapline API.

Runs alongside the main source (OSM). OSM gives names, and phones on a minority;
Tapline's Maps search returns phone, website, rating and review count on nearly
every clinic, plus emails and Instagram found on their website.

Costs credits, so each run walks only a few (query, city) pairs, a different set
every weekday, and stops at TAPLINE_RUN_CREDITS. The plan ends 2027-01-30: after
that, or without a key, run() returns [] and the pipeline carries on with OSM.

Never raises.
"""
from __future__ import annotations

import os
from datetime import date

import requests

from config import CITIES
from modules.lead_quality import classify
from modules.maps_scraper import _own_website, parse_domain, parse_slug
from modules.researcher import is_generic_mailbox

BASE = "https://api.tapline.sh"
EXPIRES = date(2027, 1, 30)
PAGE = 20
PAGE_COST = 172  # measured 2026-12-27: 20 clinics with contacts
QUERIES = [
    ("dental clinic", "dental"),
    ("dental implant clinic", "dental"),
    ("physiotherapy clinic", "physio"),
    ("skin clinic", "medical"),
    ("eye clinic", "optometry"),
    ("multispeciality clinic", "medical"),
]

spent = 0                    # credits charged by this run
credits_left: int | None = None
_stopped = ""                # why no more calls are made this run


def _key() -> str:
    return os.getenv("TAPLINE_API_KEY", "").strip()


def _budget() -> int:
    try:
        return int(os.getenv("TAPLINE_RUN_CREDITS", "1500"))
    except ValueError:
        return 1500


def enabled(today: date | None = None) -> bool:
    return bool(_key()) and (today or date.today()) <= EXPIRES


def plan(today: date | None = None) -> list[tuple[str, str, str]]:
    """Today's (query, niche, city) searches. Counts weekdays, not days, so the
    Mon-Fri cron never skips a pair."""
    today = today or date.today()
    pairs = [(q, niche, city) for q, niche in QUERIES for city in CITIES]
    per_run = max(0, _budget() // PAGE_COST)
    weeks, weekday = divmod(today.toordinal() - 1, 7)
    start = (weeks * 5 + min(weekday, 4)) * per_run
    return [pairs[(start + i) % len(pairs)] for i in range(min(per_run, len(pairs)))]


def _get(path: str, params: dict) -> dict:
    """One GET. Returns {} on any failure; auth/credit errors stop the run."""
    global spent, _stopped
    if _stopped:
        return {}
    try:
        r = requests.get(BASE + path, params=params, headers={"X-API-Key": _key()}, timeout=90)
    except requests.RequestException as e:
        print(f"    [TAPLINE] {type(e).__name__}")
        return {}
    try:
        spent += int(r.headers.get("x-credits-charged") or 0)
    except ValueError:
        pass
    if r.status_code in (401, 402, 403, 429):
        _stopped = f"HTTP {r.status_code}"
        print(f"    [TAPLINE] stopping for this run: {_stopped}")
        return {}
    if r.status_code != 200:
        print(f"    [TAPLINE] HTTP {r.status_code}")
        return {}
    try:
        data = r.json()
    except ValueError:
        print("    [TAPLINE] reply was not JSON")
        return {}
    return data if isinstance(data, dict) else {}


def _personal_email(emails: list) -> str:
    """Same rule as researcher: never a shared mailbox (info@, care@ ...)."""
    for e in emails or []:
        if isinstance(e, str) and "@" in e and not is_generic_mailbox(e):
            return e.strip()
    return ""


def _to_lead(item: dict, city: str, niche: str) -> dict | None:
    name = (item.get("name") or "").strip()
    if not name or item.get("is_operating_business") is False:
        return None
    if not classify(name).sellable:
        return None
    website = _own_website((item.get("website") or {}).get("url"))
    phone = (item.get("phone") or {}).get("e164") or (item.get("phone") or {}).get("number") or ""
    biz_type = (item.get("categories") or [""])[0] or ""
    address = item.get("address") or ""
    contacts = item.get("contacts") or {}
    lead = {
        "company_name": name,
        "job_title": "",
        "location": city,
        "company_website": website,
        "poster_name": None,
        "date_posted": "recent",
        "job_description_text": f"{name}. {biz_type}. {address}."[:2000],
        "slug": parse_slug(name),
        "domain": parse_domain(website),
        "phone": phone.strip(),
        "maps_niche": niche,
        "business_type": biz_type,
        "address": address,
        "hours": "",
        "rating": item.get("rating") or "",
        "review_count": item.get("review_count") or "",
        "maps_url": item.get("url") or "",
        "source": "tapline",
    }
    email = _personal_email(contacts.get("emails"))
    if email:
        lead["email"] = email
    insta = ((contacts.get("social_profiles") or {}).get("instagram") or [""])[0]
    handle = insta.split("instagram.com/")[-1].split("?")[0].strip("/") if "instagram.com/" in insta else ""
    if handle and "/" not in handle:
        lead["instagram_handle"] = handle
    return lead


def run(city: str) -> list[dict]:
    """Leads for the searches today's plan has in this city, best rated first."""
    if not enabled():
        return []
    leads: dict[str, dict] = {}
    for query, niche, where in plan():
        if where != city or _stopped or spent + PAGE_COST > _budget():
            continue
        data = _get("/v1/google-maps/search/contacts",
                    {"query": f"{query} in {city}", "limit": PAGE, "gl": "in"})
        found = [x for x in (_to_lead(i, city, niche) for i in data.get("results") or []
                             if isinstance(i, dict)) if x]
        for lead in found:
            leads.setdefault(lead["slug"], lead)
        print(f"    [TAPLINE] {city} | '{query}' -> {len(found)} leads ({spent} credits so far)")
    return sorted(leads.values(), key=lambda x: float(x["rating"] or 0), reverse=True)


def refresh_credits() -> int | None:
    """Credits left on the account. The call itself is free."""
    global credits_left
    if not enabled():
        return None
    left = _get("/v1/account/credits", {}).get("total_credits_remaining")
    if isinstance(left, (int, float)):
        credits_left = int(left)
    return credits_left
