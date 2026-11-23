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

    def add_turn(self, user: str, assistant: str) -> None:
        with self.lock:
            self._maybe_expire()
            if user:
                self.history.append({"role": "user", "content": user})
            if assistant:
                self.history.append({"role": "assistant", "content": assistant})
            self.history = self.history[-self.max_turns * 2:]
            self._last_turn = time.monotonic()

    def get_history(self) -> list[dict[str, str]]:
        with self.lock:
            self._maybe_expire()
            return list(self.history)

    def _maybe_expire(self) -> None:
        if self.history and time.monotonic() - self._last_turn > self.idle_reset_s:
            self.history.clear()

    def reset(self) -> None:
        with self.lock:
            self.history.clear()
            self.pending = None
