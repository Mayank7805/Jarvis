"""
core/tts.py — Text-to-speech.

Primary: edge-tts neural voices (online). Fallback: Windows SAPI via pywin32
(offline, already installed). Voice is chosen per language (en / hi / hinglish).

All playback runs inside `audio_state.speaking()` so the mic ignores it, and
under `audio_state.speech_lock` so replies, alerts and timers never overlap.
Music is ducked while speaking via `duck_hooks`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import tempfile
import threading
import time
from typing import Callable, Iterable

from core.audio_state import audio_state
from core.text import clean_for_speech, detect_language

log = logging.getLogger(__name__)

# Music player registers fn(ducked: bool) here.
duck_hooks: list[Callable[[bool], None]] = []


def _duck(on: bool) -> None:
    for hook in list(duck_hooks):
        try:
            hook(on)
        except Exception as e:
            log.debug("duck hook failed: %s", e)


class TTS:
    def __init__(self, voice: str = "en-US-GuyNeural", rate: str = "+0%", volume: str = "+0%",
                 voice_hindi: str = "hi-IN-MadhurNeural", voice_hinglish: str = "en-IN-PrabhatNeural") -> None:
        self.voices = {"en": voice, "hi": voice_hindi, "hinglish": voice_hinglish}
        self.rate = rate
        self.volume = volume
        self._stop = threading.Event()
        self._mixer_ready = False
        self._edge_ok_until = 0.0  # after an edge failure, skip straight to SAPI for a while

    # ── public ────────────────────────────────

    @property
    def is_speaking(self) -> bool:
        return audio_state.is_speaking

    def stop(self) -> None:
        self._stop.set()

    def speak(self, text: str, lang: str | None = None) -> None:
        self.speak_stream([text], lang=lang)

    def speak_stream(self, sentences: Iterable[str], lang: str | None = None,
                     on_first_audio: Callable[[], None] | None = None) -> str:
        """Synthesize sentences in a producer thread while playing the previous one.
        Returns the full spoken text."""
        spoken: list[str] = []
        q: queue.Queue = queue.Queue(maxsize=3)
        self._stop.clear()
        state = {"lang": lang}

        def producer() -> None:
            loop = asyncio.new_event_loop()
            try:
                for raw in sentences:
                    if self._stop.is_set():
                        break
                    text = clean_for_speech(raw or "")
                    if not text:
                        continue
                    spoken.append(text)
                    if state["lang"] is None:
                        state["lang"] = detect_language(text)
                    q.put(("text", text, self._synthesize(loop, text, state["lang"])))
            except Exception as e:
                log.error("TTS producer failed: %s", e)
            finally:
                loop.close()
                q.put(None)

        with audio_state.speech_lock, audio_state.speaking():
            _duck(True)
            t = threading.Thread(target=producer, name="tts-producer", daemon=True)
            t.start()
            first = True
            try:
                while True:
                    item = q.get()
                    if item is None:
                        break
                    _, text, path = item
                    if self._stop.is_set():
                        self._cleanup(path)
                        continue
                    if first and on_first_audio:
                        on_first_audio()
                    first = False
                    if path:
                        self._play_file(path)
                        self._cleanup(path)
                    else:
                        self._sapi_speak(text)
            finally:
                _duck(False)
                t.join(timeout=10)
        return " ".join(spoken)

    def warm_up(self) -> None:
        """Open the edge-tts connection path once so the first reply is faster."""
        loop = asyncio.new_event_loop()
        try:
            path = self._synthesize(loop, "Ready.", "en")
            self._cleanup(path)
            self._ensure_mixer()
        finally:
            loop.close()

    # ── internals ─────────────────────────────

    def _synthesize(self, loop, text: str, lang: str) -> str | None:
        """Return an mp3 path from edge-tts, or None to signal 'use SAPI'."""
        if time.monotonic() < self._edge_ok_until:
            return None
        fd, path = tempfile.mkstemp(suffix=".mp3", prefix="jarvis_tts_")
        os.close(fd)
        try:
            import edge_tts
            voice = self.voices.get(lang, self.voices["en"])
            comm = edge_tts.Communicate(text, voice=voice, rate=self.rate, volume=self.volume)
            loop.run_until_complete(asyncio.wait_for(comm.save(path), timeout=8))
            if os.path.getsize(path) == 0:
                raise RuntimeError("empty audio")
            return path
        except Exception as e:
            log.warning("edge-tts failed (%s) — using offline SAPI voice", e)
            self._edge_ok_until = time.monotonic() + 60
            self._cleanup(path)
            return None

    def _ensure_mixer(self) -> bool:
        if self._mixer_ready:
            return True
        try:
            os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
            import pygame
            if not pygame.mixer.get_init():
                pygame.mixer.init(frequency=24000, size=-16, channels=1, buffer=1024)
            self._mixer_ready = True
        except Exception as e:
            log.error("Audio output init failed: %s", e)
        return self._mixer_ready

    def _play_file(self, path: str) -> None:
        if not self._ensure_mixer():
            return
        import pygame
        for attempt in range(2):
            try:
                pygame.mixer.music.load(path)
                pygame.mixer.music.play()
                while pygame.mixer.music.get_busy() and not self._stop.is_set():
                    time.sleep(0.02)
                if self._stop.is_set():
                    pygame.mixer.music.stop()
                pygame.mixer.music.unload()
                return
            except Exception as e:
                log.warning("Playback error (attempt %d): %s", attempt + 1, e)
                self._mixer_ready = False
                try:
                    pygame.mixer.quit()
                except Exception:
                    pass
                if not self._ensure_mixer():
                    return

    @staticmethod
    def _sapi_speak(text: str) -> None:
        try:
            import pythoncom
            import win32com.client
            pythoncom.CoInitialize()
            try:
                win32com.client.Dispatch("SAPI.SpVoice").Speak(text)
            finally:
                pythoncom.CoUninitialize()
        except Exception as e:
            log.error("Offline TTS failed too: %s", e)

    @staticmethod
    def _cleanup(path: str | None) -> None:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass
