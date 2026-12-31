"""
core/briefing.py — Once-a-day morning briefing.

Delivered on the first launch (or first idle moment) after
`proactive.briefing_after_hour` each day. Gathers weather, today's calendar,
unread mail count (if configured) and system health, then asks Gemini for a
short natural paragraph (raw text if offline).
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime

from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)
STATE_FILE = PROJECT_ROOT / "data" / "last_greeting.json"


def already_briefed_today(today: date | None = None) -> bool:
    today = today or date.today()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data.get("last_briefing_date") == today.isoformat()
    except Exception:
        return False


def mark_briefed(today: date | None = None) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps({"last_briefing_date": (today or date.today()).isoformat()}), encoding="utf-8")


def should_brief(after_hour: int, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    return now.hour >= after_hour and not already_briefed_today(now.date())


def _greeting(name: str, hour: int) -> str:
    if 5 <= hour < 12:
        return f"Good morning, {name}."
    if 12 <= hour < 17:
        return f"Good afternoon, {name}."
    if 17 <= hour < 22:
        return f"Good evening, {name}."
    return f"Burning the midnight oil, {name}?"


def gather_facts(name: str, city: str) -> list[str]:
    facts = [_greeting(name, datetime.now().hour), f"Today is {datetime.now():%A, %B %d}."]
    try:
        from skills.world_briefing import _fetch_weather
        w = _fetch_weather(city)
        if w.get("condition") not in (None, "unavailable"):
            facts.append(f"It's {w['temp']} degrees and {w['condition']} in {w['city']}.")
    except Exception as e:
        log.debug("briefing weather failed: %s", e)
    try:
        from skills.google_calendar import schedule
        cal = schedule("today")
        if cal.ok:
            facts.append(cal.message)
    except Exception:
        pass
    try:
        from skills.email_skill import fetch_unread
        unread = fetch_unread(10)
        if unread:
            facts.append(f"You have {len(unread)} unread emails, the latest from {unread[0]['from']}.")
    except Exception:
        pass
    try:
        import psutil
        b = psutil.sensors_battery()
        if b and not b.power_plugged and b.percent < 30:
            facts.append(f"Battery is at {b.percent:.0f} percent.")
    except Exception:
        pass
    return facts


def generate_briefing(name: str = "Mayank", city: str = "Delhi") -> str:
    facts = gather_facts(name, city)
    raw = " ".join(facts)
    try:
        from core.services import services
        text = services.get_gemini().chat(
            "Turn these facts into a warm, concise spoken morning briefing of at most 4 short sentences, "
            f"JARVIS style, no lists, no new facts:\n{raw}", history=[])
        if len(text) > 20:
            return text
    except Exception as e:
        log.info("Briefing polish skipped: %s", e)
    return raw
