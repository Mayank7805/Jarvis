"""
core/audio_state.py — Single source of truth for "is Jarvis talking?".

Speech is marked with begin_speaking() / end_speaking() (core/tts.py, core/speech.py).
The wake-word listener and the recorder check `mic_blocked()` and drop audio while
Jarvis is speaking *and* for `echo_guard` seconds afterwards, so they never trigger on
its own voice. Only the barge-in monitor (core/barge_in.py) listens during a reply.

Also tracks conversation activity so proactive alerts never interrupt.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager


class AudioState:
    def __init__(self, echo_guard_s: float = 0.5) -> None:
        self.echo_guard_s = echo_guard_s
        self._lock = threading.RLock()
        self._speakers = 0
        self._last_speech_end = 0.0
        self.in_conversation = False
        self.last_user_activity = 0.0
        self.user_talking = False       # the user is mid-sentence (being recorded): nobody may speak now

    @contextmanager
    def speaking(self):
        self.begin_speaking()
        try:
            yield
        finally:
            self.end_speaking()

    def begin_speaking(self) -> None:
        with self._lock:
            self._speakers += 1

    def end_speaking(self) -> None:
        with self._lock:
            self._speakers -= 1
            self._last_speech_end = time.monotonic()

    @property
    def is_speaking(self) -> bool:
        return self._speakers > 0

    def mic_blocked(self) -> bool:
        if self._speakers > 0:
            return True
        return (time.monotonic() - self._last_speech_end) < self.echo_guard_s

    def wait_until_mic_free(self, timeout: float = 30.0) -> bool:
        end = time.monotonic() + timeout
        while self.mic_blocked():
            if time.monotonic() > end:
                return False
            time.sleep(0.05)
        return True

    def busy(self) -> bool:
        """True if an alert now would interrupt the user."""
        recent = (time.monotonic() - self.last_user_activity) < 20
        return self.is_speaking or self.in_conversation or recent

    def touch(self) -> None:
        self.last_user_activity = time.monotonic()


audio_state = AudioState()
