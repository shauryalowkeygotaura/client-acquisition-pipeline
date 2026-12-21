"""Add a Gmail sending inbox. Run:  python add_inbox.py
Asks for the address and its app password (hidden), tests the login, then saves GMAIL_ACCOUNTS to
Doppler and GitHub. Nothing is printed or written to disk. Existing inboxes are kept."""
from __future__ import annotations

import getpass
import json
import re
import smtplib
import subprocess
import sys


def read(name: str) -> str:
    done = subprocess.run(["doppler", "secrets", "get", name, "--plain"], capture_output=True, text=True, check=False)
    if done.returncode == 0:
        return done.stdout.strip()
    if "could not find" in done.stderr.lower():
        return ""
    sys.exit(f"Could not read {name} from Doppler, so nothing was changed: {done.stderr.strip()[:200]}")


def merge(accounts: list[dict], address: str, password: str) -> list[dict]:
    """Same address again means a new password; every other inbox stays as it was."""
    if any(a.get("address", "").lower() == address for a in accounts):
        return [{**a, "password": password} if a.get("address", "").lower() == address else a for a in accounts]
    return [*accounts, {"address": address, "password": password}]


def current() -> list[dict]:
    raw = read("GMAIL_ACCOUNTS")
    if raw:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            sys.exit("GMAIL_ACCOUNTS in Doppler is not valid JSON. Nothing was changed.")
    address, password = read("GMAIL_ADDRESS"), read("GMAIL_APP_PASSWORD")
    return [{"address": address, "password": password}] if address and password else []


def save(accounts: list[dict]) -> None:
    value = json.dumps(accounts)
    for cmd in (["doppler", "secrets", "set", "GMAIL_ACCOUNTS", "--silent"], ["gh", "secret", "set", "GMAIL_ACCOUNTS"]):
        done = subprocess.run(cmd, input=value, capture_output=True, text=True, check=False)
        if done.returncode:
            sys.exit(f"{cmd[0]} could not save it: {done.stderr.strip()[:200]}")


def main() -> None:
    accounts = current()
    print(f"{len(accounts)} inbox(es) connected now.")
    address = input("Gmail address: ").strip().lower()
    if not re.fullmatch(r"[a-z0-9.]+@gmail\.com", address):
        sys.exit("That is not a Gmail address. Nothing was changed.")
    password = re.sub(r"\s", "", getpass.getpass("App password (16 letters, stays hidden): "))
    if not re.fullmatch(r"[a-z]{16}", password):
        sys.exit("An app password is 16 letters, not your normal password. Nothing was changed.")
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as smtp:
            smtp.starttls()
            smtp.login(address, password)
    except smtplib.SMTPAuthenticationError:
        sys.exit("Gmail refused the login. Make a new app password and try again. Nothing was changed.")
    except (OSError, smtplib.SMTPException) as exc:
        sys.exit(f"Could not reach Gmail ({type(exc).__name__}). Nothing was changed.")
    accounts = merge(accounts, address, password)
    save(accounts)
    print(f"Works. {len(accounts)} inbox(es) connected.")


if __name__ == "__main__":
    main()
