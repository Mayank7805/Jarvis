"""
skills/google_calendar.py — Today's schedule and adding events (Google Calendar API).

One-time setup (needs a Google Cloud OAuth "Desktop app" client):
    1. Download the client JSON to data/google/credentials.json
    2. Run:  venv\\Scripts\\python -m skills.google_calendar --auth
       (opens the browser once; token saved to data/google/token.json)

Uses google-auth (already installed) + google-auth-oauthlib (for the one-time
browser consent). Plain REST calls via AuthorizedSession — no heavy
googleapiclient dependency.
"""

from __future__ import annotations

import logging
import re
import sys
from datetime import datetime, timedelta

from core.agent.registry import ToolResult
from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)
GOOGLE_DIR = PROJECT_ROOT / "data" / "google"
CREDS_FILE = GOOGLE_DIR / "credentials.json"
TOKEN_FILE = GOOGLE_DIR / "token.json"
SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
API = "https://www.googleapis.com/calendar/v3/calendars/primary/events"

NOT_CONNECTED = ToolResult(False, "Google Calendar isn't connected yet. Follow the calendar setup step in the README once.")


def _session():
    from google.auth.transport.requests import AuthorizedSession, Request
    from google.oauth2.credentials import Credentials
    if not TOKEN_FILE.exists():
        return None
    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    return AuthorizedSession(creds)


def authorize() -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow
    if not CREDS_FILE.exists():
        sys.exit(f"Put your OAuth client file at {CREDS_FILE} first.")
    creds = InstalledAppFlow.from_client_secrets_file(str(CREDS_FILE), SCOPES).run_local_server(port=0)
    GOOGLE_DIR.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    print(f"Saved token to {TOKEN_FILE}")


def _local_tz() -> str:
    return datetime.now().astimezone().strftime("%z")  # e.g. +0530


def _fmt_time(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%I:%M %p").lstrip("0")
    except Exception:
        return iso


def describe_events(events: list[dict], day_label: str = "today") -> str:
    if not events:
        return f"Your calendar is clear {day_label}."
    parts = []
    for e in events[:5]:
        start = e.get("start", {})
        when = "all day" if "date" in start else _fmt_time(start.get("dateTime", ""))
        parts.append(f"{e.get('summary', 'an event')} at {when}" if when != "all day" else f"{e.get('summary', 'an event')} all day")
    more = f", plus {len(events) - 5} more" if len(events) > 5 else ""
    noun = "event" if len(events) == 1 else "events"
    return f"You have {len(events)} {noun} {day_label}: " + "; ".join(parts) + more + "."


def schedule(day: str = "today") -> ToolResult:
    try:
        s = _session()
    except Exception as e:
        return ToolResult(False, f"Calendar login expired, please re-run calendar setup. ({e})")
    if s is None:
        return NOT_CONNECTED
    base = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    if day == "tomorrow":
        base += timedelta(days=1)
    try:
        r = s.get(API, params={"timeMin": base.isoformat(), "timeMax": (base + timedelta(days=1)).isoformat(),
                               "singleEvents": "true", "orderBy": "startTime", "maxResults": 20}, timeout=10)
        r.raise_for_status()
    except Exception as e:
        return ToolResult(False, f"I couldn't reach Google Calendar: {e}")
    events = r.json().get("items", [])
    return ToolResult(True, describe_events(events, day), data=events)


def parse_when(text: str, now: datetime | None = None) -> datetime | None:
    """'tomorrow at 5 pm', 'today 14:30', 'at 9am', 'kal 6 baje' -> datetime."""
    now = now or datetime.now()
    t = text.lower()
    day = now.date()
    if re.search(r"\b(tomorrow|kal)\b", t):
        day = day + timedelta(days=1)
    m = re.search(r"(\d{1,2})(?::|\.)?(\d{2})?\s*(am|pm|baje)?", t)
    if not m:
        return None
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm == "pm" and hour < 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    if ampm == "baje" and hour < 8:
        hour += 12  # "6 baje" usually means evening
    if hour > 23 or minute > 59:
        return None
    dt = datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute)
    if dt < now and not re.search(r"\b(today|aaj)\b", t) and day == now.date():
        dt += timedelta(days=1)
    return dt


def add_event(title: str, when: str, duration_minutes: int = 60) -> ToolResult:
    start = parse_when(when)
    if start is None:
        return ToolResult(False, "When should I schedule it? Say something like tomorrow at 5 pm.")
    try:
        s = _session()
    except Exception as e:
        return ToolResult(False, f"Calendar login expired: {e}")
    if s is None:
        return NOT_CONNECTED
    tz = datetime.now().astimezone().tzinfo
    body = {"summary": title,
            "start": {"dateTime": start.replace(tzinfo=tz).isoformat()},
            "end": {"dateTime": (start + timedelta(minutes=duration_minutes)).replace(tzinfo=tz).isoformat()}}
    try:
        r = s.post(API, json=body, timeout=10)
        r.raise_for_status()
    except Exception as e:
        return ToolResult(False, f"I couldn't add the event: {e}")
    return ToolResult(True, f"Added {title} on {start:%A} at {start:%I:%M %p}.".replace(" 0", " "), verified=True)


if __name__ == "__main__":
    if "--auth" in sys.argv:
        authorize()
    else:
        print(schedule().message)
