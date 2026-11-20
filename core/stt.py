"""
core/stt.py — Speech-to-text with faster-whisper (CPU, int8).

The model is loaded once. `*.en` models are English-only; a multilingual
model ("tiny", "base") enables Hindi/Hinglish (set stt.model in config).
"""

from __future__ import annotations

import logging

import numpy as np

log = logging.getLogger(__name__)

# Whisper hallucinates these on silence/noise; drop them.
_HALLUCINATIONS = {"thank you.", "thanks for watching!", "thank you for watching.", "you", "bye.", ".", "okay.",
                   "subtitles by the amara.org community"}


class STT:
    def __init__(self, model_size: str = "tiny.en", device: str = "cpu", compute_type: str = "int8",
                 beam_size: int = 1, no_speech_threshold: float = 0.6, language: str | None = None,
                 initial_prompt: str | None = None, cpu_threads: int = 8) -> None:
        from faster_whisper import WhisperModel
        self.beam_size = beam_size
        self.no_speech_threshold = no_speech_threshold
        self.language = "en" if model_size.endswith(".en") else language
        self.initial_prompt = initial_prompt
        log.info("Loading Whisper '%s' (%s/%s)...", model_size, device, compute_type)
        self.model = WhisperModel(model_size, device=device, compute_type=compute_type, cpu_threads=cpu_threads)

    def transcribe(self, audio: np.ndarray | None) -> str | None:
        if audio is None or len(audio) == 0:
            return None
        audio = audio.astype(np.float32, copy=False)
        try:
            segments, _info = self.model.transcribe(
                audio, beam_size=self.beam_size, language=self.language, vad_filter=True,
                condition_on_previous_text=False, initial_prompt=self.initial_prompt,
                # temperature 0 disables whisper's retry-at-higher-temperature loop, which took
                # ~4 s on Hindi/Hinglish speech; timestamps aren't needed for commands.
                temperature=0.0, without_timestamps=True)
            texts = [s.text.strip() for s in segments if s.no_speech_prob <= self.no_speech_threshold and s.text.strip()]
        except Exception as e:
            log.error("Transcription error: %s", e)
            return None
        text = " ".join(texts).strip()
        if len(text) < 2 or text.lower() in _HALLUCINATIONS:
            return None
        return text
