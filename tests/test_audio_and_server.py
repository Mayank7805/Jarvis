import time

import numpy as np
import pytest

from core import audio_capture
from core.audio_capture import ClapDetector, record_speech, threshold_from_ambient
from core.audio_state import AudioState, audio_state


def test_threshold_from_ambient_is_clamped():
    assert threshold_from_ambient(0.0) == audio_capture.MIN_THRESHOLD
    assert threshold_from_ambient(1.0) == audio_capture.MAX_THRESHOLD
    assert threshold_from_ambient(0.004, 3.5) == pytest.approx(0.014)


def test_echo_guard_blocks_mic_while_and_after_speaking():
    s = AudioState(echo_guard_s=0.1)
    assert not s.mic_blocked()
    with s.speaking():
        assert s.is_speaking and s.mic_blocked()
    assert s.mic_blocked()          # inside the echo guard
    time.sleep(0.12)
    assert not s.mic_blocked()


def test_clap_detector_double_clap():
    c = ClapDetector(spike_threshold=0.3, max_interval=0.8)
    loud, quiet = np.full(100, 0.9, np.float32), np.zeros(100, np.float32)
    assert not c.feed(loud, now=10.0)
    assert not c.feed(quiet, now=10.1)
    assert c.feed(loud, now=10.4)
    # single clap followed by one too late is not a double clap
    c2 = ClapDetector()
    c2.feed(loud, now=20.0); c2.feed(quiet, now=20.1)
    assert not c2.feed(loud, now=21.5)


class FakeStream:
    """Feeds pre-built audio blocks to record_speech()."""
    def __init__(self, blocks):
        self.blocks = list(blocks)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        block = self.blocks.pop(0) if self.blocks else np.zeros(n, np.float32)
        return block.reshape(-1, 1), False


def blocks(pattern, n=1024):
    out = []
    for kind, count in pattern:
        for _ in range(count):
            out.append((np.random.default_rng(0).normal(0, 0.2, n) if kind == "speech" else np.zeros(n)).astype(np.float32))
    return out


def test_record_speech_captures_utterance_and_stops_on_silence(monkeypatch):
    audio_state._last_speech_end = 0
    stream = FakeStream(blocks([("silence", 5), ("speech", 20), ("silence", 20)]))
    monkeypatch.setattr(audio_capture, "open_input_stream", lambda **kw: stream)
    audio = record_speech(silence_threshold=0.05, silence_duration=0.5, no_speech_timeout=5)
    assert audio is not None
    assert 20 * 1024 <= len(audio) <= 32 * 1024   # speech + pre-roll + trailing silence


def _level_blocks(levels, n=1024):
    """One block per level: Gaussian noise with that RMS (0 = digital silence)."""
    rng = np.random.default_rng(1)
    return [(rng.normal(0, 1, n) * lv).astype(np.float32) for lv in levels]


def test_record_speech_waits_longer_after_a_single_word(monkeypatch):
    """'Jarvis… [1 s thinking]… open MetaTrader' is one command, not 'Jarvis.' then a new turn."""
    audio_state._last_speech_end = 0
    # 0.5 s word, 1.0 s pause (longer than silence_duration, shorter than opening_pause), 1 s more speech
    levels = [0.2] * 8 + [0.0] * 16 + [0.2] * 16 + [0.0] * 40
    monkeypatch.setattr(audio_capture, "open_input_stream", lambda **kw: FakeStream(_level_blocks(levels)))
    audio = record_speech(silence_threshold=0.05, silence_duration=0.7, opening_pause=1.2, no_speech_timeout=5)
    assert audio is not None and len(audio) >= (8 + 16 + 16) * 1024      # the second half was kept

    # without the opening pause the same audio is cut after the first word
    monkeypatch.setattr(audio_capture, "open_input_stream", lambda **kw: FakeStream(_level_blocks(levels)))
    short = record_speech(silence_threshold=0.05, silence_duration=0.7, no_speech_timeout=5)
    assert short is not None and len(short) < (8 + 16) * 1024


def test_record_speech_keeps_soft_word_endings(monkeypatch):
    """Once talking, speech a bit under the onset threshold (trailing syllables) doesn't end the turn."""
    audio_state._last_speech_end = 0
    levels = [0.2] * 30 + [0.035] * 15 + [0.2] * 10 + [0.0] * 30     # 0.035 = 70 % of the 0.05 threshold
    monkeypatch.setattr(audio_capture, "open_input_stream", lambda **kw: FakeStream(_level_blocks(levels)))
    audio = record_speech(silence_threshold=0.05, silence_duration=0.7, no_speech_timeout=5)
    assert audio is not None and len(audio) >= (30 + 15 + 10) * 1024


def test_record_speech_returns_none_without_speech(monkeypatch):
    audio_state._last_speech_end = 0
    stream = FakeStream(blocks([("silence", 400)]))
    monkeypatch.setattr(audio_capture, "open_input_stream", lambda **kw: stream)
    t = time.monotonic()
    assert record_speech(silence_threshold=0.05, no_speech_timeout=0.3) is None
    assert time.monotonic() - t < 3


def test_record_speech_survives_missing_mic(monkeypatch):
    def broken(**kw):
        raise RuntimeError("Microphone unavailable")
    monkeypatch.setattr(audio_capture, "open_input_stream", broken)
    monkeypatch.setattr(audio_capture.time, "sleep", lambda s: None)
    assert record_speech() is None


# ── server ────────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient
    import server.app as app_mod

    class FakeRouter:
        last_route = "chat"

    class FakeAssistant:
        import threading
        ready = threading.Event()
        started_at = time.time()
        voice_enabled = False
        last_error = ""
        router = FakeRouter()
        detector = None

        def process_text(self, text, speak=False, channel="api"):
            return f"echo: {text}"

    FakeAssistant.ready.set()
    monkeypatch.setattr(app_mod, "_assistant", FakeAssistant())
    return TestClient(app_mod.app)


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["ok"] is True and "rss_mb" in r.json()


def test_command_runs_through_assistant(client):
    r = client.post("/command", json={"text": "hello"})
    assert r.status_code == 200 and r.json()["reply"] == "echo: hello"
    assert client.post("/command", json={"text": ""}).status_code == 422


def test_screenshot_path_traversal_rejected(client):
    assert client.get("/screenshots/..%5C..%5C.env").status_code in (400, 404)
    assert client.get("/screenshots/notascreenshot.txt").status_code == 400


def test_mic_level_is_reported_to_the_hud_throttled():
    from core import audio_capture
    seen = []
    audio_capture.level_listener = seen.append
    try:
        state = {}
        audio_capture._report_level(0.05, 0.01, state)      # 0.05 / (0.01*5) = 1.0
        audio_capture._report_level(0.02, 0.01, state)      # within 50 ms: dropped
        state["at"] = 0
        audio_capture._report_level(0.0, 0.01, state)
        assert seen == [1.0, 0.0]
    finally:
        audio_capture.level_listener = None
