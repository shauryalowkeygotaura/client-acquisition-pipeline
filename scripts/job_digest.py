"""Daily internship/job digest from Hacker News + YC, emailed to Shaurya.

Sources (all free, no key):
  1. HN job stories (YC companies hiring): hacker-news.firebaseio.com/v0/jobstories
  2. The current month's "Ask HN: Who is hiring?" thread (Algolia API), top-level
     comments only, each comment = one company's posting.

Only items from the last LOOKBACK_H hours are kept (the cron runs daily, so no
state file is needed), and only ones fits() scores > 0 (intern/junior/contract,
voice-AI-ish). Email goes out over the same Gmail SMTP app password the
outreach pipeline uses. Nothing is sent when there are zero matches.

Run:  doppler run -p client-acquisition-pipeline -c dev -- python scripts/job_digest.py [--dry]
Env:  GMAIL_ADDRESS, GMAIL_APP_PASSWORD, JOBS_DIGEST_TO (default = GMAIL_ADDRESS),
      JOBS_LOOKBACK_H (default 26)
"""
from __future__ import annotations

import html
import json
import os
import re
import smtplib
import sys
import time
import urllib.request
from email.mime.text import MIMEText

LOOKBACK_H = int(os.getenv("JOBS_LOOKBACK_H", "26"))
UA = {"User-Agent": "job-digest/1.0"}

# Roles a remote high schooler can actually get, plus his domain (voice AI).
JUNIOR_RE = re.compile(r"\b(intern(ship)?s?|junior|new grad|entry[- ]level|students?|part[- ]time|"
                       r"contract(or)?|freelance|fractional)\b", re.I)
DOMAIN_RE = re.compile(r"\b(voice|speech|audio|telephony|tts|asr)\b", re.I)
SENIOR_RE = re.compile(r"\b(senior|sr\.?|staff|principal|lead|manager|director|head of|vp)\b", re.I)
OPEN_GEO_RE = re.compile(r"\b(anywhere|worldwide|global(ly)?|india|apac|any timezone)\b", re.I)
LOCKED_GEO_RE = re.compile(r"remote[^|\n]{0,12}\(?\s*(us|usa|u\.s\.|uk|eu|europe|canada|na)\b"
                           r"|\b(us|usa|uk|eu) only\b", re.I)


def fits(title: str, body: str) -> int:
    """0 = drop. Higher = better: intern/junior + open geo beats voice-only."""
    text = f"{title}\n{body}"
    junior, domain = bool(JUNIOR_RE.search(text)), bool(DOMAIN_RE.search(text))
    if not (junior or domain):
        return 0
    if re.search(r"commission[- ]only|unpaid|equity[- ]only", text, re.I):
        return 0
    if SENIOR_RE.search(title) and not JUNIOR_RE.search(title):
        return 0
    if LOCKED_GEO_RE.search(text) and not OPEN_GEO_RE.search(text):
        return 0
    return 2 * junior + domain + bool(OPEN_GEO_RE.search(text))


def get_json(url: str):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status} from {url}")
        try:
            return json.loads(r.read().decode("utf-8"))
        except json.JSONDecodeError as e:
            raise RuntimeError(f"bad JSON from {url}: {e}") from e


def clean(text: str) -> str:
    text = re.sub(r"<p>", "\n", text or "")
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def hn_jobstories(since: float) -> list[dict]:
    out = []
    for jid in (get_json("https://hacker-news.firebaseio.com/v0/jobstories.json") or [])[:60]:
        try:
            it = get_json(f"https://hacker-news.firebaseio.com/v0/item/{int(jid)}.json") or {}
        except Exception as e:  # one bad item never kills the digest
            print(f"skip job {jid}: {e}", file=sys.stderr)
            continue
        if it.get("time", 0) < since:
            continue
        title = clean(it.get("title", ""))
        body = clean(it.get("text", ""))
        score = fits(title, body)
        if score:
            out.append({"src": "YC job", "title": title, "score": score,
                        "url": it.get("url") or f"https://news.ycombinator.com/item?id={jid}",
                        "snippet": body[:280]})
    return out


def whos_hiring(since: float) -> list[dict]:
    q = get_json("https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring"
                 "&query=who%20is%20hiring&hitsPerPage=3")
    hits = [h for h in q.get("hits", []) if "who is hiring" in (h.get("title") or "").lower()]
    if not hits:
        return []
    thread = hits[0]["objectID"]
    c = get_json(f"https://hn.algolia.com/api/v1/search_by_date?tags=comment,story_{thread}"
                 f"&numericFilters=created_at_i>{int(since)}&hitsPerPage=500")
    out = []
    for h in c.get("hits", []):
        if str(h.get("parent_id")) != str(thread):  # top-level postings only
            continue
        body = clean(h.get("comment_text", ""))
        first = body.split("\n", 1)[0]
        score = fits(first, body) if re.search(r"\bremote\b", body, re.I) else 0
        if score:
            out.append({"src": "Who is hiring", "title": first[:140], "score": score,
                        "url": f"https://news.ycombinator.com/item?id={h['objectID']}",
                        "snippet": body[len(first):][:280].strip()})
    return out


def render(items: list[dict]) -> str:
    lines = [f"{len(items)} new HN/YC postings that fit (intern / junior / contract / voice AI, open-geo remote).", ""]
    for i, it in enumerate(items, 1):
        lines += [f"{i}. [{it['src']}] {it['title']}", f"   {it['url']}"]
        if it["snippet"]:
            lines.append("   " + " ".join(it["snippet"].split())[:240])
        lines.append("")
    lines.append("Reply playbook: Projects/internship-hunt-2026/cold-outreach.md")
    return "\n".join(lines)


def send(body: str, n: int) -> None:
    addr, pwd = os.getenv("GMAIL_ADDRESS"), os.getenv("GMAIL_APP_PASSWORD")
    if not addr or not pwd:
        raise SystemExit("GMAIL_ADDRESS / GMAIL_APP_PASSWORD missing: cannot email the digest")
    to = os.getenv("JOBS_DIGEST_TO") or addr
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = f"{n} new HN/YC jobs for you ({time.strftime('%d %b')})"
    msg["From"], msg["To"] = addr, to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(addr, pwd)
        s.sendmail(addr, [to], msg.as_string())
    print(f"emailed {n} postings to {to}")


def main() -> int:
    since = time.time() - LOOKBACK_H * 3600
    items: list[dict] = []
    for fn in (hn_jobstories, whos_hiring):
        try:
            items += fn(since)
        except Exception as e:
            print(f"{fn.__name__} failed: {e}", file=sys.stderr)
    items.sort(key=lambda it: -it["score"])
    body = render(items)
    if "--dry" in sys.argv:
        print(body)
        return 0
    if not items:
        print("no matching postings today, nothing sent")
        return 0
    send(body, len(items))
    return 0


if __name__ == "__main__":
    sys.exit(main())
