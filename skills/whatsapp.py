"""
skills/whatsapp.py — Send a WhatsApp message from the desktop app.

Two routes:
  • a saved phone number (data/phone_contacts.json, or digits spoken directly) → the
    whatsapp://send deep link opens that exact chat with the text filled in;
  • otherwise the app's own chat search (Ctrl+F, name, Enter), then a quick check that the
    open chat's header shows the name before anything is sent.

Every send is confirmed first (Safety.CONFIRM in the registry). If the chat can't be verified
the text is typed but not sent, and the user is told so.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from urllib.parse import quote

from core.agent.registry import ToolResult
from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)
PHONES_FILE = PROJECT_ROOT / "data" / "phone_contacts.json"


def _phones() -> dict[str, str]:
    try:
        return {k.lower(): v for k, v in json.loads(PHONES_FILE.read_text(encoding="utf-8")).items()}
    except Exception:
        return {}


def phone_for(contact: str) -> str | None:
    """Digits for a contact: spoken/typed number, or a saved one. Adds India's 91 to bare 10-digit numbers."""
    c = (contact or "").strip()
    digits = re.sub(r"\D", "", c)
    if len(digits) < 10:
        digits = re.sub(r"\D", "", _phones().get(c.lower(), ""))
    if len(digits) == 10:
        digits = "91" + digits
    return digits if len(digits) >= 11 else None


def save_contact(name: str, phone: str) -> ToolResult:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) < 10 or not (name or "").strip():
        return ToolResult(False, "I need a name and a phone number with at least 10 digits.")
    book = {}
    try:
        book = json.loads(PHONES_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    book[name.strip()] = digits
    PHONES_FILE.parent.mkdir(parents=True, exist_ok=True)
    PHONES_FILE.write_text(json.dumps(book, indent=2, ensure_ascii=False), encoding="utf-8")
    return ToolResult(True, f"Saved {name.strip()}'s number for WhatsApp.")


def confirm_text(args: dict) -> str:
    return f"Send WhatsApp to {args.get('contact')}: \"{str(args.get('message', ''))[:140]}\"?"


def _front(timeout: float = 8.0) -> bool:
    from skills.system_control import focus_window
    return focus_window("WhatsApp", timeout=timeout)


def _chat_shows(name: str) -> bool:
    """Does the foreground WhatsApp window show `name` (the open chat's header)? Bounded UIA read."""
    from skills import ui_automation as ua

    def work():
        win = ua._find_window(None)
        if win is None:
            return False
        low = name.lower()
        box = win.rectangle()
        # the chat list on the left also shows names; only the right pane's header counts
        min_x = box.left + 0.38 * box.width()
        max_y = box.top + 0.2 * box.height()
        for e in ua._snapshot(win, budget_s=4.0):
            if low not in e.name.lower():
                continue
            try:
                r = e.wrapper.element_info.rectangle
                if r.left >= min_x and r.top <= max_y:
                    return True
            except Exception:
                continue
        return False
    try:
        got = ua._worker.call(work, timeout=8)
        return got is True
    except Exception as e:  # noqa: BLE001
        log.info("WhatsApp chat check failed: %s", e)
        return False


def whatsapp_send(contact: str, message: str) -> ToolResult:
    import pyautogui
    from skills.system_control import _foreground_title, type_text
    pyautogui.FAILSAFE = False
    contact, message = (contact or "").strip(), (message or "").strip()
    if not contact or not message:
        return ToolResult(False, "I need who to send it to and what to say.")

    phone = phone_for(contact)
    if phone:
        os.startfile(f"whatsapp://send?phone={phone}&text={quote(message)}")
        if not _front():
            return ToolResult(False, "WhatsApp didn't come to the front, so nothing was sent.")
        time.sleep(2.0)                         # chat loads, text arrives in the box
        if "whatsapp" not in _foreground_title().lower():
            return ToolResult(False, "WhatsApp lost focus before sending, so nothing was sent.")
        pyautogui.press("enter")
        return ToolResult(True, f"Sent to {contact} on WhatsApp.")

    from skills.app_launcher import open_app
    opened = open_app("WhatsApp")
    if not opened.ok or not _front():
        return ToolResult(False, "I couldn't open WhatsApp, so nothing was sent.")
    time.sleep(0.8)
    pyautogui.hotkey("ctrl", "f")               # chat search
    time.sleep(0.4)
    pyautogui.hotkey("ctrl", "a")
    r = type_text(contact, window="WhatsApp")
    if not r.ok:
        return r
    time.sleep(1.5)                             # results filter in
    pyautogui.press("enter")                    # opens the top match; focus goes to the message box
    time.sleep(1.2)
    verified = _chat_shows(contact)
    r = type_text(message, press_enter=verified, window="WhatsApp")
    if not r.ok:
        return r
    if verified:
        return ToolResult(True, f"Sent to {contact} on WhatsApp.")
    return ToolResult(False, f"I typed the message in WhatsApp but couldn't confirm the open chat is {contact}, "
                             "so I didn't press send. Check it and press Enter, or save their number "
                             "(save_contact) so I can open the exact chat next time.")
