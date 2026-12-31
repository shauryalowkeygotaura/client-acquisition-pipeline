# pipeline.py
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# Timezone → IANA zone name. Extend as you add new target markets.
_LOCATION_TZ: dict[str, str] = {
    "jaipur": "Asia/Kolkata", "delhi": "Asia/Kolkata",
    "bangalore": "Asia/Kolkata", "mumbai": "Asia/Kolkata",
    "hyderabad": "Asia/Kolkata", "pune": "Asia/Kolkata",
    "india": "Asia/Kolkata",
    "sydney": "Australia/Sydney", "melbourne": "Australia/Melbourne",
    "london": "Europe/London", "uk": "Europe/London",
    "new york": "America/New_York", "los angeles": "America/Los_Angeles",
    "toronto": "America/Toronto",
}
_SEND_HOUR_START = 9   # 9 AM local time
_SEND_HOUR_END   = 18  # 6 PM local time
_SEND_WEEKDAYS   = {0, 1, 2, 3, 4}  # Mon–Fri


def has_contact_method(job: dict) -> bool:
    """Can this lead be reached by any channel the pipeline owns?

    Email, phone or a website (which email_finder turns into an address) are
    the only three routes in. A lead with none of them is a name, and a name
    cannot be contacted.
    """
    # Stripped, because a whitespace-only field is truthy and a scraper
    # that found nothing often writes " " rather than "".
    return any((job.get(k) or "").strip()
               for k in ("email", "phone", "company_website"))


def _in_send_window(location: str) -> bool:
    """Return True if it's currently office hours in the lead's timezone."""
    loc = (location or "").lower()
    tz_name = next((tz for key, tz in _LOCATION_TZ.items() if key in loc), "Asia/Kolkata")
    try:
        local_now = datetime.now(ZoneInfo(tz_name))
        return (local_now.weekday() in _SEND_WEEKDAYS
                and _SEND_HOUR_START <= local_now.hour < _SEND_HOUR_END)
    except Exception:
        return True  # unknown timezone — fail open


from config import CITIES, MAPS_BACKFILL_MIN
from modules import (
    scraper, researcher, enricher, scorer, personalizer,
    generator, sheets_writer, email_sender, linkedin, whatsapp, instagram,
    reply_handler, analytics, optimizer, apollo_scraper, osm_scraper,
    maps_scraper, tapline_scraper, run_metrics, learning, lead_gate, sending_control,
    send_gate,
)
from modules.security_utils import get_audit_log

audit = get_audit_log()

# Lead source: "indeed" (SerpAPI, default) or "apollo" (Obscura + cookies)
LEAD_SOURCE = os.getenv("LEAD_SOURCE", "indeed").lower()

# ── Free-tier SerpAPI budget guard ───────────────────────────────────────────
# SerpAPI free = 100 searches/month. Scraping all cities every weekday burns
# that in ~2 runs, after which every run silently finds 0 leads ("account has
# run out of searches"). To stay free AND keep producing leads, set
# MAX_CITIES_PER_RUN to a small number: we then scrape a ROTATING window of that
# many cities, advancing by day-of-year so every city is covered over a few
# days. Default 0 = no limit (original all-cities behavior, opt-in).
MAX_CITIES_PER_RUN = int(os.getenv("MAX_CITIES_PER_RUN", "0"))
SERPAPI_FREE_LIMIT = 100  # searches/month on the free plan (shown on dashboard)


def _source_key(module) -> str:
    """Canonical source tag for a lead's origin, written to source_type."""
    if module is apollo_scraper:
        return "apollo"
    if module is osm_scraper:
        return "osm"
    if module is maps_scraper:
        return "maps"
    return "indeed"  # scraper.py (Indeed, with internal google_jobs fallback)


def _stamp_source(jobs: list[dict], key: str) -> None:
    """Tag each lead with where it came from, unless the scraper already did."""
    for job in jobs:
        job.setdefault("source_type", job.get("source") or key)


_INDIA_KEYS = (
    "india", "delhi", "mumbai", "bangalore", "bengaluru", "hyderabad",
    "pune", "jaipur", "chennai", "kolkata", "ahmedabad", "kochi",
)


def _lead_region(location: str) -> str:
    """india vs default — drives the learned channel send order."""
    loc = (location or "").lower()
    return "india" if any(k in loc for k in _INDIA_KEYS) else "default"


def _select_cities():
    """Rotate a window of MAX_CITIES_PER_RUN cities, advancing daily, so the
    SerpAPI free quota lasts the month. 0 = all cities (unchanged behavior)."""
    if MAX_CITIES_PER_RUN <= 0 or MAX_CITIES_PER_RUN >= len(CITIES):
        return list(CITIES)
    start = datetime.now(timezone.utc).timetuple().tm_yday * MAX_CITIES_PER_RUN % len(CITIES)
    rotated = CITIES[start:] + CITIES[:start]
    return rotated[:MAX_CITIES_PER_RUN]


# ── Routing thresholds ───────────────────────────────────────────────────────
# high priority (score ≥ 7): full outreach (email + LinkedIn)
# medium priority (4–6):     email only
# low priority (<4):         skip entirely

SCORE_HIGH = 7
SCORE_LOW = 4

# Run analytics + optimizer every N leads saved
OPTIMIZER_INTERVAL = 50

# After-hours call check (2026-11-20). When on, a new lead that has both a
# phone and an email is saved but NOT emailed yet: it waits as
# status=awaiting_call_check until scripts/after_hours_check.py (run locally,
# Shaurya's phone) records what happened when the clinic was called after
# closing. The next run's send_checked() then emails it with that true line
# as the opener. Off by default so the funnel never stalls on a phone that
# isn't plugged in: `gh variable set CALL_CHECK_FIRST --body 1` to switch on.
CALL_CHECK_FIRST = os.getenv("CALL_CHECK_FIRST") == "1"
SEND_CHECKED_MAX = int(os.getenv("SEND_CHECKED_MAX", "10"))
# Only leads worth a cold call are held for a call check (Shaurya has the phone
# 14:00-16:00 only, so ~5 calls a day). Everyone else is emailed as usual.
CALL_CHECK_MIN_SCORE = int(os.getenv("CALL_CHECK_MIN_SCORE", str(SCORE_HIGH)))
AWAITING_CHECK = "awaiting_call_check"

# Leads found outside office hours wait here for send_deferred() (2026-12-16).
# GitHub starts this job hours late (19:25 to 05:01 IST in December), so most
# runs finish outside the window. Those leads were saved, skipped, and then
# deduped as "already in Sheets" by every later run: never emailed.
AWAITING_WINDOW = "awaiting_send_window"
# Written just before an email leaves. If the sheet then refuses the "sent" mark,
# the lead is stuck here, out of every queue, instead of being emailed again.
SENDING = "sending"
# First-touch emails per IST day. Both senders count against it; if the scrape
# and the hourly sender overlap the day can end a few over, never double-sent.
SEND_DAILY_MAX = int(os.getenv("SEND_DAILY_MAX", "10"))


def send_checked() -> int:
    """Email leads whose after-hours call check is done. Returns emails sent.

    Only .github/workflows/send.yml calls this (before send_deferred, same
    concurrency group), so two jobs can never email the same clinic. Counts
    against SEND_DAILY_MAX like every other first touch.
    """
    if sending_control.is_paused():
        print("  [CALL CHECK] sending is paused, nothing sent")
        return 0
    try:
        leads = sheets_writer.get_all_leads()
    except Exception as e:
        print(f"  [CALL CHECK] could not read sheet: {e}")
        return 0
    room = min(SEND_CHECKED_MAX, SEND_DAILY_MAX - _emailed_today(leads))
    sent_n = 0
    for lead in leads:
        if sent_n >= room:
            break
        if lead.get("status") != AWAITING_CHECK or not lead.get("call_check_at"):
            continue
        if lead.get("email_sent") == "TRUE" or lead.get("opted_out") == "yes" or not lead.get("email"):
            continue
        slug = lead.get("slug")
        company = lead.get("company_name", "")
        if not slug or not _in_send_window(lead.get("location", "")):
            continue
        ok_target, why = lead_gate.check(lead)
        if not ok_target:
            sheets_writer.update_field(slug, "status", "off_target")
            print(f"    [CALL CHECK] {company}: off-target ({why}), not sending")
            continue
        if _inbox_used(lead, leads):
            sheets_writer.update_field(slug, "status", "duplicate_email")
            print(f"    [CALL CHECK] {company}: that inbox was already used for another lead, not sending")
            continue
        data = dict(lead)
        if (data.get("call_check") or "").strip().upper() == "ANSWERED":
            data["call_check"] = ""  # they picked up: no "rang out" line to use
        try:
            data = generator.run(data)
        except Exception as e:
            print(f"    [CALL CHECK] {company}: generation failed ({e}), will retry next run")
            continue
        sheets_writer.update_fields(slug, {
            f: data.get(f, "") for f in ("email_subject", "email_body", "message_variant_id")})
        sheets_writer.update_field(slug, "status", SENDING)
        ok, msg_id, sender = email_sender.send(data)
        if not ok:
            sheets_writer.update_field(slug, "status", lead["status"])
            print(f"    [CALL CHECK] {company}: send failed, will retry next run")
            continue
        _mark_emailed(slug, msg_id, sender, "call_checked")
        lead["email_sent"] = "TRUE"  # so a branch sharing this inbox is skipped later in the loop
        print(f"    [CALL CHECK] emailed {company} with its call-check opener")
        sent_n += 1
    return sent_n


def _mark_emailed(slug: str, msg_id: str, sender: str, tier: str) -> None:
    sheets_writer.mark_sent(slug, msg_id, sender, status="sent")
    audit.append("email_sender", "send", slug, ok=True,
                 detail={"channel": "email", "tier": tier, "message_id": msg_id, "sender": sender})


def _queue_unsent(data: dict, saved: bool) -> None:
    """Keep a new lead whose email did not go out (sending paused, inbox limit, mail server down).

    It is in the sheet now, so every later run skips it as already saved: without
    this it is never emailed. One the send gate refuses would be refused every hour.
    """
    if saved and not send_gate.check(data.get("email_subject", ""), data.get("email_body", "")):
        sheets_writer.update_field(data["slug"], "status", AWAITING_WINDOW)


def _inbox_used(lead: dict, leads: list[dict]) -> bool:
    """True when this address was already emailed, replied, bounced or opted out under another name."""
    return any(row.get("email_sent") == "TRUE" or row.get("opted_out") == "yes"
               or row.get("status") in ("bounced", SENDING) or row.get("reply_status")
               or row.get("conversation_stage") in ("dead", "booked", "closed", "handoff")
               for row in sheets_writer.rows_sharing_inbox(lead, leads))


def _emailed_today(leads: list[dict]) -> int:
    ist = ZoneInfo("Asia/Kolkata")
    today, n = datetime.now(ist).date(), 0
    for lead in leads:
        if lead.get("email_sent") != "TRUE":
            continue
        try:
            at = datetime.fromisoformat(str(lead.get("sent_at") or ""))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        n += at.astimezone(ist).date() == today
    return n


def send_deferred() -> int:
    """Email leads that were found outside office hours, best score first.

    Only .github/workflows/send.yml calls this. One caller, one concurrency
    group: two jobs reading the sheet at once would email a clinic twice.
    """
    if sending_control.is_paused():
        print("  [DEFERRED] sending is paused, the queue waits")
        return 0
    leads = sheets_writer.get_all_leads()
    room = SEND_DAILY_MAX - _emailed_today(leads)
    # With the call check switched off, leads it was holding join the normal
    # queue instead of waiting forever for a call that will never happen.
    queued = {AWAITING_WINDOW} if CALL_CHECK_FIRST else {AWAITING_WINDOW, AWAITING_CHECK}
    waiting = [x for x in leads
               if x.get("status") in queued and x.get("email_sent") != "TRUE"
               and x.get("opted_out") != "yes" and x.get("email") and x.get("slug")]

    def score(lead: dict) -> int:
        try:
            return int(lead.get("lead_score") or 0)
        except ValueError:
            return 0

    print(f"  [DEFERRED] {len(waiting)} waiting, room for {max(room, 0)} more today")
    sent_n = 0
    for lead in sorted(waiting, key=score, reverse=True):
        if sent_n >= room:
            break
        if not _in_send_window(lead.get("location", "")):
            continue
        company = lead.get("company_name", "")
        ok_target, why = lead_gate.check(lead)
        if not ok_target:
            sheets_writer.update_field(lead["slug"], "status", "off_target")
            print(f"    [DEFERRED] {company}: off-target ({why}), not sending")
            continue
        if _inbox_used(lead, leads):
            sheets_writer.update_field(lead["slug"], "status", "duplicate_email")
            print(f"    [DEFERRED] {company}: that inbox was already used for another lead, not sending")
            continue
        sheets_writer.update_field(lead["slug"], "status", SENDING)
        ok, msg_id, sender = email_sender.send(dict(lead))
        if not ok:
            sheets_writer.update_field(lead["slug"], "status", lead["status"])
            print(f"    [DEFERRED] {company}: not sent, stays in the queue")
            continue
        _mark_emailed(lead["slug"], msg_id, sender, "deferred")
        lead["email_sent"] = "TRUE"  # so a branch sharing this inbox is skipped later in the loop
        print(f"    [DEFERRED] emailed {company}")
        sent_n += 1
    return sent_n


def run():
    print(f"[{datetime.now(timezone.utc).isoformat()}] Pipeline starting...")
    # Call-checked leads are sent by send.yml (send-checked), not here: this
    # job has no concurrency group, so sending them here too could double-send.
    existing = sheets_writer.get_all_leads()
    learned = learning.load()  # previous run's learned channel order (self-improving)
    total_saved = 0
    total_emailed = 0
    emailed_before = _emailed_today(existing)
    total_linkedin = 0
    total_whatsapp = 0
    total_instagram = 0
    total_skipped_low = 0
    # Why a saved lead produced no outreach. Until these existed the run
    # summary said "38 new, 0 emailed, 0 WhatsApp" with no reason, and the
    # workflow stayed green: 15,010 leads found over three months, 225
    # saved, 5 contacted, and nothing in the log said why.
    total_no_contact = 0      # no email, no phone, no website - unreachable
    total_no_email = 0        # qualified, but the only channel open needed one
    total_tz_skipped = 0      # outside the lead's office hours
    lead_list: list[dict] = []  # published to runs/leads.json for the Command Center

    if LEAD_SOURCE == "apollo":
        source_module, source_label = apollo_scraper, "Apollo"
    elif LEAD_SOURCE == "osm":
        source_module, source_label = osm_scraper, "OSM"
    else:
        source_module, source_label = scraper, "Indeed"

    # ── Preflight: SerpAPI quota ─────────────────────────────────────────────
    # scraper.py runs on SerpAPI. If the free monthly
    # quota is spent, every search returns 0 and we'd silently save nothing.
    # Check remaining searches (free /account call) and auto-fall back to OSM
    # (Overpass: keyless, no quota, no cookies) so the funnel self-heals without
    # any manual intervention. OSM is preferred over Apollo here because Apollo
    # needs live session cookies that expire.
    serp_left: int | None = None
    if LEAD_SOURCE not in ("apollo", "osm"):
        serp_left = scraper.searches_left()
        if serp_left == 0:
            print("  [PREFLIGHT] SerpAPI quota exhausted (0 left this month, resets "
                  "on account anniversary). Falling back to OSM (free, keyless) source.")
            source_module = osm_scraper
            source_label = "OSM (auto-fallback)"

    cities = _select_cities()
    total_found = 0
    total_tapline = 0
    scraper_errors = 0
    osm_rescued = False
    maps_backfilled = False
    primary_is_osm = source_module is osm_scraper
    print(f"  Scraping {len(cities)}/{len(CITIES)} cities this run "
          f"(MAX_CITIES_PER_RUN={MAX_CITIES_PER_RUN or 'all'}): {', '.join(cities)}")

    for city in cities:
        print(f"  Scraping {source_label}: {city}")
        jobs: list[dict] = []
        try:
            jobs = source_module.run(city)
            print(f"    Found {len(jobs)} leads")
        except Exception as e:
            scraper_errors += 1
            print(f"    Scraper failed for {city}: {e}")
        _stamp_source(jobs, _source_key(source_module))

        # ── Tapline: today's paid Maps searches, on top of the main source ───
        # First in line, because these carry a phone, a rating and often an
        # email, and the day's send slots are few. Empty without a key.
        extra = tapline_scraper.run(city)
        _stamp_source(extra, "tapline")
        total_tapline += len(extra)
        jobs = extra + jobs

        # ── Maps backfill: last *paid* resort ────────────────────────────────
        # When the primary source comes up thin and SerpAPI quota remains, top up
        # from Google Maps (every local clinic/school in the city) before falling
        # to the keyless OSM floor. Maps is paid (SerpAPI), so it only fires while
        # quota is left; once quota is 0, OSM below is the real backstop.
        if (len(jobs) < MAPS_BACKFILL_MIN and not primary_is_osm
                and serp_left != 0):
            try:
                maps_jobs = maps_scraper.run(city)
                _stamp_source(maps_jobs, "maps")
                if maps_jobs:
                    maps_backfilled = True
                    print(f"    [MAPS BACKFILL] {source_label} thin ({len(jobs)}) — "
                          f"maps added {len(maps_jobs)} for {city}")
                    jobs.extend(maps_jobs)
            except Exception as e:
                print(f"    [MAPS BACKFILL] failed for {city}: {e}")

        # Per-city rescue: if everything above produced nothing (dead Apollo
        # cookies, no listings, spent quota, or a transient error) and the
        # primary wasn't already OSM, fall to the free keyless floor so the
        # funnel never sits silently at 0.
        if not jobs and not primary_is_osm:
            try:
                jobs = osm_scraper.run(city)
                _stamp_source(jobs, "osm")
                if jobs:
                    osm_rescued = True
                    print(f"    [OSM RESCUE] {source_label} gave 0 — OSM found {len(jobs)} for {city}")
            except Exception as e:
                print(f"    [OSM RESCUE] failed for {city}: {e}")

        total_found += len(jobs)
        if not jobs:
            continue

        for job in jobs:
            company = job["company_name"]
            try:
                # Dedupe BEFORE enrichment and before any send. save() gates on
                # the same rule, but by then the outreach has already gone out —
                # so this gate is the one that actually prevents re-messaging a
                # clinic we contacted on a previous run. Scrapers stamp `slug`
                # at harvest time (see osm_scraper._to_lead), so the slug half of
                # the check is populated here, before researcher.run().
                if sheets_writer.already_saved(job, existing):
                    print(f"    [SKIP] {company} (already in Sheets)")
                    audit.append("pipeline", "skip", company, ok=True,
                                 detail={"reason": "duplicate_lead",
                                         "domain": job.get("domain") or "",
                                         "slug": job.get("slug") or ""})
                    continue

                # A lead with no email, no phone and no website cannot be
                # reached by ANY channel this pipeline owns. All 38 leads
                # saved on 2026-09-03 were exactly that: no site, no phone,
                # every one scored 5, every channel false. Enriching and
                # scoring them costs LLM calls to produce a row that can
                # never be actioned, so they are refused at the door.
                #
                # Checked BEFORE researcher.run(): enrichment can discover a
                # website, but not from a bare name, and the scrapers already
                # carry whatever contact details the source had.
                if not has_contact_method(job):
                    total_no_contact += 1
                    print(f"    [SKIP] {company} - no email, phone or website; nothing could contact it")
                    audit.append("pipeline", "skip", company, ok=True,
                                 detail={"reason": "no_contact_method"})
                    continue

                print(f"    Processing: {company}")

                # ── Enrichment + Scoring ─────────────────────────────────
                data = researcher.run(job)
                # The address is only known now, so the check above could not see it.
                if sheets_writer.rows_sharing_inbox(data, existing):
                    print(f"    [SKIP] {company} (its email address is already in Sheets)")
                    audit.append("pipeline", "skip", company, ok=True,
                                 detail={"reason": "duplicate_email", "slug": job.get("slug") or ""})
                    continue
                data = enricher.run(data)
                data = scorer.run(data)

                priority = data.get("lead_priority", "medium")
                score = data.get("lead_score", 0)
                niche = data.get("niche", "?")
                print(f"      Niche: {niche} | Score: {score} | Priority: {priority}")

                # Drop low-priority leads entirely
                if score < SCORE_LOW:
                    total_skipped_low += 1
                    print(f"      [SKIP] Low score ({score}) — not worth outreach")
                    audit.append("pipeline", "skip", company, ok=True,
                                 detail={"reason": "low_score", "score": score, "niche": niche})
                    continue

                # ── Target gate: only real clinics get outreach ──────────────
                target_ok, target_reason = lead_gate.check(data)
                if not target_ok:
                    total_skipped_low += 1
                    print(f"      [SKIP] off-target: {target_reason}")
                    audit.append("pipeline", "skip", company, ok=True,
                                 detail={"reason": "off_target", "why": target_reason})
                    continue

                # ── Person-level personalization (only for qualified leads) ──
                data = personalizer.run(data)
                if data.get("person_hook") or data.get("company_hook"):
                    print(f"      [PERSONALIZED] hooks found for {company}")

                # ── Message generation ────────────────────────────────────
                data = generator.run(data)

                # ── Generate opt-out token before persisting ──────────────
                data["opt_out_token"] = email_sender.generate_opt_out_token()

                # Carry the lead's origin source through to the Sheet + dashboard.
                data["source_type"] = job.get("source_type", _source_key(source_module))

                # ── Persist ───────────────────────────────────────────────
                saved = sheets_writer.save(data, existing)
                if saved:
                    total_saved += 1
                    # Slug too, not just domain — otherwise the same websiteless
                    # clinic appearing in two cities' results inside ONE run
                    # passes the in-memory check twice.
                    existing.append({"domain": data.get("domain") or "",
                                     "slug": data.get("slug") or "",
                                     "email": data.get("email") or ""})

                    # Trigger optimizer every N leads
                    if total_saved % OPTIMIZER_INTERVAL == 0:
                        print(f"\n  [OPTIMIZER] Running at {total_saved} leads saved...")
                        try:
                            optimizer.run()
                        except Exception as e:
                            print(f"  [OPTIMIZER] Failed: {e}")

                slug = data["slug"]

                # Hold for the after-hours call check (see CALL_CHECK_FIRST).
                # Before the window check, or a lead found at night never gets held.
                if (CALL_CHECK_FIRST and data.get("phone") and data.get("email")
                        and score >= CALL_CHECK_MIN_SCORE):
                    sheets_writer.update_field(slug, "status", AWAITING_CHECK)
                    print(f"      [HOLD] {company}: waiting for the after-hours call check")
                    continue

                # ── Daily cap: the rest wait in the queue ─────────────────
                if data.get("email") and emailed_before + total_emailed >= SEND_DAILY_MAX:
                    if saved:
                        sheets_writer.update_field(slug, "status", AWAITING_WINDOW)
                    print(f"      [QUEUED] {company}: today's {SEND_DAILY_MAX} emails are used up")
                    continue

                # ── Timezone window check ─────────────────────────────────
                location = data.get("location", "")
                if not _in_send_window(location):
                    total_tz_skipped += 1
                    print(f"      [TZ SKIP] {company} — outside office hours in {location or 'IST'}. "
                          f"Run pipeline between 9am–6pm local time.")
                    audit.append("pipeline", "skip", company, ok=True,
                                 detail={"reason": "tz_window", "location": location or "unknown"})
                    if saved and data.get("email"):
                        sheets_writer.update_field(slug, "status", AWAITING_WINDOW)
                        print(f"      [QUEUED] {company}: will be emailed in office hours")
                    continue

                sent = {"email": False, "linkedin": False,
                        "whatsapp": False, "instagram": False}

                # ── Send: high priority → all channels, in the LEARNED order ──
                # Each channel is a closure with identical behavior to before;
                # they fire in the order learning.py found works best for this
                # lead's region (self-improving). Counters use nonlocal so the
                # closures update run()'s tallies.
                if score >= SCORE_HIGH:
                    def _send_email():
                        nonlocal total_emailed, total_no_email
                        if not data.get("email"):
                            total_no_email += 1
                            print(f"      [NO EMAIL] {company} — no address found")
                            return
                        print(f"      [EMAIL HIGH] → {data['email']}")
                        ok, msg_id, sender = email_sender.send(data)
                        if ok:
                            sheets_writer.mark_sent(slug, msg_id, sender)
                            total_emailed += 1
                            sent["email"] = True
                            audit.append("email_sender", "send", slug, ok=True,
                                         detail={"channel": "email", "score": score,
                                                 "to": data["email"], "message_id": msg_id,
                                                 "sender": sender, "tier": "high"})
                        else:
                            print("      [EMAIL NOT SENT] reason above; if none, check Gmail credentials / daily limit")
                            _queue_unsent(data, saved)
                            audit.append("email_sender", "send", slug, ok=False,
                                         detail={"channel": "email", "tier": "high"})

                    def _send_linkedin():
                        nonlocal total_linkedin
                        li_sent = linkedin.send(data)
                        if li_sent:
                            sheets_writer.update_field(slug, "linkedin_sent", "TRUE")
                            if not data.get("email"):
                                sheets_writer.update_field(slug, "sent_at", datetime.now(timezone.utc).isoformat())
                                sheets_writer.update_channel(slug, "linkedin")
                            total_linkedin += 1
                            sent["linkedin"] = True
                        audit.append("linkedin", "send", slug, ok=bool(li_sent),
                                     detail={"channel": "linkedin", "score": score})

                    def _send_whatsapp():
                        nonlocal total_whatsapp
                        wa_sent = whatsapp.send(data)
                        if wa_sent:
                            total_whatsapp += 1
                            sent["whatsapp"] = True
                        audit.append("whatsapp", "send", slug, ok=bool(wa_sent),
                                     detail={"channel": "whatsapp", "score": score})

                    def _send_instagram():
                        # Send-only; gated behind INSTAGRAM_ENABLED. Thread is
                        # hidden after send so only repliers resurface — see
                        # modules/instagram.py.
                        nonlocal total_instagram
                        ig_sent = instagram.send(data)
                        if ig_sent:
                            sheets_writer.update_field(slug, "instagram_sent", "TRUE")
                            total_instagram += 1
                            sent["instagram"] = True
                        audit.append("instagram", "send", slug, ok=bool(ig_sent),
                                     detail={"channel": "instagram", "score": score})

                    channel_fns = {
                        "email": _send_email, "linkedin": _send_linkedin,
                        "whatsapp": _send_whatsapp, "instagram": _send_instagram,
                    }
                    region = _lead_region(location)
                    order = (learned.get("channel_order_by_region", {}).get(region)
                             or learning.DEFAULT_CHANNEL_ORDER[region])
                    for ch in order:
                        fn = channel_fns.get(ch)
                        if fn:
                            fn()

                # ── Send: medium priority → email only ───────────────────
                elif score >= SCORE_LOW:
                    if data.get("email"):
                        print(f"      [EMAIL MED] → {data['email']}")
                        ok, msg_id, sender = email_sender.send(data)
                        if ok:
                            sheets_writer.mark_sent(slug, msg_id, sender)
                            total_emailed += 1
                            sent["email"] = True
                            audit.append("email_sender", "send", slug, ok=True,
                                         detail={"channel": "email", "score": score,
                                                 "to": data["email"], "message_id": msg_id,
                                                 "sender": sender, "tier": "medium"})
                        else:
                            print("      [EMAIL NOT SENT] reason above; if none, check Gmail credentials / daily limit")
                            _queue_unsent(data, saved)
                            audit.append("email_sender", "send", slug, ok=False,
                                         detail={"channel": "email", "tier": "medium"})
                    else:
                        total_no_email += 1
                        print(f"      [NO EMAIL] {company} — no address found, skipping")

                # ── Record for the Command Center lead list (runs/leads.json) ──
                lead_list.append({
                    "label": company,
                    "source": data.get("source_type", ""),
                    "niche": niche,
                    "score": score,
                    "city": city,
                    "phone": data.get("phone", ""),
                    "whatsapp": data.get("whatsapp", "") or data.get("phone", ""),
                    "website": data.get("website", ""),
                    "channels": sent,  # which channels auto-fired for this lead
                })

            except Exception as e:
                print(f"    [ERROR] {company}: {e}")
                sheets_writer.log_error(company, str(e))
                continue

    print(
        f"\nNo contact method: {total_no_contact} | No email address: {total_no_email} | "
        f"Outside office hours: {total_tz_skipped}"
        f"\nDone. Found: {total_found} | Saved: {total_saved} | Emailed: {total_emailed} | "
        f"LinkedIn: {total_linkedin} | WhatsApp: {total_whatsapp} | "
        f"Instagram: {total_instagram} | Skipped (low score): {total_skipped_low}"
    )

    # Publish the lead list for the Command Center dashboard (runs/leads.json).
    run_metrics.write_leads(lead_list)

    # ── Emit run metrics for the Command Center dashboard ────────────────────
    # "degraded" = the run was clean but the upstream scraper produced nothing,
    # which on the free plan almost always means SerpAPI hit its monthly wall.
    quota_wall = total_found == 0 and total_saved == 0
    if quota_wall:
        status = "degraded"
        osm_in_use = source_label.startswith("OSM")
        apollo_in_use = source_label.startswith("Apollo")
        if serp_left == 0 and osm_in_use:
            # SerpAPI ran dry → auto-fell back to OSM, which still found nothing.
            cause = ("SerpAPI quota exhausted (0 left, resets monthly); auto-fell back to OSM "
                     "but it returned 0 for these cities/niches")
        elif osm_in_use:
            cause = "OSM returned 0 for these cities/niches (no matching OpenStreetMap listings)"
        elif apollo_in_use:
            # Apollo gave 0 (almost always expired cookies); the per-city OSM
            # rescue ran (not primary_is_osm) and also came back empty.
            cause = ("Apollo returned 0 — session cookies likely expired "
                     "(re-run scripts/save_apollo_cookies.py); OSM rescue also found 0")
        else:
            # serp_left==0 always routes to the OSM fallback above, so here the
            # SerpAPI source ran with quota remaining; the OSM rescue also found 0.
            cause = "primary source and OSM rescue both returned 0 (no new listings)"
        summary = f"0 leads from {len(cities)} cities — {cause}"
    else:
        status = "ok"
        prefix = "[OSM rescue] " if osm_rescued else "[+maps] " if maps_backfilled else ""
        summary = (f"{prefix}{total_found} found, {total_saved} new, {total_emailed} emailed, "
                   f"{total_whatsapp} WhatsApp, {total_instagram} IG, {total_linkedin} LinkedIn")
    run_metrics.write(
        mode="scrape",
        status=status,
        summary=summary,
        metrics={
            "found": total_found, "saved": total_saved, "emailed": total_emailed,
            "linkedin": total_linkedin, "whatsapp": total_whatsapp,
            "instagram": total_instagram,
            "skipped_low": total_skipped_low, "scraper_errors": scraper_errors,
            "no_contact_method": total_no_contact, "no_email_address": total_no_email,
            "tz_skipped": total_tz_skipped,
            "cities_scraped": len(cities), "lead_source": LEAD_SOURCE,
            "tapline_found": total_tapline, "tapline_credits": tapline_scraper.spent,
            "osm_rescued": osm_rescued, "maps_backfilled": maps_backfilled,
            "effective_source": "osm" if (osm_rescued or source_label.startswith("OSM")) else LEAD_SOURCE,
        },
        budgets={
            "serpapi": {
                "limit": SERPAPI_FREE_LIMIT,
                "left": serp_left,
                "note": ("not checked (apollo source)" if serp_left is None
                         else "exhausted" if serp_left == 0
                         else "monthly free plan"),
            },
            **({"tapline": {"limit": 99999, "left": tapline_scraper.refresh_credits(),
                            "note": f"ends {tapline_scraper.EXPIRES}"}}
               if tapline_scraper.enabled() else {}),
        },
    )

    # ── Self-improving loop ──────────────────────────────────────────────────
    # Recompute learned levers (best variant per niche, channel order, scoring
    # weights) from accumulated reply/booking outcomes and write runs/learned.json
    # for the NEXT run to read. Best-effort; never raises.
    learning.run()

    # ── Daily LinkedIn queue (sent by hand from the DESK tab) ────────────────
    try:
        from modules import linkedin_daily
        queued = linkedin_daily.queue()
        print(f"  [LINKEDIN] {queued} clinics queued for today")
    except Exception as e:
        print(f"  [LINKEDIN] queue failed: {e}")
    try:
        from modules import people_daily
        print(f"  [PEOPLE] {people_daily.queue()} people queued for today")
    except Exception as e:
        print(f"  [PEOPLE] queue failed: {e}")
    run_metrics.write_desk()


def run_reply_handler():
    """
    Check inbox for replies and send follow-ups.
    Run this separately (e.g. daily cron, different from the main scrape loop).
    """
    print(f"[{datetime.now(timezone.utc).isoformat()}] Checking replies...")

    # Each external call is isolated so one failure still records the others'
    # work. An unhandled crash would otherwise lose all metrics for the run.
    reply_stats: dict = {}
    followups_sent = 0
    wa_sent = 0
    errors: list[str] = []

    try:
        reply_stats = reply_handler.run(since_days=7) or {}
    except Exception as e:
        errors.append(f"replies:{type(e).__name__}")
        print(f"    [replies] inbox check failed: {e}")
    if reply_stats.get("inbox_error"):
        errors.append(f"inbox:{reply_stats['inbox_error']}")

    try:
        # Without the inbox we don't know who said STOP or answered already.
        if errors:
            print("    [followups] skipped: the replies could not be checked first")
        else:
            followups_sent = reply_handler.send_follow_ups(max_per_run=20) or 0
    except Exception as e:
        errors.append(f"followups:{type(e).__name__}")
        print(f"    [followups] send failed: {e}")

    try:
        wa_sent = whatsapp.process_whatsapp_replies(max_per_run=20) or 0
    except Exception as e:
        errors.append(f"whatsapp:{type(e).__name__}")
        print(f"    [whatsapp] reply processing failed: {e}")

    print("Reply handling complete.")

    metrics = {
        "inbox_msgs": reply_stats.get("inbox_msgs", 0),
        "replies_handled": reply_stats.get("replies_handled", 0),
        "replies_new": reply_stats.get("replies_new", 0),
        "optouts": reply_stats.get("optouts", 0),
        "handoffs": reply_stats.get("handoffs", 0),
        "bounces": reply_stats.get("bounces", 0),
        "followups_sent": followups_sent,
        "whatsapp_followups_sent": wa_sent,
    }
    did_work = any(metrics.values())
    if errors:
        status = "error"
        summary = "Partial failure: " + ", ".join(errors)
    elif did_work:
        status = "ok"
        summary = (f"{metrics['replies_new']} new replies (handed to Shaurya), {metrics['followups_sent']} "
                   f"email follow-ups, {metrics['optouts']} opt-outs")
    else:
        status = "ok"
        summary = "Checked inbox + follow-up queue, nothing due"
    run_metrics.write(mode="replies", status=status, summary=summary, metrics=metrics)
    run_metrics.write_desk()


def run_analytics():
    """Refresh the niche_analytics tab manually."""
    rows = analytics.run()
    print(f"Analytics updated. {len(rows)} niches tracked.")
    for r in rows:
        print(f"  {r['niche']}: {r['booked_call_rate']:.1%} booked ({r['total_sent']} sent)")


def run_audit_verify(tail_n: int = 20):
    """Verify the audit chain and print the most recent records."""
    result = audit.verify_chain()
    print(f"Audit log: {audit.path}")
    print(f"Chain check: {result}")
    recent = audit.tail(tail_n)
    print(f"\nLast {len(recent)} record(s):")
    for r in recent:
        print(f"  {r['ts']:.0f}  {r['actor']:<14}  {r['action']:<6}  "
              f"{'OK ' if r['ok'] else 'ERR'}  {r['target']}  {r.get('detail', {})}")


if __name__ == "__main__":
    import sys
    mode = sys.argv[1] if len(sys.argv) > 1 else "pipeline"

    try:
        if mode == "ig_queue":
            from modules import ig_queue
            ig_queue.run()
        elif mode == "replies":
            run_reply_handler()
        elif mode == "analytics":
            run_analytics()
        elif mode == "audit":
            run_audit_verify()
        elif mode == "send-checked":
            print(f"Call-checked leads emailed: {send_checked()}")
        elif mode == "send-deferred":
            print(f"Deferred leads emailed: {send_deferred()}")
        else:
            run()
    except Exception as e:
        # Record the failure for the dashboard, then re-raise so CI still
        # surfaces a red run and the stack trace lands in the Actions log.
        run_metrics.write(mode=mode, status="error", summary=f"{type(e).__name__}: {e}")
        raise
