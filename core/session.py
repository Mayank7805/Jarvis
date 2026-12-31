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

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created > self.ttl


class Session:
    def __init__(self, max_turns: int = 10, idle_reset_s: float = 900) -> None:
        self.max_turns = max_turns
        self.idle_reset_s = idle_reset_s
        self.history: list[dict[str, str]] = []
        self.pending: PendingConfirmation | None = None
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
            self.history = self.history[-self.max_turns * 2:]
            self._last_turn = time.monotonic()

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
