"""
core/agent/toolsets.py — Which tools to offer the model on each request.

Sending all ~65 tool schemas costs ~5,300 tokens per request. Groq's free tier allows
8,000 tokens/minute per model, so that would mean one request a minute. Instead each
request gets the CORE group plus the groups its words point to, and the model can load
any other group itself with the `use_tools` call (handled inside the agent loop).
"""

from __future__ import annotations

import re

GROUPS: dict[str, tuple[str, ...]] = {
    "core": ("live_price", "web_lookup", "system_info", "open_app", "open_url", "read_screen", "remember_fact",
             "recall_fact", "weather", "news", "set_volume", "play_music", "music_control", "set_timer",
             "my_location", "show_in_monitor"),
    "places": ("directions", "nearby_places", "show_on_map", "enable_location", "close_monitor_view"),
    "home": ("home_control", "home_status", "home_devices"),
    "tv": ("tv_control", "tv_status", "tv_pair"),
    "desktop": ("list_windows", "window_action", "read_window", "click_element", "set_text", "click_on_screen",
                "type_text", "new_document", "press_keys", "wait", "take_screenshot", "clipboard"),
    "browser": ("web_search", "browser_open", "browser_read", "browser_look", "browser_click", "browser_type", "browser_key",
                "browser_nav"),
    "communication": ("email_summary", "email_draft", "email_send", "email_send_draft", "calendar_today",
                      "calendar_add", "draft_message", "whatsapp_send", "save_contact"),
    "files": ("find_files", "open_file", "write_file", "delete_file", "add_note", "read_notes", "clear_notes",
              "list_folder", "largest_files", "make_folder", "move_files"),
    "system": ("top_processes", "set_brightness", "power", "cancel_timers", "run_command", "git_status", "open_project",
               "start_project", "network_usage"),
    "market": ("market_predict", "market_watch_add", "market_watch_remove", "market_watchlist", "market_report",
               "market_order", "market_positions", "market_close"),
    "build": ("create_skill", "run_skill", "list_skills"),
}

DESCRIPTIONS = {
    "desktop": "operate apps: read controls, click, type, keys, windows, screenshot, clipboard",
    "browser": "own browser: open/read sites, charts, click, forms; YouTube search",
    "communication": "Gmail, Calendar, WhatsApp send, message drafts",
    "files": "files, folders, notes, disk space",
    "system": "brightness, power, processes, network, commands, git projects",
    "market": "trading predictions, watchlist, orders, positions",
    "home": "house appliances (Home Assistant): lights, fans, AC, geyser, locks",
    "tv": "the TV on this WiFi: power, volume, apps, play a title on Netflix/Prime/YouTube, pairing",
    "places": "routes, distances, places nearby, maps, location on/off",
    "build": "write and run a new Python skill",
}

_TRIGGERS = {
    "desktop": r"click|button|window|type |typing|write|likh|notepad|calculator|calc\b|\bapp\b|application|field|"
               r"menu|minimi[sz]e|maximi[sz]e|\bclose\b|word\b|excel|powerpoint|vs ?code|settings|explorer|paint|"
               r"spotify|whatsapp|on (my|the) screen|kholo|band karo|screenshot|screen ?shot|clipboard|\bcopy\b|\bpaste\b",
    "browser": r"browser|website|\bsite\b|web ?page|\bpage\b|chrome|edge|tradingview|trading view|youtube|amazon|"
               r"flipkart|wikipedia|online|\bchart\b|graph|login|log in|sign in|\bform\b|\.com|\.in\b|\.org|"
               r"look ?up|search for|google|\bvideo",
    "communication": r"e-?mail|\bmail|gmail|inbox|calendar|meeting|schedule|event|appointment|message|whatsapp|"
                     r"reply|bhejo|draft|interview|tomorrow|\bmy day\b|agenda|\bprep\b|prepare|\bteam\b|standup|"
                     r"stand-up|deadline",
    "files": r"\bfile|folder|document|\bdoc\b|pdf|\bnotes?\b|\bsave\b|delete|desktop|download|\bopen my\b|"
             r"\bspace\b|storage|\bdisk|\bdrive\b|biggest|largest|organi[sz]e|tidy|clean ?up|declutter|\bsort\b|"
             r"back ?up|backup|\bmess",
    "system": r"brightness|shut ?down|restart|reboot|sleep|\block\b|command|terminal|cmd\b|powershell|\bgit\b|"
              r"project|server|\bpip\b|npm|install|uninstall|process|ipconfig|wifi|network|internet|bandwidth|"
              r"\bslow|\blag|speed|battery|power|performance|\bhot\b|overheat|\bram\b|memory|\bcpu\b|"
              r"\bapps? (using|eating|taking)|task manager",
    # trading intent only: a plain "bitcoin price" is answered by live_price in core
    "market": r"\btrade|trading|\bbuy\b|\bsell\b|position|watchlist|watch list|predict|signal|bullish|bearish|"
              r"\bchart|tradingview|trading view|forecast|analy[sz]|should i|stop ?loss|\btarget\b|\btrend|"
              r"\bpair\b|market (report|alert|watch|view)|\bkharid|\bbech",
    "places": r"\broutes?\b|\bpath\b|shortest|distance|how far|directions?\b|\bnear(by| me| to)?\b|"
              r"\bmaps?\b|location|where is|\bclose (it|that|the (map|video|view))\b|"
              r"how (long|much time).{0,30}(reach|get|go|drive|walk)|\breach\b|kitna door|\brasta\b|"
              r"\bcafe|coffee shop|restaurant|\bfood\b|\batm\b|hospital|pharmacy|chemist|petrol|\bmetro\b|"
              r"parking|\bhotel|\bgym\b|supermarket|grocery",
    "home": r"\blights?\b|\blamps?\b|\bbulbs?\b|\bfans?\b|pankha|\ba\.?c\.?\b|air ?con|geyser|heater|\bplugs?\b|"
            r"socket|curtains?|blinds?|\bdoor\b|\block\b|unlock|garage|\bgate\b|thermostat|"
            r"bedroom|living room|kitchen|\bhall\b|balcony|bathroom|\bhome\b|\bhouse\b|\bghar\b|batti|"
            r"\bscene\b|purifier|cooler|vacuum|jala|bujha",
    "tv": r"\btv\b|\bt\.v\b|television|\btelly\b|netflix|hotstar|prime video|zee5|sonyliv|\bhdmi\b|\bchannel\b|"
          r"\bwatch\b|\bmovie|\bfilm\b|\bseries\b|\bepisode",
    "build": r"\bskills?\b|automate|\bscript\b|\bbulk\b|\bbatch\b|rename (all|every|my|the)|organi[sz]e|"
             r"sort (my|the|all)|convert|\bcsv\b|clean ?up|tidy|duplicates?",
}
_TRIGGER_RE = {g: re.compile(p, re.I) for g, p in _TRIGGERS.items()}


def select_groups(text: str, recent: str = "") -> set[str]:
    """Groups for a request: core plus whatever the request (and the last turns) point to."""
    groups = {"core"}
    for g, rx in _TRIGGER_RE.items():
        if rx.search(text) or (recent and rx.search(recent)):
            groups.add(g)
    return groups


def tool_names(groups: set[str], all_names: list[str]) -> list[str]:
    """Names to offer for these groups. Registry tools not listed in any group are always offered,
    so a newly added tool is never silently invisible."""
    listed = {n for names in GROUPS.values() for n in names}
    wanted = {n for g in groups for n in GROUPS.get(g, ())}
    return [n for n in all_names if n in wanted or n not in listed]


USE_TOOLS = {
    "name": "use_tools",
    "description": "Load more tools. Groups: "
                   + "; ".join(f"{g} = {d}" for g, d in DESCRIPTIONS.items()),
    "parameters": {"type": "object", "additionalProperties": False,
                   "properties": {"groups": {"type": "array", "minItems": 1,
                                             "items": {"type": "string", "enum": sorted(DESCRIPTIONS)}}}},
}
