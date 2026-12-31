"""
core/stt.py — Speech-to-text.

Engines (stt.engine in config):
  "groq" (default)  — Groq's hosted Whisper large-v3 (~1 s, large free quota) with the language fixed
                      to English: English stays English and Hindi/Hinglish comes out in Roman
                      script. Auto-detect mistook Hinglish for Norwegian or Estonian. Results that
                      look invented (low confidence, or the prompt read back on noise) are dropped.
                      Falls back to Gemini, then local Whisper.
  "cloud"           — Gemini transcribes the clip with a Hinglish-aware prompt (English stays
                      English, Hindi is written in Roman script). Much more accurate than a
                      small local model on Indian-accented English and mixed Hindi/English.
                      Falls back to local Whisper if Gemini is offline, out of quota or slow.
  "local"           — faster-whisper only (CPU, int8). Fully offline.

The local model is always loaded so the fallback is instant.
"""

from __future__ import annotations

import difflib
import io
import logging
import re
import threading
import time
import wave

import numpy as np

from core.answers import read_answer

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

# Groq Whisper confidence (mean token log-probability, weighted by segment length). Measured with the
# full prompt on 30 Hindi / Hinglish / Indian-English commands (clean, noisy, quiet): real speech
# scored -0.11 to -0.47; text invented on room noise ("Thank you for watching.") -0.6 to -0.67.
_MIN_LOGPROB = -0.8           # below this the transcript is treated as a guess and dropped
_SHORT_MIN_LOGPROB = -0.55    # stricter for 1-6 word results ("I'm sure it's all about it.")
_MAX_COMPRESSION = 2.4        # higher = repetition loop ("the the the ...")

# While Jarvis waits for a yes/no (or the security code) a one-word reply is expected. Whisper scores
# single words low ("Yes!" -0.69, "Yes." -0.82 in the 07 Dec log), so in that state a short reply made of
# answer words or digits is kept down to this confidence instead of being dropped as noise.
_ANSWER_MIN_LOGPROB = -1.6
_ANSWER_PROMPT = "Yes. No. Haan. Nahi. Send it. Do it. Cancel. Okay. 4 7 1 9."
_ANSWER_WORDS = re.compile(
    r"^(?:(?:jarvis|yes|yeah|yep|yup|sure|ok|okay|confirm(?:ed)?|do|it|go|ahead|proceed|send|please|haan|han|haa|ha|"
    r"ji|kar|karo|kardo|bilkul|theek|thik|hai|affirmative|no|nope|nah|cancel|stop|don't|dont|not|abort|never|mind|"
    r"nahi|nahin|mat|rehne|ruko|na|zero|one|two|three|four|five|six|seven|eight|nine|ek|do|teen|char|paanch|chhe|"
    r"saat|aath|nau|shunya|\d+)\s*)+$")


def is_answer(text: str) -> bool:
    """A short yes / no / code reply ("Yes!", "haan ji", "send it", "4 7 1 9")."""
    t = re.sub(r"[^\w' ]", " ", (text or "").lower()).split()
    return 0 < len(t) <= 6 and bool(_ANSWER_WORDS.match(" ".join(t)))


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _echoes_prompt(text: str, prompt: str = _GROQ_PROMPT) -> bool:
    """On noise Whisper sometimes reads its prompt back. One prompt-like sentence can be a real
    command, even two ("Notepad kholo aur aaj ka weather kaisa hai?"); three or more never is. Only the example
    sentences count, not the vocabulary list ("stop loss, take profit" is a real command)."""
    phrases = [_norm(p) for p in re.split(r"[.?!]", prompt) if len(_norm(p).split()) >= 3]
    t = _norm(text)
    return sum(1 for ph in phrases if ph and ph in t) >= 3


def _confidence(segments: list[dict]) -> float | None:
    scored = [(len(s.get("text") or "") or 1, s["avg_logprob"]) for s in segments
              if isinstance(s.get("avg_logprob"), (int, float))]
    if not scored:
        return None
    return sum(w * lp for w, lp in scored) / sum(w for w, _ in scored)


def _accept_groq(result: dict, expect_answer: bool = False) -> tuple[str | None, float | None, str]:
    """(text or None, confidence, reason it was dropped)."""
    text = _clean(result.get("text"))
    segments = result.get("segments") or []
    conf = _confidence(segments)
    if text is None:
        return None, conf, "empty"
    if expect_answer and read_answer(text) == "no":
        return text, conf, ""                       # a no or a stop always counts, however badly it was heard
    if expect_answer and is_answer(text) and (conf is None or conf >= _ANSWER_MIN_LOGPROB):
        return text, conf, ""
    if _echoes_prompt(text):
        return None, conf, "prompt echo"
    if any((s.get("compression_ratio") or 0) > _MAX_COMPRESSION for s in segments):
        return None, conf, "repetition"
    if conf is not None:
        if conf < _MIN_LOGPROB:
            return None, conf, "low confidence"
        if conf < _SHORT_MIN_LOGPROB and len(text.split()) <= 6:
            return None, conf, "low confidence (short)"
    return text, conf, ""


_FILLER = {"jarvis", "the", "a", "an", "to", "is", "it", "of", "and", "please", "hey", "ok", "okay"}


def _agrees(second: str, guess: str) -> bool:
    """Gemini's reading of a clip Whisper was unsure about is used only if it sounds like Whisper's guess
    ("Pair the TV." for "Pay as a TV."). On a noise-only test clip Gemini once invented "paisa kitna hai?";
    acting on an unrelated invented command is worse than asking again."""
    a, b = _norm(second), _norm(guess)
    if not a or not b:
        return False
    words_a, words_b = set(a.split()) - _FILLER, set(b.split()) - _FILLER
    if words_a & words_b:
        return True
    strip = lambda t: " ".join(w for w in t.split() if w != "jarvis")  # noqa: E731
    return difflib.SequenceMatcher(None, strip(a), strip(b)).ratio() >= 0.6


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
    redact = False                         # the user is saying the security code: don't log the words
    expect_answer = False                  # Jarvis asked yes/no (or for the code): keep short answers
    last_confidence: float | None = None   # Groq's confidence for the latest transcript (None = n/a)
    # True when the latest clip had speech that could not be made out (dropped as a guess), as opposed to
    # silence or noise. The assistant then says it didn't catch that instead of silently listening again.
    last_unclear = False

    def __init__(self, model_size: str = "tiny.en", device: str = "cpu", compute_type: str = "int8",
                 beam_size: int = 1, no_speech_threshold: float = 0.6, language: str | None = None,
                 initial_prompt: str | None = None, cpu_threads: int = 8,
                 engine: str = "cloud", cloud_models: list[str] | None = None,
                 cloud_timeout_s: float = 10.0, vocabulary: str | None = None,
                 groq_model: str = "whisper-large-v3", groq_language: str | None = "en") -> None:
        self.beam_size = beam_size
        self.no_speech_threshold = no_speech_threshold
        self.language = "en" if model_size.endswith(".en") else language
        self.initial_prompt = initial_prompt
        self.engine = engine
        self.last_engine: str | None = None
        # Local Whisper is the last fallback, and importing it takes 20-50 s (ctranslate2 pulls in
        # transformers). With a cloud engine it loads in the background after startup.
        self._model = None
        self._model_ready = threading.Event()
        self._model_error: Exception | None = None
        self._model_args = (model_size, device, compute_type, cpu_threads)
        if engine in ("cloud", "groq"):
            threading.Thread(target=self._load_local, kwargs={"warm": True}, name="whisper-load", daemon=True).start()
        else:
            self._load_local()
            if self._model_error:
                raise self._model_error

        self._groq = None
        self._groq_off_until = 0.0
        self._groq_prompt = _GROQ_PROMPT + (f" {vocabulary}." if vocabulary else "")
        self.groq_model = groq_model
        self.groq_language = groq_language
        if engine == "groq":
            from core.services import services
            self._groq = services.get_groq()
            if self._groq is not None:
                log.info("STT: Groq %s (language=%s), then Gemini, then local Whisper", groq_model, groq_language or "auto")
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

    def _second_opinion(self, audio: np.ndarray) -> str | None:
        if self._cloud is None or time.time() < self._cloud_off_until:
            return None
        t0 = time.perf_counter()
        try:
            text = self._transcribe_cloud(audio)
        except Exception as e:  # noqa: BLE001 - offline, quota, timeout
            self._cloud_off_until = time.time() + 60
            log.warning("Gemini second opinion failed (%s)", str(e)[:160])
            return None
        if text and _echoes_prompt(text, self._cloud_prompt):
            text = None
        if text:
            self.last_engine = f"cloud:{self._cloud.last_model_used}"
        log.info("Gemini second opinion %.2fs: %r", time.perf_counter() - t0, "[security code]" if self.redact else text)
        return text

    def _transcribe_groq(self, audio: np.ndarray) -> str | None:
        prompt = _ANSWER_PROMPT if self.expect_answer else self._groq_prompt
        result = self._groq.transcribe(_to_wav_bytes(audio), prompt=prompt, model=self.groq_model,
                                       language=self.groq_language, verbose=True)
        text, conf, why = _accept_groq(result, expect_answer=self.expect_answer)
        self.last_confidence = conf
        self._groq_dropped = why.startswith("low confidence")
        self._groq_guess = result.get("text") or ""
        if why and why != "empty":
            log.info("STT dropped %r (%s, confidence %s)",
                     "[security code]" if self.redact else (result.get("text") or "")[:80], why,
                     "n/a" if conf is None else f"{conf:.2f}")
        return text

    def _load_local(self, warm: bool = False) -> None:
        model_size, device, compute_type, cpu_threads = self._model_args
        t0 = time.perf_counter()
        try:
            from faster_whisper import WhisperModel
            log.info("Loading Whisper '%s' (%s/%s)...", model_size, device, compute_type)
            self._model = WhisperModel(model_size, device=device, compute_type=compute_type, cpu_threads=cpu_threads)
            if warm:
                self._run_local(np.zeros(16000, np.float32))
            log.info("Local Whisper ready in %.1fs (offline fallback)", time.perf_counter() - t0)
        except Exception as e:  # noqa: BLE001 - missing package, bad model files
            self._model_error = e
            log.error("Local Whisper unavailable: %s", e)
        finally:
            self._model_ready.set()

    @property
    def model(self):
        """The local Whisper model, waiting for the background load if it's still running."""
        if not self._model_ready.wait(timeout=120) or self._model is None:
            raise RuntimeError(f"local Whisper not available ({self._model_error or 'still loading'})")
        return self._model

    def _transcribe_local(self, audio: np.ndarray) -> str | None:
        return self._run_local(audio)

    def _run_local(self, audio: np.ndarray) -> str | None:
        model = self._model if self._model is not None else self.model
        segments, _info = model.transcribe(
            audio, beam_size=self.beam_size, language=self.language, vad_filter=True,
            condition_on_previous_text=False, initial_prompt=self.initial_prompt,
            # temperature 0 disables whisper's retry-at-higher-temperature loop, which took
            # ~4 s on Hindi/Hinglish speech; timestamps aren't needed for commands.
            temperature=0.0, without_timestamps=True)
        segments = list(segments)
        self.last_confidence = _confidence([{"text": s.text, "avg_logprob": getattr(s, "avg_logprob", None)} for s in segments])
        texts = [s.text.strip() for s in segments if s.no_speech_prob <= self.no_speech_threshold and s.text.strip()]
        return _clean(" ".join(texts))

    # ── public ────────────────────────────────

    def warm_up(self) -> None:
        """Run the local model once so the offline fallback has no first-call delay (with a cloud engine the
        background loader already does this)."""
        if self.engine not in ("cloud", "groq"):
            self._transcribe_local(np.zeros(16000, np.float32))

    def transcribe(self, audio: np.ndarray | None) -> str | None:
        if audio is None or len(audio) == 0:
            return None
        self.last_unclear, self.last_confidence = False, None
        audio = audio.astype(np.float32, copy=False)
        if float(np.sqrt(np.mean(audio ** 2))) < _SILENCE_RMS:
            return None

        if self._groq is not None and time.time() >= self._groq_off_until:
            t0 = time.perf_counter()
            try:
                self._groq_dropped = False
                text = self._transcribe_groq(audio)
                self.last_engine = "groq"
                log.info("Groq STT %.2fs, confidence %s: %r", time.perf_counter() - t0,
                         "n/a" if self.last_confidence is None else f"{self.last_confidence:.2f}",
                         "[security code]" if self.redact else text)
                if text or not self._groq_dropped:
                    # "Okay." is dropped as a typical invention on noise, but it is not nothing: ask again
                    self.last_unclear = not text and self.expect_answer and _norm(self._groq_guess) in ("okay", "ok")
                    return text
                # Speech Whisper could only guess at (a quiet or distant voice: "pair the TV" came out as
                # "Pay as a TV" on 24 Dec). Gemini listens to the same clip before the command is given up.
                text = self._second_opinion(audio)
                if text and _agrees(text, self._groq_guess):
                    return text
                if text:
                    log.info("Second opinion %r ignored: it does not match what Whisper heard",
                             "[security code]" if self.redact else text)
                self.last_unclear = True
                return None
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
                log.debug("Cloud STT %.2fs: %r", time.perf_counter() - t0, "[security code]" if self.redact else text)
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
