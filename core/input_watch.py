"""
core/input_watch.py — You stay in charge of your own mouse and keyboard.

  * Takeover: while Jarvis is driving the desktop (it has clicked or typed in the last few seconds of
    a task), moving the mouse, clicking or pressing a key yourself stops the task at once. Jarvis
    stops typing mid-word (see the PyAutoGUI patch below) and says the PC is yours.
  * Escape twice, anywhere: stops whatever Jarvis is doing (speaking, a task, a countdown). It works
    in any app and with any window in front, unlike the HUD's own Esc.
  * Smooth cursor: glide_to() moves the pointer along an eased path you can follow with your eyes,
    instead of teleporting, and can be stopped half-way.

How it tells you apart from Jarvis: Windows marks input that a program synthesizes (PyAutoGUI,
pywinauto) as "injected" in its low-level hooks, so only your real hand on the mouse counts. Cursor
jumps from SetCursorPos are not marked, so a takeover needs a real, continuous movement (several
moves over a few dozen pixels), never one jump.

The hooks are installed only while Jarvis is busy and removed shortly after, and the hook callback
only records timestamps: deciding and acting happens on a separate thread, so your mouse never lags.
"""

from __future__ import annotations

import logging
import math
import queue
import sys
import threading
import time
from collections import deque
from typing import Callable

log = logging.getLogger(__name__)

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_QUIT = 0x0012
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
WM_MOUSEMOVE = 0x0200
_BUTTON_DOWNS = {0x0201, 0x0204, 0x0207, 0x020B, 0x020A, 0x020E}   # left/right/middle/X down, wheels
LLMHF_INJECTED = 0x01
LLKHF_INJECTED = 0x10
VK_ESCAPE = 0x1B


class InputJudge:
    """The decisions, kept free of Windows so they can be tested. Feed it events; it returns what
    happened: None, "takeover" or "escape"."""

    def __init__(self, move_px: float = 30, arm_s: float = 10.0, esc_window_s: float = 0.6,
                 settle_s: float = 0.15) -> None:
        self.move_px = move_px          # real movement needed for a takeover (path length)
        self.arm_s = arm_s              # Jarvis counts as driving this long after its last synthetic input
        self.esc_window_s = esc_window_s
        self.settle_s = settle_s        # real-looking moves this close to synthetic input are Jarvis's
        self.last_injected = -1e9
        self.gliding = False            # Jarvis is moving the cursor itself (SetCursorPos, unmarked)
        self.moves: deque[tuple[float, int, int]] = deque()
        self.esc_down_at = -1e9
        self.esc_held = False

    def armed(self, now: float) -> bool:
        return now - self.last_injected <= self.arm_s

    def injected(self, now: float) -> None:
        self.last_injected = now
        self.moves.clear()              # a SetCursorPos jump just before this belongs to Jarvis

    def mouse_move(self, now: float, x: int, y: int) -> str | None:
        if self.gliding or now - self.last_injected < self.settle_s:
            self.moves.clear()
            return None
        if not self.armed(now):
            return None
        self.moves.append((now, x, y))
        while self.moves and now - self.moves[0][0] > 0.5:
            self.moves.popleft()
        if len(self.moves) < 3 or now - self.moves[0][0] < 0.04:
            return None
        pts = list(self.moves)
        path = sum(math.hypot(b[1] - a[1], b[2] - a[2]) for a, b in zip(pts, pts[1:]))
        if path >= self.move_px:
            self.moves.clear()
            return "takeover"
        return None

    def mouse_button(self, now: float) -> str | None:
        return "takeover" if self.armed(now) and not self.gliding else None

    def key(self, now: float, vk: int, down: bool) -> str | None:
        if vk == VK_ESCAPE:
            if not down:
                self.esc_held = False
                return None
            if self.esc_held:           # auto-repeat of a held key is not a second press
                return None
            self.esc_held = True
            if now - self.esc_down_at <= self.esc_window_s:
                self.esc_down_at = -1e9
                return "escape"
            self.esc_down_at = now
            return None
        if down and self.armed(now):
            return "takeover"
        return None


class InputWatch:
    """Installs the hooks while busy() is true and calls on_takeover / on_escape on its own thread.

    busy()       Jarvis is speaking, running a task, waiting for a yes or counting down
    driving()    a task is running (only then does your own input count as taking over)
    """

    def __init__(self, busy: Callable[[], bool], driving: Callable[[], bool],
                 on_takeover: Callable[[], None], on_escape: Callable[[], None],
                 takeover: bool = True, escape: bool = True, move_px: float = 30,
                 idle_unhook_s: float = 1.5) -> None:
        self.busy = busy
        self.driving = driving
        self.on_takeover = on_takeover
        self.on_escape = on_escape
        self.takeover_enabled = takeover
        self.escape_enabled = escape
        self.idle_unhook_s = idle_unhook_s
        self.judge = InputJudge(move_px=move_px)
        # Set when you take over or press Escape twice; synthetic input raises until the task ends
        self.stop_input = threading.Event()
        self._events: queue.Queue[str] = queue.Queue()
        self._hook_thread: threading.Thread | None = None
        self._hook_tid = 0
        self._hooked = threading.Event()
        self._fired_for_task = False
        self._alive = False
        self._procs: list = []           # keep the ctypes callbacks alive while hooked

    # ── lifecycle ─────────────────────────────

    def start(self) -> "InputWatch":
        if sys.platform != "win32" or not (self.takeover_enabled or self.escape_enabled):
            return self
        self._alive = True
        threading.Thread(target=self._manage, name="input-watch", daemon=True).start()
        threading.Thread(target=self._dispatch, name="input-actions", daemon=True).start()
        install_pyautogui_guard(self.stop_input)
        log.info("Input watch on: takeover=%s, double-Escape=%s", self.takeover_enabled, self.escape_enabled)
        return self

    def stop(self) -> None:
        self._alive = False
        self._unhook()

    def _manage(self) -> None:
        idle_since = None
        was_driving = False
        while self._alive:
            try:
                busy, driving = bool(self.busy()), bool(self.driving())
            except Exception:  # noqa: BLE001
                busy, driving = False, False
            now = time.monotonic()
            if driving and not was_driving:          # a new task: your earlier stop no longer applies
                self.stop_input.clear()
                self._fired_for_task = False
            if not driving:
                if was_driving:
                    self.judge.last_injected = -1e9  # the task is over: nothing is being driven now
                self.stop_input.clear()              # a stop only ever applies to the running task
            was_driving = driving
            if busy:
                idle_since = None
                if not self._hooked.is_set() and self._hook_thread is None:
                    self._hook()
            elif self._hook_thread is not None:
                idle_since = idle_since or now
                if now - idle_since >= self.idle_unhook_s:
                    self._unhook()
                    idle_since = None
            time.sleep(0.1)

    def _dispatch(self) -> None:
        while self._alive:
            try:
                what = self._events.get(timeout=1)
            except queue.Empty:
                continue
            try:
                if what == "takeover":
                    if self._fired_for_task or not self.driving():
                        continue
                    self._fired_for_task = True
                    self.stop_input.set()
                    log.info("Takeover: you moved the mouse or pressed a key while Jarvis was driving")
                    self.on_takeover()
                elif what == "escape":
                    if self.driving():
                        self.stop_input.set()
                    log.info("Escape pressed twice: stopping")
                    self.on_escape()
            except Exception as e:  # noqa: BLE001
                log.warning("Input action %s failed: %s", what, e)

    def _fire(self, what: str | None) -> None:
        if what == "takeover" and self.takeover_enabled:
            self._events.put(what)
        elif what == "escape" and self.escape_enabled:
            self._events.put(what)

    # ── Windows hooks ─────────────────────────

    def _hook(self) -> None:
        self._hooked.clear()
        self._hook_thread = threading.Thread(target=self._hook_loop, name="input-hooks", daemon=True)
        self._hook_thread.start()
        self._hooked.wait(1.0)

    def _unhook(self) -> None:
        t = self._hook_thread
        if t is None:
            return
        import ctypes
        if self._hook_tid:
            ctypes.windll.user32.PostThreadMessageW(self._hook_tid, WM_QUIT, 0, 0)
        t.join(timeout=1.0)
        self._hook_thread = None
        self._hooked.clear()

    def _hook_loop(self) -> None:
        import ctypes
        from ctypes import wintypes
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class MSLL(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("mouseData", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

        class KBDLL(ctypes.Structure):
            _fields_ = [("vk", wintypes.DWORD), ("scan", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        judge = self.judge

        def mouse_proc(code, wparam, lparam):
            if code >= 0:
                try:
                    m = ctypes.cast(lparam, ctypes.POINTER(MSLL)).contents
                    now = time.monotonic()
                    if m.flags & LLMHF_INJECTED:
                        judge.injected(now)
                    elif wparam == WM_MOUSEMOVE:
                        self._fire(judge.mouse_move(now, m.x, m.y))
                    elif wparam in _BUTTON_DOWNS:
                        self._fire(judge.mouse_button(now))
                except Exception:  # noqa: BLE001 - never break the user's mouse
                    pass
            return user32.CallNextHookEx(None, code, wparam, lparam)

        def key_proc(code, wparam, lparam):
            if code >= 0:
                try:
                    k = ctypes.cast(lparam, ctypes.POINTER(KBDLL)).contents
                    now = time.monotonic()
                    if k.flags & LLKHF_INJECTED:
                        judge.injected(now)
                    else:
                        down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                        if down or wparam in (WM_KEYUP, WM_SYSKEYUP):
                            self._fire(judge.key(now, int(k.vk), down))
                except Exception:  # noqa: BLE001
                    pass
            return user32.CallNextHookEx(None, code, wparam, lparam)

        mp, kp = HOOKPROC(mouse_proc), HOOKPROC(key_proc)
        self._procs = [mp, kp]
        self._hook_tid = kernel32.GetCurrentThreadId()
        hmod = kernel32.GetModuleHandleW(None)
        hooks = [user32.SetWindowsHookExW(WH_MOUSE_LL, mp, hmod, 0),
                 user32.SetWindowsHookExW(WH_KEYBOARD_LL, kp, hmod, 0)]
        if not all(hooks):
            log.warning("Input hooks could not be installed (error %s)", kernel32.GetLastError())
        self._hooked.set()
        try:
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for h in hooks:
                if h:
                    user32.UnhookWindowsHookEx(h)
            self._hook_tid = 0
            self._procs = []


# ── stopping synthetic input half-way ────────────────────────────────────

_guard: dict = {"stop": None}


class UserTookOver(Exception):
    """Raised inside Jarvis's own mouse/keyboard calls once the user has taken over."""


def install_pyautogui_guard(stop: threading.Event) -> None:
    """PyAutoGUI checks failSafeCheck() before every key and click (also each character typed), so
    raising there stops typing mid-word the moment you take over. The corner fail-safe still works."""
    _guard["stop"] = stop
    try:
        import pyautogui
    except Exception:  # noqa: BLE001
        return
    if getattr(pyautogui.failSafeCheck, "_jarvis", False):
        return
    original = pyautogui.failSafeCheck

    def check():
        if stop.is_set():
            raise pyautogui.FailSafeException("Stopped: you took over the mouse and keyboard.")
        original()
    check._jarvis = True
    pyautogui.failSafeCheck = check


def stopped() -> bool:
    s = _guard["stop"]
    return bool(s is not None and s.is_set())


# ── smooth cursor ────────────────────────────────────────────────────────

_SPEEDS = {"smooth": 1.0, "fast": 0.5, "instant": 0.0}
_motion = {"speed": "smooth", "judge": None}


def configure_motion(speed: str = "smooth", watch: InputWatch | None = None) -> None:
    _motion["speed"] = speed if speed in _SPEEDS else "smooth"
    _motion["judge"] = watch.judge if watch is not None else None


def glide_duration(distance: float, speed: str = "smooth") -> float:
    """Short hops are quick, long ones take a bit longer, never more than ~0.45 s."""
    factor = _SPEEDS.get(speed, 1.0)
    if factor <= 0 or distance < 4:
        return 0.0
    return min(0.45, max(0.12, 0.08 + distance / 2600)) * factor


def _ease(t: float) -> float:
    return 4 * t * t * t if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2      # ease-in-out cubic


def glide_to(x: int, y: int) -> None:
    """Move the cursor to (x, y) smoothly. Raises UserTookOver if you take over during the glide."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    x0, y0, x, y = pt.x, pt.y, int(x), int(y)
    duration = glide_duration(math.hypot(x - x0, y - y0), _motion["speed"])
    if duration <= 0:
        user32.SetCursorPos(x, y)
        return
    judge: InputJudge | None = _motion["judge"]
    if judge is not None:
        judge.gliding = True
    try:
        start = time.perf_counter()
        while True:
            if stopped():
                raise UserTookOver("Stopped: you took over the mouse.")
            t = min(1.0, (time.perf_counter() - start) / duration)
            e = _ease(t)
            user32.SetCursorPos(round(x0 + (x - x0) * e), round(y0 + (y - y0) * e))
            if t >= 1.0:
                break
            time.sleep(0.008)
    finally:
        if judge is not None:
            judge.injected(time.monotonic())   # the glide's own cursor events end now
            judge.gliding = False


if __name__ == "__main__":      # python -m core.input_watch : feel it without starting Jarvis
    import pyautogui

    print("Self-test for 15 seconds. Jarvis 'types' a dot every second (in no window: it only presses Shift).")
    print("  * move your mouse or press a key  -> TAKEOVER")
    print("  * press Esc twice quickly          -> ESCAPE")
    done = threading.Event()
    w = InputWatch(busy=lambda: not done.is_set(), driving=lambda: not done.is_set(),
                   on_takeover=lambda: print("  TAKEOVER: you moved the mouse / pressed a key, Jarvis would stop"),
                   on_escape=lambda: print("  ESCAPE: pressed twice, Jarvis would stop")).start()
    end = time.monotonic() + 15
    while time.monotonic() < end:
        if not w.stop_input.is_set():
            w._fired_for_task = False
        try:
            pyautogui.press("shift")        # synthetic input: arms the takeover, never triggers it
        except pyautogui.FailSafeException:
            print("  (Jarvis's next key press was blocked, as it would be after a takeover)")
            w.stop_input.clear()
        time.sleep(1)
    done.set()
    w.stop()
    print("Done.")
