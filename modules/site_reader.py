"""Read a business's own website for free: plain HTTP, then a local browser for JavaScript pages.

Added 2026-12-16. The 2026-12-15 run found 2,340 leads and emailed 0: Firecrawl
had no credits left, all 761 page reads failed, and without a page there is no
email, no fact to open with, and no score above the cut. On 120 of those same
failed sites plain requests read 81 (Scrapling read 74). Since 2026-12-19 Firecrawl
goes first while it has credits (researcher.py) and this reads everything else.

At most two pages per business: the homepage and the contact page it links to.
Websites come from scraped listings, so every URL and every redirect is checked
to be a public address before it is fetched.
"""
from __future__ import annotations

import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests

log = logging.getLogger(__name__)

TIMEOUT = (6, 12)
MAX_BYTES = 2_000_000
MAX_REDIRECTS = 4
# Below this much visible text the page is a JavaScript shell or a parked domain.
MIN_TEXT = 400
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SiteReader/1.0)",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-IN,en;q=0.9",
}
_CHALLENGE = re.compile(r"just a moment\.\.\.|sgcaptcha|cf-chl-|verify you are human", re.I)
_CONTACT = re.compile(r"contact|reach[-_ ]?us|appointment", re.I)
_FILE = re.compile(r"\.(pdf|docx?|xlsx?|pptx?|jpe?g|png|zip)$", re.I)
_SKIP_TAGS = {"script", "style", "noscript", "template", "svg"}


@dataclass
class Site:
    url: str
    html: str          # homepage + contact page
    text: str          # visible text of both
    pages: int

    @property
    def readable(self) -> bool:
        return len(self.text) >= MIN_TEXT


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._skip = 0
        self._href: str | None = None
        self._label: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag == "a":
            self._href, self._label = dict(attrs).get("href") or "", []

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join(self._label)))
            self._href = None

    def handle_data(self, data):
        if self._skip or not data.strip():
            return
        self.parts.append(data.strip())
        if self._href is not None:
            self._label.append(data.strip())


def parse(html: str) -> tuple[str, list[tuple[str, str]]]:
    """(visible text, [(href, label)])."""
    page = _Page()
    try:
        page.feed(html)
        page.close()
    except Exception as e:  # malformed markup: keep what was parsed so far
        log.debug("HTML parse stopped early: %s", e)
    return re.sub(r"\s+", " ", " ".join(page.parts)).strip(), page.links


def is_public_url(url: str) -> bool:
    """http(s), a default port, and every address it resolves to is public."""
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname or p.port not in (None, 80, 443):
            return False
        infos = socket.getaddrinfo(p.hostname, None)
        return bool(infos) and all(
            ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)
    except (ValueError, OSError):
        return False


def _get(url: str) -> tuple[str, str] | None:
    """(final url, html), or None for anything that is not a readable page."""
    for _ in range(MAX_REDIRECTS + 1):
        if not is_public_url(url):
            return None
        try:
            with requests.get(url, headers=_HEADERS, timeout=TIMEOUT,
                              allow_redirects=False, stream=True) as r:
                if r.is_redirect:
                    url = urljoin(url, r.headers["Location"])
                    continue
                if r.status_code != 200 or "html" not in r.headers.get("Content-Type", "").lower():
                    log.info("site_reader: %s answered %s", url, r.status_code)
                    return None
                body = b""
                for chunk in r.iter_content(65536):
                    body += chunk
                    if len(body) >= MAX_BYTES:
                        break
                # requests assumes latin-1 when no charset is declared; Indian
                # clinic sites are UTF-8 in practice.
                declared = "charset" in r.headers.get("Content-Type", "").lower()
                html = body.decode((r.encoding if declared else None) or "utf-8", "replace")
        except (requests.RequestException, LookupError) as e:
            log.info("site_reader: %s failed: %s", url, type(e).__name__)
            return None
        return None if _CHALLENGE.search(html[:5000]) else (url, html)
    return None


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").removeprefix("www.")


def is_page_url(url: str) -> bool:
    """Not a document: Firecrawl charges one credit per PDF page."""
    return not _FILE.search(urlparse(url).path)


def contact_link(base: str, html: str) -> str | None:
    return _contact_link(base, parse(html)[1])


def _render(url: str) -> tuple[str, str] | None:
    """(final url, html) after the page's scripts ran, in the Chromium the workflow installs."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                page = browser.new_page(user_agent=_HEADERS["User-Agent"])
                page.route("**/*", lambda r: r.continue_() if r.request.resource_type in
                           ("document", "script", "xhr", "fetch") and is_public_url(r.request.url) else r.abort())
                page.goto(url, timeout=20000, wait_until="domcontentloaded")
                try:
                    page.wait_for_function("n => document.body.innerText.length > n", arg=MIN_TEXT, timeout=8000)
                except Exception:
                    pass  # still short: the caller decides
                final, html = page.url, page.content()
            finally:
                browser.close()
    except Exception as e:
        log.info("site_reader: could not render %s: %s", url, type(e).__name__)
        return None
    return (final, html) if is_public_url(final) else None


def _contact_link(base: str, links: list[tuple[str, str]]) -> str | None:
    for href, label in links:
        target = urljoin(base, href).split("#")[0]
        if (_host(target) == _host(base) and target.rstrip("/") != base.rstrip("/")
                and (_CONTACT.search(urlparse(target).path) or _CONTACT.search(label))):
            return target
    return None


def read(website: str | None, render: bool = False) -> Site | None:
    """The homepage plus its contact page, or None if the site can't be read.
    render: open pages that are empty without JavaScript in a browser."""
    if not website:
        return None
    raw = website.strip()
    if "://" in raw:
        candidates = [raw]
        if raw.startswith("https://"):
            candidates.append("http://" + raw[len("https://"):])
    else:
        candidates = [f"https://{raw}", f"http://{raw}"]
    home = next((got for got in map(_get, candidates) if got), None)
    if not home:
        return None
    url, html = home
    text, links = parse(html)
    get = _get
    if render and len(text) < MIN_TEXT:
        drawn = _render(url)
        if drawn:
            url, html = drawn
            text, links = parse(html)
            get = _render
    pages = 1
    contact = _contact_link(url, links)
    extra = get(contact) if contact else None
    if extra:
        html += "\n" + extra[1]
        text += " " + parse(extra[1])[0]
        pages = 2
    return Site(url=url, html=html, text=text, pages=pages)
