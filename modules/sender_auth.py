"""Does a sending domain prove who it is? Gmail and Outlook check before inboxing.

Since 2024 Gmail and Outlook require SPF, DKIM and DMARC from anyone sending
them volume; mail without them goes to spam or is rejected. A gmail.com or
outlook.com address is covered by Google and Microsoft. A custom-domain inbox
is covered only if its DNS says so, and one bad week on a domain is remembered
long after the records are fixed. So an account whose domain fails the check
is never used, and the run log says exactly which record is missing.
"""
from __future__ import annotations

import logging
import re

import dns.exception
import dns.resolver

log = logging.getLogger(__name__)

# Providers that sign as their own domain: nothing to check.
_PROVIDER_DOMAINS = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com"}

# Where each relay publishes its DKIM key when the account names no selector.
_DKIM_SELECTORS = {
    "smtp-relay.brevo.com": ("brevo1", "brevo2"),
    "smtp.resend.com": ("resend",),
    "in-v3.mailjet.com": ("mailjet",),
    "smtp.gmail.com": ("google",),
}

# An empty p= means the key was revoked.
_KEY = re.compile(r"(?:^|;)\s*p=[A-Za-z0-9+/]")

_cache: dict[tuple, list[str]] = {}


def _txt(name: str) -> list[str]:
    try:
        answer = dns.resolver.resolve(name, "TXT", lifetime=5)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers,
            dns.exception.Timeout):
        return []
    return [b"".join(r.strings).decode("utf-8", "replace") for r in answer]


def problems(address: str, smtp_host: str = "", dkim_selector: str = "") -> list[str]:
    """What stops this account's mail from passing SPF, DKIM and DMARC. [] = fine."""
    domain = address.rsplit("@", 1)[-1].strip().lower()
    if domain in _PROVIDER_DOMAINS:
        return []
    key = (domain, smtp_host, dkim_selector)
    if key in _cache:
        return _cache[key]

    found: list[str] = []
    spf = [t for t in _txt(domain) if t.lower().startswith("v=spf1")]
    if len(spf) != 1:
        found.append(f"{domain}: needs exactly one SPF record (v=spf1), has {len(spf)}")
    if not any(t.lower().startswith("v=dmarc1") for t in _txt(f"_dmarc.{domain}")):
        found.append(f"_dmarc.{domain}: no DMARC record (v=DMARC1)")
    selectors = (dkim_selector,) if dkim_selector else _DKIM_SELECTORS.get(smtp_host, ())
    if not selectors:
        found.append(f"{domain}: set dkim_selector on this account so DKIM can be checked")
    elif not any(_KEY.search(t) for s in selectors for t in _txt(f"{s}._domainkey.{domain}")):
        found.append(f"{domain}: no DKIM key at {' or '.join(s + '._domainkey' for s in selectors)}")
    _cache[key] = found
    return found


def usable(acct: dict) -> bool:
    found = problems(acct.get("address", ""), str(acct.get("smtp_host") or "").lower(),
                     str(acct.get("dkim_selector") or ""))
    for p in found:
        log.error("Not sending from %s: %s", acct.get("address"), p)
        print(f"      [SENDER AUTH] not using {acct.get('address')}: {p}")
    return not found
