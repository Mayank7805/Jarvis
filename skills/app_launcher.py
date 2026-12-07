"""
skills/app_launcher.py — Open applications safely and verify they opened.

No model-generated shell: names are resolved against a known map, then the
Start-menu shortcuts (.lnk), then the App Paths registry via os.startfile.
After launching we wait for a matching window so a following "type ..." step
lands in the right place.
"""

from __future__ import annotations

import difflib
import logging
import os
import re
import subprocess
from pathlib import Path

from core.agent.registry import ToolResult
from skills.system_control import focus_window

log = logging.getLogger(__name__)

# name -> (launch target, window-title hint for verification)
APP_MAP: dict[str, tuple[str, str]] = {
    "notepad": ("notepad.exe", "Notepad"),
    "calculator": ("calc.exe", "Calculator"),
    "paint": ("mspaint.exe", "Paint"),
    "file explorer": ("explorer.exe", "File Explorer"),
    "explorer": ("explorer.exe", "File Explorer"),
    "task manager": ("taskmgr.exe", "Task Manager"),
    "terminal": ("wt.exe", "Terminal"),
    "command prompt": ("cmd.exe", "Command Prompt"),
    "cmd": ("cmd.exe", "cmd"),
    "powershell": ("powershell.exe", "PowerShell"),
    "chrome": ("chrome.exe", "Chrome"),
    "google chrome": ("chrome.exe", "Chrome"),
    "edge": ("msedge.exe", "Edge"),
    "brave": ("brave.exe", "Brave"),
    "firefox": ("firefox.exe", "Firefox"),
    "vs code": ("code", "Visual Studio Code"),
    "vscode": ("code", "Visual Studio Code"),
    "visual studio code": ("code", "Visual Studio Code"),
    "word": ("winword.exe", "Word"),
    "excel": ("excel.exe", "Excel"),
    "powerpoint": ("powerpnt.exe", "PowerPoint"),
    "spotify": ("spotify:", "Spotify"),
    "settings": ("ms-settings:", "Settings"),
    "camera": ("microsoft.windows.camera:", "Camera"),
    "photos": ("ms-photos:", "Photos"),
    "store": ("ms-windows-store:", "Store"),
    "snipping tool": ("snippingtool.exe", "Snipping"),
    "control panel": ("control.exe", "Control Panel"),
    "whatsapp": ("whatsapp:", "WhatsApp"),
    "vlc": ("vlc.exe", "VLC"),
}

# Hindi/Hinglish names people actually say
ALIASES = {"notepad ko": "notepad", "calc": "calculator", "browser": "chrome", "code": "vs code",
           "file manager": "file explorer", "my computer": "file explorer", "this pc": "file explorer"}

_SAFE_NAME = re.compile(r"^[\w .+&'-]{1,60}$", re.UNICODE)


def _start_menu_shortcuts() -> dict[str, Path]:
    roots = [Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
             Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft/Windows/Start Menu/Programs"]
    found: dict[str, Path] = {}
    for root in roots:
        if root.exists():
            for lnk in root.rglob("*.lnk"):
                found.setdefault(lnk.stem.lower(), lnk)
    return found


_shortcut_cache: dict[str, Path] | None = None


def resolve_app(name: str) -> tuple[str, str, str] | None:
    """Return (canonical name, target, window hint) or None."""
    global _shortcut_cache
    n = re.sub(r"\b(app|application|the|please|for me|ko|kholo|open)\b", " ", name.lower())
    n = re.sub(r"\s+", " ", n).strip(" .")
    n = ALIASES.get(n, n)
    if n in APP_MAP:
        return n, *APP_MAP[n]
    close = difflib.get_close_matches(n, APP_MAP.keys(), n=1, cutoff=0.75)
    if close:
        return close[0], *APP_MAP[close[0]]
    if _shortcut_cache is None:
        _shortcut_cache = _start_menu_shortcuts()
    if n in _shortcut_cache:
        return n, str(_shortcut_cache[n]), n
    close = difflib.get_close_matches(n, _shortcut_cache.keys(), n=1, cutoff=0.7)
    if close:
        return close[0], str(_shortcut_cache[close[0]]), close[0]
    partial = [k for k in _shortcut_cache if n and n in k]
    if partial:
        k = min(partial, key=len)
        return k, str(_shortcut_cache[k]), n
    return None


def open_app(name: str, wait_for_window: bool = True) -> ToolResult:
    if not _SAFE_NAME.match(name or ""):
        return ToolResult(False, "That app name doesn't look right.")
    if re.search(r"\bworld ?monitor\b", name, re.I):     # Jarvis's own panel, not a Windows app
        try:
            from server.event_bus import event_bus
            event_bus.broadcast("monitor_panel", {"open": True})
        except Exception:
            pass
        return ToolResult(True, "The World Monitor is open on Jarvis's screen.")
    resolved = resolve_app(name)
    if resolved is None:
        # Last resort: let Windows resolve a bare exe name via App Paths (no shell parsing).
        target, label, hint = name.strip() + ("" if name.endswith(".exe") else ".exe"), name, name
    else:
        label, target, hint = resolved
        if label in APP_MAP:
            label = hint  # properly cased display name: "Notepad", "Visual Studio Code"
    try:
        if target == "code":
            subprocess.Popen("code", shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # fixed literal
        else:
            os.startfile(target)
    except OSError:
        return ToolResult(False, f"I couldn't find {name} on this PC.")
    if not wait_for_window:
        return ToolResult(True, f"Opening {label}.")
    ok = focus_window(hint, timeout=7)
    return ToolResult(True, f"Opened {label}." if ok else f"Launched {label}, but I couldn't confirm its window.",
                      verified=ok, data={"window": hint})


def open_url(url: str) -> ToolResult:
    import webbrowser
    if not re.match(r"^https?://", url):
        if re.match(r"^[\w.-]+\.[a-z]{2,}(/.*)?$", url, re.I):
            url = "https://" + url
        else:
            return ToolResult(False, "That doesn't look like a web address.")
    webbrowser.open(url)
    return ToolResult(True, f"Opened {re.sub(r'^https?://(www\\.)?', '', url).split('/')[0]}.")


def web_search(query: str, site: str | None = None, open_in_browser: bool = False) -> ToolResult:
    """Research on Jarvis's own screen by default; Chrome only when the user explicitly asks for it."""
    import webbrowser
    from urllib.parse import quote_plus
    youtube = bool(site and "youtube" in site.lower())
    if open_in_browser:
        url = (f"https://www.youtube.com/results?search_query={quote_plus(query)}" if youtube
               else f"https://www.google.com/search?q={quote_plus(query)}")
        webbrowser.open(url)
        return ToolResult(True, f"Opened the search for {query} in the browser.")
    if youtube:
        from skills.monitor import show_in_monitor
        return show_in_monitor(youtube_search=query)
    from skills.research import web_research
    return web_research(query)
