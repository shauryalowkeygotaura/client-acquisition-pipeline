"""
modules/reply_handler.py — Phase 4 upgrade

Checks Gmail INBOX for replies from leads.
Classifies each reply → generates a response → sends it → updates sheets.

Requires: GMAIL_ADDRESS, GMAIL_APP_PASSWORD env vars (same as email_sender).
Run this module from the pipeline daily (separate from the main send loop).

CTA Ladder (never skip a step). Touch 1 (modules/generator.py) asks only for permission
to send the free demo; by the time a lead reaches this module they have already said
something back, so the ask escalates to the meeting:
  Stage 1 (initial reply):     Confirm the free demo on their details, ask for a short meeting.
  Stage 2 (follow_up_1):       Ask again with two concrete windows. Still no link.
  Stage 3 (warm):              Drop the booking link.
  Stage 4 (follow_up_2):       Booking link once more, then stop.

Sender identity, the proof number and the offer all come from modules/persona.py — do not
restate them here, or the two halves of the conversation drift apart.
"""
import email as email_lib
import imaplib
import json
import logging
import os
import random
import re
import smtplib
from datetime import datetime, timezone
from email.mime.text import MIMEText
from html import unescape

from openai import OpenAI

from config import LLM_MODEL, LLM_BASE_URL
from modules import jev, names, persona, sheets_writer

log = logging.getLogger(__name__)

GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
BOOKING_LINK = os.getenv("BOOKING_LINK", "https://meet.google.com")  # Google Meet or Calendly link

IMAP_HOST = "imap.gmail.com"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587

# ── Reply classification ─────────────────────────────────────────────────────

_CLASSIFY_PROMPT = """
You are classifying a reply to a cold outreach email about an AI voice receptionist.

Reply text:
{reply}

Classify into exactly ONE of these categories:
- interested: they expressed curiosity, asked a question, want to know more, or said yes
- neutral: acknowledged but gave no clear signal (e.g. "thanks", "noted", "will think about it")
- objection: pushed back with a specific concern (cost, trust, timing, already have a solution, etc.)
- not_relevant: completely off-topic, auto-reply, wrong person, spam, or unsubscribe

Also extract:
- objection_type: if objection, what is the core concern? (cost/timing/trust/existing_solution/other). Empty string otherwise.
- brief_summary: 1 sentence summary of what they said.
- ready_to_meet: true if they agreed to a call or meeting, proposed or confirmed a time,
  asked for a meeting link, or asked questions that need the real person to answer
  (who the clinics are, credentials, pricing). false otherwise.

Return ONLY valid JSON with keys: category, objection_type, brief_summary, ready_to_meet.
""".strip()


def _classify_reply_jev(reply_text: str) -> dict:
    """Jev path: typed answers with probabilities instead of parsed LLM JSON.

    ready_to_meet uses a 0.5 cutoff on purpose: a false handoff costs Shaurya
    one email to read, a missed one lets the bot talk over a live meeting.
    """
    a = jev.evaluate(reply_text[:4000], {
        "category": jev.choice("Classify this reply to a cold email about an AI voice receptionist.", {
            "interested": "Curious, asked a question, wants to know more, or said yes",
            "neutral": "Acknowledged with no clear signal, e.g. thanks, noted",
            "objection": "Pushed back with a specific concern",
            "not_relevant": "Off-topic, auto-reply, wrong person, spam, or unsubscribe",
        }),
        "objection_type": jev.choice("If they pushed back, what is the core concern?", {
            "cost": None, "timing": None, "trust": None, "existing_solution": None,
            "other": None, "none": "No objection raised",
        }),
        "ready_to_meet": jev.noul(
            "They agreed to a call or meeting, proposed or confirmed a time, asked for a "
            "meeting link, or asked something only the real person can answer (which "
            "clinics use it, credentials, pricing)."),
    })
    obj = a["objection_type"]["choice"]
    return {
        "category": a["category"]["choice"],
        "objection_type": "" if obj == "none" else obj,
        "brief_summary": " ".join(reply_text.split())[:160],
        "ready_to_meet": a["ready_to_meet"]["noul"] >= 0.5,
    }


def _classify_reply(reply_text: str) -> dict:
    """Classify a reply: Jev first, Groq LLM as fallback.

    Returns {category, objection_type, brief_summary, ready_to_meet}."""
    if jev.available():
        try:
            return _classify_reply_jev(reply_text)
        except (jev.JevUnavailable, KeyError, TypeError) as e:
            log.warning("Jev classify failed (%s); falling back to Groq", e)
    if not GROQ_API_KEY:
        log.warning("GROQ_API_KEY not set — skipping classification")
        return {"category": "neutral", "objection_type": "", "brief_summary": reply_text[:100]}

    client = OpenAI(api_key=GROQ_API_KEY, base_url=LLM_BASE_URL)
    try:
        resp = client.chat.completions.create(
            model=LLM_MODEL,
            messages=[{"role": "user", "content": _CLASSIFY_PROMPT.format(reply=reply_text[:2000])}],
            temperature=0.2,
            max_tokens=300,
            response_format={"type": "json_object"},
        )
        raw = resp.choices[0].message.content or "{}"
        return json.loads(raw)
    except Exception as e:
        log.error("classify_reply LLM failed: %s", e)
        return {"category": "neutral", "objection_type": "", "brief_summary": ""}


# ── Response generation ──────────────────────────────────────────────────────

# Fallback copy, used only when the LLM is unavailable or errors. Kept in the
# student voice so a degraded run never sends a message in the old vendor frame
# — a prospect who got the school-project opener and then a sales rebuttal has
# caught us switching masks mid-conversation.
_OBJECTION_REBUTTALS = {
    "cost": (
        "Fair question, and the honest answer is the demo costs you nothing. "
        "I'd rather you see it working on your own clinic's details first and "
        "decide after that. Want me to set it up?"
    ),
    "timing": (
        "That's fair. Setting up the demo takes nothing from you though, and it "
        "takes me about a day. Want me to send it over when it's ready?"
    ),
    "trust": (
        "Reasonable, I wouldn't take my word for it either. "
        "Want me to send a short recording of it handling a call for a similar clinic? "
        "You can hear exactly how it sounds before deciding anything."
    ),
    "existing_solution": (
        "Got it, what are you using currently? "
        "I ask because most setups still miss calls after hours or during peak times. "
        "If yours doesn't, it's genuinely not worth switching."
    ),
    "other": (
        "Fair point. Happy to answer anything specific, or I can just set the demo "
        "up on your details so you can see exactly what it does. Would that help?"
    ),
}

# Used when there is no LLM and no specific objection to answer.
_DEFAULT_REPLY = (
    f"Thanks for getting back to me. I can set the demo up on {{}}'s own details "
    f"for free so you can hear it properly. Want me to?\n\n— {persona.SENDER_NAME}"
).replace("{}", "your clinic")

_RESPONSE_PROMPT = """
You are {sender_name}, a school student at {school}. You are NOT an agency, a company, or a
freelancer. You built a voice agent for a school project and this business replied to you.
Write a reply FROM {sender_name} TO the business owner at {company_name}.

Keep the frame you opened with. You are still the student — do not graduate into a vendor the
moment they show interest. No "our team", no "we", no "clients", no pricing, no packages.

Context:
- Business type: {niche}
- Their reply (summary): {brief_summary}
- Their full reply: {reply_text}
- Reply category: {category}
- Objection type (if any): {objection_type}
- Conversation stage: {stage}

This is a DRAFT for Shaurya to edit and send himself. Goal: a yes to setting up the free week
on their clinic (after-hours calls only, one code on, one code off, free, for his school project).
If they said yes: thank them in one line and ask for the ONE thing he needs next: the clinic's
main number and their opening hours. If they asked a question, answer it in plain words.
If they want to see it first: offer to send a short video of it answering a call.
HONESTY (hard): never invent a fact. No client names, no "confidentiality", no "privacy" excuses,
no results, no meeting links. If you don't know an answer, write [SHAURYA: answer this] instead.

Hard rules:
- 30 to 70 words. Short sentences. No buzzwords. No "I hope". Sound like a real human.
- "I" = {sender_name}, the student. "You/your" = the business owner.
- Sign off: — {sender_name}

Return ONLY the reply text. No JSON, no subject line, no explanation.
""".strip()


def _generate_response(lead: dict, classification: dict, reply_text: str = "") -> str:
    """LLM-powered response for every category. Hardcoded rebuttals are fallback only."""
    category = classification.get("category", "neutral")
    objection_type = classification.get("objection_type", "other")
    stage = lead.get("conversation_stage", "initial")

    if not GROQ_API_KEY:
        if category == "objection":
            return _OBJECTION_REBUTTALS.get(objection_type, _OBJECTION_REBUTTALS["other"])
        return _DEFAULT_REPLY

    client = OpenAI(api_key=GROQ_API_KEY, base_url=LLM_BASE_URL)
    try:
        resp = client.chat.completions.create(
            model=LLM_MODEL,
            messages=[{"role": "user", "content": _RESPONSE_PROMPT.format(
                company_name=lead.get("company_name", "your business"),
                niche=lead.get("niche", "service business"),
                brief_summary=classification.get("brief_summary", ""),
                reply_text=reply_text[:500],
                category=category,
                objection_type=objection_type or "none",
                stage=stage,
                booking_link=BOOKING_LINK,
                sender_name=persona.SENDER_NAME,
                school=persona.SCHOOL,
            )}],
            temperature=0.55,
            max_tokens=200,
        )
        text = (resp.choices[0].message.content or "").strip()
        if text:
            return text
        raise ValueError("empty LLM response")
    except Exception as e:
        log.error("generate_response LLM failed: %s — using fallback", e)
        if category == "objection":
            return _OBJECTION_REBUTTALS.get(objection_type, _OBJECTION_REBUTTALS["other"])
        return _DEFAULT_REPLY


# ── Gmail IMAP + SMTP ────────────────────────────────────────────────────────

class InboxUnread(RuntimeError):
    """An inbox could not be read. `messages` holds what did arrive from it and the others."""

    def __init__(self, reason: str, messages: list[dict]):
        super().__init__(reason)
        self.messages = messages


def _inboxes() -> list[tuple[str, str]]:
    """Every Gmail account we send from. Relay accounts (smtp_host) forward their replies to Gmail."""
    from .email_sender import _load_accounts
    boxes = {}
    if GMAIL_ADDRESS and GMAIL_APP_PASSWORD:
        boxes[GMAIL_ADDRESS.lower()] = (GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
    for acct in _load_accounts():
        if (acct.get("smtp_host") or SMTP_HOST).strip().lower() == SMTP_HOST:
            boxes.setdefault(acct["address"].lower(), (acct["address"], acct["password"]))
    return list(boxes.values())


def _fetch_inbox_replies(since_date: str) -> list[dict]:
    """
    Fetch emails received since since_date (DD-Mon-YYYY format, e.g. '01-Apr-2026')
    in every account we send from. Returns list of {from_addr, subject, body, message_id}.
    Raises InboxUnread if any account failed: an unread inbox must not pass for an empty one,
    or people who said STOP get a follow-up.
    """
    boxes = _inboxes()
    if not boxes:
        log.error("Gmail credentials not set — cannot check inbox")
        raise InboxUnread("no Gmail credentials", [])
    replies, failed = [], []
    for address, password in boxes:
        try:
            _read_inbox(address, password, since_date, replies)
        except Exception as e:
            log.error("IMAP fetch failed: %s", e)
            failed.append(type(e).__name__)
    if failed:
        raise InboxUnread(f"{len(failed)} of {len(boxes)} inboxes failed ({', '.join(failed)})", replies)
    return replies


def _html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<(style|script|head)\b.*?</\1>", "", html)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", text)
    return unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ").strip()


def _is_auto_reply(msg) -> bool:
    """Out-of-office and "we got your email" machines say so in their headers (RFC 3834)."""
    auto = str(msg.get("Auto-Submitted", "no")).split(";")[0].strip().lower()
    return (auto not in ("", "no") or bool(msg.get("X-Autoreply") or msg.get("X-Autorespond"))
            or str(msg.get("Precedence", "")).strip().lower() == "auto_reply")


def _read_inbox(address: str, password: str, since_date: str, replies: list[dict]) -> None:
    """Append one account's messages to `replies`."""
    mail = imaplib.IMAP4_SSL(IMAP_HOST)
    mail.login(address, password)
    mail.select("INBOX")

    _, data = mail.search(None, f'(SINCE "{since_date}" NOT FROM "{address}")')
    msg_ids = data[0].split()

    for mid in msg_ids:
        _, msg_data = mail.fetch(mid, "(RFC822)")
        raw = msg_data[0][1]
        msg = email_lib.message_from_bytes(raw)

        from_addr = email_lib.utils.parseaddr(msg.get("From", ""))[1].lower()
        subject = msg.get("Subject", "")
        body = ""

        # Plain text if there is any, else the HTML with its tags removed.
        for kind in ("text/plain", "text/html"):
            for part in msg.walk():
                if part.get_content_type() == kind:
                    payload = part.get_payload(decode=True)
                    if payload:
                        body = payload.decode(errors="replace")
                        break
            if body.strip():
                if kind == "text/html":
                    body = _html_to_text(body)
                break

        # Strip quoted reply history (keep only the new content)
        body = re.split(r'\n[>\-]{3,}|\nOn .+ wrote:', body)[0].strip()

        try:
            received = email_lib.utils.parsedate_to_datetime(msg.get("Date", ""))
            if received.tzinfo is None:
                received = received.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            received = None

        replies.append({
            "from_addr": from_addr,
            "subject": subject,
            "body": body[:3000],
            "message_id": msg.get("Message-ID", ""),
            "received_at": received,
            "thread_ids": re.findall(r"<[^<>\s]+>", f"{msg.get('In-Reply-To', '')} {msg.get('References', '')}"),
            "auto": _is_auto_reply(msg),
        })

    mail.logout()


def _send_reply(
    to_addr: str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
    references: str | None = None,
    sender_account: str | None = None,
    kind: str = "reply",
    company: str = "",
) -> bool:
    """
    Send a reply via Gmail SMTP.
    - kind: "reply" | "followup" go through the kill switch and send_gate;
      "notice" (the handoff email to Shaurya himself) is exempt, so a pause
      can never silence the alert that a lead is waiting.
    - in_reply_to / references: thread the email inside the original conversation.
    - sender_account: send from the same address that sent email 1 (rotation safety).
    """
    from email.utils import formatdate, make_msgid

    # Resolve credentials: prefer the stored sender_account, fall back to env default
    from_addr = sender_account or GMAIL_ADDRESS
    password = None
    if sender_account:
        # Look up password from GMAIL_ACCOUNTS JSON
        import json as _json
        raw = os.getenv("GMAIL_ACCOUNTS")
        if raw:
            try:
                accounts = _json.loads(raw)
                match = next((a for a in accounts if a.get("address") == sender_account), None)
                if match:
                    password = match.get("password")
            except Exception:
                pass
    if not password:
        password = GMAIL_APP_PASSWORD

    if not from_addr or not password:
        log.error("No Gmail credentials available for reply send.")
        return False

    if kind != "notice":
        from . import send_gate, sending_control
        if sending_control.is_paused():
            log.warning("Sending paused (%s); not sending %s to %s",
                        sending_control.status().get("reason"), kind, company or "lead")
            return False
        reasons = send_gate.check(subject, body, kind)
        if reasons:
            log.warning("send_gate blocked %s to %s: %s", kind, company or "lead", reasons)
            send_gate.record(company, kind, reasons)
            return False

    from .security_utils import get_audit_log, redact_text
    audit = get_audit_log()
    try:
        msg = MIMEText(body, "plain")
        msg["From"] = from_addr
        msg["To"] = to_addr
        msg["Subject"] = subject if (kind == "notice" or subject.lower().startswith("re:")) else f"Re: {subject}"
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid()
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = references or in_reply_to
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(from_addr, password)
            server.send_message(msg)
        audit.append("reply_handler", "send", to_addr, ok=True,
                     detail={"channel": "email", "kind": "reply_or_followup",
                             "message_id": msg["Message-ID"], "sender": from_addr,
                             "in_reply_to": in_reply_to or ""})
        return True
    except Exception as e:
        log.error("Reply send failed to %s: %s", to_addr, redact_text(str(e)))
        audit.append("reply_handler", "send", to_addr, ok=False,
                     detail={"channel": "email", "kind": "reply_or_followup",
                             "error": redact_text(str(e))})
        return False


# ── Next conversation stage ──────────────────────────────────────────────────

def _next_stage(current: str, category: str) -> str:
    if category == "not_relevant":
        return "dead"
    if current == "initial":
        return "follow_up_1"
    if current == "follow_up_1":
        return "follow_up_2"
    if category == "interested":
        return "warm"
    return current


# ── Main entry point ─────────────────────────────────────────────────────────

def run(since_days: int = 7):
    """
    Check Gmail for replies from leads in the sheet.
    since_days: how far back to search (default 7 days).
    """
    from datetime import timedelta
    since_dt = datetime.now(timezone.utc) - timedelta(days=since_days)
    since_date = since_dt.strftime("%d-%b-%Y")

    unread = ""
    try:
        inbox = _fetch_inbox_replies(since_date)
    except InboxUnread as e:  # handle what did arrive, and tell the caller
        inbox, unread = e.messages, str(e)
    if not inbox:
        log.info("reply_handler: no new inbox messages since %s", since_date)
        return {"inbox_msgs": 0, "replies_handled": 0, "optouts": 0, "inbox_error": unread}

    # Build email→lead index from sheet
    leads = sheets_writer.get_all_leads()
    email_to_lead = {
        (lead.get("email") or "").lower(): lead
        for lead in leads
        if lead.get("email")
    }

    # Bounces first: a delivery-failure notice is not a reply, and its sender
    # (mailer-daemon) is never a lead, so it would otherwise be ignored and the
    # dead address would keep getting follow-ups.
    bounced_now, inbox = _handle_bounces(inbox, email_to_lead)
    _bounce_rate_guard(leads)

    # People answer from another address than the one we wrote to. The thread still
    # says which lead it is. Machines are dropped: an out-of-office used to close the
    # lead, and the owner's real answer after it was then ignored.
    by_message_id = {(lead.get("message_id") or "").strip(): lead for lead in leads if lead.get("message_id")}
    people = []
    for msg in inbox:
        if msg.get("auto"):
            continue
        if msg["from_addr"] not in email_to_lead:
            lead = next((by_message_id[i] for i in msg.get("thread_ids", ()) if i in by_message_id), None)
            if lead:
                email_to_lead[msg["from_addr"]] = lead
        people.append(msg)
    inbox = people

    replies_handled = 0  # bot-sent replies: always 0 since 2026-11-20 (drafts only)
    replies_new = 0      # unique leads whose NEW reply arrived this run
    optouts = 0
    handoffs = 0

    # One reply per lead per run, answering only their NEWEST message. The
    # search window is 7 days and holds every message they ever sent in it, so
    # looping over all of them re-answered old mail on every run: on 2026-09-24
    # one clinic owner got 4 replies in 23 seconds to questions already settled.
    latest: dict[str, dict] = {}
    for msg in inbox:
        prev = latest.get(msg["from_addr"])
        if prev is None or (msg["received_at"] or _EPOCH) >= (prev["received_at"] or _EPOCH):
            latest[msg["from_addr"]] = msg

    for msg in latest.values():
        sender = msg["from_addr"]
        lead = email_to_lead.get(sender)
        if not lead:
            continue  # Not one of our leads

        slug = lead.get("slug")
        if not slug:
            continue

        # Skip dead, booked, closed, or handed-to-Shaurya conversations
        stage = lead.get("conversation_stage", "initial")
        if stage in ("dead", "booked", "closed", "handoff"):
            continue

        # Already answered: replied_at is stamped after every handled message,
        # so anything received before it was dealt with on an earlier run.
        if _already_handled(msg, lead):
            continue
        if lead.get("opted_out", "no") == "yes":
            continue

        log.info("Processing reply from %s (%s)", sender, lead.get("company_name"))

        if _is_opt_out(msg["body"]):
            log.info("Opt-out received from %s — marking opted_out=yes", sender)
            for row in [lead, *sheets_writer.rows_sharing_inbox(lead, leads)]:
                if row.get("slug"):
                    sheets_writer.update_field(row["slug"], "opted_out", "yes")
                    sheets_writer.update_reply(row["slug"], "not_relevant", "dead")
            optouts += 1
            continue

        classification = _classify_reply(msg["body"])
        category = classification.get("category", "neutral")
        objection_type = classification.get("objection_type", "")

        if category == "not_relevant":
            sheets_writer.update_reply(slug, "not_relevant", "dead")
            continue

        # 2026-11-20: the bot NEVER writes to a lead who has replied. On
        # 2026-09-17 a warm lead (agreed to a call, asked for a demo link) got
        # 17 bot emails in 7 days, contradicting each other and inventing
        # "student confidentiality agreements". A human reply is worth more than
        # any speed the bot buys. Every real reply now goes to Shaurya with a
        # suggested draft; he edits and sends it himself from the same thread.
        draft = _generate_response(lead, classification, reply_text=msg["body"])
        _notify_handoff(lead, msg, classification, draft=draft)
        sheets_writer.update_reply(slug, category, "handoff", objection_type)
        handoffs += 1
        replies_new += 1
        log.info("Reply from %s handed to Shaurya (category=%s)", sender, category)

    return {
        "inbox_msgs": len(inbox),
        "replies_handled": replies_handled,
        "replies_new": replies_new,
        "optouts": optouts,
        "handoffs": handoffs,
        "bounces": bounced_now,
        "inbox_error": unread,
    }


# "stop" alone or as a request. Not "can you stop by on Saturday?", which used to
# close a warm lead without telling anyone. Anything unclear goes to Shaurya anyway.
_OPT_OUT = re.compile(
    r"(?:^|[.,!;:]|\bplease\b|\bkindly\b)\s*stop(?:\s+(?:please|now|it|all|this|thanks|thank you))?\s*(?:[.,!;(]|$)"
    r"|\bstop\s+(?:e-?mailing|mailing|contacting|messaging|writing|sending|spamming)\b"
    r"|\bunsubscribe\b|\bopt(?:ing)?[ -]?out\b"
    r"|\bremove\s+(?:me|us|my|our|this)\b"
    r"|\b(?:do not|don['\u2019]?t|never)\s+(?:e-?mail|contact|message|write to)\s+(?:me|us)\b",
    re.I | re.M)


def _is_opt_out(body: str) -> bool:
    return bool(re.search(r"\bSTOP\b", body) or _OPT_OUT.search(body))


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


# ── Bounces (borrowed from Harvey's handler, 2026-10-01) ─────────────────────

_DSN_SENDER = re.compile(r"^(mailer-daemon|postmaster)@", re.I)
_DSN_SUBJECT = re.compile(r"delivery status notification|undeliverable|"
                          r"mail delivery (failed|subsystem)|returned mail|"
                          r"address not found|failure notice", re.I)
# "Still trying" notices come from the same sender. The address may be fine.
_DSN_DELAY = re.compile(r"\A.*\bdelay(?:ed)?\b|delivery incomplete|will (?:retry|be retried)", re.I)
_EMAIL_IN_TEXT = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _handle_bounces(inbox: list[dict], email_to_lead: dict) -> tuple[int, list[dict]]:
    """Mark leads whose address bounced as dead. Returns (count, non-bounce msgs)."""
    keep, bounced = [], 0
    for msg in inbox:
        if not (_DSN_SENDER.match(msg["from_addr"]) or _DSN_SUBJECT.search(msg["subject"] or "")):
            keep.append(msg)
            continue
        if _DSN_DELAY.search(f"{msg['subject']}\n{msg['body']}"):
            continue
        for addr in _EMAIL_IN_TEXT.findall(msg["body"] or ""):
            lead = email_to_lead.get(addr.lower())
            if lead and lead.get("status") != "bounced" and lead.get("slug"):
                sheets_writer.update_field(lead["slug"], "status", "bounced")
                sheets_writer.update_reply(lead["slug"], "not_relevant", "dead")
                lead["status"] = "bounced"
                bounced += 1
                log.warning("Bounce: %s (%s) marked dead", lead.get("company_name"), addr)
                break
    return bounced, keep


def _bounce_rate_guard(leads: list[dict]) -> None:
    """Pause all sending if >= BOUNCE_PAUSE_RATE of the last 14 days bounced."""
    from datetime import timedelta
    from . import sending_control
    cutoff = datetime.now(timezone.utc) - timedelta(days=14)
    sent = bounced = 0
    for lead in leads:
        if lead.get("email_sent") != "TRUE":
            continue  # LinkedIn messages and inbound leads also stamp sent_at
        try:
            at = datetime.fromisoformat((lead.get("sent_at") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if at >= cutoff:
            sent += 1
            bounced += lead.get("status") == "bounced"
    if sending_control.check_bounce_rate(sent, bounced):
        log.error("SENDING PAUSED: %s", sending_control.status().get("reason"))


def _already_handled(msg: dict, lead: dict) -> bool:
    """True when this message arrived before the lead's last handled reply."""
    received = msg.get("received_at")
    replied_raw = lead.get("replied_at") or ""
    if not received or not replied_raw:
        return False
    try:
        replied = datetime.fromisoformat(replied_raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if replied.tzinfo is None:
        replied = replied.replace(tzinfo=timezone.utc)
    return received <= replied


def _notify_handoff(lead: dict, msg: dict, classification: dict, draft: str = "") -> None:
    """Email Shaurya (to himself) that a lead replied, with a suggested draft."""
    if not GMAIL_ADDRESS:
        log.error("Handoff for %s but GMAIL_ADDRESS unset; no notice sent", lead.get("slug"))
        return
    body = (
        f"{lead.get('company_name', 'A lead')} replied. The bot has NOT answered and never will; "
        f"reply yourself in their thread.\n\n"
        f"From: {msg['from_addr']}\n"
        f"Category: {classification.get('category', '')}\n"
        f"Summary: {classification.get('brief_summary', '')}\n\n"
        f"Their message:\n{msg['body'][:1500]}\n\n"
        f"---- Suggested draft (edit before sending; anything in [brackets] is for you) ----\n"
        f"{draft or '(no draft generated)'}\n"
    )
    if not _send_reply(GMAIL_ADDRESS, f"REPLY WAITING: {lead.get('company_name', msg['from_addr'])}", body,
                       kind="notice"):
        log.error("Handoff notice for %s failed to send; check the sheet for stage=handoff",
                  lead.get("slug"))


# v3 per-channel follow-up caps. SMB B2B benchmarks show 5–7 touchpoints
# to first response, so the legacy cap of 3 was leaving money on the table.
# Override via env: EMAIL_FOLLOWUP_MAX=5 etc.
# 2026-11-20: 5 -> 2. Five near-identical nudges to people who never opened
# the first one tell Gmail the mail is unwanted. 3 touches total.
EMAIL_FOLLOWUP_MAX = int(os.getenv("EMAIL_FOLLOWUP_MAX", "2"))
WHATSAPP_FOLLOWUP_MAX = int(os.getenv("WHATSAPP_FOLLOWUP_MAX", "3"))
INSTAGRAM_FOLLOWUP_MAX = int(os.getenv("INSTAGRAM_FOLLOWUP_MAX", "2"))


def _safe_int(value) -> int:
    """Parse a sheet cell into an int, tolerating None/'' /non-numeric → 0."""
    try:
        return int(value) if value not in (None, "") else 0
    except (ValueError, TypeError):
        return 0


def _email_followup_count(lead: dict) -> int:
    """Take the max of new per-channel counter and legacy aggregate so partially
    migrated rows are handled correctly. Both fields are kept in sync going
    forward via sheets_writer.increment_channel_followup."""
    try:
        new = int(lead.get("email_follow_up_count") or 0)
    except (ValueError, TypeError):
        new = 0
    try:
        legacy = int(lead.get("follow_up_count") or 0)
    except (ValueError, TypeError):
        legacy = 0
    return max(new, legacy)


# Two wordings per touch so the same text never goes to every lead. No
# statistics, no estimates: the only facts are the offer and the short name.
_FU_TEMPLATES = {
    0: [
        "Just checking this reached you.\n\n"
        "The free week for {short} still stands.\n"
        "After-hours calls only.\n"
        "One code turns it on. One code turns it off.\n\n"
        "Want me to set it up? If not, no worries.\n\n{sender}",
        "Sending this once more in case it got buried.\n\n"
        "I can run it free for a week at {short}.\n"
        "Only on calls after closing.\n"
        "Your staff can switch it off in five seconds.\n\n"
        "Should I set it up? A no is fine too.\n\n{sender}",
    ],
    1: [
        "Last note from me.\n\n"
        "If after-hours calls at {short} ever become a problem, reply \"yes\".\n"
        "I'll set up the free week the same day.\n\n"
        "Good luck with the clinic.\n\n{sender}",
        "I won't email again after this.\n\n"
        "The offer for {short} stays open.\n"
        "One word, \"yes\", and I set up the free week.\n\n"
        "Thanks for reading.\n\n{sender}",
    ],
}


def _follow_up_body(n: int, short: str, sender: str) -> str:
    options = _FU_TEMPLATES.get(n) or _FU_TEMPLATES[max(_FU_TEMPLATES)]
    return random.choice(options).format(short=short, sender=sender)


def send_follow_ups(max_per_run: int = 10):
    """
    Send follow-up messages to leads who haven't replied.

    v3: cap is now per-channel. Email defaults to 5 touchpoints (was 3),
    matching SMB B2B benchmark of 5–7 to first response. Day windows
    extended accordingly. Legacy follow_up_count is still incremented so
    existing analytics/optimizer reads keep working.
    """
    from datetime import timedelta
    leads = sheets_writer.get_all_leads()
    sent_count = 0

    for lead in leads:
        if sent_count >= max_per_run:
            break

        slug = lead.get("slug")
        email = lead.get("email")
        sent_at_str = lead.get("sent_at", "")
        follow_up_count = _email_followup_count(lead)
        reply_status = lead.get("reply_status", "")
        stage = lead.get("conversation_stage", "initial")

        opted_out = lead.get("opted_out", "no")
        if not email or not sent_at_str or reply_status or follow_up_count >= EMAIL_FOLLOWUP_MAX:
            continue
        if stage in ("dead", "booked", "closed") or opted_out == "yes":
            continue
        if lead.get("email_sent") != "TRUE":
            continue  # sent_at is also stamped by a LinkedIn message

        try:
            sent_at = datetime.fromisoformat(sent_at_str.replace("Z", "+00:00"))
        except ValueError:
            continue

        days_since = (datetime.now(timezone.utc) - sent_at).days

        # 3 touches: day 0, day 4-6, day 10-12. Three days wide each, because this
        # job is off at weekends: day 4-5 after a Tuesday is Saturday and Sunday.
        windows = {0: (4, 6), 1: (10, 12)}
        win = windows.get(follow_up_count)
        if not win or not (win[0] <= days_since <= win[1]):
            continue

        company = lead.get("company_name", "your business")
        short = names.short_name(company)
        subject = lead.get("email_subject", "following up")
        sender = persona.SENDER_NAME
        body = _follow_up_body(follow_up_count, short, sender)

        msg_id = lead.get("message_id") or None
        sender_acct = lead.get("sender_account") or None

        sent = _send_reply(
            email, subject, body,
            in_reply_to=msg_id,
            references=msg_id,
            sender_account=sender_acct,
            kind="followup",
            company=company,
        )
        if sent:
            # v3: increment per-channel counter (also syncs legacy follow_up_count)
            try:
                sheets_writer.increment_channel_followup(slug, "email")
            except Exception as e:
                # Fall back to legacy increment if per-channel helper is missing
                log.warning("increment_channel_followup failed (%s) — using legacy", e)
                sheets_writer.increment_follow_up(slug)
            sent_count += 1
            log.info("Email follow-up %d/%d sent to %s (threaded=%s)",
                     follow_up_count + 1, EMAIL_FOLLOWUP_MAX, company, bool(msg_id))

    return sent_count
