"""Talking over Jarvis: echo is ignored, the user's voice pauses the reply, then stops or resumes it."""

import numpy as np
import pytest

from core import barge_in
from core.barge_in import BargeInDetector, BargeInMonitor

BLOCK = 1024
BLOCK_S = BLOCK / 16000          # 64 ms
THRESHOLD = 0.01                 # the room's calibrated speech threshold


def level_block(level: float) -> np.ndarray:
    """A block whose RMS is `level` (a constant signal has RMS equal to its value)."""
    return np.full(BLOCK, level, np.float32)


class FakeTTS:
    def __init__(self):
        self.paused = False
        self.events: list[str] = []
        self.speaking = True

    @property
    def audible(self):
        return self.speaking and not self.paused

    def pause(self):
        self.paused = True
        self.events.append("pause")

    def resume(self):
        self.paused = False
        self.events.append("resume")

    def stop(self):
        self.paused = False
        self.speaking = False
        self.events.append("stop")


class FakeStream:
    """Plays the given levels; when they run out, the reply is over."""
    def __init__(self, levels, on_end):
        self.levels = list(levels)
        self.on_end = on_end

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        if not self.levels:
            self.on_end()
            return np.zeros((n, 1), np.float32), False
        return level_block(self.levels.pop(0)).reshape(-1, 1), False


def run_monitor(monkeypatch, levels, **kw):
    tts = FakeTTS()
    mon = BargeInMonitor(tts, THRESHOLD, block_size=BLOCK, silence_duration=0.5, opening_pause=0.5, **kw)
    monkeypatch.setattr(barge_in, "open_input_stream", lambda **k: FakeStream(levels, mon._done.set))
    mon._run()                    # on this thread: deterministic
    return mon, tts


ECHO = [0.03, 0.05, 0.02, 0.04] * 5          # Jarvis's own voice in the mic, ~1.3 s
USER_OVER_ECHO = [0.15] * 6                  # the user talking over it, ~0.4 s
SETTLE = [0.0, 0.0]                          # Jarvis paused: the room goes quiet


# ── detector ──────────────────────────────────

def test_echo_alone_never_interrupts():
    d = BargeInDetector(THRESHOLD, BLOCK_S)
    rng = np.random.default_rng(1)
    assert not any(d.feed(float(v)) for v in rng.uniform(0.02, 0.06, 300))


def test_a_voice_clearly_louder_than_the_echo_interrupts():
    d = BargeInDetector(THRESHOLD, BLOCK_S, sustain_s=0.3)
    for v in ECHO:
        assert not d.feed(v)
    hits = [d.feed(0.15) for _ in range(6)]
    assert hits[-1] and not hits[0]           # needs to last ~0.3 s, not one block


def test_a_single_loud_click_does_not_interrupt():
    d = BargeInDetector(THRESHOLD, BLOCK_S)
    for v in ECHO:
        d.feed(v)
    assert not d.feed(0.5)
    assert not any(d.feed(v) for v in ECHO)


def test_nothing_triggers_before_the_echo_level_is_known():
    d = BargeInDetector(THRESHOLD, BLOCK_S, warmup_s=0.5)
    assert not any(d.feed(0.2) for _ in range(5))


# ── monitor ───────────────────────────────────

def test_user_who_keeps_talking_stops_the_reply_and_is_recorded(monkeypatch):
    talk = [0.1] * 15                        # 1 s more of the user, then they pause
    mon, tts = run_monitor(monkeypatch, ECHO + USER_OVER_ECHO + SETTLE + talk + [0.0] * 12)
    assert tts.events == ["pause", "stop"]
    assert mon.result.kind == "speech"
    # the words that triggered it are kept, not only what came after the pause
    assert len(mon.result.audio) >= (len(USER_OVER_ECHO) + len(talk)) * BLOCK


def test_a_short_sound_resumes_the_reply(monkeypatch):
    mon, tts = run_monitor(monkeypatch, ECHO + USER_OVER_ECHO + [0.0] * 12 + ECHO,
                           is_stop=lambda audio: False)
    assert tts.events == ["pause", "resume"]
    assert mon.result is None


def test_a_short_stop_word_ends_the_reply(monkeypatch):
    mon, tts = run_monitor(monkeypatch, ECHO + USER_OVER_ECHO + [0.0] * 12, is_stop=lambda audio: True)
    assert tts.events == ["pause", "stop"]
    assert mon.result.kind == "stop"


def test_a_running_task_is_never_cut_off(monkeypatch):
    mon, tts = run_monitor(monkeypatch, ECHO + USER_OVER_ECHO + SETTLE + [0.1] * 15,
                           can_interrupt=lambda: False)
    assert tts.events == [] and mon.result is None


def test_reply_is_never_left_paused_if_the_monitor_fails(monkeypatch):
    tts = FakeTTS()
    mon = BargeInMonitor(tts, THRESHOLD, block_size=BLOCK, is_stop=lambda a: 1 / 0)

    class Boom(FakeStream):
        def read(self, n):
            if tts.paused:
                raise OSError("mic unplugged")
            return super().read(n)
    monkeypatch.setattr(barge_in, "open_input_stream", lambda **k: Boom(ECHO + USER_OVER_ECHO, mon._done.set))
    mon._run()
    assert not tts.paused


def test_no_mic_means_no_interruption(monkeypatch):
    tts = FakeTTS()
    mon = BargeInMonitor(tts, THRESHOLD)

    def broken(**k):
        raise RuntimeError("no mic")
    monkeypatch.setattr(barge_in, "open_input_stream", broken)
    mon.start()
    assert mon.finish() is None and tts.events == []


@pytest.mark.parametrize("method", ["pause", "stop"])
def test_tts_pause_state(method):
    from core.tts import TTS
    t = TTS()
    t.pause()
    assert t.paused
    getattr(t, "resume" if method == "pause" else "stop")()
    assert not t.paused
