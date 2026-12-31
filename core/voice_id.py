"""
core/voice_id.py — Is it the owner speaking? Speaker verification for the risky actions (trades, unlocking
doors / gates) so a guest, the TV or a video can't approve them.

Model: microsoft/wavlm-base-plus-sv (WavLM x-vector, ~380 MB, CPU, ~0.5 s per utterance), through
transformers + torch. It loads in the background after startup, and only once a voiceprint exists.

  enroll:   venv\\Scripts\\python -m core.voice_id --enroll     read 5 sentences aloud (~30 s)
  test:     venv\\Scripts\\python -m core.voice_id --test       say something, see the score
  remove:   venv\\Scripts\\python -m core.voice_id --remove

The voiceprint (data/voice_id.npz) holds only embeddings, never audio. Voice ID is a second lock, not a
replacement for the code: tested with synthetic voices, one other male voice scored as high as the owner, so
the security code (core/security.py) is always required, and when the voice is clearly someone else's even
the right code is refused (an overheard code is then useless to them).
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

MODEL = "microsoft/wavlm-base-plus-sv"
PATH = Path(__file__).resolve().parent.parent / "data" / "voice_id.npz"
SR = 16000
THRESHOLD = 0.86          # cosine similarity; the model card's suggested same-speaker cut-off
REJECT = 0.75             # below this, with enough speech, it is clearly someone else
MIN_SPEECH_S = 1.2        # less voiced speech than this (a bare "yes") can't be judged either way

_PHRASES = (
    "Jarvis, what's the weather like in Delhi this evening?",
    "Please place a buy order on bitcoin with a small size.",
    "Open the front door and turn on the living room lights.",
    "Read me the latest news about the stock market today.",
    "Yes, go ahead. That's correct, I confirm it.",
)


class VoiceID:
    def __init__(self) -> None:
        self._model = None
        self._fe = None
        self._ready = threading.Event()
        self._loading = False
        self._error: Exception | None = None
        self._lock = threading.Lock()
        self._print: np.ndarray | None = None

    # ── model ─────────────────────────────────

    @staticmethod
    def enrolled() -> bool:
        return PATH.exists()

    def start_loading(self) -> None:
        """Load the model on a background thread (no-op when not enrolled or already loading)."""
        with self._lock:
            if self._loading or not self.enrolled():
                return
            self._loading = True
        threading.Thread(target=self._load, name="voice-id-load", daemon=True).start()

    def _load(self) -> None:
        t0 = time.perf_counter()
        try:
            import torch
            from transformers import AutoFeatureExtractor, WavLMForXVector
            torch.set_num_threads(max(1, min(4, torch.get_num_threads())))
            self._fe = AutoFeatureExtractor.from_pretrained(MODEL)
            self._model = WavLMForXVector.from_pretrained(MODEL).eval()
            log.info("Voice ID ready in %.1fs", time.perf_counter() - t0)
        except Exception as e:  # noqa: BLE001 - missing packages / offline first download
            self._error = e
            log.error("Voice ID unavailable: %s", e)
        finally:
            self._ready.set()

    def _ensure(self, wait_s: float) -> bool:
        if not self._loading:
            self._loading = True
            self._load()
        return self._ready.wait(wait_s) and self._model is not None

    def embed(self, audio: np.ndarray) -> np.ndarray:
        import torch
        audio = np.asarray(audio, np.float32).reshape(-1)
        with torch.inference_mode():
            e = self._model(**self._fe(audio, sampling_rate=SR, return_tensors="pt")).embeddings[0].numpy()
        return e / (np.linalg.norm(e) or 1.0)

    # ── verify ────────────────────────────────

    def voiceprint(self) -> np.ndarray | None:
        if self._print is None and self.enrolled():
            self._print = np.load(PATH)["mean"]
        return self._print

    def verify(self, audio: np.ndarray | None, wait_s: float = 20.0) -> tuple[bool | None, float]:
        """(True / False, score), or (None, 0) when it can't tell: not enrolled, no audio, model not ready,
        or too little speech. True = sounds like the owner; False = clearly someone else."""
        if audio is None or not self.enrolled() or len(audio) < SR * 0.4:
            return None, 0.0
        if not self._ensure(wait_s):
            return None, 0.0
        voiced = trim_silence(audio)
        try:
            score = float(np.dot(self.embed(voiced), self.voiceprint()))
        except Exception as e:  # noqa: BLE001
            log.warning("Voice check failed: %s", e)
            return None, 0.0
        seconds = len(voiced) / SR
        ok = True if score >= THRESHOLD else False if (score < REJECT and seconds >= MIN_SPEECH_S) else None
        log.info("Voice ID: %s (score %.2f, %.1fs of speech)",
                 {True: "owner", False: "NOT the owner", None: "unsure"}[ok], score, seconds)
        return ok, score


def trim_silence(audio: np.ndarray, frame: int = 400) -> np.ndarray:
    """Drop quiet frames so silence doesn't dilute the voiceprint comparison."""
    audio = np.asarray(audio, np.float32).reshape(-1)
    n = len(audio) // frame
    if n < 3:
        return audio
    frames = audio[: n * frame].reshape(n, frame)
    energy = np.sqrt((frames ** 2).mean(axis=1))
    keep = energy >= max(0.25 * np.median(energy[energy > 0]) if (energy > 0).any() else 0, 1e-4)
    voiced = frames[keep].reshape(-1)
    return voiced if len(voiced) >= SR * 0.4 else audio


_shared: VoiceID | None = None


def get() -> VoiceID:
    global _shared
    if _shared is None:
        _shared = VoiceID()
    return _shared


# ── command line: enroll / test / remove ─────────────────────────────────

def _record(seconds: float) -> np.ndarray:
    import sounddevice as sd
    audio = sd.rec(int(seconds * SR), samplerate=SR, channels=1, dtype="float32")
    sd.wait()
    return audio.reshape(-1)


def _cli() -> None:
    import argparse
    p = argparse.ArgumentParser(description="Jarvis voice ID (owner verification for risky actions)")
    p.add_argument("--enroll", action="store_true")
    p.add_argument("--test", action="store_true")
    p.add_argument("--remove", action="store_true")
    a = p.parse_args()
    if a.remove:
        PATH.unlink(missing_ok=True)
        print("Voiceprint removed. Risky actions now need the security code.")
        return
    v = get()
    print("Loading the voice model (the first time downloads ~380 MB)...")
    v._ensure(600)
    if v._model is None:
        raise SystemExit(f"Voice model unavailable: {v._error}")
    if a.enroll:
        print("\nRead each sentence in your normal voice, about where you usually sit. 5 seconds each.\n")
        embs = []
        for i, phrase in enumerate(_PHRASES, 1):
            input(f"[{i}/5] Press Enter, then say:  \"{phrase}\" ")
            audio = _record(5.0)
            if float(np.sqrt(np.mean(audio ** 2))) < 0.003:
                print("   That was nearly silent: check the microphone and run --enroll again.")
                return
            embs.append(v.embed(trim_silence(audio)))
            print("   got it")
        embs = np.array(embs)
        mean = embs.mean(axis=0)
        mean /= np.linalg.norm(mean)
        self_scores = embs @ mean
        PATH.parent.mkdir(parents=True, exist_ok=True)
        np.savez(PATH, mean=mean, clips=embs)
        print(f"\nVoiceprint saved. Your clips match it at {self_scores.min():.2f}-{self_scores.max():.2f} "
              f"(threshold {THRESHOLD}).")
        if self_scores.min() < THRESHOLD + 0.03:
            print("Some clips were close to the threshold: enrolling again in a quieter moment may help.")
        print("Restart Jarvis. Trades and unlocking need your code AND a voice that isn't clearly someone else's.")
    elif a.test:
        if not v.enrolled():
            raise SystemExit("Not enrolled yet: run with --enroll first.")
        input("Press Enter, then say anything for 4 seconds... ")
        ok, score = v.verify(_record(4.0))
        print(f"Score {score:.2f} (threshold {THRESHOLD}): {'that is you' if ok else 'NOT matched'}")
    else:
        print("Voiceprint:", "enrolled" if v.enrolled() else "not enrolled (run --enroll)")


if __name__ == "__main__":
    _cli()
