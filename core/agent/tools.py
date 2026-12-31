"""
core/agent/tools.py — Every action Jarvis can take, registered with a JSON schema
and a safety level. The planner can only choose from this list.

BLOCKED tools are registered on purpose so attempts are refused *and logged*
(the old agent could exec model-generated Python and shell commands).
"""

from __future__ import annotations

import ctypes
import os
import re
import time
from ctypes import wintypes
from pathlib import Path

from core.agent.registry import Safety, Tool, ToolRegistry, ToolResult


def _s(**props) -> dict:
    """Small helper to build an object schema. Keys ending in '?' are optional."""
    required = [k for k in props if not k.endswith("?")]
    return {"type": "object", "additionalProperties": False, "required": required,
            "properties": {k.rstrip("?"): v for k, v in props.items()}}


STR = {"type": "string", "minLength": 1}
OPT_STR = {"type": "string"}
LEVEL = {"type": "integer", "minimum": 0, "maximum": 100}
LANG = {"type": "string", "enum": ["en", "hi", "hinglish"]}


# ── small tools implemented here ─────────────────────────────────────────

def _desktop() -> Path:
    for c in (Path.home() / "OneDrive" / "Desktop", Path.home() / "Desktop"):
        if c.exists():
            return c
    return Path.home()


def write_file(filename: str, content: str) -> ToolResult:
    safe = re.sub(r'[<>:"/\\|?*]', "_", filename).strip() or "note.txt"
    path = _desktop() / safe
    is_new = not path.exists()
    path.write_text(content, encoding="utf-8")
    if is_new:   # the kill switch can take back a file this task created (to the Recycle Bin)
        from core.agent.autonomy import record_undo
        record_undo(f"removed {safe}", lambda: delete_file(str(path)))
    return ToolResult(True, f"Saved {safe} on your Desktop.", data={"files_written": [str(path)]},
                      verified=path.exists())


def _file_exists_on_desktop(args: dict) -> Safety:
    safe = re.sub(r'[<>:"/\\|?*]', "_", args.get("filename", ""))
    return Safety.CONFIRM if (_desktop() / safe).exists() else Safety.SAFE


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


def delete_file(path: str) -> ToolResult:
    """Move a file to the Recycle Bin (recoverable)."""
    p = Path(os.path.expandvars(os.path.expanduser(path)))
    if not p.is_absolute():
        p = _desktop() / p
    if not p.exists():
        return ToolResult(False, f"I can't find {p.name}.")
    protected = [Path(os.environ.get("WINDIR", r"C:\Windows")), Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))]
    if any(str(p).lower().startswith(str(d).lower()) for d in protected) or p == p.anchor:
        return ToolResult(False, "That location is protected, I won't delete there.")
    op = _SHFILEOPSTRUCTW(wFunc=3, pFrom=str(p) + "\0\0", fFlags=0x0040 | 0x0010 | 0x0004 | 0x0400)  # recycle, silent
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0 or p.exists():
        return ToolResult(False, f"Deleting {p.name} failed (code {rc}).")
    return ToolResult(True, f"Moved {p.name} to the Recycle Bin.", verified=True)


def open_file(path: str) -> ToolResult:
    p = Path(os.path.expandvars(os.path.expanduser(path)))
    if not p.exists():
        return ToolResult(False, f"I can't find {p.name}.")
    os.startfile(str(p))
    return ToolResult(True, f"Opened {p.name}.")


def clipboard(action: str, text: str = "") -> ToolResult:
    import pyperclip
    if action == "copy":
        pyperclip.copy(text)
        return ToolResult(True, "Copied to clipboard.")
    content = (pyperclip.paste() or "").strip()
    if not content:
        return ToolResult(True, "The clipboard is empty.")
    return ToolResult(True, "Your clipboard says: " + (content[:200] + "..." if len(content) > 200 else content), data=content)


def system_info(kind: str = "all") -> ToolResult:
    import psutil
    parts = []
    if kind in ("battery", "all"):
        b = psutil.sensors_battery()
        if b:
            parts.append(f"battery {b.percent:.0f} percent{' and charging' if b.power_plugged else ''}")
    if kind in ("cpu", "all"):
        parts.append(f"CPU {psutil.cpu_percent(interval=0.3):.0f} percent")
    if kind in ("ram", "all"):
        vm = psutil.virtual_memory()
        parts.append(f"RAM {vm.percent:.0f} percent used, {vm.available / 1e9:.1f} GB free")
    if kind in ("disk", "all"):
        du = psutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\")
        parts.append(f"disk {du.percent:.0f} percent full")
    return ToolResult(True, (", ".join(parts) or "No data").capitalize() + ".")


def weather(city: str = "") -> ToolResult:
    from core.config import get_config
    from skills.weather import get_weather_data
    reply, data = get_weather_data(city or get_config().user.city)
    if data:
        try:
            from server.event_bus import event_bus
            event_bus.broadcast("content_update", {"type": "weather", "payload": data})
        except Exception:
            pass
    return ToolResult(bool(data), reply, data=data)


def news(topic: str = "") -> ToolResult:
    from skills.news import get_news_data
    if topic:
        reply, headlines = get_news_data(f"news about {topic}")
    else:  # top stories: reuse the dashboard's cached fetcher (falls back to US when India is empty)
        from skills.world_briefing import _fetch_news
        arts = _fetch_news(category="general", count=10)
        headlines = [{"title": a["title"], "source": a["source"]} for a in arts]
        reply = (f"Top headlines: {arts[0]['title'].rstrip('.')}." + (f" Also, {arts[1]['title'].rstrip('.')}." if len(arts) > 1 else "")
                 if arts else "I couldn't reach the news service right now.")
    if headlines:
        try:
            from server.event_bus import event_bus
            event_bus.broadcast("content_update", {"type": "news", "payload": {"headlines": headlines}})
        except Exception:
            pass
    return ToolResult(bool(headlines), reply, data=headlines)


def remember_fact(fact: str) -> ToolResult:
    from core.services import services
    if services.memory is None:
        return ToolResult(False, "My memory isn't available right now.")
    services.memory.remember("fact", fact)
    return ToolResult(True, "Got it, I'll remember that.")


def recall_fact(query: str) -> ToolResult:
    from core.services import services
    hit = services.memory.recall(query) if services.memory else None
    if hit:
        hit = re.sub(r"^(fact|note):\s*", "", hit).rstrip(".")
    return ToolResult(bool(hit), f"You told me {hit}." if hit else "I don't have anything saved about that.")


def top_processes(sort: str = "memory", count: int = 5) -> ToolResult:
    """Group processes by name (Chrome has dozens) and rank by memory or CPU."""
    import psutil
    procs = list(psutil.process_iter(["name", "memory_info"]))
    if sort == "cpu":
        for p in procs:
            try:
                p.cpu_percent(None)
            except Exception:
                pass
        time.sleep(0.5)
    totals: dict[str, float] = {}
    for p in procs:
        try:
            name = (p.info.get("name") or "?").removesuffix(".exe")
            if name in ("System Idle Process", "Idle"):
                continue
            val = p.cpu_percent(None) / (psutil.cpu_count() or 1) if sort == "cpu" else \
                (p.info["memory_info"].rss / 2**20 if p.info.get("memory_info") else 0)
            totals[name] = totals.get(name, 0) + val
        except Exception:
            continue
    top = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)[:count]
    unit = (lambda v: f"{v:.0f} percent CPU") if sort == "cpu" else (lambda v: f"{v / 1024:.1f} GB" if v >= 1024 else f"{v:.0f} MB")
    return ToolResult(True, "; ".join(f"{n}: {unit(v)}" for n, v in top), data=top)


def web_lookup(query: str) -> ToolResult:
    """Live web answer with sources, shown in the World Monitor (skills/research.py)."""
    from skills.research import web_research
    return web_research(query)


def _set_volume_undoable(**args) -> ToolResult:
    from core.agent.autonomy import record_undo
    from skills import system_control
    before = system_control.get_volume()
    res = system_control.set_volume(**args)
    if res.ok and before is not None and args.get("action") not in ("mute", "unmute"):
        record_undo(f"volume back to {before} percent", lambda: system_control.set_volume(level=before))
    return res


def _set_brightness_undoable(**args) -> ToolResult:
    from core.agent.autonomy import record_undo
    from skills import system_control
    try:
        import screen_brightness_control as sbc
        before = (sbc.get_brightness() or [None])[0]
    except Exception:
        before = None
    res = system_control.set_brightness(**args)
    if res.ok and before is not None:
        record_undo(f"brightness back to {before} percent", lambda: system_control.set_brightness(level=before))
    return res


# ── generated skills (core/agent/skill_forge.py) ─────────────────────────

def register_generated(r: ToolRegistry, forge, name: str) -> None:
    """Expose a kept generated skill as a tool, skill_<name>. Keeping it saves the code, it is not a yes to every run:
    a real run can use the internet and write files, so each one asks."""
    meta = forge.index().get(name) or {}
    params = dict(meta.get("parameters") or {"type": "object"})
    params.setdefault("type", "object")
    r.register(Tool(f"skill_{name}", f"[Skill Jarvis wrote and the user kept; asks before each run] {meta.get('description', name)}",
                    params, lambda **a: forge.run(name, a, sandbox=False),
                    safety=Safety.CONFIRM, confirm_text=lambda a: _skill_question(name, a)))


def _skill_question(name: str, args: dict | None, kept: bool = True) -> str:
    """What will run and with which values, all of them: the yes is for exactly this run."""
    values = ", ".join(f"{k}: {v}" for k, v in (args or {}).items())
    which = "my saved skill" if kept else "the new skill"
    return (f"Shall I run {which} {name.replace('_', ' ')}{' with ' + values if values else ''}? "
            "It can use the internet and create files.")


def _register_file_ops(r: ToolRegistry) -> None:
    """Folder tools for open-ended requests (skills/files_ops.py)."""
    from skills import files_ops as fo
    where = {"type": "string", "description": "a folder: downloads, desktop, documents, pictures, home, "
                                              "'downloads/sub folder' or a full path"}
    r.register(Tool("list_folder", "List what's in a folder (name, size, date), e.g. to see what's in Downloads "
                    "before organising it.",
                    _s(**{"path?": where, "sort?": {"type": "string", "enum": ["date", "size", "name", "type"]},
                          "limit?": {"type": "integer", "minimum": 1, "maximum": 200}}), fo.list_folder))
    r.register(Tool("largest_files", "Find the biggest files under a folder and the free space on each drive "
                    "('what's eating my disk', 'free up space'). Read-only.",
                    _s(**{"path?": where, "limit?": {"type": "integer", "minimum": 1, "maximum": 50},
                          "min_mb?": {"type": "number", "minimum": 1}}), fo.largest_files))
    r.register(Tool("network_usage", "Measure the current download/upload rate and list the processes holding the "
                    "most internet connections ('what's eating my internet').",
                    _s(**{"seconds?": {"type": "number", "minimum": 1, "maximum": 10}}), fo.network_usage))
    r.register(Tool("make_folder", "Create a folder (undoable).", _s(path=where), fo.make_folder))
    r.register(Tool("move_files", "Move files into a folder, creating it if needed; never overwrites. Undoable. "
                    f"Moving more than {fo.MAX_MOVE_WITHOUT_ASKING} files at once asks the user first, so group them.",
                    _s(files={"type": "array", "minItems": 1, "maxItems": 500, "items": {"type": "string"},
                              "description": "file names (relative to source) or full paths"},
                       destination=where, **{"source?": where}), fo.move_files,
                    safety_fn=lambda a: Safety.CONFIRM if len(a.get("files") or []) > fo.MAX_MOVE_WITHOUT_ASKING
                    else Safety.SAFE, confirm_text=fo.describe_move))


def _register_forge(r: ToolRegistry) -> None:
    from core.agent.skill_forge import get_forge
    forge = get_forge()
    code_desc = ("Python source defining run(**args) that returns a string or JSON-able value. Standard library "
                 "(and installed packages like requests) only; no eval/exec, no subprocess, no deleting files, "
                 "no secrets. Tests can use the global SANDBOX_DIR (a temp folder) for files.")
    add = r.register
    add(Tool("create_skill", "Write a new Python skill when no existing tool can do the job (after checking the "
             "other tool groups and the web). It is saved on probation and its tests run at once in a sandbox "
             "(no network, writes only to SANDBOX_DIR). Call again with the same name to fix it.",
             _s(name={"type": "string", "pattern": "^[a-z][a-z0-9_]{2,40}$"},
                description=STR, code={"type": "string", "minLength": 10, "description": code_desc},
                tests={"type": "string", "minLength": 10,
                       "description": "Python test_ functions that call run(...) and assert on the result"},
                created_because={"type": "string", "minLength": 3, "description": "the user's request, briefly"},
                **{"parameters?": {"type": "object", "description": "JSON schema of run()'s keyword arguments"}}),
             forge.create))
    add(Tool("run_skill", "Run a generated skill. sandbox=true (default) is a safe trial with no network and no "
             "writes outside a temp folder; sandbox=false runs it for real (needs passed tests and the "
             "user's yes, every time).",
             _s(name=STR, **{"args?": {"type": "object"}, "sandbox?": {"type": "boolean"}}),
             lambda name, args=None, sandbox=True: forge.run(name, args or {}, sandbox),
             safety_fn=lambda a: Safety.SAFE if a.get("sandbox", True) else Safety.CONFIRM,
             confirm_text=lambda a: _skill_question(str(a.get("name", "")), a.get("args"),
                                                    forge.index().get(a.get("name"), {}).get("status") == "kept")))
    add(Tool("list_skills", "List the skills Jarvis has written (kept and on probation).", _s(), forge.listing))
    for name in forge.kept():
        try:
            register_generated(r, forge, name)
        except Exception as e:  # a broken index entry must not stop Jarvis starting
            import logging
            logging.getLogger(__name__).warning("Kept skill %s not registered: %s", name, e)
    forge.on_kept = lambda name: register_generated(r, forge, name)


# ── registry ─────────────────────────────────────────────────────────────

def build_registry() -> ToolRegistry:
    from skills import app_launcher, dev_tools, email_skill, file_search, google_calendar, messaging, notes
    from skills import screenshot, system_control, timer, whatsapp
    from skills.music import player

    r = ToolRegistry()
    add = r.register

    add(Tool("open_app", "Open a desktop application (notepad, chrome, vs code, spotify, settings...). Waits for its window.",
             _s(name=STR), app_launcher.open_app))
    add(Tool("open_url", "Open a website in the browser.", _s(url=STR), app_launcher.open_url))
    add(Tool("web_search", "Web research shown on Jarvis's screen; site='youtube' shows a video there. "
             "open_in_browser=true ONLY if the user says Chrome / browser.",
             _s(query=STR, **{"site?": OPT_STR, "open_in_browser?": {"type": "boolean"}}), app_launcher.web_search))
    add(Tool("type_text", "Type text into a window (give window=its title to focus it first).",
             _s(text=STR, **{"press_enter?": {"type": "boolean"}, "window?": OPT_STR}), system_control.type_text))
    add(Tool("new_document", "Open a new blank document (Ctrl+N) in an editor and verify it; use between open_app and type_text.",
             _s(**{"app?": OPT_STR}), system_control.new_document))
    add(Tool("press_keys", "Press a key or shortcut, e.g. 'ctrl+s', 'enter', 'alt+tab', 'win+d'.",
             _s(keys=STR), system_control.press_keys))
    add(Tool("wait", "Pause between steps (seconds, max 15).",
             _s(seconds={"type": "number", "minimum": 0, "maximum": 15}), system_control.wait))
    add(Tool("set_volume", "Set system volume 0-100 or action mute/unmute/up/down/max.",
             _s(**{"level?": LEVEL, "action?": {"type": "string", "enum": ["mute", "unmute", "up", "down", "max"]}}),
             _set_volume_undoable))
    add(Tool("set_brightness", "Set screen brightness 0-100 or action up/down/max.",
             _s(**{"level?": LEVEL, "action?": {"type": "string", "enum": ["up", "down", "max"]}}),
             _set_brightness_undoable))
    add(Tool("power", "Lock, sleep, shutdown, restart the PC, or cancel a pending shutdown.",
             _s(action={"type": "string", "enum": ["lock", "sleep", "shutdown", "restart", "cancel"]}), system_control.power,
             safety_fn=lambda a: Safety.CONFIRM if a.get("action") in ("shutdown", "restart", "sleep") else Safety.SAFE,
             confirm_text=lambda a: f"Do you really want me to {a.get('action')} the computer?"))
    add(Tool("system_info", "Battery, CPU, RAM or disk status.",
             _s(**{"kind?": {"type": "string", "enum": ["battery", "cpu", "ram", "disk", "all"]}}), system_info))
    add(Tool("take_screenshot", "Save a screenshot.", _s(), screenshot.take_screenshot))
    add(Tool("read_screen", "Look at the screen and answer a question about it.",
             _s(**{"question?": OPT_STR, "lang?": LANG}), screenshot.read_screen))
    add(Tool("add_note", "Save a note.", _s(text=STR), lambda text: notes.add_note(text)))
    add(Tool("read_notes", "Read the latest notes aloud.", _s(**{"count?": {"type": "integer", "minimum": 1, "maximum": 20}}),
             lambda count=5: notes.read_notes(count)))
    add(Tool("clear_notes", "Delete all notes (a backup is kept).", _s(), lambda: notes.clear_notes(),
             safety=Safety.CONFIRM, confirm_text=lambda a: "Clear all your notes?"))
    add(Tool("set_timer", "Start a countdown timer.",
             _s(seconds={"type": "number", "exclusiveMinimum": 0}, **{"label?": OPT_STR}), timer.set_timer))
    add(Tool("cancel_timers", "Cancel all running timers.", _s(), timer.cancel_timers))
    add(Tool("play_music", "Play a song/artist/genre from YouTube.", _s(query=STR), player.play))
    add(Tool("music_control", "Pause, resume, stop, louder or quieter music.",
             _s(action={"type": "string", "enum": ["pause", "resume", "stop", "louder", "quieter"]}), player.control))
    # ── Location + showing things in the HUD's World Monitor (not in a browser) ──
    from skills import location, monitor
    add(Tool("my_location", "The user's current location and address ('where am I'), marked on the World Monitor map.",
             _s(), location.my_location))
    add(Tool("enable_location", "Turn on Windows location services (when my_location says they're off).",
             _s(), location.enable_location, safety=Safety.CONFIRM,
             confirm_text=lambda a: "Location services are off. Shall I turn them on?"))
    add(Tool("show_on_map", "Show a place on a map in the World Monitor ('open Google Maps', 'show X on the map'); "
             "provider 'hud' = Jarvis's own map.",
             _s(**{"place?": OPT_STR, "lat?": {"type": "number"}, "lon?": {"type": "number"},
                   "zoom?": {"type": "integer", "minimum": 2, "maximum": 20},
                   "provider?": {"type": "string", "enum": ["google", "hud"]}}), location.show_on_map))
    add(Tool("show_in_monitor", "Show a YouTube video (link or youtube_search words), map link or image in the "
             "World Monitor: the default way to show things.",
             _s(**{"url?": OPT_STR, "youtube_search?": OPT_STR, "title?": OPT_STR}), monitor.show_in_monitor))
    add(Tool("close_monitor_view", "Close what's shown in the World Monitor and return to the world map.",
             _s(), monitor.close_monitor_view))

    from skills.live_data import live_price
    add(Tool("live_price", "Exact live price with source and time: currencies, crypto, metals, crude, indices, "
             "stocks. ALWAYS use for any price or exchange rate.",
             _s(asset={"type": "string", "minLength": 1,
                       "description": "e.g. USDINR, bitcoin, gold, nifty, EURUSD, TCS.NS, AAPL"}), live_price))
    add(Tool("web_lookup", "Live web search for facts that change (scores, events, fuel prices, recommendations); "
             "answer and sources also shown in the World Monitor.",
             _s(query=STR), web_lookup))
    from skills import directions as nav
    add(Tool("directions", "Shortest route between two places, worked out by Jarvis: distance, time without traffic, "
             "main roads, alternatives; drawn on the World Monitor map. Use for 'shortest path / route / how far / "
             "how long to reach'. Give FULL place names with area and city (expand abbreviations: 'GGSIPU' -> "
             "'Guru Gobind Singh Indraprastha University, Dwarka, Delhi'). Empty origin = the user's location.",
             _s(destination=STR, **{"origin?": OPT_STR,
                                    "mode?": {"type": "string", "enum": ["driving", "walking", "cycling"]}}),
             nav.directions))
    add(Tool("nearby_places", "Places of a kind near somewhere (cafe, restaurant, food, atm, hospital, pharmacy, "
             "petrol, metro, parking, gym, park, mall, supermarket, hotel...), nearest first, marked on the World "
             "Monitor map. No prices or ratings: for 'cheapest' / 'best' also use web_lookup. Full place names.",
             _s(what=STR, **{"near?": OPT_STR, "radius_m?": {"type": "integer", "minimum": 200, "maximum": 5000}}),
             nav.nearby_places))
    from skills import home
    add(Tool("home_control", "Control a home appliance through Home Assistant: lights, fans, plugs, AC, geyser, TV, "
             "curtains, locks, scenes. device = the name and/or room as the user said it ('bedroom light', 'hall fan', "
             "'all lights', 'living room ac'). Risky ones (unlock, geyser/AC/heater on, many devices) ask the user first.",
             _s(device=STR, action={"type": "string", "enum": list(home._ACTIONS)},
                **{"value?": {"type": ["number", "string"], "description": "brightness/speed/volume 0-100, temperature "
                              "in degrees C, colour name or hvac mode (cool, heat, dry, fan_only, auto)"}}),
             home.home_control, safety_fn=home.risky, confirm_text=home.confirm_text))
    add(Tool("home_status", "State of a home device ('is the geyser on?'), or of the whole house when device is empty.",
             _s(**{"device?": OPT_STR}), home.home_status))
    add(Tool("home_devices", "List the home devices Jarvis can control, by room (optionally one room).",
             _s(**{"area?": OPT_STR}), home.home_devices))
    from skills import tv
    add(Tool("tv_control", "Control the TV on this WiFi (Google TV) directly. Anything the user wants ON THE TV goes "
             "here, never to the PC, browser or World Monitor. action: on/off/toggle; volume (value 0-100), "
             "volume_up/volume_down (value = how much, default 10); mute/unmute; channel (value = number), "
             "channel_up/channel_down; input (value = HDMI number); app (value = youtube, netflix, prime video, hotstar, "
             "spotify...); watch (value = film/show/song title, app = netflix, prime video, hotstar...: opens it and "
             "plays the title); youtube (value = what to play or a YouTube link); ask (value = any request for the "
             "TV's Google Assistant, e.g. 'turn on subtitles'); type (value = text for the TV's search box); "
             "play/pause/play_pause/stop/next/previous/rewind/forward; home/back/up/down/left/right/ok.",
             _s(action={"type": "string", "enum": list(tv.ACTIONS)},
                **{"value?": {"type": ["number", "string"]}, "app?": OPT_STR}), tv.tv_control))
    add(Tool("tv_status", "Is the TV on, which app is on its screen, its volume.", _s(), tv.tv_status))
    add(Tool("tv_pair", "Pair with a TV on this WiFi. Call with no code to start (the TV then shows a 6-character "
             "code); call again with the code the user reads out.", _s(**{"code?": OPT_STR}), tv.tv_pair))
    add(Tool("weather","Current weather for a city (default: home city).", _s(**{"city?": OPT_STR}), weather))
    add(Tool("news", "Latest headlines, optionally on a topic.", _s(**{"topic?": OPT_STR}), news))
    add(Tool("clipboard", "Read the clipboard or copy text to it.",
             _s(action={"type": "string", "enum": ["read", "copy"]}, **{"text?": OPT_STR}), clipboard))
    add(Tool("write_file", "Create a text file on the Desktop.", _s(filename=STR, content=OPT_STR), write_file,
             safety_fn=_file_exists_on_desktop, confirm_text=lambda a: f"{a.get('filename')} already exists. Overwrite it?"))
    add(Tool("delete_file", "Move a file to the Recycle Bin.", _s(path=STR), delete_file, safety=Safety.CONFIRM,
             confirm_text=lambda a: f"Move {Path(a.get('path', '')).name} to the Recycle Bin?"))
    add(Tool("open_file", "Open a file by full path.", _s(path=STR), open_file))
    add(Tool("find_files", "Semantic search of the user's folders; opens the best match ('pull up my ML notes').",
             _s(query=STR, **{"open_best?": {"type": "boolean"}}), file_search.find_files))
    _register_file_ops(r)
    add(Tool("email_summary", "Summarize unread Gmail.", _s(**{"count?": {"type": "integer", "minimum": 1, "maximum": 20}}),
             lambda count=5: email_skill.summarize_inbox(count)))
    add(Tool("email_draft", "Write an email draft (saved to Gmail drafts, not sent).",
             _s(to=STR, about=STR, **{"lang?": LANG}), email_skill.draft_email))
    add(Tool("email_send", "Send an email.", _s(to=STR, subject=OPT_STR, body=STR), email_skill.send_email,
             safety=Safety.CONFIRM, confirm_text=lambda a: _email_question(a.get("to"), a.get("subject"), a.get("body"))))
    add(Tool("email_send_draft", "Send the most recent email draft.", _s(), email_skill.send_last_draft,
             safety=Safety.CONFIRM, safety_fn=lambda a: Safety.CONFIRM if _last_draft() else Safety.SAFE,   # none: just says so
             confirm_text=lambda a: _draft_confirm()))
    add(Tool("calendar_today", "Read the calendar schedule for today or tomorrow.",
             _s(**{"day?": {"type": "string", "enum": ["today", "tomorrow"]}}), google_calendar.schedule))
    add(Tool("calendar_add", "Add a calendar event.",
             _s(title=STR, when=STR, **{"duration_minutes?": {"type": "integer", "minimum": 5, "maximum": 1440}}),
             google_calendar.add_event, safety=Safety.CONFIRM,
             confirm_text=lambda a: f"Add {a.get('title')} to your calendar, {a.get('when')}?"))
    add(Tool("draft_message", "Draft a chat message for someone; copied to clipboard, not sent.",
             _s(recipient=STR, intent=STR, **{"tone?": OPT_STR, "lang?": LANG}), messaging.draft_message))
    add(Tool("whatsapp_send", "Send a WhatsApp message to a contact name or phone number (the app does it).",
             _s(contact=STR, message=STR), whatsapp.whatsapp_send, safety=Safety.CONFIRM,
             confirm_text=whatsapp.confirm_text))
    add(Tool("save_contact", "Save someone's phone number for WhatsApp.", _s(name=STR, phone=STR),
             whatsapp.save_contact))
    add(Tool("git_status", "Git status of a project.", _s(**{"project?": OPT_STR}), dev_tools.git_status))
    add(Tool("open_project", "Open a project folder in VS Code.", _s(**{"project?": OPT_STR}), dev_tools.open_in_vscode))
    add(Tool("start_project", "Start a project's dev server in a new terminal.", _s(**{"project?": OPT_STR}),
             dev_tools.start_server))
    add(Tool("remember_fact", "Remember a personal fact for later.", _s(fact=STR), remember_fact))
    add(Tool("recall_fact", "Recall a fact the user asked me to remember.", _s(query=STR), recall_fact))

    # Markets: predictions come from the user's external prediction service (docs/PREDICTOR_API.md)
    from skills import market
    sym = {"type": "string", "minLength": 1,
           "description": "Asset as spoken or as a ticker: 'bitcoin', 'BTC', 'EUR/USD', 'gold', 'ETHUSDT'"}
    tf = {"type": "string", "description": "Chart timeframe, e.g. '15m', '1h', '4h', '1d'. Omit for the default."}
    add(Tool("market_predict", "Bullish/bearish prediction with confidence for a forex pair, crypto or metal "
             "('BTC ka 4 hour prediction', 'is EUR/USD bullish', 'gold ka trend kya hai'). Also gives the price.",
             _s(symbol=sym, **{"timeframe?": tf}), market.predict))
    add(Tool("market_watch_add", "Add an asset to the market watchlist; Jarvis re-checks it in the background and "
             "alerts on a signal flip or a strong signal.", _s(symbol=sym, **{"timeframe?": tf}), market.watch_add))
    add(Tool("market_watch_remove", "Remove an asset from the market watchlist.", _s(symbol=sym), market.watch_remove))
    add(Tool("market_watchlist", "List the assets on the market watchlist.", _s(), market.watch_show))
    add(Tool("market_report", "Fresh predictions for every asset on the watchlist (market report / summary).",
             _s(), market.market_report))
    # Orders always need a "yes". When trading is off the call runs straight away and just says so,
    # rather than asking for a confirmation that can't lead anywhere.
    trade_safety = lambda _args: Safety.CONFIRM if market.trading_enabled() else Safety.SAFE  # noqa: E731
    # An order with impossible levels (stop above target on a buy) fails at once with the reason, no "yes" asked.
    order_safety = lambda a: Safety.SAFE if market.check_order_levels(  # noqa: E731
        str(a.get("side", "")), a.get("stop_loss"), a.get("take_profit")) else trade_safety(a)
    price = {"type": "number", "exclusiveMinimum": 0}
    add(Tool("market_order", "Place a buy or sell order through the user's trading service.",
             _s(symbol=sym, side={"type": "string", "enum": ["buy", "sell"]},
                **{"size?": price, "stop_loss?": price, "take_profit?": price}),
             market.place_order, safety=Safety.CONFIRM, safety_fn=order_safety, confirm_text=market.describe_order))
    add(Tool("market_positions", "Open trading positions and their profit/loss.", _s(), market.positions))
    add(Tool("market_close", "Close the open position on an asset.", _s(symbol=sym), market.close_position,
             safety=Safety.CONFIRM, safety_fn=trade_safety,
             confirm_text=lambda a: f"Close your {market._say_symbol(market.normalize_symbol(a['symbol']))} position? "
                                    "Say yes to confirm."))

    # ── Operate any Windows app (UI Automation) ──
    from skills import browser, shell, ui_automation as ui
    win = {"type": "string", "description": "Part of the window title; omit for the focused window"}
    target = {"type": "string", "minLength": 1,
              "description": "Element number from the last read (e.g. '7') or its visible name"}
    add(Tool("list_windows", "List the titles of all open windows.", _s(), ui.list_windows))
    add(Tool("window_action", "Focus, minimize, maximize, restore or close a window by (part of) its title.",
             _s(title=STR, **{"action?": {"type": "string",
                                         "enum": ["focus", "minimize", "maximize", "restore", "close"]}}),
             ui.window_action))
    add(Tool("read_window", "See inside a desktop app: returns a numbered list of its buttons, fields, menus, tabs, "
             "links and their values. Use before click_element / set_text.", _s(**{"window?": win}), ui.read_window))
    add(Tool("click_element", "Click a control in a desktop app by its number from read_window or by name.",
             _s(target=target, **{"window?": win, "double?": {"type": "boolean"}}), ui.click_element,
             safety_fn=ui.risky_target, confirm_text=ui.describe_click))
    add(Tool("set_text", "Put text into a field of a desktop app (by number from read_window or by name).",
             _s(target=target, text=OPT_STR, **{"window?": win, "press_enter?": {"type": "boolean"}}), ui.set_text))
    add(Tool("click_on_screen", "Vision fallback: find something described in words on the screen and click it. "
             "Use only when read_window doesn't list it.",
             _s(description=STR, **{"double?": {"type": "boolean"}}), ui.click_on_screen,
             safety_fn=ui.risky_target, confirm_text=ui.describe_click))

    # ── Jarvis's own browser (Playwright + Edge) ──
    add(Tool("browser_open", "Open a URL (or search words) in Jarvis's own browser, which it can read and operate. "
             "Prefer this over open_url whenever you need to read or interact with the site.",
             _s(url=STR), browser.browser_open))
    add(Tool("browser_read", "Read the current page in Jarvis's browser: its text plus a numbered list of links, "
             "buttons and fields.", _s(), browser.browser_read))
    add(Tool("browser_look", "Look at the current page in Jarvis's browser with vision and answer a question about "
             "what is visible. Use for charts (TradingView etc.), images and anything drawn rather than written.",
             _s(question=STR), browser.browser_look))
    add(Tool("browser_click","Click a link/button in Jarvis's browser by number from browser_read or visible text.",
             _s(target=target), browser.browser_click, safety_fn=browser.risky_click, confirm_text=browser.describe_click))
    add(Tool("browser_type", "Fill a field in Jarvis's browser (by number or label); submit=true presses Enter.",
             _s(target=target, text=OPT_STR, **{"submit?": {"type": "boolean"}}), browser.browser_type))
    add(Tool("browser_key", "Press a key in Jarvis's browser, e.g. 'Enter', 'Escape', 'Ctrl+F'.",
             _s(keys=STR), browser.browser_key))
    add(Tool("browser_nav", "Back, forward, reload, scroll or tab actions in Jarvis's browser.",
             _s(action={"type": "string", "enum": ["back", "forward", "reload", "scroll_down", "scroll_up",
                                                   "new_tab", "close_tab"]}), browser.browser_nav))

    add(Tool("top_processes", "Apps/processes using the most memory or CPU right now.",
             _s(**{"sort?": {"type": "string", "enum": ["memory", "cpu"]},
                   "count?": {"type": "integer", "minimum": 1, "maximum": 20}}), top_processes))

    # ── Commands ──
    add(Tool("run_command", "Run a Windows command (cmd) and get its output. Read-only commands (tasklist, ipconfig, "
             "git status, pip list...) run directly; anything else asks the user first.",
             _s(command=STR, **{"cwd?": OPT_STR}), shell.run_command,
             safety_fn=lambda a: shell.classify(str(a.get("command", ""))), confirm_text=shell.describe))

    # ── Self-extension: skills Jarvis writes itself, sandbox-tested, kept only with the user's OK ──
    from core.config import get_config
    if getattr(get_config().agent, "allow_skill_creation", True):
        _register_forge(r)

    # Deliberately blocked — present so attempts are refused and logged. Generated code only runs
    # through create_skill / run_skill (sandbox first, real runs need a yes).
    add(Tool("run_shell", "Run an arbitrary shell command.", _s(command=STR), None, safety=Safety.BLOCKED))
    add(Tool("run_python", "Execute generated Python code.", _s(code=STR), None, safety=Safety.BLOCKED))

    from core.agent.send_guard import GUARDED
    for name in GUARDED:            # these could press "send" somewhere: checked on every call
        r.get(name).guarded = True
    return r


def _last_draft() -> dict:
    from core.services import services
    return services.state.get("last_email_draft") or {}


def _email_question(to, subject, body) -> str:
    """The address it really goes to and the whole text: the yes is for exactly this."""
    from core.agent.send_guard import question
    from skills.email_skill import resolve_recipient
    addr = resolve_recipient(str(to or "")) or ""
    who = f"{to} ({addr})" if addr and addr.lower() != str(to or "").lower() else str(to or "")
    return "Email. " + question(who, f"Subject: {subject or 'Message from Jarvis'}. {str(body or '').strip()}")


def _draft_confirm() -> str:
    d = _last_draft()
    return _email_question(d.get("to"), d.get("subject"), d.get("body"))
