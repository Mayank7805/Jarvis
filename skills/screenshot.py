"""
skills/screenshot.py — Screenshots and screen understanding (Gemini Vision).

take_screenshot()           -> saves PNG to data/screenshots, returns path
read_screen(question)       -> captures the screen and asks Gemini Vision.
    "read my screen", "what's on my screen", "solve the question on screen",
    "explain this error", "screen pe kya hai" all land here via the planner.
"""

from __future__ import annotations

import io
import logging
import re
from datetime import datetime
from pathlib import Path

from core.agent.registry import ToolResult
from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)
SCREENSHOTS_DIR = PROJECT_ROOT / "data" / "screenshots"
_KEEP = 30  # keep only the newest N screenshots

SCREEN_WORDS = r"(screen|monitor|display|window)"
READ_SCREEN_RE = re.compile(
    rf"\b(read|see|look at|check|what'?s on|what is on|describe|analy[sz]e|explain|summari[sz]e|solve|answer"
    rf"|translate|debug|fix)\b.*\b{SCREEN_WORDS}\b"
    rf"|\b{SCREEN_WORDS}\b.*\b(pe|par)\b.*\b(kya|dekho|padho|solve|batao)\b"
    rf"|\bon (my |the )?{SCREEN_WORDS}\b.*\?$",
    re.I,
)
SCREENSHOT_RE = re.compile(r"\b(take|capture|grab|save)\b.*\b(screenshot|screen ?shot|screen capture)\b|^screenshot\b|\bscreenshot (lo|le lo|lelo)\b", re.I)


def _grab() -> "Image.Image":
    import mss
    from PIL import Image
    with mss.mss() as sct:
        raw = sct.grab(sct.monitors[1])
        return Image.frombytes("RGB", raw.size, raw.rgb)


def _prune() -> None:
    shots = sorted(SCREENSHOTS_DIR.glob("screenshot_*.png"))
    for old in shots[:-_KEEP]:
        try:
            old.unlink()
        except OSError:
            pass


def phone_screenshot() -> Path | None:
    """The screen as a compact JPEG for sending to the phone."""
    try:
        SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        img = _grab()
        img.thumbnail((1600, 1600))
        path = SCREENSHOTS_DIR / "phone_latest.jpg"
        img.save(path, "JPEG", quality=80)
        return path
    except Exception as e:  # noqa: BLE001
        log.warning("Phone screenshot failed: %s", e)
        return None


def take_screenshot() -> ToolResult:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    img = _grab()
    path = SCREENSHOTS_DIR / f"screenshot_{datetime.now():%Y%m%d_%H%M%S}.png"
    img.save(path, "PNG")
    _prune()
    _broadcast(path)
    return ToolResult(True, "Screenshot saved.", data={"path": str(path)}, verified=path.exists())


def _broadcast(path: Path) -> None:
    try:
        from server.event_bus import event_bus
        event_bus.broadcast("content_update", {"type": "screenshot", "payload": {"filepath": path.name}})
    except Exception:
        pass


def build_vision_prompt(question: str, lang: str = "en") -> str:
    q = (question or "").strip()
    detail = bool(re.search(r"\b(detail|explain|step by step|steps|full|everything|vistar)\b", q, re.I))
    length = "Explain clearly in up to 6 short sentences." if detail else "Answer in at most 2 short sentences."
    task = ("If there is a question, problem or exercise visible, solve it and state the final answer first, "
            "then a one-line reason. ") if re.search(r"\b(solve|answer|question|problem|sawal|hal)\b", q, re.I) else ""
    lang_line = {"hi": "Reply in Hindi.", "hinglish": "Reply in Hinglish (Roman script)."}.get(lang, "Reply in English.")
    return (f"This is a screenshot of the user's screen. The user asked: \"{q or 'What is on my screen?'}\". "
            f"{task}{length} Plain spoken language, no markdown, no lists. {lang_line}")


def read_screen(question: str = "", lang: str = "en") -> ToolResult:
    from core.services import services
    img = _grab()
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    path = SCREENSHOTS_DIR / f"screenshot_{datetime.now():%Y%m%d_%H%M%S}.png"
    img.save(path, "PNG")
    _prune()
    _broadcast(path)
    # Downscale + JPEG keeps the upload small (≈150 KB) and the call fast.
    img.thumbnail((1600, 1600))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    try:
        answer = services.get_gemini().vision(buf.getvalue(), build_vision_prompt(question, lang), mime_type="image/jpeg")
    except Exception as e:
        log.warning("Vision failed: %s", e)
        return ToolResult(False, "I captured the screen but couldn't reach the vision model right now.")
    if not answer:
        return ToolResult(False, "I looked at the screen but couldn't make sense of it.")
    return ToolResult(True, answer, data={"path": str(path)})
