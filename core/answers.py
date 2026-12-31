"""
core/answers.py — Is this reply a yes?

read_answer() compares the whole reply, never one word inside a sentence:

    yes          a short, clear yes: "yes", "haan", "haan bhej do", "yes send it", "ok send"
    no           "no", "stop", "ruko", "mat bhejo"...; also a short reply with both ("yes no wait")
    correction   (messages) a yes or no that changes the name or the text: "yes, but say 3 pm", "no, to Rahul"
    unclear      sounds like an answer but isn't a plain one: laughter, "ok", "yes but wait", "yes I know what you mean"
    ""           not an answer: a new request

For anything but a yes nothing runs. llm/router.py asks again once after an unclear reply, then cancels.
"""

from __future__ import annotations

import contextvars
import re

# A spoken yes counts from this confidence up (mean log-probability). In the logs the user's real yeses scored -0.18 to
# -0.49 once Jarvis listened for an answer; words invented on room noise scored -0.6 and below.
MIN_YES_CONFIDENCE = -0.55

SURE, LOW, UNKNOWN = "sure", "low", "unknown"

# How sure the words are, for a request handled on this thread (a phone voice note). Typed words are sure.
heard: contextvars.ContextVar[str] = contextvars.ContextVar("jarvis_heard", default=SURE)

_YES = r"yes|yeah|yep|yup|haan|haa|han|ji haan"
_SOFT = r"ok|okay|sure|alright|theek hai|thik hai|bilkul|please|now|ji|jarvis|sir|thanks|thank you"      # not a yes alone
_DO = r"do it|do that|go ahead|proceed|confirm|confirmed|kar ?do|karo|kar dijiye"
_IT = r"(?: (?:it|that|this|them))?"
_VERBS = (                                     # (tools, what may follow the yes): a "send it" doesn't confirm a delete
    (r"whatsapp_send|email_send|email_send_draft",
     r"(?:(?:usko|WHO ko) )?(?:send(?: (?:it|that|this|(?:the )?(?:message|email|mail|reply)))?|bhej ?do|bhejo|bhej de|"
     r"bhej dijiye)(?: to (?:him|her|them|WHO))?"),
    (r"delete_file|clear_notes", rf"(?:delete|remove|clear){_IT}(?: kar ?do| karo)?|hata ?do"),
    (r"power", r"shut ?down|shut it down|restart|turn it off"),
    (r"run_command|run_skill|skill_\w+", rf"run{_IT}|chala ?do"),
    (r"click_element|click_on_screen|browser_click", rf"click{_IT}"),
    (r"market_order|market_close", r"place it|place the order|close it"),
    (r"move_files", rf"move{_IT}"),
)
_NO_LEAD = re.compile(r"^(?:(?:jarvis|ok|okay|please|arre|haan|yes) )*(?:(?P<soft>no|nope|nah|nahi|nahin|nai)|stop|cancel|abort|ruko|"
                      r"ruk|rukiye|mat|dont|do not|never ?mind|rehne do|leave (?:it|that|this)|chh?odo)\b(?P<rest>.*)$")
_HARD_NO = re.compile(r"\b(stop|cancel|abort|ruko|rukiye|mat|dont|do not|nahi|nahin|rehne do|never ?mind)\b")
_ANSWER_LEAD = re.compile(rf"^(?:{_YES}|ok|okay|sure|alright|theek hai|thik hai|bilkul|ji|ha|hmm+|hm|wait|hold on|{_DO})\b")
_NOISE = re.compile(r"^(?:(?:(?:ha|he|hi|ho)+h?|ha+|hmm*|um+|uh+|ah+|oh+|na|wait|but)\s*)+$")
_ANSWERISH = re.compile(rf"^(?:(?:{_YES}|{_SOFT}|{_DO}|ha|na|no|nope|wait|but|lekin|send|it)\s*)+$")
_NUMBER = re.compile(r"\d|\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|ek|do(?= baje)|teen|char|paanch|chhe|"
                     r"saat|aath|nau|das)\b(?! (?:minute|second|moment|sec|min)\b)")
_LEADS = re.compile(rf"^(?:(?:{_YES}|{_SOFT}|{_DO}|no|nope|nah|nahi|nahin|nai|but|lekin|magar|wait|actually|sorry)\b ?)+")
_CUE = re.compile(r"\b(change|instead|rather|replace|say|write|tell (?:him|her|them)|spell\w*|add|meant|likho|bolo|badlo|badal\w*)\b|"
                  r"\bmake it\b|^(?:send (?:it )?)?(?:to|for|at) \w|\b\w+ ko\b")
# The same without a yes or no in front: "to Rahul", "make it 3 pm", "change the message to ..."
_BARE_FIX = re.compile(r"^(send|to|say|write|make it|actually|sorry)\b|\b(change|instead|correct|wrong|make it|"
                       r"tell (him|her|them)|spell\w*|message|likho|bhej\w*|badlo|badal)\b")


def _words(text: str) -> str:
    from core.text import romanize_hindi
    t = re.sub(r"['’]", "", romanize_hindi(text or "").lower())
    return " ".join(re.findall(r"[^\W_]+", t))


def _is_yes(low: str, tool: str, who: str) -> bool:
    verbs = [v for tools, v in _VERBS if not tool or re.fullmatch(tools, tool)]
    name = _words(who)
    parts = [name, *name.split()] if name else []
    names = "|".join(sorted((re.escape(p) for p in parts), key=len, reverse=True)) or r"(?!)"
    act = "|".join([_DO, *verbs]).replace("WHO", f"(?:{names})")
    if len(low.split()) > 8 + len(name.split()):
        return False
    return bool(re.fullmatch(rf"(?:(?:{_YES}|{_SOFT}|{act})(?: |$))+", low)
                and re.search(rf"(?:^| )(?:{_YES}|{act})(?: |$)", low))


def read_answer(text: str, tool: str = "", send: bool = False, who: str = "") -> str:
    """`tool`: what is waiting for the yes ("" = anything). `send`: it is a message to `who`."""
    low = _words(text)
    if not low:
        return ""
    if send and tool not in ("whatsapp_send", "email_send", "email_send_draft"):
        tool = "whatsapp_send"                      # Enter or a click that sends: the same words confirm it
    if _is_yes(low, tool, who):
        return "unclear" if "?" in (text or "") else "yes"
    rest = _LEADS.sub("", low)
    fixes = send and bool(rest) and bool(_NUMBER.search(rest) or _CUE.search(rest))
    short = len(low.split()) <= 6
    m = _NO_LEAD.match(low)
    if m:
        return "correction" if m["soft"] and fixes and not _HARD_NO.search(m["rest"]) else "no"
    if low in ("na", "na na") or (short and _HARD_NO.search(low)):
        return "no"
    if _ANSWERISH.match(low) and re.search(r"\b(no|nope)\b", low):
        return "no"
    if _ANSWER_LEAD.match(low):
        return "correction" if fixes else "unclear"
    if _NOISE.match(low):
        return "unclear"
    return "correction" if send and _BARE_FIX.search(low) else ""


def certainty(confidence: float | None) -> str:
    """How sure a transcript is. None: the engine didn't say (Gemini)."""
    return UNKNOWN if confidence is None else SURE if confidence >= MIN_YES_CONFIDENCE else LOW
