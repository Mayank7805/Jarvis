"""
core/tts.py — Text-to-speech.

English sentences use tts.voice; sentences with Hindi (Devanagari) use tts.hindi_voice.
Primary: edge-tts neural voice (online). Fallback: a female Windows offline voice
(Microsoft Heera, en-IN) via SAPI, which gets Devanagari rewritten in Roman script.

Everything spoken is an Utterance with its own stop and pause flags, and takes the speaker through
core/speech.py, so replies, alerts and timers never overlap and one can't un-stop another. While
something plays, `audio_state` marks Jarvis as speaking so the listeners ignore it.
Music is ducked while speaking via `duck_hooks`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import re
import tempfile
import threading
import time
from collections import OrderedDict
from typing import Callable, Iterable

from core.audio_state import audio_state
from core.state import state_machine
from core.speech import REPLY, speech_queue
from core.text import clean_for_speech, has_devanagari, romanize_hindi

log = logging.getLogger(__name__)

# Music player registers fn(ducked: bool) here.
duck_hooks: list[Callable[[bool], None]] = []


def _duck(on: bool) -> None:
    for hook in list(duck_hooks):
        try:
            hook(on)
        except Exception as e:
            log.debug("duck hook failed: %s", e)


GAP_S = 0.4     # a pause between sentences longer than this frees the speaker and the mic


class Utterance:
    """One thing being said, from the first word waiting to the last one played."""

    def __init__(self, priority: int = REPLY, turn=None) -> None:
        self.priority = priority
        self.turn = turn
        self.stop = threading.Event()
        self.paused = threading.Event()     # barge-in: hold playback while checking if the user is talking

    @property
    def stopped(self) -> bool:
        return self.stop.is_set() or (self.turn is not None and self.turn.silenced)


class TTS:
    def __init__(self, voice: str = "en-US-AvaNeural", rate: str = "+0%", volume: str = "+0%",
                 offline_voice: str = "Heera", hindi_voice: str = "hi-IN-SwaraNeural") -> None:
        self.voice = voice
        self.hindi_voice = hindi_voice      # reads sentences with Hindi (Devanagari) in them
        self.offline_voice = offline_voice   # part of the Windows voice's name; "" = Windows default
        self.rate = rate
        self.volume = volume
        self._lock = threading.Lock()
        self._live: list[Utterance] = []    # being said or waiting to be said
        self._current = Utterance()         # the newest reply, or whatever is playing
        self._audible = threading.Event()   # set while the neural voice is actually coming out of the speaker
        self._mixer_ready = False
        self._ready: OrderedDict[tuple[str, str], bytes] = OrderedDict()   # short lines already voiced
        self._edge_ok_until = 0.0  # after an edge failure, skip straight to SAPI for a while

    # ── public ────────────────────────────────

    @property
    def is_speaking(self) -> bool:
        return audio_state.is_speaking

    @property
    def audible(self) -> bool:
        """True while the (pausable) neural voice is playing; False in gaps, when paused, or offline."""
        return self._audible.is_set()

    @property
    def paused(self) -> bool:
        return self._current.paused.is_set()

    @property
    def stopped(self) -> bool:
        """The current reply was stopped (talked over with "stop", Esc, the kill switch)."""
        return self._current.stopped

    def stop(self) -> None:
        """Silence what is playing and every reply still to come. Alerts waiting in the queue are kept."""
        with self._lock:
            for u in [self._current, *self._live]:
                if u is self._current or u.priority == REPLY:
                    u.stop.set()
                    u.paused.clear()

    def pause(self) -> None:
        """Hold the reply where it is (resume() continues it, stop() ends it)."""
        self._current.paused.set()

    def resume(self) -> None:
        self._current.paused.clear()

    def voice_for(self, text: str) -> tuple[str, str]:
        """(what to send, which voice): Hindi goes to the Hindi voice as written; with no Hindi voice
        it is turned into Roman script for the English one."""
        if has_devanagari(text):
            if self.hindi_voice:
                return text, self.hindi_voice
            return romanize_hindi(text), self.voice
        return text, self.voice

    def speak(self, text: str, lang: str | None = None, priority: int = REPLY, turn=None) -> None:
        self.speak_stream([text], lang=lang, priority=priority, turn=turn)

    def speak_stream(self, sentences: Iterable[str], lang: str | None = None,
                     on_first_audio: Callable[[], None] | None = None, priority: int = REPLY, turn=None) -> str:
        """Synthesize sentences in a producer thread while playing the previous one. Blocks until everything
        is said, or until it is stopped (then at once, even if the model is still working on the rest).
        Returns the full spoken text. `lang` is accepted for callers but no longer changes the voice."""
        spoken: list[str] = []
        q: queue.Queue = queue.Queue()
        u = Utterance(priority, turn)
        with self._lock:
            self._live.append(u)
            if priority == REPLY:
                self._current = u

        def producer() -> None:
            loop = asyncio.new_event_loop()
            first_sentence = True
            try:
                for raw in sentences:
                    if u.stopped:
                        break
                    text = clean_for_speech(raw or "")
                    if not _SPEAKABLE.search(text):   # "..." or a lone dash: edge-tts returns no audio for it
                        continue
                    spoken.append(text)
                    say, voice = self.voice_for(text)
                    # The first sentence starts playing after ~1 s of audio has streamed in,
                    # instead of after the whole sentence is synthesized (saves 0.3-0.8 s).
                    emitted = []

                    def emit(path, t=say, emitted=emitted):
                        if u.stopped:            # nobody will play it
                            self._cleanup(path)
                            return
                        # 2nd+ pieces of one sentence are "part"s, chained gaplessly by the player
                        q.put(("part" if emitted else "text", t, path))
                        emitted.append(path)
                    parts = self._synthesize_parts(loop, say, early_split=first_sentence, emit=emit, voice=voice)
                    if parts == 0:
                        q.put(("text", romanize_hindi(say), None))  # offline -> SAPI (English voice: Roman)
                    first_sentence = False
                close = getattr(sentences, "close", None)
                if u.stopped and close:
                    close()   # interrupted: end the reply's generator so its turn is saved as far as it got
            except Exception as e:
                log.error("TTS producer failed: %s", e)
            finally:
                loop.close()
                q.put(None)

        threading.Thread(target=producer, name="tts-producer", daemon=True).start()
        first, on_air, quiet_since = True, False, time.monotonic()
        try:
            while not u.stopped:
                try:
                    item = q.get(timeout=0.03)
                except queue.Empty:
                    # Waiting for the model or a tool: give the speaker and the mic back meanwhile
                    if on_air and time.monotonic() - quiet_since > GAP_S:
                        self._off_air()
                        on_air = False
                    continue
                if item is None:
                    if turn is not None:
                        turn.answered = True
                    break
                _, text, path = item
                if not on_air:
                    if not speech_queue.acquire(priority, lambda: u.stopped):
                        self._cleanup(path)
                        break
                    self._on_air(u)
                    on_air = True
                while u.paused.is_set() and not u.stopped:
                    time.sleep(0.01)
                if u.stopped:
                    self._cleanup(path)
                    break
                if first and on_first_audio:
                    on_first_audio()
                first = False
                if path:
                    self._play_chain(path, q, u)
                else:
                    self._sapi_speak(text, u)
                quiet_since = time.monotonic()
        finally:
            if on_air:
                self._off_air()
            with self._lock:
                self._live.remove(u)
            while True:                          # audio made but never played
                try:
                    item = q.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    self._cleanup(item[2])
        return " ".join(spoken)

    def _on_air(self, u: Utterance) -> None:
        self._current = u
        audio_state.begin_speaking()
        state_machine.voice_started()
        _duck(True)

    def _off_air(self) -> None:
        _duck(False)
        audio_state.end_speaking()
        state_machine.voice_ended()
        speech_queue.release()

    def to_file(self, text: str, lang: str = "en") -> str | None:  # noqa: ARG002 - same voice for every language
        """Synthesize text to one mp3 file (for a phone voice reply). None if edge-tts is unavailable."""
        import asyncio
        import tempfile
        try:
            import edge_tts
            fd, path = tempfile.mkstemp(suffix=".mp3", prefix="jarvis_reply_")
            os.close(fd)
            say, voice = self.voice_for(text)
            comm = edge_tts.Communicate(say, voice=voice, rate=self.rate, volume=self.volume)
            asyncio.run(comm.save(path))
            return path
        except Exception as e:  # noqa: BLE001
            log.warning("Voice reply synthesis failed: %s", e)
            return None

    def warm_up(self, line: str = "Ready.") -> None:
        """Open the edge-tts connection path once so the first reply is faster. `line` is kept, ready to play."""
        loop = asyncio.new_event_loop()
        try:
            path = self._synthesize(loop, line)
            self._cleanup(path)
            self._ensure_mixer()
        finally:
            loop.close()

    # ── internals ─────────────────────────────

    def _synthesize(self, loop, text: str) -> str | None:
        """Whole sentence to one mp3 path, or None to signal 'use SAPI'."""
        paths: list[str] = []
        self._synthesize_parts(loop, text, early_split=False, emit=paths.append)
        return paths[0] if paths else None

    BYTES_PER_SECOND = 6000   # edge-tts default: 24 kHz, 48 kbit/s mono mp3
    EARLY_SPLIT_BYTES = 6000  # start playing after ~1 s of audio has arrived
    SECOND_TRY_S = 1.8        # no audio by then: ask again alongside, and play whichever answers first
    KEEP_CHARS, KEEP_LINES = 60, 64   # short lines ("One moment, sir.") stay in memory and start at once

    async def _stream(self, text: str, voice: str):
        """edge-tts chunks. The service sometimes takes 5 s or fails for no reason, so a slow or failed first
        attempt gets one more beside it; the first to answer is used and the other dropped."""
        import edge_tts

        def attempt():
            gen = edge_tts.Communicate(text, voice=voice, rate=self.rate, volume=self.volume,
                                       boundary="WordBoundary").stream()
            task = asyncio.ensure_future(gen.__anext__())
            gens[task] = gen
            return task

        gens: dict = {}
        waiting = {attempt()}
        error: BaseException | None = None
        winner = None
        try:
            while winner is None:
                done, waiting = await asyncio.wait(waiting, timeout=self.SECOND_TRY_S if len(gens) == 1 else None,
                                                   return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.exception() is None:
                        winner = winner or task
                    else:
                        error = error or task.exception()
                if winner is None:
                    if len(gens) == 1:
                        waiting.add(attempt())
                    elif not waiting:
                        if isinstance(error, StopAsyncIteration):     # ended without a single chunk
                            return
                        raise error
            for task in waiting:
                task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)
            yield winner.result()
            async for chunk in gens[winner]:
                yield chunk
        finally:
            for task in gens:
                task.cancel()
            await asyncio.gather(*gens, return_exceptions=True)
            for gen in gens.values():
                close = getattr(gen, "aclose", None)
                if close:
                    await close()

    def _synthesize_parts(self, loop, text: str, early_split: bool, emit, voice: str | None = None) -> int:
        """Stream edge-tts audio. Emits mp3 file paths as they are ready (2 parts when
        early_split, split on an MP3 frame boundary). Returns the number of parts emitted."""
        if time.monotonic() < self._edge_ok_until:
            return 0
        voice = voice or self.voice
        emitted = 0
        buf = bytearray()
        whole = bytearray()
        keep = len(text) <= self.KEEP_CHARS

        def flush(data: bytes) -> None:
            nonlocal emitted
            fd, path = tempfile.mkstemp(suffix=".mp3", prefix="jarvis_tts_")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            emit(path)
            emitted += 1

        if keep and (voice, text) in self._ready:
            self._ready.move_to_end((voice, text))
            flush(self._ready[(voice, text)])
            return emitted

        async def run() -> None:
            nonlocal buf
            split_done = not early_split
            words: list[tuple[float, float]] = []  # (start_s, end_s) from edge-tts word timings
            async for chunk in self._stream(text, voice):
                if chunk.get("type") == "WordBoundary":
                    start = chunk["offset"] / 1e7
                    words.append((start, start + chunk["duration"] / 1e7))
                    continue
                if chunk.get("type") != "audio":
                    continue
                buf += chunk["data"]
                whole.extend(chunk["data"])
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
            if keep and whole:
                self._ready[(voice, text)] = bytes(whole)
                while len(self._ready) > self.KEEP_LINES:
                    self._ready.popitem(last=False)

        try:
            loop.run_until_complete(asyncio.wait_for(run(), timeout=10))
        except Exception as e:
            if emitted == 0 and type(e).__name__ == "NoAudioReceived":
                # The service is up but could not voice this text: only this sentence goes to the offline
                # voice. On 24 Dec one such sentence switched every reply to the offline voice for a minute.
                log.warning("edge-tts had no audio for %r — offline voice for this sentence only", text[:60])
            elif emitted == 0:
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

    def _play_chain(self, path: str, q: queue.Queue, u: Utterance) -> None:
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
            self._audible.set()
            chained = False
            held = False
            while not u.stopped:
                if u.paused.is_set():        # barge-in: freeze mid-word, keep the position
                    if not held:
                        pygame.mixer.music.pause()
                        self._audible.clear()
                        held = True
                    time.sleep(0.01)
                    continue
                if held:
                    pygame.mixer.music.unpause()
                    self._audible.set()
                    held = False
                if not pygame.mixer.music.get_busy():
                    break
                if not chained:
                    with q.mutex:
                        nxt = q.queue[0] if q.queue else None
                    if nxt is not None and nxt[0] == "part" and nxt[2]:
                        q.get_nowait()
                        pygame.mixer.music.queue(nxt[2])
                        files.append(nxt[2])
                        chained = True
                time.sleep(0.01)
            if u.stopped:
                pygame.mixer.music.stop()
            pygame.mixer.music.unload()
        except Exception as e:
            log.warning("Playback error: %s", e)
            self._mixer_ready = False
        finally:
            self._audible.clear()
            for f in files:
                self._cleanup(f)

    # Windows keeps its newer voices (Ravi, Heera) in the OneCore list, which SAPI does not show by default.
    _SAPI_VOICE_LISTS = (r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices",
                         r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech\Voices")

    def _sapi_speak(self, text: str, u: Utterance) -> None:
        try:
            import pythoncom
            import win32com.client
            pythoncom.CoInitialize()
            try:
                v = win32com.client.Dispatch("SAPI.SpVoice")
                self._pick_sapi_voice(v, win32com.client)
                v.Speak(text, 1)                          # 1 = in the background, so it can be stopped
                while not v.WaitUntilDone(50):
                    if u.stopped:
                        v.Speak("", 3)                    # 2 = drop what is left
                        break
            finally:
                pythoncom.CoUninitialize()
        except Exception as e:
            log.error("Offline TTS failed too: %s", e)

    def _pick_sapi_voice(self, v, client) -> None:
        """Use the Windows voice whose name contains `offline_voice`, so offline Jarvis sounds the same."""
        want = (self.offline_voice or "").lower()
        if not want:
            return
        for list_id in self._SAPI_VOICE_LISTS:
            try:
                cat = client.Dispatch("SAPI.SpObjectTokenCategory")
                cat.SetId(list_id, False)
                for token in cat.EnumerateTokens():
                    if want in token.GetDescription().lower():
                        v.Voice = token
                        return
            except Exception as e:  # noqa: BLE001
                log.debug("Windows voice list %s unreadable: %s", list_id, e)
        if not getattr(self, "_warned_voice", False):
            self._warned_voice = True
            log.warning("Offline voice '%s' is not installed; using the Windows default voice", self.offline_voice)

    @staticmethod
    def _cleanup(path: str | None) -> None:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


_SPEAKABLE = re.compile(r"[^\W_]")   # a letter or digit, in any script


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
