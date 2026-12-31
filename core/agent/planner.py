"""
core/agent/planner.py — Turn a request into ordered tool steps.

1. parse_local(): deterministic regex planner for common single and compound
   commands ("open notepad and type hello", "volume 40 then play lofi").
   Instant, offline, no LLM call.
2. GeminiPlanner: for anything actionable the local parser can't handle.
   Gets the tool catalogue as JSON schemas and must answer with JSON steps.
   Steps are validated against the registry; invalid plans get one repair try.
"""

from __future__ import annotations

import json
import logging
import re

from core.agent.registry import ToolRegistry
from core.text import has_word

log = logging.getLogger(__name__)

Step = dict  # {"tool": str, "args": dict}

_LEAD = re.compile(r"^\s*((and|so)\s+)?((hey|ok|okay|hi)\s+)?(jarvis|friday)?[\s,]*(please\s+|can you\s+|could you\s+|would you\s+|"
                   r"will you\s+|i want you to\s+|i (?:request|need|would like|'d like) you to\s+|just\s+|zara\s+|jara\s+)*", re.I)
_SPLIT = re.compile(r"(\s*(?:,\s*)?\b(?:and then|then|after that|and also|and|aur phir|aur|phir|uske baad|fir)\b\s*|\s*[;,]\s+(?=\w))", re.I)

_APP_WORDS = r"(open|launch|start|run|kholo|khol do|chalu karo|start karo)"
_SITES = {"youtube": "https://www.youtube.com", "gmail": "https://mail.google.com", "google": "https://www.google.com",
          "github": "https://github.com", "chatgpt": "https://chatgpt.com", "linkedin": "https://www.linkedin.com",
          "instagram": "https://www.instagram.com", "netflix": "https://www.netflix.com", "amazon": "https://www.amazon.in",
          "twitter": "https://x.com", "stackoverflow": "https://stackoverflow.com", "leetcode": "https://leetcode.com",
          "wikipedia": "https://www.wikipedia.org", "maps": "https://maps.google.com"}
_NUM = r"(\d{1,3})"


def _clean(text: str) -> str:
    t = _LEAD.sub("", text.strip()).strip()
    return t.rstrip(" .!?")


def _volume(c: str) -> Step | None:
    if not re.search(r"\b(volume|awaaz|aawaz|sound)\b", c) and not re.fullmatch(r"(un)?mute( (it|the (pc|computer|sound)))?", c):
        return None
    if re.search(r"\bunmute\b", c):
        return {"tool": "set_volume", "args": {"action": "unmute"}}
    if re.search(r"\bmute\b|\bband karo\b", c):
        return {"tool": "set_volume", "args": {"action": "mute"}}
    m = re.search(_NUM + r"\s*(%|percent)?", c)
    if m:
        return {"tool": "set_volume", "args": {"level": min(100, int(m.group(1)))}}
    if re.search(r"\b(max|full|maximum|poora)\b", c):
        return {"tool": "set_volume", "args": {"action": "max"}}
    if re.search(r"\b(up|increase|raise|louder|badhao|zyada|tez)\b", c):
        return {"tool": "set_volume", "args": {"action": "up"}}
    if re.search(r"\b(down|decrease|lower|reduce|quieter|kam|dheere|dheema)\b", c):
        return {"tool": "set_volume", "args": {"action": "down"}}
    return None


def _brightness(c: str) -> Step | None:
    if "brightness" not in c and "roshni" not in c:
        return None
    m = re.search(_NUM, c)
    if m:
        return {"tool": "set_brightness", "args": {"level": int(m.group(1))}}
    if re.search(r"\b(max|full)\b", c):
        return {"tool": "set_brightness", "args": {"action": "max"}}
    if re.search(r"\b(up|increase|raise|badhao|zyada)\b", c):
        return {"tool": "set_brightness", "args": {"action": "up"}}
    if re.search(r"\b(down|decrease|lower|reduce|dim|kam)\b", c):
        return {"tool": "set_brightness", "args": {"action": "down"}}
    return None


def _power(c: str) -> Step | None:
    if re.search(r"\b(cancel|abort|stop)\b.*\b(shutdown|shut down|restart)\b", c):
        return {"tool": "power", "args": {"action": "cancel"}}
    target = r"(the |my )?(pc|computer|laptop|system|machine|windows)"
    if re.search(rf"\b(lock)\b( {target})?$", c) or re.search(rf"^lock {target}", c):
        return {"tool": "power", "args": {"action": "lock"}}
    if (re.search(r"\bshut ?down\b", c) or re.search(rf"\b(turn off|power off|band kar(o|do))\b {target}", c)
            or re.fullmatch(r"(turn off|power off|switch off)( (it|everything))?", c)) and \
            not re.search(r"\b(music|song|light|tv|bluetooth|wifi|alarm)\b", c):
        return {"tool": "power", "args": {"action": "shutdown"}}
    if re.search(rf"\b(restart|reboot)\b( {target})?", c):
        return {"tool": "power", "args": {"action": "restart"}}
    if re.search(rf"\b(put|send)\b {target} to sleep|\bsleep mode\b|^sleep {target}$", c):
        return {"tool": "power", "args": {"action": "sleep"}}
    return None


def _timer(c: str) -> Step | None:
    from skills.timer import extract_label, parse_duration
    if not re.search(r"\b(timer|alarm|remind me in|countdown)\b", c) and not re.search(r"\bremind me\b.*\b(in|after)\b", c):
        return None
    if re.search(r"\b(cancel|stop|delete)\b.*\btimers?\b", c):
        return {"tool": "cancel_timers", "args": {}}
    secs = parse_duration(c)
    if not secs:
        return None
    args = {"seconds": secs}
    label = extract_label(c)
    if label:
        args["label"] = label
    return {"tool": "set_timer", "args": args}


def _music(c: str) -> Step | None:
    m = re.match(r"^(pause|resume|stop|unpause)\b.*\b(music|song|playback|gaana|gana)\b|^(pause|resume|stop) (it|the music)$", c)
    if m:
        action = (m.group(1) or m.group(3)).replace("unpause", "resume")
        return {"tool": "music_control", "args": {"action": action}}
    if re.search(r"\b(music|song)\b.*\b(louder|quieter)\b", c):
        return {"tool": "music_control", "args": {"action": "louder" if "louder" in c else "quieter"}}
    m = re.match(r"^(play|bajao|chalao|put on|listen to)\s+(some\s+|the song\s+|song\s+|music\s+)?(.+?)(\s+(song|gaana|bajao|on youtube))?$", c)
    if m and not re.search(r"\b(video|game|movie)\b", m.group(3)):
        return {"tool": "play_music", "args": {"query": m.group(3)}}
    m = re.match(r"^(.+?)\s+(bajao|play karo|chalao)$", c)
    if m:
        return {"tool": "play_music", "args": {"query": m.group(1)}}
    return None


def _email(c: str) -> Step | None:
    if re.search(r"\b(check|read|summari[sz]e|any|show|what'?s in)\b.*\b(e-?mails?|mails?|inbox|gmail)\b"
                 r"|\b(e-?mails?|mails?|inbox)\b.*\b(summary|batao|check karo|dikhao)\b", c) and "send" not in c:
        return {"tool": "email_summary", "args": {}}
    if re.fullmatch(r"(send|bhej do|bhejo)( it| the (draft|email|mail))?( now)?", c):
        return {"tool": "email_send_draft", "args": {}}
    m = re.match(r"^(draft|write|compose)\s+(an?\s+)?(e-?mail|mail)\s+to\s+(.+?)\s+(about|regarding|saying|that)\s+(.+)$", c)
    if m:
        return {"tool": "email_draft", "args": {"to": m.group(4), "about": m.group(6)}}
    m = re.match(r"^(send|shoot)\s+(an?\s+)?(e-?mail|mail)\s+to\s+(.+?)\s+(saying|that says|with message|message)\s+(.+)$", c)
    if m:
        return {"tool": "email_send", "args": {"to": m.group(4), "subject": "Message from Jarvis", "body": m.group(6)}}
    return None


def _calendar(c: str) -> Step | None:
    if re.search(r"\b(calendar|schedule|agenda|meetings?)\b", c) and \
            re.search(r"\b(what'?s|what is|show|read|check|my|today|tomorrow|kya hai|batao)\b", c) and \
            not re.search(r"\b(add|create|schedule a|book|set up)\b", c):
        return {"tool": "calendar_today", "args": {"day": "tomorrow" if re.search(r"\b(tomorrow|kal)\b", c) else "today"}}
    m = re.match(r"^(add|create|schedule|book|set up)\s+(an?\s+)?(event|meeting|appointment|call|reminder)?\s*(called |for |with )?(.+?)\s+"
                 r"((?:today|tomorrow|kal|on|at)\b.*)$", c)
    if m and re.search(r"\d", m.group(6)):
        return {"tool": "calendar_add", "args": {"title": m.group(5).strip() or "Event", "when": m.group(6)}}
    return None


def _dev(c: str) -> Step | None:
    m = re.search(r"\bgit status\b(?:\s+(?:of|for|in)\s+(?:the\s+)?(.+?))?(?:\s+project)?$", c)
    if m:
        return {"tool": "git_status", "args": {"project": m.group(1) or "jarvis"}}
    m = re.match(rf"^{_APP_WORDS}\s+(?:the\s+|my\s+)?(.+?)\s+project(?:\s+in\s+(?:vs ?code|code))?$|^{_APP_WORDS}\s+(?:the\s+|my\s+)?(.+?)\s+in\s+(?:vs ?code|code)$", c)
    if m:
        name = m.group(2) or m.group(4)
        return {"tool": "open_project", "args": {"project": name}}
    m = re.match(r"^(start|run|launch)\s+(?:the\s+|my\s+)?(.+?)\s+(server|dev server|backend|frontend)$", c)
    if m:
        return {"tool": "start_project", "args": {"project": m.group(2)}}
    return None


def _files(c: str) -> Step | None:
    m = re.match(r"^(pull up|find|search for|look for|locate|show me|open|dhundo)\s+(my\s+)(.+?)(\s+(notes|files?|docs?|documents?|pdfs?|notebooks?))?$", c)
    if m and (m.group(2) or m.group(5)):
        q = (m.group(3) + (m.group(4) or "")).strip()
        return {"tool": "find_files", "args": {"query": q}}
    return None


def _message(c: str) -> Step | None:
    m = re.match(r"^(?P<verb>send|type|text|whatsapp|bhejo)\s+(an?\s+)?(?P<wa>whatsapp\s+)?(?P<kind>message|text|msg)?\s*"
                 r"((to|for)\s+)?(?P<who>[a-z][\w .'-]{0,40}?|\+?[\d ]{10,16})\s+(on whatsapp\s+)?"
                 r"(saying|that|telling (him|her|them)( that)?|:)\s+(?P<msg>.+)$", c)
    if m and (m.group("kind") or m.group("wa") or m.group("verb") == "whatsapp"):
        return {"tool": "whatsapp_send", "args": {"contact": m.group("who").strip(), "message": m.group("msg").strip()}}
    m = re.match(r"^(draft|write|compose)\s+(a\s+)?(message|text|whatsapp|msg|reply)\s+(to|for)\s+(.+?)\s+(saying|about|that|asking|telling)\s+(.+)$", c)
    if m:
        return {"tool": "draft_message", "args": {"recipient": m.group(5), "intent": f"{m.group(6)} {m.group(7)}"}}
    return None


def _memory(c: str) -> Step | None:
    m = re.match(r"^(remember|yaad rakhna|yaad rakho)( that)?\s+(.+)$", c)
    if m and not re.match(r"^(to|me to)\b", m.group(3)):
        return {"tool": "remember_fact", "args": {"fact": m.group(3)}}
    m = re.match(r"^(what did i tell you about|do you remember|what'?s my|what is my)\s+(.+)$", c)
    if m and re.match(r"^(what did|do you)", c):
        return {"tool": "recall_fact", "args": {"query": m.group(2)}}
    return None


def _open(c: str) -> Step | None:
    m = re.match(rf"^{_APP_WORDS}\s+(?:the\s+|my\s+)?(.+?)(?:\s+(?:app|application|website|site))?$", c)
    if not m:
        m2 = re.match(r"^(.+?)\s+(kholo|khol do|open karo|chalu karo)$", c)
        if not m2:
            return None
        target = m2.group(1)
    else:
        target = m.group(2)
    target = target.strip()
    if re.match(r"^(https?://|www\.)|^[\w-]+\.(com|in|org|net|io|dev|ai)(/|$)", target):
        return {"tool": "open_url", "args": {"url": target}}
    if target in _SITES:
        from skills.app_launcher import APP_MAP
        if target not in APP_MAP:
            return {"tool": "open_url", "args": {"url": _SITES[target]}}
    return {"tool": "open_app", "args": {"name": target}}


def _type(c: str, raw: str) -> Step | None:
    sov = re.match(r"^(.+?)\s+(likho|likh do|type karo|type kar do)$", raw.strip(), re.I)  # Hindi word order
    if sov:
        return {"tool": "type_text", "args": {"text": sov.group(1).strip()}}
    m = re.match(r"^(type|write|likho|type karo)\s+(.+)$", c)
    if not m or re.match(r"^(a |an )?(note|e-?mail|mail|message)\b", m.group(2)):
        return None
    # Use original casing from the raw clause
    raw_m = re.match(r"^\s*\S+(?:\s+karo)?\s+(.+)$", raw.strip())
    text = raw_m.group(1) if raw_m else m.group(2)
    text = re.sub(r"^(out\s+)?[\"']|[\"']$", "", text).strip()
    press_enter = False
    return {"tool": "type_text", "args": {"text": text, **({"press_enter": True} if press_enter else {})}}


def _keys(c: str) -> Step | None:
    m = re.match(r"^(press|hit|tap|dabao)\s+(the\s+)?(.+?)(\s+key)?$", c)
    if m:
        return {"tool": "press_keys", "args": {"keys": m.group(3).replace(" plus ", "+").replace(" and ", "+")}}
    if re.fullmatch(r"(save it|save the file|save karo)", c):
        return {"tool": "press_keys", "args": {"keys": "ctrl+s"}}
    return None


def _search(c: str) -> Step | None:
    m = re.match(r"^(search|google|look up|search for)\s+(for\s+)?(.+?)(\s+on\s+(youtube|google))?$", c)
    if m and not re.search(r"\bmy\b", m.group(3)):
        args = {"query": m.group(3)}
        if m.group(5) == "youtube":
            args["site"] = "youtube"
        return {"tool": "web_search", "args": args}
    m = re.match(r"^(.+?)\s+(search karo|google karo|youtube pe search karo)$", c)
    if m:
        return {"tool": "web_search", "args": {"query": m.group(1), **({"site": "youtube"} if "youtube" in c else {})}}
    return None


def _misc(c: str, lang: str) -> Step | None:
    from skills.notes import classify_notes_intent, extract_note_body
    from skills.screenshot import READ_SCREEN_RE, SCREENSHOT_RE
    if READ_SCREEN_RE.search(c):
        return {"tool": "read_screen", "args": {"question": c, "lang": lang}}
    if SCREENSHOT_RE.search(c):
        return {"tool": "take_screenshot", "args": {}}
    intent = classify_notes_intent(c)
    if intent == "read":
        return {"tool": "read_notes", "args": {}}
    if intent == "clear":
        return {"tool": "clear_notes", "args": {}}
    if intent == "write":
        body = extract_note_body(c)
        return {"tool": "add_note", "args": {"text": body}} if body else None
    m = re.match(r"^wait( for)? (\d+) (seconds?|secs?)$", c)
    if m:
        return {"tool": "wait", "args": {"seconds": int(m.group(2))}}
    # Live numbers must come from the tool, never from the LLM (it once invented "9.4 GB free").
    if re.search(r"\b(battery|cpu|ram|memory|disk|storage|system status)\b", c) and \
            re.search(r"\b(what|how|check|status|kitna|kitni|batao|level|free|left|available|usage|used|much)\b", c) and \
            not re.search(r"\b(remember|in your memory|from memory)\b", c):
        kind = next((k for k in ("battery", "cpu", "ram", "disk") if k in c or (k == "ram" and "memory" in c)), "all")
        return {"tool": "system_info", "args": {"kind": kind}}
    # Current events must come from the news API, not the LLM's memory
    m = re.match(r"^(?:what(?:'s| is) the )?(?:latest |today'?s |top |breaking )?(?:news|headlines)(?:\s+(?:on|about|regarding|for|in)\s+(.+))?$"
                 r"|^(?:any|latest|what'?s the latest) (?:news|updates?) (?:on|about) (.+)$|^(.+?) (?:ki|ke) (?:news|khabar)(?: batao)?$", c)
    if m:
        topic = next((g for g in m.groups() if g), "")
        return {"tool": "news", "args": {"topic": topic} if topic else {}}
    if re.search(r"\b(clipboard)\b", c) and re.search(r"\b(what|read|show)\b", c):
        return {"tool": "clipboard", "args": {"action": "read"}}
    m = re.match(r"^(?:what'?s|what is|how'?s|how is)\s+the\s+weather(?:\s+(?:in|at|like in)\s+(.+?))?(?:\s+(?:today|now|right now))?$"
                 r"|^weather(?:\s+in\s+(.+))?$|^(.+?)\s+(?:ka|mein)\s+(?:mausam|weather)(?:\s+kaisa hai)?$", c)
    if m:
        city = m.group(1) or m.group(2) or m.group(3) or ""
        return {"tool": "weather", "args": {"city": city.strip()} if city.strip() else {}}
    return None


_MKT_SHOW = re.compile(r"\b(watch ?list)\b")
_MKT_REPORT = re.compile(r"\b(market|trading|crypto|forex) (report|summary|update|status)\b|\bmarket (kaisa|ka haal)\b")
_MKT_REMOVE = re.compile(r"\b(remove|delete|stop (watching|tracking|monitoring)|unwatch|hatao|hata do|nikalo)\b")
_MKT_ADD = re.compile(r"\b(watch|track|monitor|keep an eye|nazar rakho|nazar rakhna|alert me|add)\b")
_MKT_PREDICT = re.compile(r"\b(predict(ion)?s?|signal|bullish|bearish|trend|outlook|forecast|analy[sz]e|analysis|chart|"
                          r"price|rate|buy or sell|long or short|direction|kya lag raha|kaisa (lag raha|hai)|kidhar)\b")


_MKT_POSITIONS = re.compile(r"\b(open|my|trading|current|running)\s+(positions?|trades?)\b|\bpositions?\s+(dikhao|batao)\b"
                            r"|\b(p ?& ?l|pnl)\b")
_MKT_TAKE = re.compile(r"\b(take|place|execute|enter)\s+(this|the|that|it|ye|yeh)\s+trade\b"
                       r"|\btrade\s+(le lo|lelo|lagao|laga do|kar do|karo)\b")
_MKT_QUESTION = re.compile(r"\b(buy or sell|long or short|should i|is it (a )?good|good time|kya .*(lena|lu|loon|kharid))")
_MKT_BUY = re.compile(r"\b(buy|long|kharido|khareedo|khareed lo|le lo)\b")
_MKT_SELL = re.compile(r"\b(sell|short|becho|bech do)\b")
_MKT_CLOSE = re.compile(r"\b(close|exit|square off|band karo|kaat do)\b")
_MKT_SIZE = re.compile(r"\b(?:size|qty|quantity)\s*(\d+(?:\.\d+)?)|\b(\d+(?:\.\d+)?)\s*(?:lots?|units?)\b"
                       r"|\b(?:buy|sell|long|short)\s+(\d*\.\d+|\d+)\s+[a-z]")


def _market(c: str) -> Step | None:
    """Forex/crypto commands -> market tools. Live prices/signals must never come from the chat model."""
    from skills.market import find_asset, find_timeframe, take_last_trade
    asset = find_asset(c)
    if _MKT_SHOW.search(c) and not asset and re.search(r"\b(show|what|which|list|read|kya|batao|dikhao|my)\b", c):
        return {"tool": "market_watchlist", "args": {}}
    if _MKT_REPORT.search(c) and not asset:
        return {"tool": "market_report", "args": {}}
    if _MKT_POSITIONS.search(c) and not _MKT_CLOSE.search(c):
        return {"tool": "market_positions", "args": {}}
    if _MKT_TAKE.search(c):
        args = take_last_trade()
        return {"tool": "market_order", "args": args} if args else None
    if not asset:
        return None
    args = {"symbol": asset}
    tf = find_timeframe(c)
    if _MKT_REMOVE.search(c) and (_MKT_SHOW.search(c) or re.search(r"\b(watching|tracking|monitoring)\b", c)):
        return {"tool": "market_watch_remove", "args": args}
    if _MKT_CLOSE.search(c) and not _MKT_SHOW.search(c):
        return {"tool": "market_close", "args": args}
    side = "buy" if _MKT_BUY.search(c) else "sell" if _MKT_SELL.search(c) else None
    if side and not _MKT_QUESTION.search(c) and not _MKT_PREDICT.search(c):
        order = {"symbol": asset, "side": side}
        m = _MKT_SIZE.search(c)
        if m:
            order["size"] = float(next(g for g in m.groups() if g))
        return {"tool": "market_order", "args": order}
    if tf:
        args["timeframe"] = tf
    if _MKT_ADD.search(c) and (_MKT_SHOW.search(c) or not re.search(r"\badd\b", c)):
        return {"tool": "market_watch_add", "args": args}
    if _MKT_PREDICT.search(c) or _MKT_QUESTION.search(c):   # "should I buy BTC?" is a question, not an order
        return {"tool": "market_predict", "args": args}
    return None


_PRICE_Q = re.compile(r"\b(price|prices|rate|kitna|kitne|kitni|value|trading at|quote|bhav|bhaav|daam|worth|"
                      r"kya chal raha)\b")
_PRICE_NOT = re.compile(r"\b(trend|bullish|bearish|chart|analy[sz]e|analysis|predict|prediction|forecast|should|signal|"
                        r"petrol|diesel|cng|lpg|gas cylinder|onion|tomato|house|flat|flight|ticket|interest|repo|"
                        r"inflation|gst|tax|salary|hotel)\b")


def _price(c: str) -> Step | None:
    """'dollar rate', 'bitcoin price', 'nifty kitna hai' -> live_price (exact feed, no language model)."""
    if not _PRICE_Q.search(c) or _PRICE_NOT.search(c):
        return None
    from skills.live_data import _YAHOO_NAMES
    from skills.market import find_asset
    asset = find_asset(c)
    if not asset:
        names = sorted(_YAHOO_NAMES, key=len, reverse=True)
        m = re.search(r"\b(" + "|".join(re.escape(n) for n in names) + r")\b", c)
        asset = m.group(1) if m else None
    return {"tool": "live_price", "args": {"asset": asset}} if asset else None


_LOCATION_Q = re.compile(r"\b(my (current |exact |live )?location|where am i|where i am|meri (current )?location|"
                         r"mera location|main kaha?n? (hu|hoon)|my coordinates|current location)\b")


def _home(c: str) -> Step | None:
    """'turn off the bedroom light', 'pankha band karo', 'set the ac to 24' -> Home Assistant (skills/home.py)."""
    from skills.home import parse_command
    return parse_command(c)


def _tv(c: str) -> Step | None:
    """'turn off the tv', 'tv pe youtube kholo', 'play lofi on the tv' -> the living-room TV (skills/tv.py)."""
    from skills.tv import parse_command
    return parse_command(c)


def _location(c: str) -> Step | None:
    """'where am I', 'show me my location' -> my_location (Windows location, shown on the HUD map)."""
    return {"tool": "my_location", "args": {}} if _LOCATION_Q.search(c) else None


_CLAUSE_PARSERS = (_location, _tv, _home, _misc, _price, _market, _volume, _brightness, _power, _timer, _email, _calendar, _dev, _message, _memory,
                   _music, _files, _keys, _search)


def parse_clause(clause: str, lang: str = "en") -> Step | None:
    raw = _clean(clause)
    c = raw.lower()
    if not c:
        return None
    for parser in _CLAUSE_PARSERS:
        step = parser(c, lang) if parser is _misc else parser(c)
        if step:
            return step
    return _type(c, raw) or _open(c)


_CONTINUATION_TOOLS = {"type_text", "add_note", "draft_message", "email_draft", "email_send", "web_search", "remember_fact",
                       "read_screen"}
# If a fragment can't be parsed on its own, a whole-sentence match on these is trusted
# ("Bitcoin ka 4h prediction batao, bullish hai ya bearish?").
_WHOLE_WINS = {"play_music", "find_files", "market_predict", "market_watch_add", "market_order"}


def parse_local(text: str, lang: str = "en") -> list[Step] | None:
    """Return ordered steps if every part of the request is understood, else None."""
    cleaned = _clean(text)
    if not cleaned:
        return None
    whole = parse_clause(cleaned, lang)
    # "open netflix and play tom and jerry", a pairing code: one TV request, not clauses to split on "and"
    if whole and (whole["tool"] == "tv_pair" or whole["args"].get("action") in ("watch", "ask", "youtube")
                  and whole["tool"] == "tv_control"):
        return [whole]
    parts = _SPLIT.split(cleaned)  # [clause, sep, clause, sep, ...]
    clauses = [(parts[i], parts[i - 1] if i else "") for i in range(0, len(parts), 2) if parts[i].strip()]
    if len(clauses) <= 1:
        return [whole] if whole else None

    steps: list[Step] = []
    for clause, sep in clauses:
        # "tv pe youtube kholo aur volume 20 karo": a clause after a TV step is about the TV too
        step = _tv(_clean(clause).lower() + " tv") if steps and steps[-1]["tool"] == "tv_control" else None
        step = step or parse_clause(clause, lang)
        if step is None:
            # "type hello and goodbye": an unparsable fragment continues the previous free-text step
            if steps and steps[-1]["tool"] in _CONTINUATION_TOOLS:
                key = next(k for k in ("text", "query", "about", "intent", "body", "fact", "question") if k in steps[-1]["args"])
                steps[-1]["args"][key] += (sep if sep.strip() in (",", ";") else " " + sep.strip() + " ") + clause.strip()
                steps[-1]["args"][key] = re.sub(r"\s+", " ", steps[-1]["args"][key]).replace(" ,", ",")
                continue
            return [whole] if whole and whole["tool"] in _CONTINUATION_TOOLS | _WHOLE_WINS else None
        steps.append(step)
    # "press enter" right after typing -> fold into the type step
    merged: list[Step] = []
    for s in steps:
        if s["tool"] == "web_search":  # a merged fragment may carry "... on youtube"
            m = re.match(r"^(.+?)\s+on\s+(youtube|google)$", s["args"]["query"], re.I)
            if m:
                s["args"]["query"] = m.group(1)
                if m.group(2).lower() == "youtube":
                    s["args"]["site"] = "youtube"
        if merged and s["tool"] == "press_keys" and s["args"]["keys"] in ("enter", "return") and merged[-1]["tool"] == "type_text":
            merged[-1]["args"]["press_enter"] = True
            continue
        # Editors may reopen old files: typing right after opening one goes into a fresh document.
        if s["tool"] == "type_text" and merged and merged[-1]["tool"] == "open_app" and \
                re.search(r"notepad|word|vs ?code|visual studio code|wordpad|code", merged[-1]["args"]["name"], re.I):
            merged.append({"tool": "new_document", "args": {"app": merged[-1]["args"]["name"]}})
        merged.append(s)
    return merged


# Words that suggest the user wants an action (used to decide whether to ask the Gemini planner)
_ACTION_HINT = re.compile(
    r"\b(open|launch|start|close|type|write|press|click|search|play|pause|stop|set|turn|increase|decrease|mute|"
    r"send|draft|email|mail|message|schedule|add|create|delete|remove|save|copy|paste|screenshot|lock|shutdown|"
    r"restart|remind|timer|find|pull up|show me|kholo|chalao|bajao|likho|bhejo|band|lagao|dikhao|bhejna|karo|"
    r"predict|prediction|bullish|bearish|watchlist|watch|track|monitor|signal|forex|crypto)\b", re.I)


def looks_actionable(text: str) -> bool:
    return bool(_ACTION_HINT.search(text))


PLANNER_SYSTEM = """You are the action planner for Jarvis, a voice assistant on Windows 11.
Convert the user's request into an ordered list of tool calls using ONLY the tools provided.
Rules:
- Output JSON only: {"steps": [{"tool": "<name>", "args": {...}}], "chat": false}
- If the request is just conversation/knowledge (no action needed), output {"steps": [], "chat": true}.
- Keep steps minimal and in the order the user said them. open_app already waits for the window.
- To type into an editor you just opened (notepad, word, vs code), put new_document between open_app and type_text.
- Never invent tools or arguments. Never use run_shell or run_python.
- For questions about what is on screen, use read_screen with the user's question.
- Any question about the direction, signal, trend or price of a currency pair, crypto coin or metal uses
  market_predict (one step per asset). Never answer market questions from your own knowledge.
- If a needed value is missing (e.g. email address), still plan the step with what the user said."""


class GeminiPlanner:
    def __init__(self, registry: ToolRegistry, gemini) -> None:
        self.registry = registry
        self.gemini = gemini
        self._catalog = json.dumps(registry.catalog(), separators=(",", ":"))

    def plan(self, text: str, lang: str = "en", context: str = "", error: str = "") -> tuple[list[Step], bool]:
        """Returns (steps, is_chat)."""
        prompt = f"TOOLS:\n{self._catalog}\n\nUser language: {lang}\n"
        if context:
            prompt += f"Context: {context}\n"
        if error:
            prompt += f"A previous attempt failed: {error}\nMake a corrected plan for what remains.\n"
        prompt += f"User request: {text}"
        data = self.gemini.generate_json(prompt, system=PLANNER_SYSTEM)
        steps, is_chat = self._validate(data)
        if steps is None:  # one repair attempt
            data = self.gemini.generate_json(prompt + f"\nYour last answer was invalid: {json.dumps(data)[:400]}. "
                                             "Fix it.", system=PLANNER_SYSTEM)
            steps, is_chat = self._validate(data)
        return steps or [], is_chat if steps is not None else True

    def _validate(self, data) -> tuple[list[Step] | None, bool]:
        if not isinstance(data, dict):
            return None, False
        raw_steps = data.get("steps") or []
        if not raw_steps:
            return [], bool(data.get("chat", True))
        steps = []
        for s in raw_steps:
            if not isinstance(s, dict):
                return None, False
            name, args = s.get("tool"), s.get("args") or {}
            if self.registry.validate(name, args):
                log.warning("Planner produced invalid step %s: %s", name, self.registry.validate(name, args))
                return None, False
            steps.append({"tool": name, "args": args})
        return steps, False
