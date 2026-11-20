"""
core/wake_word.py — "Hey Jarvis" (openWakeWord) + double-clap trigger.

The listener:
  * ignores audio while Jarvis is speaking (+ echo guard) and resets model state,
  * returns early if `external_trigger` is set (HUD button / hotkey),
  * survives mic errors (retries, never raises to the voice loop).
"""

from __future__ import annotations

import logging
import threading
import time

import numpy as np

from core.audio_capture import ClapDetector, open_input_stream
from core.audio_state import audio_state

log = logging.getLogger(__name__)


class WakeWordDetector:
    def __init__(self, model_name: str = "hey_jarvis", threshold: float = 0.5, chunk_size: int = 1280,
                 sample_rate: int = 16000, clap_threshold: float = 0.3, clap_max_interval: float = 0.8) -> None:
        import openwakeword
        from openwakeword.model import Model

        self.model_name = model_name
        self.threshold = threshold
        self.chunk_size = chunk_size
        self.sample_rate = sample_rate
        try:
            openwakeword.utils.download_models([model_name])
        except Exception as e:  # offline: models are usually cached already
            log.warning("openwakeword model download skipped: %s", e)
        self.model = Model(wakeword_models=[model_name], inference_framework="onnx")
        self.clap = ClapDetector(spike_threshold=clap_threshold, max_interval=clap_max_interval)
        self.external_trigger = threading.Event()
        log.info("Wake word model '%s' loaded (threshold %.2f)", model_name, threshold)

    def _score(self, prediction: dict) -> float:
        if self.model_name in prediction:
            return float(prediction[self.model_name])
        # model keys can carry a version suffix, e.g. hey_jarvis_v0.1
        return max((float(v) for k, v in prediction.items() if k.startswith(self.model_name)), default=0.0)

    def listen_for_wake_word(self, clap_enabled: bool = True) -> str:
        """Block until triggered. Returns 'wake_word', 'clap' or 'external'."""
        while True:
            try:
                return self._listen(clap_enabled)
            except Exception as e:
                log.error("Wake listener error (%s) — retrying in 2s", e)
                time.sleep(2)

    def _listen(self, clap_enabled: bool) -> str:
        stream = open_input_stream(retries=10, samplerate=self.sample_rate, channels=1,
                                   dtype="int16", blocksize=self.chunk_size)
        was_blocked = False
        with stream:
            while True:
                if self.external_trigger.is_set():
                    self.external_trigger.clear()
                    return "external"
                data, _ = stream.read(self.chunk_size)
                if audio_state.mic_blocked():
                    was_blocked = True
                    continue
                if was_blocked:  # flush any of our own speech from the model's buffer
                    self.model.reset(); self.clap.reset(); was_blocked = False
                pcm = data[:, 0]
                score = self._score(self.model.predict(pcm))
                if score >= self.threshold:
                    log.info("Wake word detected (%.2f)", score)
                    self.model.reset()
                    return "wake_word"
                if clap_enabled and self.clap.feed(pcm.astype(np.float32) / 32768.0):
                    log.info("Double clap detected")
                    return "clap"
