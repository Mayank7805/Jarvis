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
