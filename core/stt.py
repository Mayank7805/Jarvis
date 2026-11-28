"""
core/stt.py — Speech-to-text.

Engines (stt.engine in config):
  "groq" (default)  — Groq's hosted Whisper large-v3-turbo (~0.5 s, large free quota), prompted
                      towards Roman-script Hinglish. Falls back to Gemini, then local Whisper.
  "cloud"           — Gemini transcribes the clip with a Hinglish-aware prompt (English stays
                      English, Hindi is written in Roman script). Much more accurate than a
                      small local model on Indian-accented English and mixed Hindi/English.
                      Falls back to local Whisper if Gemini is offline, out of quota or slow.
  "local"           — faster-whisper only (CPU, int8). Fully offline.

The local model is always loaded so the fallback is instant.
"""

from __future__ import annotations

import io
import logging
import re
import time
import wave

import numpy as np

log = logging.getLogger(__name__)

# Whisper hallucinates these on silence/noise; drop them.
_HALLUCINATIONS = {"thank you.", "thanks for watching!", "thank you for watching.", "you", "bye.", ".", "okay.",
                   "subtitles by the amara.org community"}

# Below this RMS the clip is treated as silence and never sent to the cloud.
_SILENCE_RMS = 0.002

_CLOUD_PROMPT = (
    "Transcribe this audio clip. It is a spoken command to a voice assistant named Jarvis.\n"
    "The speaker is Indian and may speak English, Hindi, or a mix (Hinglish).\n"
    "Rules:\n"
    "- Write exactly what was said, word for word. Do not translate, summarise, answer or add anything.\n"
    "- English words stay in English spelling.\n"
    "- Hindi words are written in Roman (Latin) script, e.g. 'aaj mausam kaisa hai', "
    "'notepad kholo', 'BTC ka trend kya hai'. Never use Devanagari or Urdu script.\n"
    "- Use normal punctuation and capitalisation. Write numbers as digits.\n"
    "- If there is no clear speech, output exactly: <empty>\n"
    "Output only the transcript."
)


# Whisper follows the style of its prompt: Roman-script Hinglish here keeps Hindi words in Latin
# script (like the Gemini transcriber) instead of Devanagari.
_GROQ_PROMPT = ("Jarvis, notepad kholo. Aaj ka weather kaisa hai? Bitcoin ka 4 hour chart dikhao. "
                "Mujhe ek joke sunao yaar. Open Chrome and search for flights.")


def _is_network_error(e: Exception) -> bool:
    """Connection refused / DNS / TLS handshake / timeouts, as opposed to an API answer like 429."""
    import requests
    if isinstance(e, (requests.ConnectionError, requests.Timeout, TimeoutError, OSError)):
        return True
    msg = str(e).lower()
    return any(s in msg for s in ("timed out", "handshake", "getaddrinfo", "connection aborted",
                                  "max retries exceeded", "connection reset", "name resolution"))


def _to_wav_bytes(audio: np.ndarray, sample_rate: int = 16000) -> bytes:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def _clean(text: str | None) -> str | None:
    text = (text or "").strip().strip('"').strip()
    if not text or text.lower() in ("<empty>", "empty", "<empty/>"):
        return None
    text = re.sub(r"\s+", " ", text)
    if len(text) < 2 or text.lower() in _HALLUCINATIONS:
        return None
    return text


class STT:
    def __init__(self, model_size: str = "tiny.en", device: str = "cpu", compute_type: str = "int8",
                 beam_size: int = 1, no_speech_threshold: float = 0.6, language: str | None = None,
                 initial_prompt: str | None = None, cpu_threads: int = 8,
                 engine: str = "cloud", cloud_models: list[str] | None = None,
                 cloud_timeout_s: float = 10.0, vocabulary: str | None = None) -> None:
        from faster_whisper import WhisperModel
        self.beam_size = beam_size
        self.no_speech_threshold = no_speech_threshold
        self.language = "en" if model_size.endswith(".en") else language
        self.initial_prompt = initial_prompt
        self.engine = engine
        self.last_engine: str | None = None
        log.info("Loading Whisper '%s' (%s/%s)...", model_size, device, compute_type)
        self.model = WhisperModel(model_size, device=device, compute_type=compute_type, cpu_threads=cpu_threads)

        self._groq = None
        self._groq_off_until = 0.0
        self._groq_prompt = _GROQ_PROMPT + (f" {vocabulary}." if vocabulary else "")
        if engine == "groq":
            from core.services import services
            self._groq = services.get_groq()
            if self._groq is not None:
                log.info("STT: Groq Whisper, then Gemini, then local Whisper")
            else:
                log.warning("STT: GROQ_API_KEY not set - trying Gemini, then local Whisper")
        self._cloud = None
        self._cloud_prompt = _CLOUD_PROMPT + (f"\nWords and names that may appear: {vocabulary}" if vocabulary else "")
        self._cloud_off_until = 0.0
        if engine in ("cloud", "groq"):
            from llm.gemini_client import GeminiClient
            client = GeminiClient(models=cloud_models or ["gemini-flash-lite-latest", "gemini-2.5-flash"],
                                  timeout_s=cloud_timeout_s, system_prompt=self._cloud_prompt)
            if client.available:
                self._cloud = client
                log.info("STT: cloud (Gemini %s) with local Whisper fallback", client.models)
            else:
                log.warning("STT: GEMINI_API_KEY not set - using local Whisper only")

    # ── engines ───────────────────────────────

    def _transcribe_cloud(self, audio: np.ndarray) -> str | None:
        from google.genai import types
        contents = [types.Content(role="user", parts=[
            types.Part.from_bytes(data=_to_wav_bytes(audio), mime_type="audio/wav"),
            types.Part.from_text(text="Transcribe."),
        ])]
        resp = self._cloud.generate(contents, system=self._cloud_prompt, temperature=0.0)
        return _clean(resp.text)

    def _transcribe_groq(self, audio: np.ndarray) -> str | None:
        return _clean(self._groq.transcribe(_to_wav_bytes(audio), prompt=self._groq_prompt))

    def _transcribe_local(self, audio: np.ndarray) -> str | None:
        segments, _info = self.model.transcribe(
            audio, beam_size=self.beam_size, language=self.language, vad_filter=True,
            condition_on_previous_text=False, initial_prompt=self.initial_prompt,
            # temperature 0 disables whisper's retry-at-higher-temperature loop, which took
            # ~4 s on Hindi/Hinglish speech; timestamps aren't needed for commands.
            temperature=0.0, without_timestamps=True)
        texts = [s.text.strip() for s in segments if s.no_speech_prob <= self.no_speech_threshold and s.text.strip()]
        return _clean(" ".join(texts))

    # ── public ────────────────────────────────

    def warm_up(self) -> None:
        """Run the local model once so the offline fallback has no first-call delay."""
        self._transcribe_local(np.zeros(16000, np.float32))

    def transcribe(self, audio: np.ndarray | None) -> str | None:
        if audio is None or len(audio) == 0:
            return None
        audio = audio.astype(np.float32, copy=False)
        if float(np.sqrt(np.mean(audio ** 2))) < _SILENCE_RMS:
            return None

        if self._groq is not None and time.time() >= self._groq_off_until:
            t0 = time.perf_counter()
            try:
                text = self._transcribe_groq(audio)
                self.last_engine = "groq"
                log.debug("Groq STT %.2fs: %r", time.perf_counter() - t0, text)
                return text
            except Exception as e:  # noqa: BLE001 - offline, quota, timeout
                self._groq_off_until = time.time() + 60
                if _is_network_error(e):
                    # The connection itself is down or crawling: Gemini sits behind the same network, and
                    # trying it too left Jarvis stuck on "transcribing" for ~40 s. Go straight to local Whisper.
                    self._cloud_off_until = time.time() + 60
                    log.warning("Groq STT network failure (%s) - local Whisper for 60s", str(e)[:120])
                else:
                    log.warning("Groq STT failed (%s) - skipping it for 60s", str(e)[:160])

        if self._cloud is not None and time.time() >= self._cloud_off_until:
            t0 = time.perf_counter()
            try:
                text = self._transcribe_cloud(audio)
                self.last_engine = f"cloud:{self._cloud.last_model_used}"
                log.debug("Cloud STT %.2fs: %r", time.perf_counter() - t0, text)
                return text
            except Exception as e:  # noqa: BLE001 - offline, quota, timeout
                # Back off so every command doesn't pay the timeout while the network is down.
                self._cloud_off_until = time.time() + 60
                log.warning("Cloud STT failed (%s) - using local Whisper for 60s", str(e)[:160])

        try:
            text = self._transcribe_local(audio)
            self.last_engine = "local"
            return text
        except Exception as e:
            log.error("Transcription error: %s", e)
            return None
