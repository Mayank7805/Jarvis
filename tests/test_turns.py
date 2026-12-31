"""Turns: a cancelled turn never runs another tool, whatever happens after it."""

import threading
import time

from google.genai import types

from core import assistant as asst
from core.session import Session
from llm.router import collect
from tests.test_agent_loop import ScriptedGemini, make


class GatedGemini(ScriptedGemini):
    """Speaks first, then takes its time deciding on the tool call (as a slow model does)."""

    def __init__(self, turns):
        super().__init__(turns)
        self.gate = threading.Event()

    def stream_turn(self, contents, system, tools, **kw):
        if "old thing" in contents[-1].parts[0].text:
            yield ("text", "Opening it now.")
            self.gate.wait(5)
            fc = types.FunctionCall(name="open_app", args={"name": "old"}, id="old")
            yield ("call", fc)
            yield ("done", types.Content(role="model", parts=[types.Part(function_call=fc)]))
        else:
            yield ("text", "New answer.")
            yield ("done", types.Content(role="model", parts=[types.Part.from_text(text="New answer.")]))


def _reply_threads():
    return [t for t in threading.enumerate() if t.name == "reply"]


def _settle(timeout=5):
    end = time.monotonic() + timeout
    while _reply_threads() and time.monotonic() < end:
        time.sleep(0.01)


def _gated():
    r, _, calls = make([])
    g = GatedGemini([])
    r.gemini = r.agent.gemini = g
    return r, g, calls


def test_a_cancelled_turn_runs_no_tool_even_after_a_new_turn_started():
    """The bug: the next turn cleared the shared cancel flag, so the old turn carried on and acted."""
    r, g, calls = _gated()
    s = Session()
    old = asst._acknowledged(r.handle("please do the old thing for me", s), 0)
    assert next(old) == "Opening it now."
    r.cancel()
    assert collect(r.handle("what is new", s)) == "New answer."
    g.gate.set()
    _settle()
    assert calls == []


def test_a_cancelled_turn_runs_no_tool():
    r, g, calls = _gated()
    old = asst._acknowledged(r.handle("please do the old thing for me", Session()), 0)
    next(old)
    r.cancel()
    g.gate.set()
    _settle()
    assert calls == []


# ── the turn itself ───────────────────────────

def _reg(func, name="act"):
    from core.agent.registry import Tool, ToolRegistry
    reg = ToolRegistry()
    reg.register(Tool(name, "", {"type": "object", "properties": {}}, func))
    return reg


def test_the_flag_is_checked_right_before_the_tool():
    from core.turn import Turn, bind
    ran = []
    reg, turn = _reg(lambda: ran.append(1) or "ok"), Turn("voice")
    with bind(turn):
        assert reg.call("act").ok
        turn.cancel()
        res = reg.call("act")
    assert ran == [1] and not res.ok and res.data == {"cancelled": True}


def test_a_step_already_running_finishes_and_is_reported():
    from core.turn import bind, turns
    started, release, late = threading.Event(), threading.Event(), []
    reg = _reg(lambda: (started.set(), release.wait(5), "Sent.")[-1])
    turns.on_late_step = lambda turn, name, res: late.append((turn.id, name, res.message))
    old = turns.begin("hud")

    def work():
        with bind(old):
            reg.call("act")
    t = threading.Thread(target=work)
    t.start()
    started.wait(5)
    turns.begin("voice")
    release.set()
    t.join(5)
    assert old.reason == "superseded" and late == [(old.id, "act", "Sent.")]


def test_two_turns_never_act_at_the_same_time():
    from core.turn import bind, turns
    now, most, lock = [0], [0], threading.Lock()

    def act():
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.1)
        with lock:
            now[0] -= 1
        return "ok"
    reg = _reg(act)

    def work(turn):
        with bind(turn):
            reg.call("act")
    a = threading.Thread(target=work, args=(turns.begin("hud"),))
    a.start()
    time.sleep(0.03)
    b = threading.Thread(target=work, args=(turns.begin("voice"),))
    b.start()
    a.join(5), b.join(5)
    assert most[0] == 1


def test_a_cancelled_plan_stops_between_steps():
    from core.agent.executor import Executor
    from core.turn import Turn, bind
    turn, ran = Turn("hud"), []
    reg = _reg(lambda: (ran.append(1), turn.cancel(), "First done.")[-1])
    with bind(turn):
        out = Executor(reg).run([{"tool": "act"}, {"tool": "act"}])
    assert ran == [1] and out.status == "cancelled"


def test_the_wait_for_a_reply_ends_when_the_turn_is_cancelled():
    from core.turn import Turn
    turn = Turn("voice")

    def slow():
        yield "One."
        time.sleep(3)
        yield "Two."
    gen = asst._acknowledged(slow(), 0, turn)
    assert next(gen) == "One."
    threading.Timer(0.1, turn.cancel).start()
    t = time.monotonic()
    assert list(gen) == [] and time.monotonic() - t < 1
