"""You stay in charge: mouse takeover, Escape twice, the last-chance pause, smooth cursor."""

import threading
import time

import pytest

from core.input_watch import VK_ESCAPE, InputJudge, glide_duration, install_pyautogui_guard
from core.session import Session
from llm.router import collect

from tests.test_agent_loop import make


# ── telling the user apart from Jarvis ──────────────────────────────────

def moves(judge, t0, n=6, step=10, dt=0.02, x0=100):
    out = None
    for i in range(n):
        out = judge.mouse_move(t0 + i * dt, x0 + i * step, 200) or out
    return out


def test_real_mouse_movement_while_jarvis_drives_is_a_takeover():
    j = InputJudge(move_px=30)
    j.injected(10.0)                         # Jarvis clicked
    assert moves(j, 10.5) == "takeover"


def test_no_takeover_when_jarvis_is_not_driving():
    j = InputJudge(move_px=30)
    assert moves(j, 10.0) is None            # never touched the mouse this task
    j.injected(10.0)
    assert moves(j, 25.0) is None            # last synthetic input long ago


def test_a_single_cursor_jump_is_not_the_user():
    j = InputJudge(move_px=30)
    j.injected(10.0)
    assert j.mouse_move(10.5, 900, 700) is None       # SetCursorPos teleport: one event only
    j.injected(10.51)                                  # ...followed by Jarvis's click
    assert j.mouse_move(10.52, 905, 700) is None


def test_small_jitter_is_ignored():
    j = InputJudge(move_px=30)
    j.injected(10.0)
    assert moves(j, 10.5, n=6, step=2) is None         # a bumped touchpad: 10 px


def test_moves_during_a_glide_or_right_after_synthetic_input_are_jarvis():
    j = InputJudge(move_px=30)
    j.injected(10.0)
    j.gliding = True
    assert moves(j, 10.5) is None
    assert j.mouse_button(10.6) is None
    j.gliding = False
    j.injected(11.0)
    assert moves(j, 11.0, dt=0.01, n=5) is None        # inside the settle window


def test_real_click_or_key_while_driving_is_a_takeover():
    j = InputJudge()
    j.injected(10.0)
    assert j.mouse_button(10.2) == "takeover"
    assert j.key(10.3, 0x41, down=True) == "takeover"
    assert j.key(10.3, 0x41, down=False) is None


def test_escape_twice_fires_once_and_ignores_auto_repeat():
    j = InputJudge(esc_window_s=0.6)
    assert j.key(1.0, VK_ESCAPE, True) is None
    assert j.key(1.05, VK_ESCAPE, True) is None        # held key repeating, not a second press
    assert j.key(1.1, VK_ESCAPE, False) is None
    assert j.key(1.3, VK_ESCAPE, True) == "escape"
    j.key(1.35, VK_ESCAPE, False)
    assert j.key(1.5, VK_ESCAPE, True) is None         # a third press starts over


def test_escape_presses_too_far_apart_do_nothing():
    j = InputJudge(esc_window_s=0.6)
    j.key(1.0, VK_ESCAPE, True)
    j.key(1.1, VK_ESCAPE, False)
    assert j.key(2.0, VK_ESCAPE, True) is None


def test_escape_is_not_a_takeover_even_while_driving():
    j = InputJudge()
    j.injected(10.0)
    assert j.key(10.2, VK_ESCAPE, True) is None


# ── stopping Jarvis's own input half-way ────────────────────────────────

def test_pyautogui_stops_mid_typing_after_a_takeover():
    pyautogui = pytest.importorskip("pyautogui")
    stop = threading.Event()
    install_pyautogui_guard(stop)
    pyautogui.failSafeCheck()                          # fine while the user hasn't taken over
    stop.set()
    with pytest.raises(pyautogui.FailSafeException):
        pyautogui.failSafeCheck()
    stop.clear()
    install_pyautogui_guard(stop)                      # installing twice doesn't stack wrappers
    pyautogui.failSafeCheck()


def test_glide_duration_is_quick_and_scales_with_distance():
    assert glide_duration(2) == 0
    assert glide_duration(100) == pytest.approx(0.12)
    assert glide_duration(800) > glide_duration(200)
    assert glide_duration(5000) == 0.45
    assert glide_duration(800, "fast") == pytest.approx(glide_duration(800) / 2)
    assert glide_duration(800, "instant") == 0


# ── the agent: takeover keeps what was done, kill rolls back ────────────

def test_takeover_stops_the_task_without_rollback(bus):
    r, g, calls = make([
        [("call", "open_app", {"name": "notepad"})],
        [("call", "type_text", {"text": "x"})],
        [("text", "Done.")],
    ], bus=bus)
    orig = r.registry.call

    def call(name, args=None, confirmed=False):
        res = orig(name, args, confirmed)
        r.takeover()                                    # the user grabs the mouse during the first step
        return res
    r.registry.call = call
    out = collect(r.handle("open notepad and type x in it", Session()))
    assert calls == [("open_app", "notepad")]
    assert "all yours" in out and "undid" not in out
    assert ("agent_done", {"status": "cancelled", "taken_over": True}) in bus.events
    assert "takeover" in bus.names()


def test_kill_after_takeover_still_rolls_back():
    r, g, calls = make([[("call", "open_app", {"name": "notepad"})], [("text", "Done.")]])
    r.agent.cancel(rollback=False)
    r.agent.cancel(rollback=True)
    assert r.agent.rollback_on_cancel is True
    r.agent.cancel_event.clear()
    r.agent.cancel(rollback=True)
    r.agent.cancel(rollback=False)                     # a takeover can't downgrade a kill
    assert r.agent.rollback_on_cancel is True


# ── the last-chance pause after a yes ───────────────────────────────────

def paused_delete(bus, secs=0.3):
    r, g, calls = make([[("call", "delete_file", {"path": "a.txt"})], [("text", "Deleted it.")]], bus=bus)
    r.hold_seconds = secs
    s = Session()
    assert collect(r.handle("delete a.txt", s)) == "Delete a.txt?"
    return r, calls, s


def test_yes_waits_then_goes_ahead(bus):
    r, calls, s = paused_delete(bus)
    t0 = time.monotonic()
    out = collect(r.handle("yes", s))
    assert time.monotonic() - t0 >= 0.3
    assert out.startswith("Deleting it in 0.3 seconds. Say stop to cancel.") and out.endswith("Deleted it.")
    assert calls == [("delete_file", "a.txt")]
    assert "countdown" in bus.names() and ("countdown_end", {"cancelled": False}) in bus.events
    assert not r.holding.is_set()


def test_stop_during_the_pause_cancels_it(bus):
    r, calls, s = paused_delete(bus, secs=5)
    gen = r.handle("yes", s)
    assert next(gen).startswith("Deleting it in 5 seconds")
    threading.Timer(0.2, lambda: r.kill(s)).start()     # HUD Cancel / Escape twice / "Jarvis, stop"
    t0 = time.monotonic()
    rest = " ".join(gen)
    assert time.monotonic() - t0 < 2
    assert rest == "Cancelled. Nothing was done." and calls == []
    assert ("countdown_end", {"cancelled": True}) in bus.events
    assert ("agent_done", {"status": "cancelled"}) in bus.events


def test_talking_over_the_announcement_cancels_it(bus):
    r, calls, s = paused_delete(bus, secs=5)
    stopped = {"v": False}
    r.speech_stopped = lambda: stopped["v"]
    gen = r.handle("yes", s)
    next(gen)
    threading.Timer(0.2, lambda: stopped.update(v=True)).start()   # barge-in heard "stop"
    assert " ".join(gen) == "Cancelled. Nothing was done." and calls == []


def test_a_reply_stopped_before_the_pause_does_not_cancel_it(bus):
    r, calls, s = paused_delete(bus, secs=0.2)
    r.speech_stopped = lambda: True                   # left over from an earlier, interrupted reply
    assert collect(r.handle("yes", s)).endswith("Deleted it.") and calls == [("delete_file", "a.txt")]


def test_pause_waits_for_the_announcement_to_finish(bus):
    r, calls, s = paused_delete(bus, secs=0.1)
    end = time.monotonic() + 0.6
    r.speech_busy = lambda: time.monotonic() < end      # still speaking "Deleting it in..."
    t0 = time.monotonic()
    collect(r.handle("yes", s))
    assert time.monotonic() - t0 >= 0.6 + 0.8 - 0.1
    assert calls == [("delete_file", "a.txt")]


def test_no_pause_for_reversible_actions_or_phone_commands(bus):
    from core.agent import autonomy
    reg = make([])[0].registry
    assert autonomy.hold_phrase(reg, "open_app", {"name": "x"}) == ""
    assert autonomy.hold_phrase(reg, "delete_file", {"path": "x"}) == "Deleting it"
    r, calls, s = paused_delete(bus, secs=5)
    r.remote = True                                     # Telegram: nobody can see a countdown
    t0 = time.monotonic()
    assert collect(r.handle("yes", s)) == "Deleted it." and time.monotonic() - t0 < 1


def test_hold_phrases_cover_sends_orders_and_shutdown():
    from core.agent import autonomy
    from core.agent.tools import build_registry
    reg = build_registry()
    assert autonomy.hold_phrase(reg, "whatsapp_send", {"contact": "a", "message": "b"}) == "Sending it"
    assert autonomy.hold_phrase(reg, "email_send", {}) == "Sending the email"
    assert autonomy.hold_phrase(reg, "market_order", {}) == "Placing the order"
    assert autonomy.hold_phrase(reg, "power", {"action": "shutdown"}) == "Shutting down"
    assert autonomy.hold_phrase(reg, "power", {"action": "lock"}) == ""
    assert autonomy.hold_phrase(reg, "click_element", {"target": "Send"}) == "Clicking it"
    assert autonomy.hold_phrase(reg, "click_element", {"target": "Settings"}) == ""


def test_control_config_defaults():
    from core.config import JarvisConfig
    c = JarvisConfig().control
    assert c.takeover and c.escape_twice and c.pause_before_send_s == 3 and c.cursor_speed == "smooth"
