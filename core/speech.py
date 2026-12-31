"""
core/speech.py — The one queue for everything Jarvis says out loud.

Replies, alerts, timers and beeps all take the speaker through here, so two of them can never overlap:

    REPLY     what a turn says; first in line
    CRITICAL  "battery critical": waits for the current speech and for the user to finish a sentence
    ALERT     timers, reminders, news: also waits until no turn is being worked on (for up to ALERT_PATIENCE_S;
              after that it takes the next silent gap)

Nobody starts while the user is talking. The queue only decides who may play; core/tts.py plays.
"""

from __future__ import annotations

import itertools
import threading
import time
from contextlib import contextmanager
from typing import Callable

from core.audio_state import audio_state
from core.turn import turns

REPLY, CRITICAL, ALERT = 0, 1, 2
ALERT_PATIENCE_S = 20.0        # a timer is not held back by a long task for longer than this
USER_PATIENCE_S = 45.0         # longer than any recording: a stuck "user is talking" flag never mutes Jarvis


class SpeechQueue:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._owner: int | None = None      # thread that has the speaker (it may take it again)
        self._depth = 0
        self._order = itertools.count()
        self._waiting: list[tuple[int, int]] = []

    def acquire(self, priority: int = REPLY, cancelled: Callable[[], bool] | None = None) -> bool:
        """Wait for the speaker. False if `cancelled()` turned true first."""
        me = threading.get_ident()
        since = time.monotonic()
        with self._cond:
            if self._owner == me:
                self._depth += 1
                return True
            ticket = (priority, next(self._order))
            self._waiting.append(ticket)
            try:
                while True:
                    if cancelled is not None and cancelled():
                        return False
                    if self._owner is None and self._first_ready(since) == ticket:
                        self._owner, self._depth = me, 1
                        return True
                    self._cond.wait(0.03)
            finally:
                self._waiting.remove(ticket)
                self._cond.notify_all()

    def _first_ready(self, since: float) -> tuple[int, int] | None:
        waited = time.monotonic() - since
        if audio_state.user_talking and waited < USER_PATIENCE_S:
            return None
        ready = [t for t in self._waiting if t[0] < ALERT or not turns.active or waited >= ALERT_PATIENCE_S]
        return min(ready, default=None)

    def release(self) -> None:
        with self._cond:
            if self._owner != threading.get_ident():
                return
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                self._cond.notify_all()

    @contextmanager
    def slot(self, priority: int = REPLY):
        """Hold the speaker for a sound that isn't speech (a beep, a timer's tone)."""
        self.acquire(priority)
        try:
            with audio_state.speaking():
                yield
        finally:
            self.release()


speech_queue = SpeechQueue()
