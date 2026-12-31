import logging
import os
import re
import socket
from urllib.parse import unquote, urlparse

import dns.resolver
from firecrawl import FirecrawlApp
from serpapi import GoogleSearch  # pip: google-search-results

from . import site_reader, site_signals

log = logging.getLogger(__name__)

FIRECRAWL_API_KEY = os.getenv("FIRECRAWL_API_KEY")

# Set on the first "out of credits" answer. The 2026-12-15 run asked 761 more
# times after the first refusal.
_firecrawl_spent = False


def parse_domain(website: str) -> str | None:
    """Extract bare domain from a URL (duplicated from scraper to avoid circular import)."""
    if not website:
        return None
    parsed = urlparse(website)
    domain = parsed.netloc or parsed.path
    domain = domain.lower().removeprefix("www.")
    return domain if domain else None


# Domains where guessing info@/contact@ makes no sense
_NO_GUESS_DOMAINS = {
    "gmail.com", "yahoo.com", "yahoo.co.in", "hotmail.com", "outlook.com",
    "rediffmail.com", "icloud.com", "protonmail.com",
    "linkedin.com", "facebook.com", "instagram.com", "twitter.com",
    "indeed.com", "naukri.com", "glassdoor.com", "justdial.com",
    "sulekha.com", "indiamart.com", "tradeindia.com",
}


SERPAPI_KEY = os.getenv("SERPAPI_KEY")

# Known fake/artifact TLDs that appear in scraped HTML (MHTML artifacts, etc.)
_FAKE_TLDS = {"blikc", "local", "invalid", "test", "example", "localhost", "internal"}

# Real TLDs are 2–6 alpha chars; anything longer is almost certainly garbage
_TLD_RE = re.compile(r'^[a-zA-Z]{2,6}$')

# Cache MX results to avoid repeated DNS calls for the same domain
_mx_cache: dict[str, bool] = {}


def _is_valid_email_domain(email: str) -> bool:
    """Return True only if the domain has real MX records (can actually receive mail)."""
    try:
        domain = email.split("@")[1].lower()
    except IndexError:
        return False
    tld = domain.rsplit(".", 1)[-1]
    if tld in _FAKE_TLDS or not _TLD_RE.match(tld):
        return False
    if domain in _mx_cache:
        return _mx_cache[domain]
    try:
        answers = dns.resolver.resolve(domain, "MX", lifetime=4)
        # A single "." record is the domain saying it takes no mail (RFC 7505).
        _mx_cache[domain] = any(str(r.exchange).rstrip(".") for r in answers)
        return _mx_cache[domain]
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers,
            dns.exception.Timeout):
        _mx_cache[domain] = False
        return False
    except Exception:
        # Unexpected DNS error — fall back to A-record check
        try:
            socket.setdefaulttimeout(3)
            socket.getaddrinfo(domain, None)
            _mx_cache[domain] = True
            return True
        except (socket.gaierror, OSError):
            _mx_cache[domain] = False
            return False


# Generic mailbox prefixes — sending here means hitting a shared inbox or
# a department, not a decision-maker. Cold outreach to these is filtered
# (and on careers@/hr@ it's actively hostile because HR isn't the buyer).
_GENERIC_PREFIXES = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "automated",
    "info", "contact", "hello", "hi", "office",
    "support", "help", "get-help", "gethelp", "helpdesk", "service",
    "careers", "career", "jobs", "job", "hiring", "recruit", "recruiting",
    "recruitment", "hr", "humanresources", "talent",
    "admin", "administrator", "webmaster", "postmaster", "mail", "email",
    "abuse", "billing", "accounts", "accounting", "finance",
    "sales", "marketing", "press", "media", "pr",
    "team", "all", "everyone", "general", "enquiries", "enquiry",
    "inquiries", "inquiry", "feedback", "newsletter",
}


def is_generic_mailbox(email: str) -> bool:
    """True if the local-part is a shared/role mailbox (info@, hr@, ...)."""
    try:
        local = email.split("@", 1)[0].lower()
    except (IndexError, AttributeError):
        return True
    return local in _GENERIC_PREFIXES


# Filler left in website themes. gmail.com and domain.com do have mail servers,
# so the domain check alone lets these through and they bounce.
_FILLER_LOCALS = {"yourname", "your.name", "youremail", "your.email", "your", "name", "firstname.lastname",
                  "user", "username", "example", "test", "someone", "abc", "xyz", "johndoe", "john.doe"}
_FILLER_DOMAINS = {"domain.com", "yourdomain.com", "example.com", "example.org", "email.com",
                   "yoursite.com", "website.com", "company.com", "mysite.com"}


def _is_filler(email: str) -> bool:
    local, _, domain = email.lower().partition("@")
    return local in _FILLER_LOCALS or domain in _FILLER_DOMAINS


def extract_email_from_text(text: str) -> list[str]:
    """Extract personal contact emails from plain text — drops role mailboxes."""
    pattern = r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}'
    found = re.findall(pattern, text)
    candidates = [e for e in found if not is_generic_mailbox(e) and not _is_filler(e)]
    return [e for e in candidates if _is_valid_email_domain(e)]


def extract_emails_from_html(html: str) -> list[str]:
    """Extract emails from HTML via mailto: links only — drops role mailboxes.

    Running the plain-text regex on raw HTML pulls in CSS/JS artifacts.
    mailto: links are what site owners deliberately placed there.
    """
    # Decoded first: "mailto:%20dr@clinic.in" is common, and "%20dr" is no mailbox.
    links = [unquote(m) for m in re.findall(r'mailto:([^"\'<>\s?]+)', html)]
    mailto = re.findall(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', " ".join(links))
    candidates = [e for e in mailto if not is_generic_mailbox(e) and not _is_filler(e)]
    return [e for e in candidates if _is_valid_email_domain(e)]


def find_company_website(company_name: str, location: str = "") -> str | None:
    """Google search for the company's official website."""
    if not SERPAPI_KEY or not company_name or company_name.lower() == "confidential":
        return None
    try:
        query = f'"{company_name}" official website'
        if location:
            query += f" {location}"
        search = GoogleSearch({
            "q": query,
            "api_key": SERPAPI_KEY,
            "num": 3,
        })
        results = search.get_dict()
        blocked = ["indeed.com", "linkedin.com", "facebook.com", "naukri.com",
                   "glassdoor.com", "justdial.com", "sulekha.com", "twitter.com"]
        for r in results.get("organic_results", []):
            link = r.get("link", "")
            if link and not any(b in link for b in blocked):
                return link
    except Exception as e:
        log.warning("Company website search failed for %s: %s", company_name, e)
    return None


def find_linkedin_url(poster_name: str | None, company_name: str) -> str | None:
    """Search for LinkedIn profile URL via SerpAPI."""
    if not SERPAPI_KEY or not poster_name:
        return None
    try:
        search = GoogleSearch({
            "q": f'site:linkedin.com/in/ "{poster_name}" "{company_name}"',
            "api_key": SERPAPI_KEY,
            "num": 1,
        })
        results = search.get_dict()
        organic = results.get("organic_results", [])
        if organic:
            link = organic[0].get("link", "")
            if "linkedin.com/in/" in link:
                return link
    except Exception as e:
        log.warning("LinkedIn URL search failed for %s @ %s: %s", poster_name, company_name, e)
    return None


# India-aware phone extraction. Matches +91 / 0091 prefixes, optional STD 0,
# 10-digit mobiles (6-9 lead, optional 5+5 split), and STD+landline forms.
# Falls back to a NANP (US/CA) pattern for non-India leads.
_PHONE_IN_RE = re.compile(
    r'(?:(?:\+|00)\s?91[\-\s.]?|0)?'           # optional +91 / 0091 / leading 0
    r'(?:'
    r'[6-9]\d{4}[\-\s.]?\d{5}'                 # 10-digit mobile (optional 5+5 split)
    r'|\d{2,4}[\-\s.]?\d{6,8}'                 # STD code + landline number
    r')'
)
_PHONE_US_RE = re.compile(
    r'(?:\+?1[\s\-.]?)?\(?\d{3}\)?[\s\-.]?\d{3}[\s\-.]?\d{4}'
)


def extract_phone(text: str) -> str:
    """Return the first plausible phone number (India-first), else US, else ''."""
    if not text:
        return ""
    for rgx in (_PHONE_IN_RE, _PHONE_US_RE):
        for m in rgx.finditer(text):
            raw = m.group(0).strip()
            digits = re.sub(r'\D', '', raw)
            # 10 digit mobile, or 10-13 with country/STD code. Reject junk.
            if 10 <= len(digits) <= 13:
                return raw
    return ""


# Instagram usernames: 1–30 chars, letters/digits/._ only. The reserved paths
# below are Instagram's own routes, not businesses — a homepage linking to
# instagram.com/explore/ or /p/<postid> must not become a DM target.
_IG_URL_RE = re.compile(
    r'instagram\.com/(?:#!/)?([A-Za-z0-9._]{1,30})', re.IGNORECASE
)
_IG_RESERVED = {
    "p", "reel", "reels", "tv", "stories", "explore", "accounts", "about",
    "developer", "developers", "legal", "privacy", "terms", "directory",
    "web", "graphql", "api", "oauth", "login", "signup", "emails", "session",
    "challenge", "direct", "invites", "your_activity", "share",
}


def extract_instagram_handle(*texts: str) -> str:
    """First real Instagram handle linked from a business's own page, or "".

    Why this exists: modules/instagram.py has always read `instagram_handle`
    off the lead dict, and nothing ever wrote it — so the Instagram channel
    could never send, for any lead, regardless of INSTAGRAM_ENABLED. The
    homepage is already being scraped for email; the handle is sitting in the
    same HTML behind the footer's social icons and costs nothing extra to take.

    Also the only honest source for "I saw your reels": a handle found on the
    business's OWN site is evidence they have an Instagram. Guessing one from
    the business name is not, and would put a fabricated observation in front
    of a stranger.
    """
    for text in texts:
        if not text:
            continue
        for match in _IG_URL_RE.finditer(text):
            handle = match.group(1).strip(". _")
            if not handle or handle.lower() in _IG_RESERVED:
                continue
            # A bare "instagram.com/" with nothing after it matches nothing
            # useful; a handle of only dots/underscores is not a real account.
            if not any(c.isalnum() for c in handle):
                continue
            return handle
    return ""


def extract_structured_fields(markdown: str) -> dict:
    """
    Extract address, phone, services, hours from scraped markdown.
    Uses regex heuristics — best-effort, empty string if not found.
    """
    fields = {"address": "", "phone": "", "services": "", "hours": ""}

    phone = extract_phone(markdown)
    if phone:
        fields["phone"] = phone

    hours_match = re.search(
        r'(mon|tue|wed|thu|fri|sat|sun).{0,60}(am|pm)',
        markdown, re.IGNORECASE
    )
    if hours_match:
        fields["hours"] = hours_match.group(0).strip()

    services_match = re.search(
        r'(?:services?|we offer|specializ)[:\s]+([^\n]{10,200})',
        markdown, re.IGNORECASE
    )
    if services_match:
        fields["services"] = services_match.group(1).strip()

    address_match = re.search(
        r'\d{1,5}\s+[A-Z][a-z]+\s+(?:St|Ave|Blvd|Dr|Rd|Ln|Way|Place|Court)[.,\s]',
        markdown
    )
    if address_match:
        fields["address"] = address_match.group(0).strip()

    return fields


def _firecrawl_read(website: str) -> site_reader.Site | None:
    """Homepage, plus the contact page when the homepage shows no email. None hands the page to the
    free readers: no key, out of credits, rate limited, or the page failed."""
    global _firecrawl_spent
    if not FIRECRAWL_API_KEY or _firecrawl_spent or not site_reader.is_page_url(website):
        return None

    def page(app, url):
        got = app.scrape(url, formats=["markdown", "html"], timeout=30000)
        return got.markdown or "", got.html or ""

    try:
        app = FirecrawlApp(api_key=FIRECRAWL_API_KEY)
        text, html = page(app, website)
        base = website if "://" in website else f"https://{website}"
        pages = 1
        contact = site_reader.contact_link(base, html)
        if contact and not (extract_emails_from_html(html) or extract_email_from_text(text)):
            try:
                more_text, more_html = page(app, contact)
                text, html, pages = f"{text}\n{more_text}", f"{html}\n{more_html}", 2
            except Exception as e:
                _note_spent(e)
                log.warning("Firecrawl could not read %s: %s", contact, e)
    except Exception as e:
        _note_spent(e)
        log.warning("Firecrawl could not read %s, using the free reader: %s", website, e)
        return None
    site = site_reader.Site(url=base, html=html, text=text, pages=pages)
    return site if site.readable else None


def _note_spent(error: Exception) -> None:
    global _firecrawl_spent
    if "insufficient credits" in str(error).lower():
        _firecrawl_spent = True
        log.error("Firecrawl is out of credits; the free readers do the rest of this run")


def scrape_company(job: dict) -> dict:
    """
    Enrich a job dict with company research.
    Scrapes homepage via Firecrawl, extracts email + linkedin_url + structured fields.
    Falls back to /contact page if no email on homepage.
    Falls back to job_description_text if no website.
    """
    website = job.get("company_website")
    desc_text = job.get("job_description_text", "")
    company_name = job["company_name"]
    poster_name = job.get("poster_name")
    location = job.get("location", "")

    # If scraper couldn't find a website, Google it
    if not website:
        website = find_company_website(company_name, location)
        if website:
            log.info("Found website via search for %s: %s", company_name, website)

    research = {
        "address": "",
        "phone": "",
        "services": "",
        "hours": "",
        "email": None,
        "linkedin_url": None,
        "instagram_handle": "",
        "scraped_details": "",
        "website_text": "",
        "site_fact": "",
        "tone": "professional",
    }

    # Firecrawl while it has credits, then the free readers.
    site = (_firecrawl_read(website) or site_reader.read(website, render=True)) if website else None
    emails = []
    if site and site.readable:
        research["scraped_details"] = site.text[:3000]
        research["website_text"] = site.text
        research["site_fact"] = site_signals.best_fact(site.text)
        research.update(extract_structured_fields(site.text))
        research["instagram_handle"] = extract_instagram_handle(site.html, site.text)
        emails = extract_emails_from_html(site.html) or extract_email_from_text(site.text)
    else:
        research["scraped_details"] = desc_text[:2000]
    emails = emails or extract_email_from_text(desc_text)
    if emails:
        research["email"] = emails[0]

    research["linkedin_url"] = find_linkedin_url(poster_name, company_name)

    # ── Email fallback chain ─────────────────────────────────────────────────
    # Previous version blindly guessed info@/careers@/hr@ which produced 0%
    # reply rate (HR teams hate sales spam). New chain only returns a
    # personal/decision-maker email or None.
    #   1. Hunter.io free domain search (25 lookups/month)
    #   2. Snov.io free domain search (50 leads/month)
    # Both are skipped silently if API keys aren't set.
    if not research.get("email"):
        domain = parse_domain(website) if website else None
        if domain and domain not in _NO_GUESS_DOMAINS:
            try:
                from . import email_finder
                found = email_finder.find_personal_email(
                    domain=domain,
                    full_name=poster_name,
                )
                if found:
                    research["email"] = found
                    log.info("email_finder hit for %s: %s", company_name, found)
            except Exception as e:
                log.warning("email_finder failed for %s: %s", company_name, e)

    # A blank here means "the website didn't say", not "there isn't one". Without
    # this, the phone, address and email a source had already supplied were wiped
    # for every clinic whose site was missing or silent. Shared mailboxes stay out.
    known_email = (job.get("email") or "").strip()
    if not research["email"] and known_email and not is_generic_mailbox(known_email) \
            and _is_valid_email_domain(known_email):
        research["email"] = known_email
    for k in ("address", "phone", "hours", "instagram_handle"):
        research[k] = research[k] or job.get(k) or ""

    return {**job, **research}


def run(job: dict) -> dict:
    return scrape_company(job)
