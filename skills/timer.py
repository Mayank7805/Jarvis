"""
skills/timer.py — Countdown timers with a spoken + beeped alert.

"set a timer for 5 minutes", "remind me in 10 minutes to stretch",
"2 minute ka timer lagao".
"""

from __future__ import annotations

import logging
import re
import threading
import time

from core.agent.registry import ToolResult

log = logging.getLogger(__name__)
_active: list[threading.Timer] = []

_UNITS = [(r"(?:hours?|hrs?|ghante?)", 3600), (r"(?:minutes?|mins?|minat)", 60), (r"(?:seconds?|secs?)", 1)]
_WORD_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "ten": 10, "fifteen": 15,
             "twenty": 20, "thirty": 30, "forty": 40, "forty five": 45, "sixty": 60, "half an": 0.5, "half a": 0.5}


def parse_duration(text: str) -> float | None:
    t = text.lower()
    for word, num in sorted(_WORD_NUM.items(), key=lambda kv: -len(kv[0])):
        t = re.sub(rf"\b{word}\b(?=\s+(hour|hr|minute|min|second|sec|ghant))", str(num), t)
    t = re.sub(r"(\d+)\s+and\s+a\s+half", lambda m: str(float(m.group(1)) + 0.5), t)
    total, found = 0.0, False
    for unit_re, mult in _UNITS:
        for m in re.finditer(rf"(\d+(?:\.\d+)?)\s*{unit_re}\b", t):
            total += float(m.group(1)) * mult
            found = True
    return total if found and total > 0 else None


def extract_label(text: str) -> str:
    m = re.search(r"\b(?:to|for|ki|ke liye)\s+((?!\d)[a-z][\w\s']{2,40})$", text.strip().lower())
    if m and not re.search(r"\b(hour|minute|second|min|sec)s?\b", m.group(1)):
        return m.group(1).strip()
    return ""


def _human(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    parts = [f"{h} hour{'s' * (h != 1)}" if h else "", f"{m} minute{'s' * (m != 1)}" if m else "",
             f"{sec} second{'s' * (sec != 1)}" if sec else ""]
    return " and ".join(p for p in parts if p)


def _fire(label: str, seconds: float) -> None:
    from server.event_bus import event_bus
    from core.services import services
    event_bus.broadcast("content_update", {"type": "timer", "payload": {
        "duration_seconds": seconds, "remaining_seconds": 0, "label": label, "fired": True}})
    event_bus.broadcast("proactive_alert", {"type": "timer", "severity": "info",
                                            "message": f"Timer done{': ' + label if label else ''}"})
    from core.speech import ALERT, speech_queue
    with speech_queue.slot(ALERT):          # the tone and the words are one alert: nothing gets in between
        _ring()
        if services.tts is not None:
            services.tts.speak(f"Your timer is done{', ' + label if label else ''}.", priority=ALERT)


def _ring() -> None:
    try:
        import numpy as np
        import sounddevice as sd
        t = np.linspace(0, 0.25, 4000, endpoint=False)
        tone = (0.5 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
        sd.play(np.concatenate([tone, np.zeros(2400, np.float32)] * 3), 16000)
        sd.wait()
    except Exception as e:
        log.debug("alarm beep failed: %s", e)


def set_timer(seconds: float, label: str = "") -> ToolResult:
    if seconds <= 0 or seconds > 24 * 3600:
        return ToolResult(False, "Timers can be from one second up to 24 hours.")
    t = threading.Timer(seconds, _fire, args=(label, seconds))
    t.daemon = True
    t.start()
    _active.append(t)
    try:
        from server.event_bus import event_bus
        event_bus.broadcast("content_update", {"type": "timer", "payload": {
            "duration_seconds": seconds, "remaining_seconds": seconds, "label": label, "fired": False,
            "ends_at": time.time() + seconds}})
    except Exception:
        pass
    return ToolResult(True, f"Timer set for {_human(seconds)}{' for ' + label if label else ''}.")


def cancel_timers() -> ToolResult:
    n = sum(1 for t in _active if t.is_alive())
    for t in _active:
        t.cancel()
    _active.clear()
    return ToolResult(True, f"Cancelled {n} timer{'s' * (n != 1)}." if n else "No timers were running.")
