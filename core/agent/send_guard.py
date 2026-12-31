"""
core/agent/send_guard.py — Nothing leaves this PC as a message without a yes to that person and that text.

whatsapp_send, email_send and email_send_draft ask by themselves. This file covers every other tool that could
press "send" by accident or as a way round: Enter (also inside a shortcut or as a typed newline), Space on a
focused button, clicks on controls, clicks by vision, and the same in Jarvis's own browser.

check(tool, args) looks at the window, the field and the button that would really be used:

    None      nothing could be sent: the tool's own safety level applies
    ask       in a chat / email / message box: a yes is needed, and the question shows recipient and text
    refuse    recipient or text can't be read, or it is WhatsApp, which only whatsapp_send may send

It runs when the question is asked, again when the yes arrives (a different answer = the chat changed: refuse),
and the tools call blocked_here() right before the key or click, in case the focus moved meanwhile.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass

log = logging.getLogger(__name__)

SEND_TOOLS = {"whatsapp_send", "email_send", "email_send_draft"}
GUARDED = {"type_text", "press_keys", "set_text", "click_element", "click_on_screen", "browser_click", "browser_type",
           "browser_key", "tv_control"}

_EDITOR = re.compile(r"\b(notepad|word|visual studio code|vs ?code|excel|powerpoint|pycharm|sublime text)\s*$", re.I)
_MESSAGE_APP = re.compile(
    r"whats ?app|telegram|messenger|\bsignal\b|slack|discord|\bteams\b|skype|instagram|snapchat|viber|wechat|"
    r"phone link|your phone|google chat|\bmessages?\b|\bchats?\b|gmail|outlook|thunderbird|proton ?mail|zoho mail|"
    r"\be-?mails?\b|\bmail\b|\binbox\b|\bcompose\b|linkedin|facebook|twitter|\bx\.com\b|/ x\b|reddit|threads|"
    r"\bzoom\b|google meet", re.I)
_MESSAGE_HOST = re.compile(
    r"^https?://([\w-]+\.)*(whatsapp\.com|telegram\.org|messenger\.com|facebook\.com|instagram\.com|slack\.com|"
    r"discord\.com|teams\.(microsoft|live)\.com|chat\.google\.com|mail\.google\.com|outlook\.[\w.]+|"
    r"mail\.[\w.]+|linkedin\.com|twitter\.com|x\.com|reddit\.com|threads\.net|messages\.google\.com)\b", re.I)
_MESSAGE_FIELD = re.compile(
    r"\bmessage\b|\breply\b|\bcomment\b|\bcompose\b|\be-?mail body\b|say something|write something|what'?s on your mind|"
    r"what'?s happening|start a post|\bchat\b", re.I)
_SEARCH_FIELD = re.compile(r"\bsearch\b|\bfind\b|\bfilter\b|address (and search )?bar|\burl\b", re.I)
_SEND_LABEL = re.compile(
    r"\b(send|sent|submit|post|publish|reply( all)?|tweet|forward|share|bhej\w*)\b|paper ?plane|[➤➔▶✈📤]", re.I)
_HARMLESS_BUTTON = re.compile(
    r"^(minimi[sz]e|maximi[sz]e|restore|close|back|cancel|search\b.*|menu|new chat|chats?|status|settings|profile|"
    r"filter|unread|all|groups|archived|starred.*|more options|more|next|previous|emoji.*|resize.*|scroll.*|home|"
    r"inbox|drafts?|refresh|zoom (in|out)|end icon button)$", re.I)
_PRESSES = {"enter", "return", "space", "spacebar", "\n", "\r", "numpadenter", " "}
_COMPOSE_TO = re.compile(r"^\s*(?:(?:type|write|send)\s+)?(?:a\s+)?(?:message|reply)\s+(?:to\s+)?(?P<who>\S.*?)\s*$", re.I)
_TV_SENDS = re.compile(r"\b(send|message|text|whats ?app|e-?mail|sms|reply|call)\b", re.I)

_NOT_BY_HAND = ("I only send WhatsApp messages through my own WhatsApp send, which checks the chat first. "
                "Nothing was sent. Tell me who it's for and what to say.")


@dataclass(frozen=True)
class Verdict:
    ask: str = ""             # the question, with recipient and text
    refuse: str = ""          # why it won't be done


@dataclass
class Spot:
    """Where a key press or click would land."""
    window: str = ""          # window title, or page title and address
    field: str = ""           # label of the text box
    recipient: str = ""       # read from the message box or page, "" = unknown
    draft: str | None = None  # text already in the box, None = can't be read
    message: bool = False     # it is a chat, email or message box
    known: bool = True        # False: nothing could be found out


_approved: contextvars.ContextVar[str] = contextvars.ContextVar("jarvis_approved", default="")   # "" | "yes" | "send"


@contextmanager
def approved(yes: bool, send: bool = False):
    """Set by the registry while it runs a call the user has just said yes to. send = the question was "To X: ... Send
    it?"; a yes to anything else ("click 'Sen'?") doesn't cover sending."""
    token = _approved.set("" if not yes else "send" if send else "yes")
    try:
        yield
    finally:
        _approved.reset(token)


def is_approved() -> bool:
    return bool(_approved.get())


def may_send() -> bool:
    return _approved.get() == "send"


def question(who: str, text: str) -> str:
    """Recipient and the whole text, unchanged."""
    text = (text or "").strip()
    return f"To {who.strip()}: {text}{'' if text[-1:] in '.!?…।' else '.'} Send it?"


# ── telling message boxes from the rest ──────────────────────────────────

def is_message_window(title: str) -> bool:
    return bool(_MESSAGE_APP.search(title or "")) and not _EDITOR.search(title or "")


def is_message_field(label: str) -> bool:
    return bool(_MESSAGE_FIELD.search(label or "")) and not _SEARCH_FIELD.search(label or "")


def is_search(label: str) -> bool:
    return bool(_SEARCH_FIELD.search(label or ""))


def recipient_of(label: str) -> str:
    """"Type a message to Amit Mehra" / "Message @amit" -> the name; a bare "Type a message" -> ""."""
    m = _COMPOSE_TO.match(label or "")
    return m.group("who").strip(" .:…") if m else ""


def is_send_label(label: str) -> bool:
    return bool(_SEND_LABEL.search(label or ""))


def button_may_send(label: str) -> bool:
    """In a message window: a button that sends, or that nobody can say what it does."""
    return is_send_label(label) or not (label or "").strip()


def _whatsapp(spot: Spot) -> bool:
    return "whatsapp" in spot.window.lower()


# ── looking at the screen ────────────────────────────────────────────────

def _desktop_spot(window: str = "") -> Spot:
    """The window a desktop tool would act on, and the text box in it."""
    from skills import system_control, ui_automation
    title = system_control.full_title(window) if window else system_control._foreground_title()
    if not title:
        return Spot(window=window, message=is_message_window(window), known=bool(window))
    if system_control.is_jarvis_title(title) or _EDITOR.search(title):
        return Spot(window=title)
    box = ui_automation.message_box(title, focused_only=not is_message_window(title))
    label, draft = box if box else ("", None)
    return Spot(window=title, field=label, recipient=recipient_of(label), draft=draft,
                message=is_message_window(title) or is_message_field(label))


def _page_spot(target: str = "") -> tuple[Spot, dict]:
    """The page in Jarvis's own browser and the element (or the focused one) that would be used."""
    from skills import browser
    el = browser.describe_element(target)
    if el is None:
        return Spot(), {}                      # the browser isn't open: there is nothing to send
    host = bool(_MESSAGE_HOST.match(el.get("url", "")))
    label = el.get("box_label", "")
    box = bool(el.get("in_text_box")) and not _SEARCH_FIELD.search(label)
    who = recipient_of(label) or ("" if host else el.get("title", "")[:80])
    return Spot(window=f"{el.get('title', '')} {el.get('url', '')}".strip(), field=label, recipient=who,
                draft=el.get("text"), message=host or box or is_message_field(label), known=not el.get("error")), el


# ── the decision ─────────────────────────────────────────────────────────

def _decide(spot: Spot, typed: str = "", replaces: bool = False) -> Verdict | None:
    if not spot.known:
        return Verdict(refuse="I can't tell which window that would go to, so I didn't press anything.")
    if not spot.message:
        return None
    if _whatsapp(spot):
        return Verdict(refuse=_NOT_BY_HAND)
    text = typed if replaces else f"{spot.draft or ''}{typed}"
    if not spot.recipient or not text.strip() or (spot.draft is None and not replaces):
        missing = "who it would go to" if not spot.recipient else "what it would say"
        return Verdict(refuse=f"That could send a message, and I can't read {missing}, so I didn't do it. "
                              "Nothing was sent.")
    return Verdict(ask=question(spot.recipient, text))


def _check(name: str, a: dict) -> Verdict | None:
    if name == "tv_control":
        if a.get("action") == "ask" and _TV_SENDS.search(str(a.get("value") or "")):
            return Verdict(ask=f"Ask the TV's assistant: {a.get('value')}. Send it?")
        return None
    if name == "press_keys":
        keys = {k.strip().lower() for k in re.split(r"[+,]| plus ", str(a.get("keys", "")))} or {""}
        raw = str(a.get("keys", ""))
        if not (keys & _PRESSES or re.search(r"[\r\n]|\benter\b|\breturn\b", raw, re.I)
                or {"alt", "s"} <= keys):                       # Alt+S: Outlook's send
            return None
        return _decide(_desktop_spot())
    if name == "type_text":
        text = str(a.get("text", ""))
        if not a.get("press_enter") and not re.search(r"[\r\n]", text):
            return None
        return _decide(_desktop_spot(str(a.get("window") or "")), typed=text)
    if name == "set_text":
        text = str(a.get("text", ""))
        if not a.get("press_enter") and not re.search(r"[\r\n]", text):
            return None
        from skills import ui_automation
        window, label, _kind = ui_automation.target_info(a)
        if _SEARCH_FIELD.search(label):                          # Enter in the app's own search box
            return None
        spot = _desktop_spot(window)
        if is_message_field(label):
            spot.message, spot.recipient = True, recipient_of(label) or spot.recipient
        return _decide(spot, typed=text, replaces=True)
    if name in ("click_element", "click_on_screen"):
        from skills import ui_automation
        if name == "click_on_screen":                            # vision can hit the button next to it
            spot = _desktop_spot()
            return _decide(spot) if spot.message or not spot.known else None
        window, label, kind = ui_automation.target_info(a)
        return click_verdict(window, label, kind)
    # Jarvis's own browser
    if name == "browser_type" and not a.get("submit"):
        return None
    if name == "browser_key" and not re.search(r"enter|return|space|[\r\n]", str(a.get("keys", "")), re.I):
        return None
    spot, el = _page_spot(str(a.get("target") or ""))
    if name == "browser_type":
        return _decide(spot, typed=str(a.get("text", "")), replaces=True)
    if name == "browser_click":
        label = el.get("label", "")
        submits = el.get("submits_text") or (spot.message and (button_may_send(label) if el.get("button")
                                                               else is_send_label(label)))
        if not submits:
            return None
        spot.message = True
    return _decide(spot)


def click_verdict(window: str, label: str, kind: str) -> Verdict | None:
    """A click on a control whose name and kind are known (kind "" = not looked up yet)."""
    if kind in ("Edit", "Document", "DataItem", "ListItem", "TabItem", "TreeItem") and not is_send_label(label):
        return None
    if not is_message_window(window) or _HARMLESS_BUTTON.match((label or "").strip()):
        return None
    if button_may_send(label):
        return _decide(_desktop_spot(window))
    return Verdict(ask=f"This will click '{label}' in {window}. Go ahead?") if kind != "Text" else None


def click_blocked(window: str, label: str, kind: str, yes: bool, send: bool) -> bool:
    """At the moment of the click, for the control really found: is it more than the user said yes to?"""
    if not is_message_window(window) or _HARMLESS_BUTTON.match((label or "").strip()):
        return False
    if kind in ("Edit", "Document", "DataItem", "ListItem", "TabItem", "TreeItem", "Text") and not is_send_label(label):
        return False
    return not send if button_may_send(label) else not yes


_cache: dict[str, tuple[float, Verdict | None]] = {}


def check(name: str, args: dict, fresh: bool = False) -> Verdict | None:
    """The verdict for this call. Asked several times per step, so it is remembered for a moment unless `fresh`."""
    if name not in GUARDED:
        return None
    key = name + json.dumps(args, sort_keys=True, default=str)
    hit = _cache.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < 1.5:
        return hit[1]
    try:
        verdict = _check(name, args)
    except Exception as e:  # noqa: BLE001 - not knowing is a reason not to press
        log.warning("send guard could not look at %s: %s", name, e)
        verdict = Verdict(refuse="I couldn't check whether that would send something, so I didn't do it.")
    _cache.clear()
    _cache[key] = (time.monotonic(), verdict)
    return verdict


def blocked_here(title: str, ok: bool | None = None) -> str:
    """Right before Enter: why it must not be pressed in this window ("" = go ahead)."""
    if (may_send() if ok is None else ok) and "whatsapp" not in (title or "").lower():
        return ""
    if is_message_window(title):
        return "a message window is in front, and you haven't approved sending there"
    return ""


def is_send(name: str, args: dict) -> bool:
    """Does this call send something (once confirmed)?"""
    if name in SEND_TOOLS:
        return True
    v = check(name, args)
    return bool(v and (v.refuse or v.ask.endswith("Send it?")))
