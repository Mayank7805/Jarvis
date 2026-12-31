"""
skills/ui_automation.py — Operate any Windows app the way a person would, through Windows
UI Automation (the accessibility layer screen readers use) via pywinauto.

    list_windows   → what's open
    window_action  → focus / minimize / maximize / restore / close a window
    read_window    → numbered list of the window's buttons, fields, menus, links, tabs (+ values)
    click_element  → click by number (from read_window) or by name
    set_text       → put text into a field by number or name
    click_on_screen→ vision fallback: Gemini finds the described thing in a screenshot, we click it

All UIA work runs on one COM-initialised worker thread (UIA objects are COM objects tied to the
thread that made them). Clicking anything labelled like buy / pay / send / delete needs a "yes"
(see `risky_target`, used by the registry's safety_fn).
"""

from __future__ import annotations

import difflib
import logging
import queue
import re
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass

from core.agent.registry import Safety, ToolResult

log = logging.getLogger(__name__)

INTERACTIVE = ("Button", "Edit", "CheckBox", "RadioButton", "ComboBox", "ListItem", "MenuItem", "TabItem",
               "Hyperlink", "TreeItem", "SplitButton", "MenuBarItem", "DataItem", "Spinner", "Slider", "Document",
               "Text")   # named static text: results, labels, dialog messages
MAX_ELEMENTS = 120

_RISKY = re.compile(r"\b(buy|pay|purchase|checkout|check out|place order|order now|send|transfer|delete|remove|"
                    r"uninstall|format|erase|confirm payment|subscribe|book now|post|publish|submit)\b", re.I)


# ── worker thread ────────────────────────────────────────────────────────

class _UIAWorker:
    """One COM thread for UIA. If a job overruns its timeout (a huge WebView2 tree can take
    minutes), that thread is abandoned with its queue and the next call gets a fresh one, so
    one slow read never blocks the clicks and typing after it."""

    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @staticmethod
    def _run(q: queue.Queue) -> None:
        try:
            import comtypes   # importing it may already initialise COM on this thread
            comtypes.CoInitialize()
        except OSError:
            pass              # already initialised (possibly in another mode): fine for UIA clients
        while True:
            fn, fut = q.get()
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn())
                except Exception as e:  # noqa: BLE001
                    fut.set_exception(e)

    def call(self, fn, timeout: float = 20.0):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._q = queue.Queue()
                self._thread = threading.Thread(target=self._run, args=(self._q,), name="uia", daemon=True)
                self._thread.start()
            q = self._q
        fut: Future = Future()
        q.put((fn, fut))
        try:
            return fut.result(timeout=timeout)
        except FuturesTimeout:
            fut.cancel()
            with self._lock:
                if self._q is q:        # abandon the stuck thread; it exits when its job ends
                    log.warning("UIA job overran %.0fs; starting a fresh UIA thread", timeout)
                    self._thread = None
            return ToolResult(False, "That window took too long to read (it has a very large layout). "
                                     "Try keyboard shortcuts or type_text with window= instead.")


_worker = _UIAWorker()


# ── snapshot of the last read window (for "click 7") ─────────────────────

@dataclass
class _Element:
    index: int
    kind: str
    name: str
    value: str
    wrapper: object


_last: dict = {"handle": None, "title": "", "elements": []}


def _desktop():
    from pywinauto import Desktop
    return Desktop(backend="uia")


def _top_windows() -> list:
    wins = []
    for w in _desktop().windows():
        try:
            title = w.window_text()
            if title and w.is_visible() and title not in ("Program Manager", "Taskbar"):
                wins.append(w)
        except Exception:
            continue
    return wins


def _find_window(title: str | None):
    """Fuzzy-find a top-level window by title; None/'' = the foreground window."""
    if not title:
        import ctypes
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if hwnd:
            from pywinauto import Desktop
            return Desktop(backend="uia").window(handle=hwnd).wrapper_object()
        return None
    wins = _top_windows()
    low = title.lower()
    exact = [w for w in wins if low in w.window_text().lower()]
    if exact:
        return exact[0]
    names = [w.window_text() for w in wins]
    match = difflib.get_close_matches(title, names, n=1, cutoff=0.4)
    return wins[names.index(match[0])] if match else None


def _value_of(w) -> str:
    try:
        if w.element_info.control_type in ("Edit", "ComboBox", "Document"):
            v = w.iface_value.CurrentValue
            return (v or "")[:80]
    except Exception:
        pass
    try:
        if w.element_info.control_type in ("CheckBox", "RadioButton"):
            return "on" if w.get_toggle_state() else "off"
    except Exception:
        pass
    return ""


SNAPSHOT_BUDGET_S = 6.0
MAX_NODES = 3000


def _snapshot(win, budget_s: float = SNAPSHOT_BUDGET_S) -> list[_Element]:
    """Breadth-first walk of the window's controls, stopping after budget_s seconds or MAX_NODES
    nodes, so huge web-based layouts (WhatsApp, Teams) give a partial list instead of hanging."""
    out: list[_Element] = []
    seen = set()
    end = time.monotonic() + budget_s
    frontier = [win]
    visited = 0
    while frontier and visited < MAX_NODES and time.monotonic() < end and len(out) < MAX_ELEMENTS:
        node = frontier.pop(0)
        try:
            kids = node.children()
        except Exception:
            continue
        for w in kids:
            visited += 1
            frontier.append(w)
            try:
                info = w.element_info
                kind = info.control_type
                if kind not in INTERACTIVE:
                    continue
                if not w.is_visible() or info.rectangle.width() <= 0:
                    continue
                name = (info.name or "").strip().replace("\n", " ")[:80]
                value = _value_of(w)
                if not name and not value and kind not in ("Edit", "Document"):
                    continue
                key = (kind, name, info.rectangle.left, info.rectangle.top)
            except Exception:
                continue
            if key in seen:
                continue
            seen.add(key)
            out.append(_Element(len(out) + 1, kind, name, value, w))
            if len(out) >= MAX_ELEMENTS:
                break
    if frontier and time.monotonic() >= end:
        log.info("UIA snapshot stopped at the %.0fs budget with %d controls", budget_s, len(out))
    return out


def _resolve(target: str, window: str | None) -> _Element | None:
    target = str(target).strip()
    if target.isdigit() and _last["elements"]:
        i = int(target)
        els = _last["elements"]
        return els[i - 1] if 0 < i <= len(els) else None
    win = _find_window(window) if window else (_find_window(_last["title"]) if _last["title"] else _find_window(None))
    if win is None:
        return None
    els = _snapshot(win)
    _last.update(handle=win.handle, title=win.window_text(), elements=els)
    low = target.lower()
    exact = [e for e in els if e.name.lower() == low]
    if exact:
        return exact[0]
    contains = [e for e in els if low in e.name.lower()]
    if contains:
        return contains[0]
    names = [e.name for e in els]
    m = difflib.get_close_matches(target, names, n=1, cutoff=0.6)
    return els[names.index(m[0])] if m else None


# ── tools ────────────────────────────────────────────────────────────────

def list_windows() -> ToolResult:
    def work():
        return [w.window_text() for w in _top_windows()]
    titles = _worker.call(work)
    if not titles:
        return ToolResult(True, "No windows are open.")
    return ToolResult(True, "Open windows: " + " | ".join(t[:70] for t in titles[:25]), data=titles)


def window_action(title: str, action: str = "focus") -> ToolResult:
    def work():
        w = _find_window(title)
        if w is None:
            return ToolResult(False, f"No open window matches '{title}'.")
        name = w.window_text()
        if action == "close":
            w.close()
            return ToolResult(True, f"Closed {name}.")
        if action == "minimize":
            w.minimize()
            return ToolResult(True, f"Minimized {name}.")
        if action == "maximize":
            w.maximize()
        elif action == "restore":
            w.restore()
        try:
            if w.is_minimized():
                w.restore()
            w.set_focus()
        except Exception:
            from skills.system_control import focus_window
            focus_window(name[:40], timeout=2)
        return ToolResult(True, f"{'Focused' if action == 'focus' else action.capitalize() + 'd'} {name}.",
                          data={"window": name})
    return _worker.call(work)


def read_window(window: str = "") -> ToolResult:
    def work():
        win = _find_window(window or None)
        if win is None:
            return ToolResult(False, f"No open window matches '{window}'." if window else "No window has focus.")
        els = _snapshot(win)
        _last.update(handle=win.handle, title=win.window_text(), elements=els)
        lines = [f"Window: {win.window_text()}"]
        for e in els:
            line = f"[{e.index}] {e.kind} '{e.name}'"
            if e.value:
                line += f" = '{e.value}'"
            lines.append(line)
        if not els:
            lines.append("(no accessible controls found; use click_on_screen or read_screen)")
        return ToolResult(True, "\n".join(lines), data={"window": win.window_text(), "count": len(els)})
    return _worker.call(work, timeout=30)


def _glide_to(wrapper) -> None:
    """Move the pointer smoothly onto the control first, so you can see where Jarvis is clicking."""
    try:
        r = wrapper.rectangle()
        from core.input_watch import glide_to
        glide_to((r.left + r.right) // 2, (r.top + r.bottom) // 2)
    except Exception as e:  # noqa: BLE001 - UserTookOver passes through; a missing rectangle doesn't matter
        if type(e).__name__ == "UserTookOver":
            raise


def click_element(target: str, window: str = "", double: bool = False) -> ToolResult:
    from core.agent import send_guard
    ok, may_send = send_guard.is_approved(), send_guard.may_send()   # read here: the UIA thread doesn't know about the yes

    def work():
        el = _resolve(target, window or None)
        if el is None:
            return ToolResult(False, f"I couldn't find '{target}' in the window. Call read_window to see what's there.")
        w = el.wrapper
        how = "clicked"
        # The control that was really found, not what the model called it
        if (not ok and _RISKY.search(el.name)) or send_guard.click_blocked(_last["title"], el.name, el.kind, ok, may_send):
            return ToolResult(False, f"That is '{el.name or 'a button without a name'}', which needs your yes first. "
                                     "I didn't click it.", data={"send_stopped": True})

        def click(dbl: bool = False):
            _glide_to(w)
            (w.double_click_input if dbl else w.click_input)()
        try:
            if double:
                click(dbl=True)
            elif el.kind in ("Button", "MenuItem", "Hyperlink", "SplitButton", "MenuBarItem"):
                try:
                    w.invoke()
                except Exception:
                    click()
            elif el.kind in ("ListItem", "TabItem", "TreeItem", "DataItem"):
                try:
                    w.select()
                except Exception:
                    click()
            elif el.kind in ("CheckBox",):
                w.toggle()
            else:
                click()
        except Exception as e:
            if type(e).__name__ == "UserTookOver":
                return ToolResult(False, "Stopped: the user took over the mouse.")
            return ToolResult(False, f"Clicking '{el.name or target}' failed: {str(e)[:120]}")
        time.sleep(0.4)
        return ToolResult(True, f"{how.capitalize()} {el.kind.lower()} '{el.name or target}'.")
    return _worker.call(work)


def set_text(target: str, text: str, window: str = "", press_enter: bool = False) -> ToolResult:
    from core.agent import send_guard
    ok = send_guard.may_send()

    def work():
        el = _resolve(target, window or None)
        if el is None:
            return ToolResult(False, f"I couldn't find the field '{target}'. Call read_window first.")
        w = el.wrapper
        try:
            try:
                w.iface_value.SetValue(text)
            except Exception:
                _glide_to(w)
                w.click_input()
                w.type_keys("^a{BACKSPACE}", set_foreground=True)
                if re.search(r"[\r\n]", text) and not ok and (send_guard.is_message_window(_last["title"]) or send_guard.is_message_field(el.name)):
                    return ToolResult(False, "I didn't type it: its line breaks could send it.", data={"send_stopped": True})
                w.type_keys(text, with_spaces=True, with_newlines=True, pause=0.01)
            if press_enter:
                from core.input_watch import stopped
                if stopped():      # you took over while it typed: never press Enter for you
                    return ToolResult(False, "Stopped before pressing Enter: the user took over.")
                why = "" if send_guard.is_search(el.name) else (
                    send_guard.blocked_here(_last["title"], ok) or
                    ("that is a message box" if not ok and send_guard.is_message_field(el.name) else ""))
                if why:
                    return ToolResult(False, f"I didn't press Enter: {why}.", data={"send_stopped": True})
                w.type_keys("{ENTER}", set_foreground=True)
        except Exception as e:
            if type(e).__name__ == "UserTookOver":
                return ToolResult(False, "Stopped: the user took over the mouse.")
            return ToolResult(False, f"Typing into '{el.name or target}' failed: {str(e)[:120]}")
        return ToolResult(True, f"Entered text into '{el.name or target}'.")
    return _worker.call(work)


# Gemini's native detection format; works far better (even on lite models) than a custom schema.
VISION_LOCATE = ('Detect the following UI element in this Windows screenshot: "{what}". Output a JSON list where '
                 'each entry has "box_2d" ([ymin, xmin, ymax, xmax] normalised to 0-1000) and "label" (the visible '
                 'text on it, if any). Best match first. Empty list if it is not visible.')


def click_on_screen(description: str, double: bool = False) -> ToolResult:
    """Vision fallback for apps/regions without accessible controls (games, canvases, some Electron apps)."""
    import io

    import mss
    import pyautogui
    from PIL import Image

    from core.services import services
    from llm.gemini_client import parse_json_loose

    from skills.system_control import _foreground_title
    before = _foreground_title()
    with mss.mss() as sct:
        mon = sct.monitors[1]
        raw = sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.rgb)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=80)
    answer = services.get_gemini().vision(buf.getvalue(), VISION_LOCATE.format(what=description.replace('"', "'")),
                                          mime_type="image/jpeg")
    try:
        data = parse_json_loose(answer)
    except ValueError:
        return ToolResult(False, "Vision gave an unreadable answer.")
    if isinstance(data, dict):
        data = [data]
    data = next((d for d in (data or []) if isinstance(d, dict) and len(d.get("box_2d") or []) == 4), None)
    if data is None:
        return ToolResult(False, f"I couldn't see '{description}' on the screen.")
    label = str(data.get("label") or "")
    from core.agent import send_guard
    if (_RISKY.search(label) and not _RISKY.search(description)) or (
            send_guard.is_message_window(before) and not send_guard.may_send()):
        return ToolResult(False, f"The thing I found is labelled '{label}', which needs your confirmation. "
                                 "Ask again naming it explicitly.")
    now = _foreground_title()
    if now != before:
        # The screen changed while vision was thinking (user switched apps): the coordinates are stale,
        # and clicking would hit whatever is in front now.
        return ToolResult(False, f"The screen changed while I was looking ('{before[:40]}' → '{now[:40]}'), "
                                 "so I didn't click. Focus the window and try again.")
    y0, x0, y1, x1 = (float(v) for v in data["box_2d"])
    x = mon["left"] + (x0 + x1) / 2 / 1000 * mon["width"]
    y = mon["top"] + (y0 + y1) / 2 / 1000 * mon["height"]
    pyautogui.FAILSAFE = False
    from core.input_watch import UserTookOver, glide_to
    try:
        glide_to(int(x), int(y))
    except UserTookOver:
        return ToolResult(False, "Stopped: the user took over the mouse.")
    (pyautogui.doubleClick if double else pyautogui.click)(int(x), int(y))
    time.sleep(0.4)
    return ToolResult(True, f"Clicked '{label or description}' on screen.", data={"x": int(x), "y": int(y)})


# ── safety ───────────────────────────────────────────────────────────────

def _label_for(args: dict) -> str:
    target = str(args.get("target") or args.get("description") or "")
    if target.isdigit() and _last["elements"]:
        i = int(target)
        if 0 < i <= len(_last["elements"]):
            return _last["elements"][i - 1].name
    return target


def target_info(args: dict) -> tuple[str, str, str]:
    """(window title, control name, kind) a click_element / set_text call points at. Kind "" when it is only a name."""
    target = str(args.get("target") or "").strip()
    if target.isdigit() and _last["elements"]:
        i = int(target)
        if 0 < i <= len(_last["elements"]):
            e = _last["elements"][i - 1]
            return _last["title"], e.name, e.kind
    from skills import system_control
    window = str(args.get("window") or "")
    title = (system_control.full_title(window) or window) if window else (_last["title"] or system_control._foreground_title())
    named = next((e for e in _last["elements"] if e.name.lower() == target.lower()), None) if title == _last["title"] else None
    return title, named.name if named else target, named.kind if named else ""


def message_box(title: str, focused_only: bool = False) -> tuple[str, str | None] | None:
    """(label, text in it) of the message box in the window with this title: the text field that has the focus, else
    the one whose label says so. Reads only."""
    from core.agent.send_guard import is_message_field

    def text_of(w) -> str | None:
        try:
            v = (w.iface_value.CurrentValue or "").strip()
            return "" if v == (w.element_info.name or "").strip() else v
        except Exception:
            return None

    def work():
        win = next((w for w in _top_windows() if w.window_text() == title), None)
        if win is None:
            return None
        fields = win.descendants(control_type="Edit")
        focused = [w for w in fields if w.has_keyboard_focus()]
        for w in focused + ([] if focused_only else fields):
            if is_message_field(w.element_info.name or ""):
                return (w.element_info.name or "").strip(), text_of(w)
        return None
    got = _worker.call(work, timeout=6)
    return None if isinstance(got, ToolResult) else got


def risky_target(args: dict) -> Safety:
    return Safety.CONFIRM if _RISKY.search(_label_for(args)) else Safety.SAFE


def describe_click(args: dict) -> str:
    return f"This will click '{_label_for(args)}'. Go ahead?"
