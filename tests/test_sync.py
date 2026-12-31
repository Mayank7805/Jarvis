"""One speech queue: a stop is quick and final, and replies, alerts and timers never overlap."""

import threading
import time

import pytest

from core.audio_state import audio_state
from core.speech import ALERT, CRITICAL, REPLY, SpeechQueue
from core.tts import TTS


class SilentTTS(TTS):
    """The real queueing and stopping, with fake synthesis and playback (0.2 s per sentence)."""

    def __init__(self):
        super().__init__()
        self.played, self.playing, self.most = [], 0, 0

    def _synthesize_parts(self, loop, text, early_split, emit, voice=None):
        emit("audio:" + text)
        return 1

    def _cleanup(self, path):
        pass

    def _play_chain(self, path, q, u):
        self.playing += 1
        self.most = max(self.most, self.playing)
        self._audible.set()
        end = time.monotonic() + 0.2
        while time.monotonic() < end and not u.stopped:
            while u.paused.is_set() and not u.stopped:
                time.sleep(0.005)
            time.sleep(0.005)
        self._audible.clear()
        self.playing -= 1
        self.played.append(path.removeprefix("audio:"))


@pytest.fixture(autouse=True)
def quiet():
    audio_state.user_talking = audio_state.in_conversation = False
    yield
    audio_state.user_talking = False


def _run(fn, *a, **k):
    t = threading.Thread(target=fn, args=a, kwargs=k, daemon=True)
    t.start()
    return t


def _slow(delay=2.0):
    yield "First."
    time.sleep(delay)
    yield "Late."


def test_stop_is_quick_while_the_model_is_still_thinking():
    tts = SilentTTS()
    t = _run(tts.speak_stream, _slow())
    time.sleep(0.4)
    at = time.monotonic()
    tts.stop()
    t.join(5)
    assert time.monotonic() - at < 0.3 and tts.played == ["First."]


def test_a_timer_does_not_restart_a_stopped_reply():
    tts = SilentTTS()
    t = _run(tts.speak_stream, _slow(0.8))
    time.sleep(0.4)
    tts.stop()
    tts.speak("Your timer is done.", priority=ALERT)
    t.join(5)
    time.sleep(0.8)
    assert tts.played == ["First.", "Your timer is done."]


def test_a_timer_does_not_resume_a_reply_paused_for_the_user():
    tts = SilentTTS()
    t = _run(tts.speak_stream, iter(["Reply."]))
    time.sleep(0.1)
    tts.pause()
    b = _run(tts.speak, "Timer.", priority=ALERT)
    time.sleep(0.3)
    assert tts.paused and tts.played == []
    tts.resume()
    t.join(5), b.join(5)
    assert tts.played == ["Reply.", "Timer."]


def test_nothing_ever_overlaps():
    tts = SilentTTS()
    ts = [_run(tts.speak, f"{i}.", priority=p) for i, p in enumerate([REPLY, ALERT, CRITICAL, REPLY, ALERT])]
    for t in ts:
        t.join(10)
    assert tts.most == 1 and len(tts.played) == 5


def test_nobody_speaks_while_the_user_is_talking():
    tts = SilentTTS()
    audio_state.user_talking = True
    t = _run(tts.speak, "Battery critical.", priority=CRITICAL)
    time.sleep(0.2)
    assert tts.played == [] and not audio_state.is_speaking      # and the mic is not cut off
    audio_state.user_talking = False
    t.join(5)
    assert tts.played == ["Battery critical."]


def test_alerts_wait_for_the_turn_and_replies_go_first():
    from core.turn import turns
    tts, turn = SilentTTS(), turns.begin("hud")
    a = _run(tts.speak, "Alert.", priority=ALERT)
    time.sleep(0.15)
    tts.speak("Reply.")
    assert tts.played == ["Reply."]
    turns.finish(turn)
    a.join(5)
    assert tts.played == ["Reply.", "Alert."]


def test_a_long_task_does_not_hold_a_timer_back_forever(monkeypatch):
    from core import speech
    from core.turn import turns
    monkeypatch.setattr(speech, "ALERT_PATIENCE_S", 0.2)
    tts = SilentTTS()
    turns.begin("hud")
    t = _run(tts.speak, "Timer.", priority=ALERT)
    t.join(3)
    assert tts.played == ["Timer."]


def test_the_mic_is_free_while_a_reply_waits_for_the_model():
    tts = SilentTTS()
    t = _run(tts.speak_stream, _slow(1.2))
    time.sleep(1.0)                              # first sentence played, the next one is far off
    assert not audio_state.is_speaking
    t.join(5)
    assert tts.played == ["First.", "Late."]


def test_a_cancelled_turn_is_never_spoken():
    from core.turn import turns
    tts, turn = SilentTTS(), turns.begin("hud")
    t = _run(tts.speak_stream, _slow(0.5), turn=turn)
    time.sleep(0.3)
    turns.begin("voice")
    t.join(5)
    time.sleep(0.5)
    assert tts.played == ["First."]


def test_the_same_thread_can_take_the_speaker_twice():
    q = SpeechQueue()
    assert q.acquire() and q.acquire(ALERT)
    q.release()
    other, end = [], time.monotonic() + 0.2
    t = _run(lambda: other.append(q.acquire(cancelled=lambda: time.monotonic() > end)))
    t.join(2)
    assert other == [False]                      # still held once
    q.release()
    assert q.acquire()


def test_the_offline_voice_can_be_stopped(monkeypatch):
    import sys
    import types

    from core.tts import Utterance
    said = []

    class Voice:
        def Speak(self, text, flags=0):
            said.append((text, flags))

        def WaitUntilDone(self, ms):
            time.sleep(ms / 1000)
            return False
    client = types.SimpleNamespace(Dispatch=lambda name: Voice())
    monkeypatch.setitem(sys.modules, "pythoncom", types.SimpleNamespace(CoInitialize=lambda: 0, CoUninitialize=lambda: 0))
    monkeypatch.setitem(sys.modules, "win32com", types.SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "win32com.client", client)
    tts, u = TTS(offline_voice=""), Utterance()
    threading.Timer(0.2, u.stop.set).start()
    at = time.monotonic()
    tts._sapi_speak("A long sentence.", u)
    assert time.monotonic() - at < 1 and said == [("A long sentence.", 1), ("", 3)]


# ── the newest request wins, whichever channel it comes from ──

class Bus:
    def __init__(self):
        self.events = []

    def broadcast(self, event, data=None):
        self.events.append((event, data or {}))

    def names(self):
        return [e for e, _ in self.events]


class State:
    def __init__(self):
        self.said = []

    def update(self, **k):
        pass

    def add_message(self, role, text):
        self.said.append((role, text))


def _assistant(router=None):
    from core.assistant import Assistant
    from core.config import JarvisConfig
    a = Assistant(JarvisConfig(), Bus(), State())
    a.router = router
    a.tts = SilentTTS()
    return a


def _gated_assistant():
    from tests.test_turns import _gated
    r, g, calls = _gated()
    a = _assistant(r)
    r.bus = a.bus
    return a, g, calls


def test_a_new_command_replaces_the_running_one_at_once():
    a, g, calls = _gated_assistant()
    out = []
    t = _run(lambda: out.append(a.process_text("please do the old thing for me", channel="phone")))
    late = time.monotonic() + 30             # the first turn of a run loads modules: slow on a busy PC
    while not any(e == "partial_response" for e, _ in a.bus.events) and time.monotonic() < late:
        time.sleep(0.02)
    time.sleep(0.1)
    at = time.monotonic()
    assert a.process_text("what is new", channel="hud") == "New answer."
    assert time.monotonic() - at < 1
    t.join(1)
    assert out == ["Stopped that: a newer request came in."]
    g.gate.set()
    time.sleep(0.3)
    assert calls == [] and a.router.last_route == "agent_chat"
    # the conversation stays in the order it was said
    assert [m["content"] for m in a.session.get_history()] == [
        "please do the old thing for me", "Opening it now.", "what is new", "New answer."]


def test_stop_ends_a_turn_that_is_only_thinking():
    a, g, calls = _gated_assistant()
    out = []
    t = _run(lambda: out.append(a.process_text("please do the old thing for me", speak=True, channel="hud")))
    time.sleep(0.6)
    at = time.monotonic()
    a.kill()
    t.join(5)
    assert time.monotonic() - at < 0.5 and out == ["Stopped."]
    g.gate.set()
    time.sleep(0.3)
    assert calls == []


def test_a_step_that_finishes_late_is_shown_and_remembered():
    from core.agent.registry import ToolResult
    from core.turn import turns
    a, g, calls = _gated_assistant()
    old = turns.begin("hud")
    a.session.add_turn("open it", "", old.id)
    a.session.add_turn("what is new", "New answer.", turns.begin("voice").id)
    a._late_step(old, "open_app", ToolResult(True, "Opened it."))
    assert ("late_step", {"tool": "open_app", "ok": True, "message": "From your earlier request: Opened it."}) in a.bus.events
    assert [m["content"] for m in a.session.get_history()][1] == "From your earlier request: Opened it."


def test_a_cancelled_turn_stops_reading_from_the_model():
    from core.turn import Turn, TurnCancelled, bind
    from llm.groq_client import GroqClient
    turn, closed = Turn("voice"), []

    class Response:
        encoding = ""

        def close(self):
            closed.append(1)

        def iter_lines(self, decode_unicode=True):
            yield 'data: {"a": 1}'
            turn.cancel()
            yield 'data: {"a": 2}'
    with bind(turn), pytest.raises(TurnCancelled):
        got = []
        for c in GroqClient._sse(Response()):
            got.append(c)
    assert got == [{"a": 1}] and closed == [1]
