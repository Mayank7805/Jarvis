"""
core/session.py — Per-conversation state.

History persists across turns for as long as the conversation is active (and
across wake-word sessions until `reset()` or the idle timeout), so follow-ups
like "and tomorrow?" work.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class PendingConfirmation:
    prompt: str
    steps: list[dict]            # remaining plan steps, first one needs confirmation
    results: list[str]           # what has already been done
    lang: str = "en"
    agent_state: Any = None      # paused AgentLoop state (core/agent/loop.py), if the agent asked
    created: float = field(default_factory=time.monotonic)
    ttl: float = 45.0
    turn_id: int = 0             # the turn that asked
    secret: bool = False         # the answer is the security code: never shown, logged or stored
    unclear: int = 0             # unclear replies so far: asked again after the first, cancelled after the second
    channel: str = ""            # ...and where it asked: only an answer from the same place counts

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created > self.ttl


# The PC's mic and its HUD are one place (you can say or type the code there); the phone and the API are others.
_PLACES = {"voice": "pc", "hud": "pc", "console": "pc"}


def place(channel: str) -> str:
    return _PLACES.get(channel, channel)


class Session:
    def __init__(self, max_turns: int = 10, idle_reset_s: float = 900) -> None:
        self.max_turns = max_turns
        self.idle_reset_s = idle_reset_s
        self.history: list[dict[str, str]] = []
        self.pending: PendingConfirmation | None = None
        # A question was answered or dropped and Jarvis has asked nothing since: a "yes" now is an old one
        self.answer_closed = False
        self.closed: PendingConfirmation | None = None      # that question, and when it closed
        self.closed_at = 0.0
        self.lang = "en"
        self.context: dict[str, Any] = {}  # e.g. last dashboard headlines
        self._last_turn = time.monotonic()
        self.lock = threading.RLock()

    def add_turn(self, user: str, assistant: str, turn_id: int | None = None) -> None:
        """Remember an exchange. With a turn id it goes in the order the user spoke, so a cancelled turn that
        winds down after the next one was answered doesn't look like the latest thing said."""
        with self.lock:
            self._maybe_expire()
            new = [{"role": r, "content": c} for r, c in (("user", user), ("assistant", assistant)) if c]
            at = len(self.history)
            if turn_id is not None:
                for m in new:
                    m["turn"] = turn_id
                while at and self.history[at - 1].get("turn", 0) > turn_id:
                    at -= 1
            self.history[at:at] = new
            if self.pending is None and (assistant or "").rstrip().endswith("?"):
                self.answer_closed = False          # Jarvis asked something new: a yes belongs to that
            self.history = self.history[-self.max_turns * 2:]
            self._last_turn = time.monotonic()

    def ask(self, pending: PendingConfirmation, turn=None) -> bool:
        """Wait for a yes to `pending`. Refused when the turn that asks has been stopped or replaced."""
        with self.lock:
            if turn is not None:
                if turn.cancelled.is_set():
                    return False
                pending.turn_id, pending.channel = turn.id, turn.channel
            pending.created = time.monotonic()
            self.pending, self.answer_closed = pending, False
            return True

    def take_pending(self, only: PendingConfirmation | None = None) -> PendingConfirmation | None:
        """Close the open question and return it: whoever gets it is the only one who can act on it.
        `only`: close it only if it is still this one."""
        with self.lock:
            if only is not None and self.pending is not only:
                return None
            pending, self.pending = self.pending, None
            if pending is not None:
                self.answer_closed, self.closed, self.closed_at = True, pending, time.monotonic()
            return pending

    def get_history(self) -> list[dict[str, str]]:
        with self.lock:
            self._maybe_expire()
            return [{"role": m["role"], "content": m["content"]} for m in self.history]

    def _maybe_expire(self) -> None:
        if self.history and time.monotonic() - self._last_turn > self.idle_reset_s:
            self.history.clear()

    def reset(self) -> None:
        with self.lock:
            self.history.clear()
            self.pending = None
