"""
server/event_bus.py — Everything the HUD is told, in one numbered order.

Any thread calls ``event_bus.broadcast("content_update", {...})``. Each event gets the next sequence number
and is handed to the server's asyncio loop in that order.

* Events of a turn that a newer one has replaced are dropped, so late results never reach the screen
  (the few in _ALWAYS still do: they report something that really happened).
* The bus remembers what is on screen (state, transcript, open question, task card, World Monitor...).
  snapshot() gives a HUD that connects or reconnects all of it, so it never has to guess.
"""

import asyncio
import json
import logging
import threading
from collections import deque
from datetime import datetime

from core.turn import current_turn, turns

logger = logging.getLogger(__name__)

# Sent even when their turn has been replaced
_ALWAYS = {"state", "late_step", "confirm_closed", "countdown_end", "proactive_alert", "error", "kill_switch",
           "agent_rollback", "lesson", "audio_level", "system_info", "boot"}
# Remembered until the next event of the same slot; None empties the slot
_SLOTS = {
    "boot": "boot", "system_info": "system", "ui_mode": "ui_mode", "content_update": "content",
    "monitor_view": "monitor", "monitor_location": "monitor", "monitor_answer": "monitor",
    "monitor_route": "monitor", "monitor_places": "monitor", "monitor_close": "monitor",
    "open_dashboard": "dashboard", "expand_news": "dashboard", "close_dashboard": "dashboard",
    "confirm_request": "confirm", "confirm_closed": "confirm", "countdown": "countdown", "countdown_end": "countdown",
}
_EMPTIES = {"monitor_close", "close_dashboard", "confirm_closed", "countdown_end"}
_TASK_EVENTS = 300        # of the task on the card
_LINES = 12               # of the transcript


class EventBus:
    """Thread-safe singleton event bus."""

    _instance: "EventBus | None" = None
    _lock = threading.Lock()

    def __new__(cls) -> "EventBus":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return
        self._initialized = True
        self._loop: asyncio.AbstractEventLoop | None = None
        self._manager = None  # set by app.py once the server starts
        self._order = threading.RLock()
        self.reset()

    def reset(self) -> None:
        self._seq = 0
        self._state = {"state": "idle", "turn": 0, "tool": ""}
        self._slots: dict[str, dict] = {}
        self._task: list[dict] = []                # the task card: agent_* events since agent_start
        self._partial: list[dict] = []             # the reply so far, sentence by sentence
        self._transcript: deque[dict] = deque(maxlen=_LINES)

    # ── Called by app.py at startup ───────────

    def set_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """Register the uvicorn/asyncio event loop."""
        self._loop = loop

    def set_manager(self, manager) -> None:
        """Register the WebSocket ConnectionManager."""
        self._manager = manager

    # ── Public API (callable from any thread) ─

    def broadcast(self, event_type: str, data: dict | None = None) -> None:
        """Emit an event to every connected HUD. Never raises, never waits for a client."""
        turn = current_turn()
        with self._order:            # numbering, remembering and handing over are one step: that is the order
            if self._late(event_type, data, turn):
                logger.debug("Dropped %s from replaced %r", event_type, turn)
                return
            self._seq += 1
            event = {"event": event_type, "data": data or {}, "seq": self._seq, "turn": turn.id if turn else 0,
                     "timestamp": datetime.now().isoformat()}
            self._remember(event)
            if self._loop is None or self._manager is None:
                return               # the server isn't up yet: a HUD gets it from the snapshot
            try:
                self._loop.call_soon_threadsafe(self._manager.publish, event_type, self._seq,
                                                json.dumps(event, default=str))
            except Exception as e:
                logger.debug(f"EventBus broadcast failed: {e}")

    @staticmethod
    def _late(event_type: str, data: dict | None, turn) -> bool:
        if event_type in _ALWAYS or not turns.is_stale(turn):
            return False
        # a timer or a song that was started is really running, whoever asked for it
        return not (event_type == "content_update" and (data or {}).get("type") in ("timer", "music"))

    def _remember(self, event: dict) -> None:
        name, data = event["event"], event["data"]
        if name == "audio_level":
            return
        if name == "state":
            self._state = data
        elif name == "turn_start":
            if self._partial:        # the reply before this one was cut short: keep what was said of it
                self._line("jarvis", " ".join(e["data"].get("text", "") for e in self._partial))
            self._partial = []
            self._slots.pop("countdown", None)
        elif name == "transcribed":
            self._line("user", data.get("text", ""))
        elif name == "partial_response":
            self._partial.append(event)
        elif name == "responding":
            self._partial = []
            self._line("jarvis", data.get("text", ""))
        elif name == "late_step":
            self._line("jarvis", data.get("message", ""))
        slot = _SLOTS.get(name)
        if name in _EMPTIES:
            self._slots.pop(slot, None)
        elif slot:
            self._slots[slot] = event
        if name == "agent_start":
            self._task = [event]
        elif self._task and (name.startswith("agent_") or name in ("turn_start", "confirm_closed")):
            self._task = [self._task[0], *self._task[1:][-_TASK_EVENTS:], event]

    def _line(self, role: str, text: str) -> None:
        if text:
            self._transcript.append({"role": role, "text": text})

    def snapshot(self) -> dict:
        """All that a HUD needs to show the present: apply `replay` like live events, then go on after `seq`."""
        with self._order:
            replay = sorted([*self._slots.values(), *self._task, *self._partial], key=lambda e: e["seq"])
            return {"seq": self._seq, "status": self._state["state"], **self._state,
                    "transcript": list(self._transcript), "replay": replay}


# Module-level singleton for convenient imports
event_bus = EventBus()
