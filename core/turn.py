"""
core/turn.py — One user request, from the words to the end of the reply.

Every request (spoken, typed in the HUD, from the phone, through the API) is a Turn with its own ID and
its own cancel flag. Starting a new turn cancels the one before it, for good: the flag is never cleared or
shared, so whatever the old turn's threads are still waiting for (a model, a tool, a voice) is ignored
when it finally arrives.

The rule that matters most: a cancelled turn never starts another tool. begin_step() decides that under the
same lock cancel() takes, right before the tool's function is called (core/agent/registry.py). A step that
was already running when the turn was cancelled finishes, and is reported through turns.on_late_step.

The thread that works on a turn is bound to it (`with bind(turn):`), so tools and the event bus know which
turn they belong to without passing it through every call.
"""

from __future__ import annotations

import contextvars
import itertools
import logging
import threading
import time
from contextlib import contextmanager
from typing import Callable

log = logging.getLogger(__name__)

# Why a turn was cancelled
STOP = "stop"                  # "Jarvis, stop", Esc twice, the HUD's STOP: roll back what can be rolled back
SUPERSEDED = "superseded"      # a newer request took over; nothing is undone
INTERRUPTED = "interrupted"    # the user talked over the reply
TAKEOVER = "takeover"          # the user grabbed the mouse; the turn still says its closing sentence

_ids = itertools.count(1)


class TurnCancelled(Exception):
    """Raised inside a cancelled turn's own work (e.g. while waiting for the model) to end it early."""


class Turn:
    def __init__(self, channel: str = "direct", answers: int | None = None) -> None:
        self.id = next(_ids)
        self.channel = channel             # voice | hud | console | api | phone | direct (tests, internal)
        self.answers = answers             # id of the confirmation that was open when the user answered
        self.started = time.monotonic()
        self.cancelled = threading.Event()
        self.certainty = "sure"            # how well the words were heard: sure (typed) | low | unknown (core/answers.py)
        self.reason = ""
        self.rollback = False
        self.answered = False              # the whole reply has been said; only bookkeeping is left
        self._steps: list[str] = []        # the tools running right now
        self._lock = threading.Lock()
        self._callbacks: list[Callable[[], None]] = []

    def __repr__(self) -> str:
        return f"<Turn {self.id} {self.channel}{' cancelled:' + self.reason if self.reason else ''}>"

    @property
    def step(self) -> str:
        """The tool running right now."""
        steps = self._steps
        return steps[-1] if steps else ""

    @property
    def silenced(self) -> bool:
        """Nothing more of this turn may be spoken or shown."""
        return self.cancelled.is_set() and self.reason != TAKEOVER

    def cancel(self, reason: str = STOP, rollback: bool = False) -> bool:
        """Cancel for good. True the first time. A later stop can still ask for a rollback or silence a takeover."""
        with self._lock:
            first = not self.cancelled.is_set()
            if first or self.reason == TAKEOVER:
                self.reason = reason
            self.rollback = self.rollback or rollback
            self.cancelled.set()
            callbacks, self._callbacks = self._callbacks, []
        for cb in callbacks:
            try:
                cb()
            except Exception as e:  # noqa: BLE001
                log.debug("cancel callback failed: %s", e)
        turns.changed()
        return first

    def on_cancel(self, cb: Callable[[], None]) -> None:
        """Run cb when the turn is cancelled (now, if it already is)."""
        with self._lock:
            if not self.cancelled.is_set():
                self._callbacks.append(cb)
                return
        cb()

    def check(self) -> None:
        if self.cancelled.is_set():
            raise TurnCancelled(self.reason)

    def begin_step(self, name: str) -> bool:
        """May this tool start? Decided under the cancel lock: either the tool is refused, or cancel()
        comes after it and the step counts as already running."""
        with self._lock:
            if self.cancelled.is_set():
                return False
            self._steps = [*self._steps, name]
        turns.changed()
        return True

    def end_step(self, name: str, result) -> None:
        with self._lock:
            steps = list(self._steps)
            if name in steps:
                steps.remove(name)
            self._steps = steps
            late = self.cancelled.is_set() and self.reason in (SUPERSEDED, INTERRUPTED)
        turns.changed()
        if late:
            log.info("%r: %s was already running and finished: %s", self, name, getattr(result, "message", "")[:120])
            if turns.on_late_step is not None:
                try:
                    turns.on_late_step(self, name, result)
                except Exception as e:  # noqa: BLE001
                    log.warning("late step report failed: %s", e)


class Turns:
    """The current turn. There is one for the whole assistant, whichever channel it came from."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.current: Turn | None = None       # the newest turn, also after it has ended
        self.active = False                    # ...and whether it is still being worked on
        self.on_late_step: Callable | None = None    # (turn, tool name, ToolResult)
        self.on_change: Callable[[], None] | None = None     # core/state.py works out the state again

    def changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def begin(self, channel: str, answers: int | None = None) -> Turn:
        """Start a turn; the newest request wins, so the running one is cancelled."""
        with self._lock:
            old, was_active = self.current, self.active
            turn = self.current = Turn(channel, answers)
            self.active = True
        if old is not None and was_active:
            log.info("%r replaces %r", turn, old)
            old.cancel(SUPERSEDED)
        self.changed()
        return turn

    def finish(self, turn: Turn) -> None:
        with self._lock:
            if self.current is turn:
                self.active = False
        self.changed()

    def cancel(self, reason: str = STOP, rollback: bool = False) -> Turn | None:
        """Cancel the turn being worked on. Returns it, or None if nothing was running."""
        with self._lock:
            turn = self.current if self.active else None
        if turn is not None:
            turn.cancel(reason, rollback)
        return turn

    def is_stale(self, turn: Turn | None) -> bool:
        """A newer turn has started since this one."""
        cur = self.current
        return turn is not None and cur is not None and turn.id < cur.id

    def reset(self) -> None:
        """For tests."""
        self.current, self.active, self.on_late_step = None, False, None


turns = Turns()
_bound: contextvars.ContextVar[Turn | None] = contextvars.ContextVar("jarvis_turn", default=None)


def current_turn() -> Turn | None:
    """The turn this thread is working for (None outside a turn)."""
    return _bound.get()


@contextmanager
def bind(turn: Turn | None):
    token = _bound.set(turn)
    try:
        yield turn
    finally:
        _bound.reset(token)
