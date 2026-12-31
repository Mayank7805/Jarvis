"""
skills/whatsapp.py — Send a WhatsApp message from the desktop app: one yes, then everything is checked.

The yes covers this person and this exact text. After it, whatsapp_send:
  1. opens the chat: whatsapp://send for a saved phone number, else the app's own search (Ctrl+F, name, Enter);
  2. reads who the open chat belongs to, from the message box itself ("Type a message to Amit Mehra");
  3. types the text there and reads the box back: right person, exactly this text;
  4. presses Enter and waits until the message shows up in the chat.
If 2 or 3 fails nothing is sent; if 4 can't be seen it says so. There is no second route: core/agent/send_guard.py
refuses every other tool that would press send in WhatsApp.

    python -m skills.whatsapp --check "Amit Mehra"     opens that chat and reports what it can read. Types and sends nothing.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote

from core.agent.registry import ToolResult
from core.agent.send_guard import question
from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)
PHONES_FILE = PROJECT_ROOT / "data" / "phone_contacts.json"
OPEN_TIMEOUT_S = 8.0           # for the chat to open (WhatsApp shows "Loading…" for a while)
SENT_TIMEOUT_S = 10.0          # for the message to appear in the chat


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
    """The whole message, never shortened: the yes is for exactly this."""
    return question(str(args.get("contact", "")), str(args.get("message", "")))


# ── reading the open chat ────────────────────────────────────────────────

@dataclass
class Chat:
    recipient: str = ""            # "" = no chat open, or its name can't be read
    draft: str | None = None       # what is in the message box; None = can't be read
    copies: int = 0                # how many times the message is already in the conversation
    waiting: bool = False          # a message there still shows WhatsApp's "pending" clock
    box: object = None


_BOX = re.compile(r"^\s*type (?:a message|(?=to ))(?:\s*to\s+(?:group\s+)?(?P<who>.+?))?\s*$", re.I)


def _norm(text: str) -> str:
    """For comparing names: case, spacing, emoji and invisible marks don't matter; words do."""
    t = unicodedata.normalize("NFKC", text or "")
    t = "".join(c for c in t if unicodedata.category(c) not in ("Cf", "So", "Sk", "Cs", "Mn") or c.isalnum()
                or "\u0900" <= c <= "\u097f")
    return re.sub(r"\s+", " ", t).strip().casefold()


def _text(text: str) -> str:
    """For comparing messages: everything counts, except how spaces and invisible marks are stored."""
    t = unicodedata.normalize("NFC", text or "")
    return re.sub(r"\s+", " ", re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufe0e\ufe0f\ufeff]", "", t)).strip()


def same_person(contact: str, shown: str) -> bool:
    """Is the open chat (`shown`) the person the user said yes to? The full name has to match: "Amit" is not
    "Amit Mehra", because there may be another Amit. A number matches the same number."""
    a, b = re.sub(r"\D", "", contact or ""), re.sub(r"\D", "", shown or "")
    if len(a) >= 10:
        return len(b) >= 10 and a[-10:] == b[-10:]
    saved = re.sub(r"\D", "", _phones().get((contact or "").strip().lower(), ""))
    if len(saved) >= 10 and len(b) >= 10 and saved[-10:] == b[-10:]:
        return True                                  # a saved contact whose chat shows only the number
    return bool(_norm(contact)) and _norm(contact) == re.sub(r"\s*\((you|yourself)\)$", "", _norm(shown))


def _value(w) -> str | None:
    for read in (lambda: w.iface_value.CurrentValue, lambda: w.iface_text.DocumentRange.GetText(-1)):
        try:
            v = read()
            if v is not None:
                return str(v).replace("\ufeff", "").replace("\u200b", "").strip()
        except Exception:  # noqa: BLE001 - this control doesn't offer that way of reading
            continue
    return None


def _find_box(win):
    for kind in ("Edit", "Document", "Custom", "Group"):
        for w in win.descendants(control_type=kind):
            try:
                m = _BOX.match(w.element_info.name or "")
            except Exception:  # noqa: BLE001 - it went away while we looked
                continue
            if m:
                return w, (m.group("who") or "").strip()
    return None, ""


def _header(win, box, contact: str) -> str:
    """Older layouts call the box just "Type a message": then the name must stand at the top of the same pane."""
    area, frame = box.element_info.rectangle, win.rectangle()
    for kind in ("Button", "Text"):
        for w in win.descendants(control_type=kind):
            try:
                r, name = w.element_info.rectangle, w.element_info.name or ""
            except Exception:  # noqa: BLE001
                continue
            if r.left >= area.left - 150 and r.top <= frame.top + 0.2 * frame.height() and same_person(contact, name):
                return name.strip()
    return ""


def _look(contact: str, message: str) -> Chat:
    """Runs on the UIA thread."""
    from skills import ui_automation as ua
    win = ua._find_window(None)
    if win is None or "whatsapp" not in win.window_text().lower():
        return Chat()
    box, who = _find_box(win)
    if box is None:
        return Chat()
    draft = _value(box)
    if draft is not None and _BOX.match(draft):
        draft = ""                                   # the placeholder, not a text
    chat = Chat(who or _header(win, box, contact), draft, box=box)
    if message:
        area, want = box.element_info.rectangle, _text(message)
        for kind in ("Text", "ListItem", "DataItem", "Group", "Image"):
            for w in win.descendants(control_type=kind):
                try:
                    r, name = w.element_info.rectangle, _text(w.element_info.name or "")
                except Exception:  # noqa: BLE001
                    continue
                # only the conversation: above the box, and right of the chat list (which previews messages too)
                if r.bottom > area.top + 2 or r.left < area.left - 150:
                    continue
                chat.copies += want in name
                chat.waiting = chat.waiting or name.lower() in ("pending", "sending")
    return chat


def read_chat(contact: str, message: str = "") -> Chat:
    from skills import ui_automation as ua
    try:
        got = ua._worker.call(lambda: _look(contact, message), timeout=12)
        return got if isinstance(got, Chat) else Chat()
    except Exception as e:  # noqa: BLE001 - can't read it = can't confirm it
        log.info("WhatsApp chat could not be read: %s", e)
        return Chat()


# ── sending ──────────────────────────────────────────────────────────────

def _front(timeout: float = 8.0) -> bool:
    from skills.system_control import focus_window
    return focus_window("WhatsApp", timeout=timeout)


def _stop(why: str) -> ToolResult:
    """Not sent, and nobody tries another way (the registry and the agent end the task here)."""
    return ToolResult(False, why, data={"send_stopped": True})


def _halted() -> str:
    from core.input_watch import stopped
    from core.turn import current_turn
    turn = current_turn()
    if turn is not None and turn.cancelled.is_set():
        return "Stopped before sending. Nothing was sent."
    if stopped():
        return "You took over, so I stopped before sending. Nothing was sent."
    return ""


def _open_chat(contact: str, prefill: str = "") -> str:
    """Bring the person's chat up. Returns why it couldn't ("" = fine; who is really open is checked after)."""
    import pyautogui
    from skills.system_control import _foreground_title, type_text
    pyautogui.FAILSAFE = False
    phone = phone_for(contact)
    if phone:
        os.startfile(f"whatsapp://send?phone={phone}" + (f"&text={quote(prefill)}" if prefill else ""))
        return "" if _front() else "WhatsApp didn't come to the front, so nothing was sent."
    from skills.app_launcher import open_app
    if not open_app("WhatsApp").ok or not _front():
        return "I couldn't open WhatsApp, so nothing was sent."
    time.sleep(0.8)
    pyautogui.hotkey("ctrl", "f")               # chat search
    time.sleep(0.4)
    pyautogui.hotkey("ctrl", "a")
    r = type_text(contact, window="WhatsApp")
    if not r.ok:
        return f"{r.message} Nothing was sent."
    time.sleep(1.5)                             # results filter in
    if _halted() or "whatsapp" not in _foreground_title().lower():
        return _halted() or "WhatsApp lost focus, so nothing was sent."
    pyautogui.press("enter")                    # in the search box: opens the top match
    return ""


def _wait_for_chat(contact: str, message: str = "") -> Chat:
    end = time.monotonic() + OPEN_TIMEOUT_S
    while True:
        chat = read_chat(contact, message)
        if same_person(contact, chat.recipient) or time.monotonic() > end or _halted():
            return chat
        time.sleep(0.4)


def _wrong_chat(contact: str, chat: Chat) -> str:
    if chat.recipient:
        return (f"I didn't send it: the chat that opened is {chat.recipient}, not {contact}. If that's who you mean, "
                "tell me the full name as WhatsApp shows it.")
    return (f"I didn't send it: I couldn't read whose chat is open in WhatsApp, so I can't be sure it is {contact}.")


def whatsapp_send(contact: str, message: str) -> ToolResult:
    import pyautogui
    from skills.system_control import _foreground_title, type_text
    contact, message = (contact or "").strip(), (message or "").strip()
    if not contact or not message:
        return _stop("I need who to send it to and what to say. Nothing was sent.")

    problem = _open_chat(contact, prefill=message)
    if problem:
        return _stop(problem)
    chat = _wait_for_chat(contact, message)
    if _halted():
        return _stop(_halted())
    if not same_person(contact, chat.recipient):
        return _stop(_wrong_chat(contact, chat))
    if chat.draft is None:
        return _stop(f"I didn't send it: {chat.recipient}'s chat is open, but I can't read its message box.")
    if chat.draft and _text(chat.draft) != _text(message):
        return _stop(f"I didn't send it: there is already something else typed in {chat.recipient}'s chat. "
                     "Clear it or send it yourself first.")
    if not chat.draft:                          # (already filled in by the link, or left by an earlier try)
        try:
            from skills import ui_automation as ua
            ua._worker.call(chat.box.set_focus, timeout=5)
        except Exception as e:  # noqa: BLE001 - it usually has the focus already; the text is read back below
            log.debug("WhatsApp message box focus: %s", e)
        r = type_text(message, window="WhatsApp")
        if not r.ok:
            return _stop(f"{r.message} Nothing was sent.")
        time.sleep(0.4)
        chat = read_chat(contact, message)

    # The last look before Enter: same person, exactly this text, still in front, nobody said stop
    if not same_person(contact, chat.recipient):
        return _stop(_wrong_chat(contact, chat))
    if chat.draft is None or _text(chat.draft) != _text(message):
        return _stop("I didn't send it: the message box doesn't show exactly the text you approved. "
                     "It is still there for you to check.")
    if _halted():
        return _stop(_halted())
    if "whatsapp" not in _foreground_title().lower():
        return _stop("WhatsApp lost focus just before sending, so I didn't send it.")
    before = chat.copies
    pyautogui.press("enter")

    end = time.monotonic() + SENT_TIMEOUT_S
    while time.monotonic() < end:
        time.sleep(0.5)
        now = read_chat(contact, message)
        if same_person(contact, now.recipient) and now.draft == "" and now.copies > before and not now.waiting:
            return ToolResult(True, f"Sent to {now.recipient} on WhatsApp. I can see it in the chat.", verified=True)
    return _stop(f"I pressed send, but I couldn't confirm it was sent to {contact}. Please check the chat before "
                 "trying again.")


def check(contact: str) -> str:
    """Open the chat and say what can be read. Types nothing into it and sends nothing."""
    problem = _open_chat(contact)
    if problem:
        return problem
    chat = _wait_for_chat(contact)
    draft = "can't be read" if chat.draft is None else ("is empty" if not chat.draft else "has text in it")
    return (f"Open chat: {chat.recipient or 'could not be read'}\nMatches '{contact}': "
            f"{'yes' if same_person(contact, chat.recipient) else 'NO, a message would not be sent'}\n"
            f"Message box {draft}.\nNothing was typed in the chat or sent.")


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "--check":
        print(check(sys.argv[2]))
    else:
        print('Usage: python -m skills.whatsapp --check "Full name"')
