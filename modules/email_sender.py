import json
import logging
import os
import re
import secrets
import smtplib
from datetime import datetime, timezone
from email import encoders
from email.charset import QP, Charset
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from pathlib import Path

log = logging.getLogger(__name__)

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
# Per inbox per day, after warmup (10 in week 1, 25 in week 2).
# Repo variable MAX_PER_ACCOUNT; Gmail cold email best practice is 50 or fewer.
MAX_PER_ACCOUNT = min(50, int(os.getenv("MAX_PER_ACCOUNT") or 50))

# Default MIMEText("plain", "utf-8") would base64-encode the body, which
# (a) breaks downstream payload inspection and (b) gets harsher spam scoring
# than quoted-printable on Gmail's promo filter.
_BODY_CHARSET = Charset("utf-8")
_BODY_CHARSET.body_encoding = QP

_EMAIL_RE = re.compile(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$')

# In-memory send counter per account per day.
# Key: "address|YYYY-MM-DD" → count sent today.
# Resets naturally on process restart (daily runs).
_send_counts: dict[str, int] = {}


def _load_accounts() -> list[dict]:
    """
    Load Gmail sender accounts from env.

    GMAIL_ACCOUNTS = JSON array:
        [{"address": "you@gmail.com", "password": "app-pw"}, ...]

    A domain mailbox (OpenInbox on Cloudflare, sending through Brevo/Resend)
    adds its relay, e.g.
        {"address": "shaurya@yourdomain.in", "password": "<smtp key>",
         "smtp_host": "smtp-relay.brevo.com", "smtp_port": 587,
         "login": "<brevo smtp login>"}
    Replies land in OpenInbox, which forwards a copy to Gmail, so the IMAP
    reply loop keeps working unchanged.

    Falls back to the original GMAIL_ADDRESS + GMAIL_APP_PASSWORD pair
    so existing setups keep working without any config change.
    """
    raw = os.getenv("GMAIL_ACCOUNTS")
    if raw:
        try:
            accounts = json.loads(raw)
            valid = [a for a in accounts if a.get("address") and a.get("password")]
            if valid:
                return valid
        except json.JSONDecodeError:
            log.error("GMAIL_ACCOUNTS is not valid JSON — falling back to GMAIL_ADDRESS")

    addr = os.getenv("GMAIL_ADDRESS")
    pwd = os.getenv("GMAIL_APP_PASSWORD")
    if addr and pwd:
        return [{"address": addr, "password": pwd}]
    return []


# Relays an account may name. Whitelist, not free text: a typo'd or injected
# host must not receive the SMTP password.
_ALLOWED_SMTP_HOSTS = {"smtp.gmail.com", "smtp-relay.brevo.com", "smtp.resend.com",
                       "in-v3.mailjet.com"}


def _smtp_target(acct: dict) -> tuple[str, int, str]:
    """(host, port, login) for an account. Gmail when nothing is set."""
    host = str(acct.get("smtp_host") or SMTP_HOST).strip().lower()
    if host not in _ALLOWED_SMTP_HOSTS:
        raise smtplib.SMTPException(f"smtp_host {host!r} is not an allowed relay")
    try:
        port = int(acct.get("smtp_port") or SMTP_PORT)
    except (TypeError, ValueError):
        port = SMTP_PORT
    if port not in (25, 587, 2525):
        raise smtplib.SMTPException(f"smtp_port {port} is not a STARTTLS port")
    return host, port, str(acct.get("login") or acct["address"])


def _pick_account(accounts: list[dict]) -> dict | None:
    """Return the account with the fewest sends today, or None if all are maxed.

    v3: each account's effective cap is min(MAX_PER_ACCOUNT, warmup_cap).
    Warmup cap ramps 10 → 25 → 50/day across the first 3 weeks of an account's
    life. Legacy accounts without a warmup row default to MAX_PER_ACCOUNT.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    best = None
    best_count = MAX_PER_ACCOUNT + 1
    from . import sender_auth
    for acct in accounts:
        # A domain without SPF, DKIM and DMARC lands in spam and drags its
        # reputation down with it: never send from one.
        if not sender_auth.usable(acct):
            continue
        key = f"{acct['address']}|{today}"
        count = _send_counts.get(key, 0)
        # v3 warmup-adjusted cap
        try:
            from . import sender_warmup
            warmup_cap = sender_warmup.daily_cap_for(acct["address"])
        except Exception as e:
            log.debug("sender_warmup unavailable (%s) — using MAX_PER_ACCOUNT", e)
            warmup_cap = MAX_PER_ACCOUNT
        effective_cap = min(MAX_PER_ACCOUNT, warmup_cap)
        if count < effective_cap and count < best_count:
            best = acct
            best_count = count
    return best


def _increment_count(address: str) -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    key = f"{address}|{today}"
    _send_counts[key] = _send_counts.get(key, 0) + 1


def _clean_email(raw: str) -> str | None:
    cleaned = raw.strip()
    return cleaned if _EMAIL_RE.match(cleaned) else None


def generate_opt_out_token() -> str:
    """Generate a short URL-safe token for the unsubscribe footer."""
    return secrets.token_urlsafe(16)


def _unsubscribe_footer(token: str) -> str:
    return f"\n\n---\nTo stop receiving these emails, reply with STOP (ref: {token[:8]})."


def build_message(
    data: dict,
    from_addr: str,
    in_reply_to: str | None = None,
    references: str | None = None,
    attach_path: str | Path | None = None,
    demo_anchor: tuple[str, str] | None = None,
):
    """Build the outreach email.

    attach_path  COLD distribution: a small mp4 attached to the message (the
                 personalized pitch video). Promotes the body to a multipart.
    demo_anchor  WARM distribution: a (label, url) pair appended as ONE
                 descriptive labelled link (never a bare pasted URL, one max).

    With neither set the result is byte-for-byte the original plain MIMEText, so
    the existing cold campaign and all tests are unaffected.
    """
    body = data["email_body"]
    # Warm: one labelled link, placed above the opt-out footer. Cold never gets here.
    if demo_anchor:
        label, url = demo_anchor
        body += f"\n\n{label}: {url}"
    # No "reply STOP" footer (removed 2026-09-25 at Shaurya's call): it read as
    # bulk mail under a one-to-one student message. Inbound STOP replies are
    # still honoured by reply_handler, and the token is still stored per lead.

    # Plain text only: HTML triggers Gmail promo-tab routing and stricter
    # Outlook spam scoring. Body uses real \n paragraph breaks (SMTP preserves).
    text_part = MIMEText(body, "plain", _BODY_CHARSET)

    msg = text_part
    if attach_path is not None:
        # COLD video attach -> multipart/mixed (text part + the mp4).
        try:
            mp4 = Path(attach_path)
            payload = mp4.read_bytes()
            wrapper = MIMEMultipart("mixed")
            wrapper.attach(text_part)
            part = MIMEBase("video", "mp4")
            part.set_payload(payload)
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment", filename=mp4.name)
            wrapper.attach(part)
            msg = wrapper
        except OSError as e:
            # Missing/unreadable file: fall back to the plain text part. We do
            # NOT substitute a bare link: a cold lead never gets a URL.
            log.warning("Could not attach video %s (%s) - sending text only", attach_path, e)
            msg = text_part

    msg["From"] = from_addr
    msg["To"] = data["email"]
    msg["Subject"] = data["email_subject"]
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid()

    # Threading headers — makes follow-ups appear in the same Gmail thread
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to

    return msg


def send(
    data: dict,
    in_reply_to: str | None = None,
    references: str | None = None,
    force_account: str | None = None,
) -> tuple[bool, str, str]:
    """
    Send an email. Returns (success, message_id, sender_address).

    Args:
        data:          Lead dict — must have "email", "email_body", "email_subject".
        in_reply_to:   Message-ID of email 1, so follow-ups thread in Gmail.
        references:    Same as in_reply_to for simple chains.
        force_account: Use this exact address (for follow-ups that must match
                       the original sender account).
    """
    raw_email = data.get("email")
    if not raw_email:
        return False, "", ""

    email = _clean_email(raw_email)
    if not email:
        print(f"      [EMAIL ERROR] Invalid email format: {raw_email}")
        log.warning("Skipping invalid email: %r", raw_email)
        return False, "", ""

    # Defense in depth — researcher already filters generics, but if anything
    # slipped through (Apollo edge case, hand-imported lead) refuse to send.
    try:
        from . import researcher
        if researcher.is_generic_mailbox(email):
            print(f"      [EMAIL SKIP] {email} is a role mailbox, not a person")
            log.info("Skipping role mailbox: %s", email)
            return False, "", ""
    except Exception:
        pass

    # Kill switch + deterministic gate (send_gate.py). Both are hard stops:
    # a paused pipeline or a failed check never reaches SMTP.
    from . import send_gate, sending_control
    if sending_control.is_paused():
        print(f"      [EMAIL PAUSED] {sending_control.status().get('reason')}")
        return False, "", ""
    reasons = send_gate.check(data.get("email_subject", ""), data.get("email_body", ""), "cold")
    if reasons:
        print(f"      [GATE BLOCKED] {data.get('company_name', email)}: {'; '.join(reasons)}")
        log.warning("send_gate blocked %s: %s", data.get("company_name"), reasons)
        send_gate.record(data.get("company_name", ""), "cold", reasons)
        return False, "", ""

    # Optional pre-flight SMTP probe — catches typo'd or dead mailboxes.
    if os.getenv("SMTP_VERIFY_BEFORE_SEND") == "1":
        try:
            from . import email_finder
            if not email_finder.verify(email):
                print(f"      [EMAIL SKIP] {email} failed SMTP RCPT verification")
                log.info("SMTP probe rejected %s — skipping send", email)
                return False, "", ""
        except Exception as e:
            log.debug("SMTP verify error (non-fatal): %s", e)

    data = {**data, "email": email}

    accounts = _load_accounts()
    if not accounts:
        print("      [EMAIL ERROR] No Gmail accounts configured. Check .env file.")
        log.error("No Gmail accounts configured. Set GMAIL_ACCOUNTS or GMAIL_ADDRESS.")
        return False, "", ""

    if force_account:
        acct = next((a for a in accounts if a["address"] == force_account), None)
        if not acct:
            print(f"      [EMAIL ERROR] Force account {force_account} not found in config.")
            log.error("force_account %s not in GMAIL_ACCOUNTS — skipping.", force_account)
            return False, "", ""
    else:
        acct = _pick_account(accounts)
        if not acct:
            print("      [EMAIL ERROR] Daily limit reached for all Gmail accounts.")
            log.warning("All Gmail accounts at daily limit (%d/day). Skipping send.", MAX_PER_ACCOUNT)
            return False, "", ""

    # ── Distribution (feature f): cold attaches the video, warm gets the link ──
    # Centralized in modules/delivery so every channel agrees. Best-effort: any
    # planning hiccup falls back to a plain text-only send (and never a link).
    attach_path = None
    demo_anchor = None
    if os.getenv("DELIVERY_DISABLE") != "1":
        try:
            from . import delivery
            assets = delivery.email_assets(data)
            attach_path = assets.get("attach_path")
            demo_anchor = assets.get("anchor")
        except Exception as e:
            log.debug("delivery planning failed (%s) - sending plain text", e)

    msg = build_message(data, from_addr=acct["address"],
                        in_reply_to=in_reply_to, references=references,
                        attach_path=attach_path, demo_anchor=demo_anchor)
    sent_message_id = msg["Message-ID"]

    try:
        host, port, login = _smtp_target(acct)
        with smtplib.SMTP(host, port, timeout=30) as server:
            server.starttls()
            server.login(login, acct["password"])
            server.send_message(msg)
        _increment_count(acct["address"])
        # v3: record this send to the warmup tab. Best-effort — never blocks.
        try:
            from . import sender_warmup
            sender_warmup.record_send(acct["address"])
        except Exception as e:
            log.debug("sender_warmup.record_send failed (%s) — non-fatal", e)
        return True, sent_message_id, acct["address"]
    except smtplib.SMTPAuthenticationError:
        log.error("Gmail auth failed for %s. Check app password.", acct["address"])
        return False, "", ""
    except smtplib.SMTPRecipientsRefused as e:
        for recipient, (code, msg_bytes) in e.recipients.items():
            log.error("Recipient refused — %s (code %d): %s",
                      recipient, code, msg_bytes.decode(errors="replace"))
        return False, "", ""
    except smtplib.SMTPException as e:
        log.error("SMTP error sending to %s: %s", email, e)
        return False, "", ""
    except OSError as e:
        log.error("Network error sending to %s: %s", email, e)
        return False, "", ""
