"""
core/state.py — What Jarvis is doing right now: idle, listening, thinking, running_tool or speaking.

There is one state for the whole assistant. Nobody sets it: it is worked out from facts that others report,
so the voice loop, the HUD, the API, the phone and the alerts can't disagree about it.

    speaking       a voice is coming out of the speaker (core/tts.py), a reply or an alert
    running_tool   the current turn is inside a tool (core/turn.py begin_step / end_step)
    thinking       the current turn is being worked on, or speech is being turned into text
    listening      the microphone is open for a sentence (the voice loop)
    idle           none of these: waiting for the wake word

The first line that is true wins. on_change is called once per change, in order.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable

from core.turn import turns

log = logging.getLogger(__name__)

IDLE, LISTENING, THINKING, RUNNING_TOOL, SPEAKING = "idle", "listening", "thinking", "running_tool", "speaking"


class StateMachine:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._voices = 0                    # voices on the speaker (0 or 1; a timer's words nest in its slot)
        self._mic = IDLE                    # what the voice loop is doing: IDLE, LISTENING or THINKING
        self._last = (IDLE, 0, "")
        self.on_change: Callable[[str, int, str], None] | None = None    # (state, turn id, tool)

    @property
    def state(self) -> str:
        return self._last[0]

    def mic(self, state: str) -> None:
        """The voice loop: LISTENING while it records, THINKING while it transcribes, IDLE otherwise."""
        with self._lock:
            self._mic = state
            self.refresh()

    def voice_started(self) -> None:
        with self._lock:
            self._voices += 1
            self.refresh()

    def voice_ended(self) -> None:
        with self._lock:
            self._voices = max(0, self._voices - 1)
            self.refresh()

    def _now(self) -> tuple[str, int, str]:
        turn = turns.current if turns.active else None
        working = turn is not None and not turn.silenced and not turn.answered
        turn_id, tool = (turn.id, turn.step) if working else (0, "")
        if self._voices:
            return SPEAKING, turn.id if turn is not None else 0, ""
        if working:
            return (RUNNING_TOOL, turn_id, tool) if tool else (THINKING, turn_id, "")
        return self._mic, 0, ""

    def refresh(self) -> None:
        """Something changed: work the state out again and report it if it is a different one."""
        with self._lock:
            now = self._now()
            if now == self._last:
                return
            self._last = now
            if self.on_change is not None:
                try:
                    self.on_change(*now)
                except Exception as e:  # noqa: BLE001 - showing the state must never break a turn
                    log.warning("state change not reported: %s", e)

    def reset(self) -> None:
        """For tests."""
        self._voices, self._mic, self._last, self.on_change = 0, IDLE, (IDLE, 0, ""), None


state_machine = StateMachine()
turns.on_change = state_machine.refresh
