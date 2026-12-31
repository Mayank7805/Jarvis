"""Speed: a spoken acknowledgement when the first sentence is late; local Whisper loads off the startup path."""

import threading
import time

import pytest

from core import assistant as asst


def _slow(delay, *sentences):
    time.sleep(delay)
    yield from sentences


def test_fast_replies_get_no_acknowledgement():
    assert list(asst._acknowledged(iter(["Done, sir."]), 0.5)) == ["Done, sir."]


def test_slow_first_sentence_is_acknowledged_once():
    out = list(asst._acknowledged(_slow(0.4, "Found it.", "Three files."), 0.1))
    assert out[0] is asst._ACK and out[1:] == ["Found it.", "Three files."]


def test_errors_reach_the_caller():
    def boom():
        raise RuntimeError("model down")
        yield
    with pytest.raises(RuntimeError, match="model down"):
        list(asst._acknowledged(boom(), 0.5))


def test_acknowledgement_never_enters_the_reply_text():
    assert asst._ACK_TEXT.sub("", "One moment, sir. Bitcoin is 46,500.") == "Bitcoin is 46,500."
    assert asst._ACK_TEXT.sub("", "One moment please is what she said.") == "One moment please is what she said."


def test_cloud_stt_does_not_wait_for_local_whisper(monkeypatch):
    from core import stt as stt_mod
    release = threading.Event()

    def slow_load(self, warm=False):
        release.wait(5)
        self._model = "local-model"
        self._model_ready.set()
    monkeypatch.setattr(stt_mod.STT, "_load_local", slow_load)
    t = time.perf_counter()
    s = stt_mod.STT(engine="groq")
    assert time.perf_counter() - t < 3.0 and s._model is None      # the 5 s load ran in the background
    release.set()
    assert s.model == "local-model"                                 # the fallback waits for the load


# ── voice: a slow or failed first attempt gets a second one; short lines are kept ──

class _FakeEdge:
    """Each attempt follows the next script entry: (seconds before the first audio, bytes or an exception)."""

    def __init__(self, monkeypatch, *script):
        import edge_tts
        self.script, self.started, self.closed = list(script), 0, 0
        fake = self

        class Communicate:
            def __init__(self, text, **kw):
                self.plan = fake.script[min(fake.started, len(fake.script) - 1)]
                fake.started += 1

            async def stream(self):
                import asyncio
                delay, out = self.plan
                try:
                    await asyncio.sleep(delay)
                    if isinstance(out, Exception):
                        raise out
                    yield {"type": "audio", "data": out}
                finally:
                    fake.closed += 1
        monkeypatch.setattr(edge_tts, "Communicate", Communicate)


def _say(tts, text):
    import asyncio
    loop, out = asyncio.new_event_loop(), []

    def emit(path):
        with open(path, "rb") as f:
            out.append(f.read())
        tts._cleanup(path)
    try:
        n = tts._synthesize_parts(loop, text, early_split=True, emit=emit)
    finally:
        loop.close()
    assert n == len(out)
    return out


@pytest.fixture
def tts(monkeypatch):
    from core.tts import TTS
    monkeypatch.setattr(TTS, "SECOND_TRY_S", 0.1)
    return TTS()


def test_a_slow_voice_gets_a_second_attempt_and_the_first_to_answer_is_used(monkeypatch, tts):
    edge = _FakeEdge(monkeypatch, (3.0, b"slow"), (0.05, b"quick"))
    t = time.perf_counter()
    assert _say(tts, "Bitcoin is up today.") == [b"quick"]
    assert time.perf_counter() - t < 1.5 and edge.started == edge.closed == 2


def test_a_quick_voice_is_asked_once(monkeypatch, tts):
    edge = _FakeEdge(monkeypatch, (0.0, b"one"))
    assert _say(tts, "Bitcoin is up today.") == [b"one"] and edge.started == 1


def test_a_failed_first_attempt_is_tried_again_at_once(monkeypatch, tts):
    edge = _FakeEdge(monkeypatch, (0.0, OSError("reset")), (0.0, b"ok"))
    assert _say(tts, "Bitcoin is up today.") == [b"ok"] and edge.started == 2


def test_two_failed_attempts_go_to_the_offline_voice(monkeypatch, tts):
    edge = _FakeEdge(monkeypatch, (0.0, OSError("reset")))
    assert _say(tts, "Bitcoin is up today.") == [] and edge.started == 2


def test_short_lines_are_voiced_once_and_long_ones_are_not_kept(monkeypatch, tts):
    edge = _FakeEdge(monkeypatch, (0.0, b"moment"))
    assert _say(tts, "One moment, sir.") == _say(tts, "One moment, sir.") == [b"moment"]
    assert edge.started == 1
    tts.voice = "another"                       # a different voice is not served the old one's audio
    _say(tts, "One moment, sir.")
    assert edge.started == 2
    _say(tts, "x" * 61), _say(tts, "x" * 61)
    assert edge.started == 4
