"""
core/agent/claims.py — Jarvis may only say it did something if a tool did it in this turn.

The language model writes the sentences; this file decides whether they may be spoken. problem(sentence, ...) compares
what the sentence says was done (sent, checked, changed, refreshed, opened...) with the tools that really
succeeded in this turn, and route figures with the numbers a route lookup returned.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from core.agent.autonomy import READ_ONLY

MAPS = {"directions", "show_on_map", "nearby_places", "my_location", "show_in_monitor", "close_monitor_view"}
ROUTES = {"directions"}
_ANY = {"run_command", "run_skill"}            # can do anything but send

_SENT = r"sent|messaged|e-?mailed|texted|forwarded|posted|submitted|delivered"
_CHECKED = (r"checked|double[- ]?checked|cross[- ]?checked|re-?checked|verified|confirmed|looked (?:it |that |this )?(?:up|at|into)|"
            r"searched|reviewed|read(?! you)|analy[sz]ed|found(?! (?:that|it|this) (?:\w+ )?\w+$)|tested")
_MAPPED = r"re-?routed|refreshed|redrawn|redrew|plotted|recalculated|calculated|displayed|shown|marked|drawn|pulled up"
_CHANGED = (r"changed|updated|corrected|fixed|adjusted|modified|switched|replaced|edited|set|reset|refreshed|"
            r"opened|launched|started|closed|stopped|deleted|removed|cleared|saved|created|added|made|written|typed|entered|"
            r"moved|copied|renamed|installed|uninstalled|played|paused|scheduled|booked|ordered|placed|bought|sold|paid|"
            r"cancell?ed|turned|muted|unmuted|lowered|raised|increased|decreased|locked|unlocked|enabled|disabled|"
            r"connected|paired|downloaded|uploaded|clicked|pressed|completed|finished|done|arranged|organi[sz]ed|noted|"
            r"remembered|reminded|captured|taken|put")
_ADV = r"(?:(?:now|just|already|also|successfully|both|since|then|gone ahead and|re)[ -]+)*"
_VERBS = rf"(?:{_SENT}|{_CHECKED}|{_MAPPED}|{_CHANGED})"
_THINGS = (r"(?:message|e-?mail|mail|text|reply|draft|map|route|path|destination|directions?|monitor|screen|display|location|"
           r"timer|alarm|reminder|volume|brightness|sound|music|song|file|folder|note|document|app|window|tab|page|"
           r"light|fan|ac|geyser|tv|event|meeting|calendar|order|position|setting|settings|everything|it|that|this)")

# What the sentence says was done. Group "v" is the verb.
_CLAIMS = [re.compile(p, re.I) for p in (
    rf"\b(?:i|we)(?:'ve|’ve| have| had)? {_ADV}(?P<v>{_VERBS})\b",
    rf"\b(?:which )?i(?:'ve|’ve| have)?\b.{{0,60}}\band {_ADV}(?P<v>{_VERBS})\b(?= (?:it|the|your|that|this|on|to)\b)",
    rf"\b(?:map|route|path|destination|monitor|message|e-?mail|text|reply)s?(?: \S+){{0,8}}? (?:has|have|is|are|was|were)(?: all)? "
    rf"{_ADV}(?:been {_ADV})?(?P<v>{_VERBS})\b(?! (?:by|in \d))",
    rf"\b{_THINGS}s?(?: \S+){{0,8}}? (?:has|have|is|are|was|were)(?: all)? {_ADV}(?:been {_ADV})?(?P<v>{_VERBS})\b"
    r"(?! (?:by|in|on|during|for|from|as|of|with|when|using|around|at|to)\b)",
    rf"^(?:done|all done|(?P<v>{_VERBS}))(?: successfully)?(?:[,.!]|$)",
    rf"^(?:the |your |my )?{_THINGS} (?P<v>{_VERBS})(?: successfully)?(?: to \S.*)?[.!]?$",
    r"\b(?:the |my )?(?P<v>cross-?check|check|verification|lookup|search|recalculation) (?:confirms|confirmed|shows|showed|says)\b",
    r"\b(?P<v>map|route|monitor|screen|display) (?:now |is now |should now )(?:shows?|displays?|reflects?|goes|runs|visible|updated)\b",
    r"\b(?:it|that|this|map|route|path|monitor|screen)\b.{0,40}\b(?P<v>(?:clearly |now )visible)\b",
    r"\bi(?:'m|’m| am) (?:now )?(?P<v>sending|updating|refreshing|redrawing|re-?routing|recalculating|changing|correcting|"
    r"checking|verifying|opening|displaying)\b",
    # "Now playing War 2 on Netflix": said on 31 Dec with nothing played
    r"\bnow (?P<v>playing|streaming)\b(?! (?:in|at) (?:\w+ )?(?:cinemas?|theat(?:re|er)s?))",
    r"^(?:(?:ok|okay|sure|certainly|alright|right|yes|sir|of course)\b ?)*(?P<v>playing|streaming)\b"
    r"(?! (?:in|at) (?:\w+ )?(?:cinemas?|theat(?:re|er)s?))(?!.*\b(?:is|are|was|can|helps?|requires?|takes?|means|makes?|needs?)\b)",
    r"\bis now (?P<v>open|running|on|off|muted|connected|paired)\b(?= (?:on|in) (?:the |your )|$|[.!])",
    r"\b(?P<v>bhej|check|update|refresh|change|open|close|save|delete|set|theek|badal|dikha|laga|khol|hata|kar|chala|band|baja|shuru|"
    r"rok|likh|daal|jod) "
    r"(?:kar )?(?:diya|di|diye|liya|li|chuka|chuki|gaya|gayi)\b",
    r"(?P<v>भेज|चेक|अपडेट|रिफ्रेश|बदल|दिखा|लगा|खोल|हटा|कर|सेव|बंद|ठीक|चला|शुरू|बजा|रोक|लिख|डाल|जोड़|भर) ?(?:कर )?(?:दिया|दी|दिए|लिया|ली|चुका|चुकी|गया|गई)",
)]
_HINDI = _CLAIMS[-2:]
_NOT = re.compile(r"\b(not|n'?t|never|unable|failed|without|nothing|no|nahi|nahin|mat|if|once|when|after|before|until|would|"
                  r"could|can|to be|who|you)\b|n['’]t\b|नहीं|मत", re.I)
# "Company ne ... band kar diya": somebody else did it
_OTHERS = re.compile(r"\b(?!maine\b)\w+ ne\b|\b(usne|unhone|inhone|isne)\b|(?<!मैं)ने(?=\s)", re.I)
_CLAUSE = re.compile(r"(?:[,;:]| but | however | lekin | par )\s*", re.I)

_FIGURE = re.compile(r"(?P<n>\d[\d,]*(?:\.\d+)?)[ -]?(?P<u>km|kms|kilomet(?:er|re)s?|met(?:er|re)s?|miles?|minutes?|mins?|"
                     r"hours?|hrs?|किलोमीटर|किमी|मिनट|घंटे|घंटा)(?![a-z])", re.I)
_WORD_FIGURE = re.compile(r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
                          r"sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|half|hundred)\b[\w -]{0,24}?"
                          r"\b(?:km|kilomet(?:er|re)s?|miles?)\b", re.I)
_DISTANCE = re.compile(r"km|kilo|met|mile|कि", re.I)
_ROUTE_TALK = re.compile(r"\b(routes?|path|paths|driv(?:e|ing)|via|commute|directions?|distance|how far|far is|way to|shortest|"
                         r"fastest|walk(?:ing)?|reach|rasta|raasta|kitni door|kitna door|traffic|highway|expressway)\b|रास्ता|दूर", re.I)
_SPACE = re.compile(r"\b(moon|sun|earth|mars|planets?|orbit|light[- ]years?|galaxy|star)\b", re.I)


@dataclass
class Win:
    """A tool that succeeded in this turn."""
    tool: str
    message: str = ""
    verified: bool | None = None


def _supported(verb: str, wins: list[Win]) -> bool:
    v = verb.lower()
    done = {w.tool for w in wins}
    if re.fullmatch(rf"{_SENT}|sending|bhej|भेज", v):
        return any(w.tool in ("whatsapp_send", "email_send", "email_send_draft") and w.verified is True for w in wins)
    if re.fullmatch(rf"{_CHECKED}|cross-?check|check|verification|lookup|search|checking|verifying|चेक", v):
        return bool(done)
    if re.fullmatch(rf"map|route|monitor|screen|display|recalculation|(?:clearly |now )visible|{_MAPPED}|redrawing|refreshing|"
                    r"re-?routing|recalculating|displaying|dikha|दिखा", v) and v != "refreshed":
        return bool(done & (MAPS | {"browser_open", "browser_look", "web_lookup", "web_search", "news", "open_url"}))
    if v in ("playing", "streaming", "open", "running", "on", "off", "muted", "connected", "paired"):
        return bool(done)                          # a state: looking it up is enough
    return bool(done - READ_ONLY) or bool(done & {"my_location", "browser_open", "browser_nav"})


def problem(sentence: str, wins: list[Win], asked: str = "") -> str:
    """"" when the sentence may be spoken, else "claim" (something no tool did) or "figure" (a made-up route)."""
    s = re.sub(r"\s+", " ", (sentence or "").replace("’", "'")).strip()
    if not s:
        return ""
    if _figure_problem(s, wins, asked):
        return "figure"
    maps = re.search(r"\b(map|route|path|destination|monitor)\b", s, re.I)
    for clause in _CLAUSE.split(s):
        clause = clause.strip()
        if not clause or (clause.endswith("?") and not re.search(r"\bi(?:'ve| have) ", clause, re.I)):
            continue
        for rx in _CLAIMS:
            for m in rx.finditer(clause):
                before = clause[max(0, m.start() - 28):m.end()]
                if _NOT.search(re.sub(r"\byou(?:r|'re)\b", "", before)):
                    continue
                verb = m.groupdict().get("v") or "done"
                if rx in _HINDI and _OTHERS.search(clause):
                    continue
                if not _supported(verb, wins):
                    return "claim"
                # "updated the map" needs something that draws on it, not just any change
                if maps and re.fullmatch(_CHANGED, verb, re.I) and not {w.tool for w in wins} & MAPS:
                    return "claim"
    return ""


def _numbers(text: str) -> list[float]:
    return [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text) if n.strip(",")]


def _figure_problem(s: str, wins: list[Win], asked: str) -> bool:
    figures = [(float(m["n"].replace(",", "")), bool(_DISTANCE.search(m["u"]))) for m in _FIGURE.finditer(s)]
    spelled = bool(_WORD_FIGURE.search(s))
    if not figures and not spelled:
        return False
    talk = _ROUTE_TALK.search(s) or (_ROUTE_TALK.search(asked or "") and (spelled or any(d for _, d in figures)))
    if not talk or _SPACE.search(f"{s} {asked}"):
        return False
    looked_up = [n for w in wins if w.tool in ROUTES for n in _numbers(w.message)]
    if not looked_up:
        # other lookups may report a distance ("the station is 2 km away"): only what they said
        looked_up = [n for w in wins if w.tool in ("nearby_places", "web_lookup", "browser_read", "browser_look", "my_location",
                                                   "read_screen") for n in _numbers(w.message)]
    if not looked_up:
        return True
    return any(not any(abs(n - k) <= max(0.051, 0.05 * k if n == int(n) else 0.051) for k in looked_up)
               for n, _ in figures)


def honest(kinds: list[str], wins: list[Win]) -> str:
    """What to say instead."""
    if "figure" in kinds:
        return "I didn't look up a route for that just now, so I can't give you a distance or a time, and I haven't changed the map."
    if wins:
        return "I can't say the rest is done: nothing confirmed it."
    return "I can't say that's done: I didn't check, change or send anything just now."


NUDGE = ("You said something was sent, checked, changed or shown (or gave route figures), but no tool succeeded at that in "
         "this turn, so it was NOT said to the user. Either call the right tool now (routes and the map: directions), "
         "or say plainly that you haven't done it. Never state distances or times you didn't get from a tool now.")
