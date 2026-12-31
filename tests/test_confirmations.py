"""A yes only ever confirms the question it answers: same turn, same place, still open."""

import threading
import time

import pytest

from core.turn import bind, turns
from tests.test_agent_loop import make
from tests.test_sync import SilentTTS, _assistant

ASK = [("call", "delete_file", {"path": "a.txt"})]


def _asked(turn_list=None, channel="hud"):
    """An assistant that has just asked "Delete a.txt?" on `channel`."""
    r, g, calls = make([ASK, *(turn_list or [[("text", "Deleted it.")]] * 4)])
    a = _assistant(r)
    r.bus = a.bus
    assert a.process_text("delete a.txt", channel=channel) == "Delete a.txt?"
    return a, calls


def _no(reply):
    return "haven't done anything" in reply


@pytest.mark.parametrize("asked,answered", [("hud", "hud"), ("voice", "hud"), ("hud", "voice"), ("phone", "phone")])
def test_a_yes_from_where_it_was_asked_runs_it(asked, answered):
    a, calls = _asked(channel=asked)
    a.process_text("yes", channel=answered)
    assert calls == [("delete_file", "a.txt")]


@pytest.mark.parametrize("asked,answered", [("voice", "phone"), ("phone", "voice"), ("hud", "api"), ("phone", "hud")])
def test_a_yes_from_somewhere_else_runs_nothing_and_closes_it(asked, answered):
    a, calls = _asked(channel=asked)
    assert _no(a.process_text("yes", channel=answered))
    assert _no(a.process_text("yes", channel=asked))
    assert calls == []


def test_a_new_command_cancels_the_question():
    a, calls = _asked([[("text", "It's five.")], [("text", "Should not get here.")]])
    a.process_text("what's the time in Tokyo", channel="hud")
    assert a.session.pending is None and "confirm_closed" in a.bus.names()
    assert _no(a.process_text("yes", channel="hud"))
    assert calls == []


def test_a_new_command_from_the_phone_cancels_the_pc_question():
    a, calls = _asked([[("text", "It's five.")]], channel="voice")
    a.process_text("what's the time in Tokyo", channel="phone")
    assert _no(a.process_text("yes", channel="voice")) and calls == []


def test_stop_cancels_the_question():
    a, calls = _asked()
    a.kill()
    assert _no(a.process_text("yes", channel="hud")) and calls == []


def test_an_expired_question_runs_nothing():
    a, calls = _asked()
    a.session.pending.created -= 60
    assert _no(a.process_text("yes", channel="hud")) and calls == []


def test_a_second_yes_does_not_repeat_it():
    a, calls = _asked()
    a.process_text("yes", channel="hud")
    assert _no(a.process_text("yes", channel="hud")) and calls == [("delete_file", "a.txt")]


def test_a_yes_said_before_the_question_was_asked_does_not_answer_it():
    """The words were recorded while another question was open; this one came up in the meantime."""
    a, calls = _asked()
    turn = a._begin("voice", "yes", answers=a.session.pending.turn_id - 1)
    with bind(turn):
        assert _no(" ".join(a.router.handle("yes", a.session)))
    assert calls == []


def test_the_hud_buttons_answer_only_their_own_question():
    a, calls = _asked()
    asked = a.session.pending.turn_id
    assert ("confirm_request", {"prompt": "Delete a.txt?", "turn": asked}) in a.bus.events
    assert _no(a.process_text("yes", channel="hud", confirm=asked - 1)) and calls == []
    b, calls = _asked()
    b.process_text("yes", channel="hud", confirm=b.session.pending.turn_id)
    assert calls == [("delete_file", "a.txt")]


def test_a_button_pressed_after_the_question_closed_does_nothing():
    a, calls = _asked([[("text", "Shall I look it up?")]])
    asked = a.session.pending.turn_id
    a.process_text("what's the time in Tokyo", channel="hud")
    assert _no(a.process_text("yes", channel="hud", confirm=asked)) and calls == []


def test_a_yes_to_a_newer_ordinary_question_is_just_conversation():
    a, calls = _asked([[("text", "It's five. Want the weather too?")], [("text", "Sunny.")]])
    a.process_text("what's the time in Tokyo", channel="hud")
    assert a.process_text("yes", channel="hud") == "Sunny." and calls == []


def test_a_stopped_turn_cannot_ask():
    from core.session import PendingConfirmation, Session
    s, turn = Session(), turns.begin("voice")
    turn.cancel()
    assert not s.ask(PendingConfirmation("Delete it?", [], []), turn) and s.pending is None


def test_two_answers_at_once_run_it_once():
    a, calls = _asked([[("text", "Deleted it.")]] * 6)
    ts = [threading.Thread(target=a.process_text, args=("yes",), kwargs={"channel": "hud"}) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert len(calls) <= 1


def test_a_new_request_during_the_last_chance_pause_cancels_the_action():
    a, calls = _asked([[("text", "It's five.")]])
    a.tts, a.router.hold_seconds = SilentTTS(), 3
    t = threading.Thread(target=a.process_text, args=("yes",), kwargs={"channel": "hud"})
    t.start()
    time.sleep(0.3)
    a.process_text("what's the time in Tokyo", channel="voice")
    t.join(5)
    time.sleep(0.3)
    assert calls == []


# ── the security code ─────────────────────────

def test_a_new_command_cancels_an_action_waiting_for_the_code(tmp_path, monkeypatch):
    from core import security
    from tests.test_security import _router_with_order
    monkeypatch.setattr(security, "PATH", tmp_path / "s.json")
    monkeypatch.setattr(security, "_ITER", 1000)
    monkeypatch.setattr(security, "_locked_until", 0.0)
    security._fails.clear()
    security.set_pin("4815")
    r, placed = _router_with_order()
    a = _assistant(r)

    def ask():
        from core.session import PendingConfirmation
        with bind(turns.begin("voice")):
            assert a.router._ask(a.session, PendingConfirmation(
                "Buy BTC?", [{"tool": "market_order", "args": {"symbol": "BTC", "side": "buy"}}], []))
    ask()
    a.process_text("set volume to 30", channel="hud")            # digits, but not a code: no wrong try is counted
    assert not security._fails
    a.process_text("4815", channel="hud")
    assert placed == []
    ask()
    assert "not a yes" in a.process_text("yes", channel="hud") and placed == []
    a.process_text("four eight one five", channel="hud")         # say it or type it: the same place
    assert placed == [("BTC", "buy")]
    ask()
    a.process_text("4815", channel="phone")
    assert len(placed) == 1
    # ...and a code said in the wrong place, or too late, is still never shown, stored or given to a model
    ask()
    assert _no(a.process_text("my code is four eight one five", channel="phone"))
    assert _no(a.process_text("my code is 4815", channel="hud"))
    assert len(placed) == 1
    seen = str(a.bus.events) + str(a.state.said) + str(a.session.get_history())
    assert "4815" not in seen and "four eight" not in seen


def test_a_new_command_still_runs_while_the_code_is_awaited(monkeypatch):
    from core.session import PendingConfirmation
    a, calls = _asked([[("text", "It's five.")]])
    monkeypatch.setattr(a.router, "_needs_code", lambda p: "code")
    a.session.ask(PendingConfirmation("Buy?", [], []), turns.begin("hud"))
    assert a.process_text("what's the time in Tokyo", channel="hud") == "It's five."


def test_the_question_closes_itself_when_its_time_is_up():
    from core.session import PendingConfirmation
    a, calls = _asked()
    p = PendingConfirmation("Delete b.txt?", [], [], ttl=0.1)
    with bind(turns.begin("hud")):
        assert a.router._ask(a.session, p)
    time.sleep(1)
    assert a.session.pending is None and a.bus.events[-1] == ("confirm_closed", {"turn": p.turn_id})
