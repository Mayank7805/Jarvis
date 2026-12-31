"""
core/audio_capture.py — Microphone capture, silence calibration, clap detection.

* calibrate_silence_threshold(): ambient RMS x multiplier, clamped.
* record_speech(): starts after the echo guard, waits up to `no_speech_timeout`
  for speech to begin, stops after `silence_duration` of silence. Two things keep it from
  cutting you off: a longer `opening_pause` while you have only said a word or two ("Jarvis…
  [thinking]… open MetaTrader"), and hysteresis (once you are talking, a quieter level than the
  onset threshold still counts as speech, so soft word endings don't end the recording).
* open_input_stream(): retries on device errors instead of crashing.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager

import numpy as np
import sounddevice as sd

from core.audio_state import audio_state

log = logging.getLogger(__name__)

# Called with the mic level (0-1, relative to the speech threshold) about 20 times a second while
# recording, so the HUD's core can follow your voice. Set by core/assistant.py; never blocks.
level_listener = None
last_pause_s = 0.0          # silence waited for at the end of the latest recording: part of what the user waits
_LEVEL_EVERY_S = 0.05


def _report_level(level: float, threshold: float, state: dict) -> None:
    if level_listener is None:
        return
    now = time.monotonic()
    if now - state.get("at", 0.0) < _LEVEL_EVERY_S:
        return
    state["at"] = now
    try:
        level_listener(float(min(1.0, level / max(threshold * 5.0, 1e-4))))
    except Exception:
        pass

MIN_THRESHOLD = 0.004
MAX_THRESHOLD = 0.08


def rms(chunk: np.ndarray) -> float:
    if chunk.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(chunk, dtype=np.float64))))


def open_input_stream(retries: int = 5, backoff: float = 1.5, **kwargs) -> sd.InputStream:
    """Open the default mic, retrying on transient device errors (unplugged, busy)."""
    delay = 1.0
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            stream = sd.InputStream(**kwargs)
            stream.start()
            return stream
        except Exception as e:  # PortAudioError, OSError...
            last_err = e
            log.warning("Mic open failed (attempt %d/%d): %s", attempt, retries, e)
            time.sleep(delay)
            delay *= backoff
            try:  # re-scan devices; helps after a USB headset reconnect
                sd._terminate(); sd._initialize()
            except Exception:
                pass
    raise RuntimeError(f"Microphone unavailable: {last_err}")


def threshold_from_ambient(ambient_rms: float, multiplier: float = 3.5) -> float:
    return float(np.clip(ambient_rms * multiplier, MIN_THRESHOLD, MAX_THRESHOLD))


def calibrate_silence_threshold(duration: float = 1.0, sample_rate: int = 16000,
                                multiplier: float = 3.5) -> float:
    """Measure ambient noise and return a speech/silence RMS threshold."""
    audio_state.wait_until_mic_free(10)
    block = 1024
    levels: list[float] = []
    try:
        stream = open_input_stream(retries=2, samplerate=sample_rate, channels=1, dtype="float32", blocksize=block)
        with stream:
            for _ in range(max(1, int(sample_rate * duration / block))):
                data, _ = stream.read(block)
                levels.append(rms(data[:, 0]))
    except Exception as e:
        log.warning("Mic calibration failed (%s); using %.3f", e, MIN_THRESHOLD * 2)
        return MIN_THRESHOLD * 2
    # Median is robust to a single cough/click during calibration
    ambient = float(np.median(levels)) if levels else 0.0
    thr = threshold_from_ambient(ambient, multiplier)
    log.info("Mic calibrated: ambient=%.4f threshold=%.4f", ambient, thr)
    return thr


@contextmanager
def _user_talking():
    def talking(on: bool) -> None:
        audio_state.user_talking = on
    try:
        yield talking
    finally:
        audio_state.user_talking = False


def record_speech(
    sample_rate: int = 16000,
    channels: int = 1,
    block_size: int = 1024,
    silence_threshold: float = 0.01,
    silence_duration: float = 0.7,
    max_record_seconds: float = 15.0,
    no_speech_timeout: float = 6.0,
    pre_roll_blocks: int = 4,
    opening_pause: float | None = None,
    opening_speech_s: float = 1.5,
    hold_ratio: float = 0.6,
) -> np.ndarray | None:
    """Record one utterance. Returns float32 mono audio, or None if nobody spoke.

    opening_pause     silence that ends the recording while less than `opening_speech_s` of speech
                      has been heard (None = same as silence_duration)
    hold_ratio        after onset, levels above silence_threshold x this still count as speech
    """
    global last_pause_s
    last_pause_s = 0.0
    audio_state.wait_until_mic_free(30)
    frames: list[np.ndarray] = []
    pre_roll: list[np.ndarray] = []  # keep a little audio before speech onset
    has_speech = False
    silent_time = 0.0
    loud_blocks = 0
    speech_time = 0.0
    level_state: dict = {}
    hold_threshold = silence_threshold * hold_ratio
    opening_pause = silence_duration if opening_pause is None else max(opening_pause, silence_duration)
    start = time.monotonic()
    block_s = block_size / sample_rate

    try:
        stream = open_input_stream(samplerate=sample_rate, channels=channels, dtype="float32", blocksize=block_size)
    except RuntimeError as e:
        log.error("%s", e)
        time.sleep(2)
        return None

    with stream, _user_talking() as talking:
        while True:
            data, _overflow = stream.read(block_size)
            chunk = data[:, 0].copy()
            if audio_state.mic_blocked():  # Jarvis started talking (e.g. an alert) — drop it
                frames.clear(); pre_roll.clear(); has_speech = False; loud_blocks = 0
                talking(False)
                continue
            level = rms(chunk)
            _report_level(level, silence_threshold, level_state)
            elapsed = time.monotonic() - start

            if not has_speech:
                pre_roll.append(chunk)
                pre_roll = pre_roll[-pre_roll_blocks:]
                # Two consecutive loud blocks = speech onset (ignores single clicks)
                loud_blocks = loud_blocks + 1 if level >= silence_threshold else 0
                if loud_blocks >= 2:
                    has_speech = True
                    talking(True)          # from here nobody else may start speaking (core/speech.py)
                    frames.extend(pre_roll)
                elif elapsed >= no_speech_timeout:
                    return None
                continue

            frames.append(chunk)
            if level < hold_threshold:
                silent_time += block_s
            else:
                silent_time = 0.0
                speech_time += block_s
            needed = opening_pause if speech_time < opening_speech_s else silence_duration
            if silent_time >= needed or elapsed >= max_record_seconds:
                break

    last_pause_s = silent_time
    audio = np.concatenate(frames) if frames else None
    if audio is None or len(audio) < sample_rate * 0.3:
        return None
    return audio


class ClapDetector:
    """Detects two sharp amplitude spikes within `max_interval` seconds."""

    def __init__(self, spike_threshold: float = 0.3, max_interval: float = 0.8,
                 min_interval: float = 0.12, cooldown: float = 1.5) -> None:
        self.spike_threshold = spike_threshold
        self.max_interval = max_interval
        self.min_interval = min_interval
        self.cooldown = cooldown
        self._last_spike: float | None = None
        self._last_detection = 0.0
        self._in_spike = False

    def feed(self, chunk: np.ndarray, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if now - self._last_detection < self.cooldown:
            return False
        peak = float(np.max(np.abs(chunk))) if chunk.size else 0.0
        if peak >= self.spike_threshold:
            if not self._in_spike:
                self._in_spike = True
                if self._last_spike is not None and self.min_interval <= now - self._last_spike <= self.max_interval:
                    self._last_spike = None
                    self._last_detection = now
                    return True
                self._last_spike = now
        else:
            self._in_spike = False
            if self._last_spike is not None and now - self._last_spike > self.max_interval:
                self._last_spike = None
        return False

    def reset(self) -> None:
        self._last_spike = None
        self._in_spike = False
