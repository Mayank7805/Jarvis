"""
core/barge_in.py — Talk over Jarvis to interrupt it, like a phone-assistant voice mode.

While a reply plays, BargeInMonitor listens to the mic on its own thread. There is no echo
cancellation on a laptop, so the mic also hears Jarvis itself; the detector learns how loud that
echo is and only reacts to a voice clearly louder than it, for a sustained moment. Then:

  1. Jarvis PAUSES (the echo goes away, so what the mic hears now is only the room).
  2. If the voice keeps going, it was the user: Jarvis stops, and the monitor records the rest of
     what they say, keeping the words that triggered it. The conversation loop uses that audio as
     the next turn, so nothing is lost and no wake word is needed.
  3. If it was a short sound, `is_stop(audio)` decides: a stop word ("ruko", "stop") ends the reply,
     anything else (a cough, a door, the echo itself) RESUMES the reply where it paused.

Only the neural voice can pause, so the monitor reacts only while that voice is audible
(`tts.audible`); the offline Windows voice is not interruptible.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

import numpy as np

from core.audio_capture import open_input_stream, rms
from core.audio_state import audio_state

log = logging.getLogger(__name__)


class BargeInDetector:
    """Decides, block by block, whether a voice is talking over Jarvis's own echo.

    floor_threshold  the room's speech threshold (calibrated at startup)
    echo_ratio       a block counts as the user when it is this many times louder than the echo
    sustain_s        ...for this long without a break (a click or a single loud word of echo won't do)
    warmup_s         echo to hear before reacting at all, so the reference level is known
    """

    def __init__(self, floor_threshold: float, block_s: float, echo_ratio: float = 1.8,
                 sustain_s: float = 0.3, warmup_s: float = 0.5, history_s: float = 2.5) -> None:
        self.floor = floor_threshold
        self.block_s = block_s
        self.echo_ratio = echo_ratio
        self.sustain_blocks = max(2, round(sustain_s / block_s))
        self.warmup_blocks = max(1, round(warmup_s / block_s))
        self.history: deque[float] = deque(maxlen=max(self.warmup_blocks, round(history_s / block_s)))
        self.loud = 0

    def threshold(self) -> float:
        echo = float(np.percentile(self.history, 90)) if self.history else 0.0
        return max(self.floor * 2.0, echo * self.echo_ratio)

    def feed(self, level: float) -> bool:
        """One block of mic level heard while Jarvis is audible. True = the user is talking over it."""
        if len(self.history) >= self.warmup_blocks and level >= self.threshold():
            self.loud += 1
            return self.loud >= self.sustain_blocks
        self.loud = 0
        self.history.append(level)       # only echo goes into the reference, never the user's voice
        return False

    def reset_run(self) -> None:
        self.loud = 0


@dataclass
class Interruption:
    kind: str                       # "speech": the user is talking (audio holds it); "stop": a stop word
    audio: np.ndarray | None = None


class BargeInMonitor:
    """Runs beside TTS.speak_stream(). start(), then finish() once speaking returns."""

    def __init__(self, tts, silence_threshold: float, sample_rate: int = 16000, block_size: int = 1024,
                 echo_ratio: float = 1.8, sustain_s: float = 0.3, silence_duration: float = 0.7,
                 opening_pause: float = 1.2, max_record_seconds: float = 40,
                 is_stop: Callable[[np.ndarray], bool] | None = None,
                 can_interrupt: Callable[[], bool] | None = None,
                 on_interrupt: Callable[[], None] | None = None,
                 verify_s: float = 0.7, settle_s: float = 0.12) -> None:
        self.tts = tts
        self.threshold = silence_threshold
        self.sample_rate = sample_rate
        self.block_size = block_size
        self.block_s = block_size / sample_rate
        self.detector = BargeInDetector(silence_threshold, self.block_s, echo_ratio=echo_ratio, sustain_s=sustain_s)
        self.silence_duration = silence_duration
        self.opening_pause = max(opening_pause, silence_duration)
        self.max_record_seconds = max_record_seconds
        self.is_stop = is_stop
        self.can_interrupt = can_interrupt or (lambda: True)
        self.on_interrupt = on_interrupt
        self.verify_s = verify_s
        self.settle_s = settle_s
        self.result: Interruption | None = None
        self._done = threading.Event()
        self._thread: threading.Thread | None = None
        self.recording = threading.Event()   # set while the user's interrupting turn is being recorded

    def start(self) -> "BargeInMonitor":
        self._thread = threading.Thread(target=self._run, name="barge-in", daemon=True)
        self._thread.start()
        return self

    def finish(self, timeout: float | None = None) -> Interruption | None:
        """Speaking has ended. Wait for an interrupting turn to finish recording; return it, if any."""
        self._done.set()
        if self._thread is not None:
            limit = timeout if timeout is not None else self.max_record_seconds + 5
            self._thread.join(limit if self.recording.is_set() else min(limit, 2.0))
        return self.result

    # ── thread ────────────────────────────────

    def _run(self) -> None:
        try:
            stream = open_input_stream(retries=1, samplerate=self.sample_rate, channels=1, dtype="float32",
                                       blocksize=self.block_size)
        except Exception as e:  # noqa: BLE001 - no mic: Jarvis just can't be interrupted this turn
            log.debug("Barge-in mic unavailable: %s", e)
            return
        try:
            with stream:
                self._listen(stream)
        except Exception as e:  # noqa: BLE001
            log.warning("Barge-in monitor failed: %s", e)
        finally:
            if self.recording.is_set():
                audio_state.user_talking = False
            if self.tts.paused and self.result is None:
                self.tts.resume()        # never leave the reply frozen

    def _read(self, stream) -> np.ndarray:
        data, _ = stream.read(self.block_size)
        return data[:, 0].copy()

    def _listen(self, stream) -> None:
        recent: deque[np.ndarray] = deque(maxlen=self.detector.sustain_blocks + 3)   # the words that triggered it
        while not self._done.is_set():
            chunk = self._read(stream)
            recent.append(chunk)
            if not self.tts.audible or not self.can_interrupt():
                self.detector.reset_run()
                continue
            if not self.detector.feed(rms(chunk)):
                continue
            log.info("Barge-in: voice over the reply (threshold %.4f) — pausing", self.detector.threshold())
            self.tts.pause()
            frames = list(recent)
            if self._user_keeps_talking(stream, frames):
                audio_state.user_talking = True      # no alert may take the speaker the reply just left
                self.tts.stop()
                self.recording.set()
                if self.on_interrupt:
                    self.on_interrupt()
                self._record_rest(stream, frames)
                self.result = Interruption("speech", np.concatenate(frames))
                log.info("Barge-in: recorded %.1fs of the user", len(self.result.audio) / self.sample_rate)
                return
            snippet = np.concatenate(frames)
            if self.is_stop is not None and self._safe_is_stop(snippet):
                self.tts.stop()
                self.result = Interruption("stop")
                log.info("Barge-in: stop word — reply ended")
                return
            log.info("Barge-in: only a short sound — resuming")
            self.tts.resume()
            self.detector.reset_run()
            recent.clear()

    def _safe_is_stop(self, audio: np.ndarray) -> bool:
        try:
            return bool(self.is_stop(audio))
        except Exception as e:  # noqa: BLE001
            log.debug("Barge-in stop check failed: %s", e)
            return False

    def _user_keeps_talking(self, stream, frames: list[np.ndarray]) -> bool:
        """Jarvis is paused, so only the room is heard now. Speech within verify_s = the user."""
        settle_blocks = max(0, round(self.settle_s / self.block_s))
        loud = 0
        for i in range(max(1, round(self.verify_s / self.block_s))):
            chunk = self._read(stream)
            frames.append(chunk)
            if i < settle_blocks:          # the last of Jarvis's own sound dying away in the room
                continue
            loud = loud + 1 if rms(chunk) >= self.threshold else 0
            if loud >= 2:
                return True
        return False

    def _record_rest(self, stream, frames: list[np.ndarray]) -> None:
        """Keep recording until the user pauses, like record_speech() after speech onset."""
        hold = self.threshold * 0.6
        silent = 0.0
        speech = len(frames) * self.block_s
        start = time.monotonic()
        while True:
            chunk = self._read(stream)
            frames.append(chunk)
            if rms(chunk) < hold:
                silent += self.block_s
            else:
                silent = 0.0
                speech += self.block_s
            needed = self.opening_pause if speech < 1.5 else self.silence_duration
            if silent >= needed or time.monotonic() - start >= self.max_record_seconds:
                return
