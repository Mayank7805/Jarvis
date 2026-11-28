"""STT engine selection: cloud first, local fallback with back-off, silence never sent to the cloud."""

import numpy as np

from core import stt as stt_mod


def _bare_stt(cloud, groq=None):
    s = stt_mod.STT.__new__(stt_mod.STT)
    s._cloud, s._cloud_off_until, s.last_engine = cloud, 0.0, None
    s._groq, s._groq_off_until = groq, 0.0
    s._transcribe_local = lambda audio: "local text"
    return s


def test_groq_first_then_gemini_then_local():
    s = _bare_stt(FakeCloud(), groq=object())
    s._transcribe_groq = lambda audio: "groq text"
    s._transcribe_cloud = lambda audio: "cloud text"
    assert s.transcribe(_speech()) == "groq text" and s.last_engine == "groq"

    def down(audio):
        raise RuntimeError("Groq STT 429")
    s._transcribe_groq = down
    assert s.transcribe(_speech()) == "cloud text"      # Gemini picks up
    s._cloud = None
    assert s.transcribe(_speech()) == "local text"      # then local Whisper


class FakeCloud:
    last_model_used = "fake"

    def __init__(self, fail=False):
        self.fail, self.calls = fail, 0


def _speech():
    return (0.1 * np.sin(np.linspace(0, 2000, 16000))).astype(np.float32)


def test_cloud_used_when_available(monkeypatch):
    cloud = FakeCloud()
    s = _bare_stt(cloud)
    s._transcribe_cloud = lambda audio: "cloud text"
    assert s.transcribe(_speech()) == "cloud text"
    assert s.last_engine == "cloud:fake"


def test_falls_back_and_backs_off():
    s = _bare_stt(FakeCloud())
    calls = []

    def boom(audio):
        calls.append(1)
        raise RuntimeError("429 RESOURCE_EXHAUSTED")
    s._transcribe_cloud = boom
    assert s.transcribe(_speech()) == "local text"
    assert s.transcribe(_speech()) == "local text"
    assert len(calls) == 1  # second call skipped the cloud during the back-off
    assert s.last_engine == "local"


def test_silence_skips_everything():
    s = _bare_stt(FakeCloud())
    s._transcribe_cloud = lambda audio: (_ for _ in ()).throw(AssertionError("cloud called on silence"))
    assert s.transcribe(np.zeros(16000, np.float32)) is None


def test_clean_drops_empty_markers_and_hallucinations():
    assert stt_mod._clean("<empty>") is None
    assert stt_mod._clean("Thank you.") is None
    assert stt_mod._clean('"Notepad kholo"') == "Notepad kholo"


def test_network_failure_skips_gemini_too():
    """With the connection down, don't spend ~40 s trying Gemini after Groq: go straight to local."""
    import requests
    s = _bare_stt(FakeCloud(), groq=object())
    cloud_calls = []
    s._transcribe_cloud = lambda audio: cloud_calls.append(1) or "cloud text"

    def down(audio):
        raise requests.ConnectTimeout("handshake timed out")
    s._transcribe_groq = down
    assert s.transcribe(_speech()) == "local text"
    assert cloud_calls == []


def test_quota_error_still_tries_gemini():
    s = _bare_stt(FakeCloud(), groq=object())
    s._transcribe_cloud = lambda audio: "cloud text"

    def quota(audio):
        raise RuntimeError("Groq STT 429: rate limit")
    s._transcribe_groq = quota
    assert s.transcribe(_speech()) == "cloud text"
