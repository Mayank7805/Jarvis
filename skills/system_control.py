"""
skills/system_control.py — Volume, brightness, power, windows, keyboard.

Volume reliability: pycaw/COM objects are only valid on the thread that
created them, and repeated CoInitialize calls from random threads caused
the COM errors. All pycaw calls therefore run on ONE dedicated STA worker
thread. If COM still fails, we fall back to the media volume keys.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import re
import subprocess
import threading
import time
from concurrent.futures import Future

from core.agent.registry import ToolResult

log = logging.getLogger(__name__)

# ── Volume ────────────────────────────────────────────────────────────────

VK_VOLUME_MUTE, VK_VOLUME_DOWN, VK_VOLUME_UP = 0xAD, 0xAE, 0xAF


class _ComWorker:
    """Runs callables on a single COM-initialised thread."""

    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _run(self) -> None:
        import comtypes
        comtypes.CoInitialize()
        endpoint = None
        while True:
            fn, fut = self._q.get()
            try:
                if endpoint is None:
                    endpoint = _get_endpoint()
                fut.set_result(fn(endpoint))
            except Exception as e:
                endpoint = None  # device may have changed (headphones plugged); re-acquire next time
                fut.set_exception(e)

    def submit(self, fn, timeout: float = 3.0):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="com-audio", daemon=True)
                self._thread.start()
        fut: Future = Future()
        self._q.put((fn, fut))
        return fut.result(timeout=timeout)


def _get_endpoint():
    from pycaw.pycaw import AudioUtilities
    dev = AudioUtilities.GetSpeakers()
    ep = getattr(dev, "EndpointVolume", None)
    if ep is not None:
        return ep
    # older pycaw returns a raw IMMDevice
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import IAudioEndpointVolume
    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return iface.QueryInterface(IAudioEndpointVolume)


_com = _ComWorker()


def _press_vk(vk: int, times: int = 1) -> None:
    for _ in range(times):
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
        time.sleep(0.01)


def get_volume() -> int | None:
    try:
        return round(_com.submit(lambda ep: ep.GetMasterVolumeLevelScalar()) * 100)
    except Exception as e:
        log.warning("get_volume failed: %s", e)
        return None


def set_volume(level: int | None = None, action: str | None = None) -> ToolResult:
    """level 0-100, or action in {mute, unmute, up, down, max}."""
    action = (action or "").lower() or None
    try:
        if action in ("mute", "unmute"):
            _com.submit(lambda ep: ep.SetMute(1 if action == "mute" else 0, None))
            return ToolResult(True, "Muted." if action == "mute" else "Unmuted.", verified=True)
        if action in ("up", "down"):
            cur = get_volume() or 50
            level = cur + (10 if action == "up" else -10)
        if action == "max":
            level = 100
        if level is None:
            return ToolResult(False, "Tell me a volume level, like 40 percent.")
        level = max(0, min(100, int(level)))
        _com.submit(lambda ep: (ep.SetMute(0, None), ep.SetMasterVolumeLevelScalar(level / 100, None)))
        actual = get_volume()
        return ToolResult(True, f"Volume set to {level} percent.", verified=actual is not None and abs(actual - level) <= 2)
    except Exception as e:
        log.warning("pycaw failed (%s); using media keys", e)
        if action == "mute" or action == "unmute":
            _press_vk(VK_VOLUME_MUTE)
            return ToolResult(True, "Toggled mute.")
        if level is None:
            _press_vk(VK_VOLUME_UP if action == "up" else VK_VOLUME_DOWN, 5)
            return ToolResult(True, f"Volume {action}.")
        _press_vk(VK_VOLUME_DOWN, 50)          # each key = 2 %, go to 0 first
        _press_vk(VK_VOLUME_UP, round(level / 2))
        return ToolResult(True, f"Volume set to about {level} percent.")


# ── Brightness ────────────────────────────────────────────────────────────

def set_brightness(level: int | None = None, action: str | None = None) -> ToolResult:
    try:
        import screen_brightness_control as sbc
        if action in ("up", "down"):
            cur = (sbc.get_brightness() or [50])[0]
            level = cur + (15 if action == "up" else -15)
        if action == "max":
            level = 100
        if level is None:
            return ToolResult(False, "Tell me a brightness level, like 70 percent.")
        level = max(5, min(100, int(level)))
        sbc.set_brightness(level)
        return ToolResult(True, f"Brightness set to {level} percent.")
    except Exception as e:
        return ToolResult(False, f"I couldn't change the brightness: {e}")


# ── Power ─────────────────────────────────────────────────────────────────

def power(action: str) -> ToolResult:
    action = action.lower()
    if action == "lock":
        ctypes.windll.user32.LockWorkStation()
        return ToolResult(True, "Locking the PC.")
    if action == "sleep":
        subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        return ToolResult(True, "Going to sleep.")
    if action == "shutdown":
        subprocess.Popen(["shutdown", "/s", "/t", "15"])
        return ToolResult(True, "Shutting down in 15 seconds. Say cancel shutdown to stop it.")
    if action == "restart":
        subprocess.Popen(["shutdown", "/r", "/t", "15"])
        return ToolResult(True, "Restarting in 15 seconds. Say cancel shutdown to stop it.")
    if action == "cancel":
        subprocess.run(["shutdown", "/a"], capture_output=True)
        return ToolResult(True, "Shutdown cancelled.")
    return ToolResult(False, f"Unknown power action {action}.")


# ── Keyboard / typing ─────────────────────────────────────────────────────

_KEY_ALIASES = {"control": "ctrl", "windows": "win", "escape": "esc", "return": "enter",
                "del": "delete", "page up": "pageup", "page down": "pagedown", "spacebar": "space"}


def _foreground_title() -> str:
    try:
        import pygetwindow as gw
        w = gw.getActiveWindow()
        return w.title if w else ""
    except Exception:
        return ""


def full_title(part: str) -> str:
    """The whole title of the open window that focus_window(part) would bring up ("" = none)."""
    try:
        import pygetwindow as gw
        return next((w.title for w in gw.getAllWindows() if w.title and part.lower() in w.title.lower()), "")
    except Exception:
        return ""


def is_jarvis_title(title: str) -> bool:
    """True for Jarvis's own windows, however the title is punctuated ("J.A.R.V.I.S — HUD")."""
    letters = re.sub(r"[^a-z]", "", (title or "").lower())
    return "jarvis" in letters


def type_text(text: str, press_enter: bool = False, window: str = "") -> ToolResult:
    """Type into the focused window (or first focus `window`). ASCII is typed key-by-key; anything
    else (Hindi, emoji, long text) is pasted via the clipboard, which is restored."""
    import pyautogui
    pyautogui.FAILSAFE = False
    if window and not focus_window(window, timeout=4):
        return ToolResult(False, f"I couldn't bring {window} to the front, so I didn't type anything.")
    title = _foreground_title()
    if is_jarvis_title(title):
        return ToolResult(False, "My own window has focus, so I didn't type there. "
                                 "Say which window to type in (type_text window=...).")
    if window and window.lower() not in title.lower():
        return ToolResult(False, f"{title or 'Another window'} is in front instead of {window}, so I didn't type.")
    time.sleep(0.15)
    if text.isascii() and len(text) <= 200 and not re.search(r"[\r\n\t]", text):     # typed, these would be key presses
        pyautogui.write(text, interval=0.012)
    else:
        import pyperclip
        try:
            old = pyperclip.paste()
        except Exception:
            old = None
        pyperclip.copy(text)
        time.sleep(0.05)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.15)
        if old is not None:
            threading.Timer(0.6, lambda: pyperclip.copy(old)).start()
    if press_enter:
        now = _foreground_title()
        if now != title:     # focus moved while typing: never press Enter in the wrong place
            return ToolResult(False, f"Focus moved to {now or 'another window'} while typing, so I didn't press Enter.")
        from core.agent.send_guard import blocked_here
        why = blocked_here(now)
        if why:
            return ToolResult(False, f"I typed it but didn't press Enter: {why}.", data={"send_stopped": True})
        pyautogui.press("enter")
    where = f" into {title}" if title else ""
    return ToolResult(True, f"Typed it{where}.")


def press_keys(keys: str) -> ToolResult:
    """keys like 'ctrl+s', 'alt+tab', 'enter', 'win+d'."""
    import pyautogui
    parts = [p.strip().lower() for p in re.split(r"[+,]| plus ", keys) if p.strip()]
    parts = [_KEY_ALIASES.get(p, p) for p in parts]
    bad = [p for p in parts if p not in pyautogui.KEYBOARD_KEYS]
    if bad or not parts:
        return ToolResult(False, f"I don't know the key {', '.join(bad) or keys}.")
    if {"enter", "return", "space", "\n", "\r", " "} & set(parts):
        from core.agent.send_guard import blocked_here
        why = blocked_here(_foreground_title())
        if why:
            return ToolResult(False, f"I didn't press it: {why}.", data={"send_stopped": True})
    pyautogui.hotkey(*parts) if len(parts) > 1 else pyautogui.press(parts[0])
    return ToolResult(True, f"Pressed {' plus '.join(parts)}.")


_NEW_DOC_TITLE = re.compile(r"\buntitled\b|\bdocument\s?\d+\b|\bnew (tab|document)\b|\bbook\d\b", re.I)


def new_document(app: str = "") -> ToolResult:
    """Ctrl+N in the focused editor, then verify the title shows a new, untitled document.
    Prevents typing into a file the app restored from last session (Windows 11 Notepad does this)."""
    import pyautogui
    pyautogui.FAILSAFE = False
    if app:
        from skills.app_launcher import resolve_app
        r = resolve_app(app)
        if r:
            focus_window(r[2], timeout=3)
    pyautogui.hotkey("ctrl", "n")
    end = time.monotonic() + 3
    title = ""
    while time.monotonic() < end:
        time.sleep(0.25)
        title = _foreground_title()
        if _NEW_DOC_TITLE.search(title):
            return ToolResult(True, "", verified=True, data={"window": title})
    return ToolResult(False, f"I couldn't open a blank document (the window shows '{title or 'nothing'}'), "
                             "so I didn't type, to avoid changing an existing file", verified=False)


def wait(seconds: float) -> ToolResult:
    time.sleep(max(0.0, min(float(seconds), 15.0)))
    return ToolResult(True, "")


def is_window_open(title_part: str) -> bool:
    try:
        import pygetwindow as gw
        return any(title_part.lower() in (w.title or "").lower() for w in gw.getAllWindows())
    except Exception:
        return False


def focus_window(title_part: str, timeout: float = 6.0) -> bool:
    """Wait for a window whose title contains title_part and bring it to front."""
    try:
        import pygetwindow as gw
    except Exception:
        return False
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        wins = [w for w in gw.getAllWindows() if title_part.lower() in (w.title or "").lower() and w.title]
        if wins:
            w = wins[0]
            try:
                if w.isMinimized:
                    w.restore()
                # Alt tap lets SetForegroundWindow succeed from a background process
                import pyautogui
                pyautogui.press("alt")
                w.activate()
            except Exception:
                pass
            time.sleep(0.25)
            if title_part.lower() in _foreground_title().lower():
                return True
        time.sleep(0.25)
    return False
