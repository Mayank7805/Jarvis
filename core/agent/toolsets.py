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
    "core": ("live_price", "web_lookup", "system_info", "top_processes", "open_app", "open_url", "web_search",
             "read_screen", "take_screenshot", "remember_fact", "recall_fact", "weather", "news", "set_volume",
             "play_music", "music_control", "set_timer", "clipboard",
             "my_location", "enable_location", "show_on_map", "show_in_monitor", "close_monitor_view"),
    "desktop": ("list_windows", "window_action", "read_window", "click_element", "set_text", "click_on_screen",
                "type_text", "new_document", "press_keys", "wait"),
    "browser": ("browser_open", "browser_read", "browser_look", "browser_click", "browser_type", "browser_key",
                "browser_nav"),
    "communication": ("email_summary", "email_draft", "email_send", "email_send_draft", "calendar_today",
                      "calendar_add", "draft_message"),
    "files": ("find_files", "open_file", "write_file", "delete_file", "add_note", "read_notes", "clear_notes",
              "list_folder", "largest_files", "make_folder", "move_files"),
    "system": ("set_brightness", "power", "cancel_timers", "run_command", "git_status", "open_project",
               "start_project", "network_usage"),
    "market": ("market_predict", "market_watch_add", "market_watch_remove", "market_watchlist", "market_report",
               "market_order", "market_positions", "market_close"),
    "build": ("create_skill", "run_skill", "list_skills"),
}

DESCRIPTIONS = {
    "desktop": "operate desktop apps: read a window's controls, click, type, focus/close windows, vision click",
    "browser": "Jarvis's own browser: open sites, read pages, look at charts, click, fill forms",
    "communication": "Gmail (read, draft, send), Google Calendar, chat message drafts",
    "files": "search/list/open/create/move/delete files and folders, biggest files and free space, notes",
    "system": "brightness, lock/sleep/shutdown, network usage, Windows commands, git and developer projects",
    "market": "trading: predictions, watchlist, report, orders and positions",
    "build": "write, sandbox-test and run a new Python skill when no other tool can do the job",
}

_TRIGGERS = {
    "desktop": r"click|button|window|type |typing|write|likh|notepad|calculator|calc\b|\bapp\b|application|field|"
               r"menu|minimi[sz]e|maximi[sz]e|\bclose\b|word\b|excel|powerpoint|vs ?code|settings|explorer|paint|"
               r"spotify|whatsapp|on (my|the) screen|kholo|band karo",
    "browser": r"browser|website|\bsite\b|web ?page|\bpage\b|chrome|edge|tradingview|trading view|youtube|amazon|"
               r"flipkart|wikipedia|online|\bchart\b|graph|login|log in|sign in|\bform\b|\.com|\.in\b|\.org|"
               r"look ?up|search for|google",
    "communication": r"e-?mail|\bmail|gmail|inbox|calendar|meeting|schedule|event|appointment|message|whatsapp|"
                     r"reply|bhejo|draft|interview|tomorrow|\bmy day\b|agenda|\bprep\b|prepare|\bteam\b|standup|"
                     r"stand-up|deadline",
    "files": r"\bfile|folder|document|\bdoc\b|pdf|\bnotes?\b|\bsave\b|delete|desktop|download|\bopen my\b|"
             r"\bspace\b|storage|\bdisk|\bdrive\b|biggest|largest|organi[sz]e|tidy|clean ?up|declutter|\bsort\b|"
             r"back ?up|backup|\bmess",
    "system": r"brightness|shut ?down|restart|reboot|sleep|\block\b|command|terminal|cmd\b|powershell|\bgit\b|"
              r"project|server|\bpip\b|npm|install|uninstall|process|ipconfig|wifi|network|internet|bandwidth|"
              r"\bslow|\blag|speed|battery|power|performance|\bfan\b|\bhot\b|overheat|\bram\b|memory|\bcpu\b",
    "market": r"bitcoin|\bbtc\b|\beth\b|ethereum|crypto|forex|\bgold\b|silver|\btrade|trading|\bbuy\b|\bsell\b|"
              r"position|watchlist|watch list|predict|signal|bullish|bearish|nifty|sensex|stock|eur/?usd|usd|"
              r"\bpair\b|market",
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
    "description": "Load more tools for this task when the ones you have aren't enough. Groups: "
                   + "; ".join(f"{g} = {d}" for g, d in DESCRIPTIONS.items()),
    "parameters": {"type": "object", "additionalProperties": False, "required": ["groups"],
                   "properties": {"groups": {"type": "array", "minItems": 1,
                                             "items": {"type": "string", "enum": sorted(DESCRIPTIONS)}}}},
}
