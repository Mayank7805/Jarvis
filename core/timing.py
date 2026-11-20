"""
core/timing.py — Per-turn latency tracking.

One TurnTimer per user turn. Call mark("stage") as the turn progresses;
finish() writes a single line to data/logs/timings.log, e.g.:

    wake->first_audio=1.84s | record=2.10 stt=0.31 route=0.02 first_token=0.71 tts_first=0.45
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("jarvis.timings")


class TurnTimer:
    def __init__(self, label: str = "turn") -> None:
        self.label = label
        self.t0 = time.perf_counter()
        self._last = self.t0
        self.stages: dict[str, float] = {}

    def mark(self, stage: str) -> float:
        now = time.perf_counter()
        self.stages[stage] = now - self._last
        self._last = now
        return self.stages[stage]

    def since_start(self) -> float:
        return time.perf_counter() - self.t0

    def finish(self, note: str = "") -> str:
        parts = " ".join(f"{k}={v:.2f}" for k, v in self.stages.items())
        line = f"{self.label} total={self.since_start():.2f}s | {parts}" + (f" | {note}" if note else "")
        log.info(line)
        return line
