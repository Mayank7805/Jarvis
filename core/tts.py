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
        q: queue.Queue = queue.Queue()
        self._stop.clear()
        state = {"lang": lang}

        def producer() -> None:
            loop = asyncio.new_event_loop()
            first_sentence = True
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
                    # The first sentence starts playing after ~1 s of audio has streamed in,
                    # instead of after the whole sentence is synthesized (saves 0.3-0.8 s).
                    emitted = []

                    def emit(path, t=text, emitted=emitted):
                        # 2nd+ pieces of one sentence are "part"s, chained gaplessly by the player
                        q.put(("part" if emitted else "text", t, path))
                        emitted.append(path)
                    parts = self._synthesize_parts(loop, text, state["lang"], early_split=first_sentence, emit=emit)
                    if parts == 0:
                        q.put(("text", text, None))  # offline -> SAPI
                    first_sentence = False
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
                        self._play_chain(path, q)
                    else:
                        self._sapi_speak(text)
            finally:
                _duck(False)
                t.join(timeout=10)
        return " ".join(spoken)

    def to_file(self, text: str, lang: str = "en") -> str | None:
        """Synthesize text to one mp3 file (for a phone voice reply). None if edge-tts is unavailable."""
        import asyncio
        import tempfile
        try:
            import edge_tts
            fd, path = tempfile.mkstemp(suffix=".mp3", prefix="jarvis_reply_")
            os.close(fd)
            comm = edge_tts.Communicate(text, voice=self.voices.get(lang, self.voices["en"]), rate=self.rate,
                                        volume=self.volume)
            asyncio.run(comm.save(path))
            return path
        except Exception as e:  # noqa: BLE001
            log.warning("Voice reply synthesis failed: %s", e)
            return None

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
        """Whole sentence to one mp3 path, or None to signal 'use SAPI'."""
        paths: list[str] = []
        self._synthesize_parts(loop, text, lang, early_split=False, emit=paths.append)
        return paths[0] if paths else None

    BYTES_PER_SECOND = 6000   # edge-tts default: 24 kHz, 48 kbit/s mono mp3
    EARLY_SPLIT_BYTES = 6000  # start playing after ~1 s of audio has arrived

    def _synthesize_parts(self, loop, text: str, lang: str, early_split: bool, emit) -> int:
        """Stream edge-tts audio. Emits mp3 file paths as they are ready (2 parts when
        early_split, split on an MP3 frame boundary). Returns the number of parts emitted."""
        if time.monotonic() < self._edge_ok_until:
            return 0
        import edge_tts
        voice = self.voices.get(lang, self.voices["en"])
        emitted = 0
        buf = bytearray()

        def flush(data: bytes) -> None:
            nonlocal emitted
            fd, path = tempfile.mkstemp(suffix=".mp3", prefix="jarvis_tts_")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            emit(path)
            emitted += 1

        async def run() -> None:
            nonlocal buf
            comm = edge_tts.Communicate(text, voice=voice, rate=self.rate, volume=self.volume,
                                        boundary="WordBoundary")
            split_done = not early_split
            words: list[tuple[float, float]] = []  # (start_s, end_s) from edge-tts word timings
            async for chunk in comm.stream():
                if chunk.get("type") == "WordBoundary":
                    start = chunk["offset"] / 1e7
                    words.append((start, start + chunk["duration"] / 1e7))
                    continue
                if chunk.get("type") != "audio":
                    continue
                buf += chunk["data"]
                if not split_done and len(buf) >= self.EARLY_SPLIT_BYTES:
                    # cut in the silence between two words so the hand-over is inaudible
                    gaps = [(b[0] - a[1], (a[1] + b[0]) / 2 * self.BYTES_PER_SECOND) for a, b in zip(words, words[1:])]
                    gaps = [(w, pos) for w, pos in gaps if 2500 <= pos <= len(buf) - 600]
                    pauses = [pos for w, pos in gaps if w >= 0.06]   # a real pause (comma etc.)
                    target = int(pauses[-1] if pauses else gaps[-1][1] if gaps else self.EARLY_SPLIT_BYTES - 1500)
                    cut = _frame_boundary(buf, target)
                    if cut:
                        flush(bytes(buf[:cut]))
                        buf = buf[cut:]
                        split_done = True
            if buf:
                flush(bytes(buf))

        try:
            loop.run_until_complete(asyncio.wait_for(run(), timeout=10))
        except Exception as e:
            if emitted == 0:
                log.warning("edge-tts failed (%s) — using offline SAPI voice", e)
                self._edge_ok_until = time.monotonic() + 60
            else:
                log.warning("edge-tts stream interrupted: %s", e)
        return emitted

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

    def _play_chain(self, path: str, q: queue.Queue) -> None:
        """Play `path`; if the next queued item is another audio part, hand it to SDL's
        music queue so the two parts play back-to-back without a Python-side gap."""
        if not self._ensure_mixer():
            self._cleanup(path)
            return
        import pygame
        files = [path]
        try:
            pygame.mixer.music.load(path)
            pygame.mixer.music.play()
            chained = False
            while pygame.mixer.music.get_busy() and not self._stop.is_set():
                if not chained:
                    with q.mutex:
                        nxt = q.queue[0] if q.queue else None
                    if nxt is not None and nxt[0] == "part" and nxt[2]:
                        q.get_nowait()
                        pygame.mixer.music.queue(nxt[2])
                        files.append(nxt[2])
                        chained = True
                time.sleep(0.01)
            if self._stop.is_set():
                pygame.mixer.music.stop()
            pygame.mixer.music.unload()
        except Exception as e:
            log.warning("Playback error: %s", e)
            self._mixer_ready = False
        finally:
            for f in files:
                self._cleanup(f)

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


def _frame_boundary(data: bytearray, start: int) -> int | None:
    """Index of an MPEG audio frame header at/after `start` that is followed by another
    header one frame later (so a cut there leaves both halves decodable)."""
    for i in range(max(0, start), len(data) - 4):
        if data[i] == 0xFF and (data[i + 1] & 0xE0) == 0xE0:
            size = _frame_size(data[i:i + 4])
            if size and i + size + 1 < len(data) and data[i + size] == 0xFF and (data[i + size + 1] & 0xE0) == 0xE0:
                return i
    return None


def _frame_size(h: bytes) -> int | None:
    version_bits = (h[1] >> 3) & 0x3   # 3 = MPEG1, 2 = MPEG2, 0 = MPEG2.5
    layer_bits = (h[1] >> 1) & 0x3     # 1 = Layer III
    br_idx, sr_idx, pad = (h[2] >> 4) & 0xF, (h[2] >> 2) & 0x3, (h[2] >> 1) & 0x1
    if layer_bits != 1 or br_idx in (0, 15) or sr_idx == 3 or version_bits == 1:
        return None
    if version_bits == 3:
        bitrate = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320][br_idx] * 1000
        sr = [44100, 48000, 32000][sr_idx]
        return 144 * bitrate // sr + pad
    bitrate = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160][br_idx] * 1000
    sr = [22050, 24000, 16000][sr_idx] // (1 if version_bits == 2 else 2)
    return 72 * bitrate // sr + pad
