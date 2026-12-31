"""
core/assistant.py — Wires everything together and runs the voice loop.

    Assistant.process_text(text)  — used by the voice loop AND by POST /command
    Assistant.run_voice_loop()    — wake word -> listen -> STT -> route -> speak

The loop never dies: every iteration is wrapped, device errors back off and
retry, and per-stage timings go to data/logs/timings.log.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Iterator

import numpy as np

from core.agent.registry import Safety
from core.audio_state import audio_state
from core.state import IDLE, LISTENING, THINKING, state_machine
from core.config import JarvisConfig
from core.persona import current_address, line
from core.services import services
from core.session import Session
from core.speech import ALERT, speech_queue
from core.text import detect_language, hinglish_for_display
from core.timing import TurnTimer
from core.turn import INTERRUPTED, STOP, SUPERSEDED, Turn, bind, turns

log = logging.getLogger(__name__)

_ACK = object()      # marker: "say a short acknowledgement now"
_ACK_TEXT = re.compile(r"^One moment, [^.]{1,30}\.\s*")


def _acknowledged(sentences: Iterator[str], after_s: float, turn: Turn | None = None) -> Iterator:
    """Pass the reply's sentences through, inserting _ACK once if the first one takes longer than after_s
    (a multi-step task, or a rate-limited model switching): JARVIS answers "One moment, sir." at once instead
    of leaving silence. The reply is produced on a worker thread, bound to its turn, so the wait can be timed
    and given up the moment the turn is cancelled (the worker then ends on its own, without acting)."""
    import queue
    q: queue.Queue = queue.Queue()
    done = object()
    stop = threading.Event()

    def work() -> None:
        try:
            with bind(turn):
                for s in sentences:
                    q.put(("s", s))
                    if stop.is_set():
                        break
        except BaseException as e:  # noqa: BLE001 - re-raised on the caller's thread
            q.put(("e", e))
        finally:
            close = getattr(sentences, "close", None)
            if stop.is_set() and close:
                with bind(turn):
                    close()
            q.put(("s", done))

    threading.Thread(target=work, name="reply", daemon=True).start()
    waiting_first = after_s > 0
    ack_at = time.monotonic() + after_s
    try:
        while True:
            if turn is not None and turn.silenced:
                return
            try:
                kind, item = q.get(timeout=0.05)
            except queue.Empty:
                if waiting_first and time.monotonic() >= ack_at:
                    waiting_first = False
                    yield _ACK
                continue
            waiting_first = False
            if kind == "e":
                raise item
            if item is done:
                return
            yield item
    finally:
        stop.set()

EXIT_RE = re.compile(r"^(goodbye|bye|good bye|sleep|go to sleep|that'?s all|that is all|stop listening|"
                     r"thank you,? that'?s all|bas|bas karo|so jao|alvida)$", re.I)
STOP_RE = re.compile(r"^(stop|shut up|be quiet|quiet|chup|chup karo|ruko)$", re.I)


class Assistant:
    def __init__(self, cfg: JarvisConfig, event_bus, state) -> None:
        self.cfg = cfg
        self.bus = event_bus
        self.state = state                     # server.jarvis_state.JarvisState
        self.session = Session(max_turns=cfg.llm.max_history)
        turns.on_late_step = self._late_step
        state_machine.on_change = self._state_changed
        self.stt = None
        self.tts = None
        self.detector = None
        self.router = None
        self.silence_threshold = 0.01
        self.ready = threading.Event()
        self.started_at = time.time()
        self.voice_enabled = True
        self.ack_after_s = 2.0      # say "One moment" when the first sentence is later than this
        self.last_error = ""

    # ── startup ───────────────────────────────

    def init_brain(self) -> None:
        """Everything needed for text commands (fast; no audio models)."""
        from core.agent.tools import build_registry
        from llm.ollama_client import OllamaClient
        from llm.gemini_client import build_system_prompt
        from skills.skill_manager import SkillManager

        brain = services.get_brain()
        if not brain.available:
            log.warning("No GROQ_API_KEY or GEMINI_API_KEY — running on Ollama only")
        else:
            log.info("Brain: %s", brain.models)
        services.ollama = OllamaClient(model=self.cfg.llm.local_model, system_prompt=build_system_prompt(self.cfg.user.name))
        try:
            from core.memory import JarvisMemory
            services.memory = JarvisMemory()
        except Exception as e:
            log.error("Long-term memory disabled: %s", e)
        registry = build_registry()
        skills = SkillManager()
        from llm.router import Router
        self.router = Router(registry, brain, services.ollama, services.memory, skills, self.bus, self.cfg.user.name,
                             agent_cfg=self.cfg.agent)
        self.state.update(skills=sorted(registry.names() + skills.loaded_skills))
        self._init_control()
        # Background: semantic file index (never blocks startup)
        try:
            from skills.file_search import get_index
            get_index().build_async()
        except Exception as e:
            log.warning("File index not started: %s", e)

    def _init_control(self) -> None:
        """Mouse takeover, Escape twice, the last-chance pause and smooth cursor (core/input_watch.py)."""
        c = self.cfg.control
        r = self.router
        r.hold_seconds = c.pause_before_send_s
        r.speech_stopped = lambda: self.tts is not None and self.tts.stopped
        r.speech_busy = lambda: self.tts is not None and (self.tts.audible or self.tts.paused)
        self.input_watch = None
        try:
            from core.input_watch import InputWatch, configure_motion
            agent = r.agent

            def running() -> bool:
                return agent is not None and agent.running.is_set()

            def busy() -> bool:
                return running() or r.holding.is_set() or self.session.pending is not None or audio_state.is_speaking

            self.input_watch = InputWatch(busy=busy, driving=running, on_takeover=r.takeover, on_escape=self.kill,
                                          takeover=c.takeover, escape=c.escape_twice,
                                          move_px=c.takeover_move_px).start()
            configure_motion(c.cursor_speed, self.input_watch)
        except Exception as e:  # noqa: BLE001 - Jarvis works without it, just without these extras
            log.warning("Input watch not started: %s", e)

    def init_voice(self) -> None:
        """Audio models. Failures here leave text mode working."""
        from core.audio_capture import calibrate_silence_threshold
        from core.stt import STT
        from core.tts import TTS
        from core.wake_word import WakeWordDetector

        c = self.cfg
        audio_state.echo_guard_s = c.audio.echo_guard_ms / 1000
        from core import audio_capture
        audio_capture.level_listener = lambda v: self.bus.broadcast("audio_level", {"v": round(v, 3)})
        self.tts = TTS(voice=c.tts.voice, rate=c.tts.rate, volume=c.tts.volume,
                       offline_voice=c.tts.offline_voice, hindi_voice=c.tts.hindi_voice)
        services.tts = self.tts
        try:
            self.stt = STT(model_size=c.stt.model, device=c.stt.device, compute_type=c.stt.compute_type,
                           beam_size=c.stt.beam_size, no_speech_threshold=c.stt.no_speech_threshold,
                           language=c.stt.language, initial_prompt=c.stt.initial_prompt,
                           cpu_threads=c.stt.cpu_threads, engine=c.stt.engine,
                           cloud_models=c.stt.cloud_models, cloud_timeout_s=c.stt.cloud_timeout_s,
                           groq_model=c.stt.groq_model, groq_language=c.stt.groq_language,
                           vocabulary=c.stt.vocabulary)
            self.detector = WakeWordDetector(model_name=c.wake_word.model_name, threshold=c.wake_word.threshold,
                                             chunk_size=c.wake_word.chunk_size, sample_rate=c.audio.sample_rate,
                                             clap_threshold=c.activation.clap_spike_threshold,
                                             clap_max_interval=c.activation.clap_max_interval)
            if c.audio.silence_threshold == "auto":
                self.silence_threshold = calibrate_silence_threshold(sample_rate=c.audio.sample_rate,
                                                                     multiplier=c.audio.silence_multiplier)
            else:
                self.silence_threshold = float(c.audio.silence_threshold)
        except Exception as e:
            self.voice_enabled = False
            self.last_error = f"Voice disabled: {e}"
            log.exception("Voice input unavailable — text commands still work")

    def warm_up(self) -> None:
        t = time.perf_counter()
        for name, fn in (("stt", lambda: self.stt and self.stt.warm_up()),
                         ("tts", lambda: self.tts and self.tts.warm_up(f"One moment, {current_address()}.")),
                         ("gemini", self._probe_gemini_async)):
            try:
                fn()
            except Exception as e:
                log.warning("Warm-up %s failed: %s", name, e)
        log.info("Warm-up done in %.1fs (Gemini model in use: %s)", time.perf_counter() - t,
                 services.gemini.last_model_used if services.gemini else "-")

    @staticmethod
    def _probe_gemini_async() -> None:
        """Rank Gemini models by latency in the background; startup doesn't wait for slow ones."""
        g = services.gemini
        if g is None or not g.available or services.get_groq() is not None:
            return   # with Groq as the brain, don't spend Gemini's small daily quota on warm-up pings
        threading.Thread(target=lambda: log.info("Gemini probe: %s", g.probe()), name="gemini-probe", daemon=True).start()

    # ── text entry point (voice + API) ────────

    def respond(self, text: str, timer: TurnTimer | None = None, ack: bool = True,
                turn: Turn | None = None) -> Iterator[str]:
        """Route and stream sentences; broadcasts UI events."""
        audio_state.touch()
        shown = self._shown(text, turn)
        self.bus.broadcast("transcribed", {"text": shown})
        self.state.update(last_query=shown)
        self.state.add_message("user", shown)
        first = True
        for sentence in _acknowledged(self.router.handle(text, self.session), self.ack_after_s if ack else 0, turn):
            if sentence is _ACK:
                if timer:
                    timer.mark("ack")
                from core.persona import current_address
                yield f"One moment, {current_address()}."    # spoken only: not part of the reply or history
                continue
            if first and timer:
                timer.mark("first_sentence")
                first = False
            self.bus.broadcast("partial_response", {"text": hinglish_for_display(sentence)})
            yield sentence

    def _shown(self, text: str, turn: Turn | None = None) -> str:
        """What may be logged / shown of the user's words: the security code is masked."""
        try:
            if getattr(turn, "secret", False) or (self.router is not None and self.router.is_code(text, self.session)):
                return "[security code]"
        except Exception:  # noqa: BLE001
            pass
        return text

    def kill(self) -> str:
        """Kill switch ("Jarvis, stop", HUD STOP): stop speaking, halt the running task and roll back what
        it can. Waits for nothing, so it works while a task is running."""
        if self.tts is not None:
            try:
                self.tts.stop()
            except Exception as e:
                log.debug("tts stop failed: %s", e)
        if self.router is None:
            turns.cancel(STOP, rollback=True)
            return "Stopped."
        agent = self.router.agent
        turn = turns.cancel(STOP, rollback=True)     # first: from here this turn can neither act nor ask
        busy = (agent is not None and agent.running.is_set()) or self.session.pending is not None
        reply = self.router.kill(self.session, running=turn is not None)
        if busy:   # the HUD's Esc / STOP while idle just silences speech: no transcript noise
            self.state.add_message("assistant", hinglish_for_display(reply))
            self.bus.broadcast("responding", {"text": hinglish_for_display(reply), "route": "kill"})
        return reply

    def _begin(self, channel: str, text: str, answers: int | None = None) -> Turn:
        """Start the turn for these words. `answers`: the question that was open when they were said."""
        is_code = getattr(self.router, "is_code", None)
        secret = is_code is not None and is_code(text, self.session)     # before the question can close
        turn = turns.begin(channel, answers)
        turn.secret = secret
        self.bus.broadcast("turn_start", {"turn": turn.id, "channel": channel, "answers": answers or 0})
        opened = getattr(self.router, "open_turn", None)
        if opened is not None:
            opened(text, self.session, turn)
        return turn

    def _open_question(self) -> int | None:
        pending = self.session.pending
        return pending.turn_id if pending is not None else None

    def process_text(self, text: str, speak: bool = False, channel: str = "api", confirm: int | None = None,
                     certainty: str = "sure") -> str:
        """Handle a command from the HUD, the API, the console or the phone. Optionally speak the reply.
        The newest request wins: whatever Jarvis was doing for an earlier one is cancelled.
        channel="phone": doors and locks are refused, see Router._remote_refusal.
        confirm: this is only the answer to that turn's question (the HUD's Yes / No buttons).
        certainty: how well a voice note was heard (core/answers.py)."""
        if self.router is not None and self.router.is_kill(text):
            self.bus.broadcast("transcribed", {"text": text})
            return self.kill()
        turn = self._begin(channel, text, self._open_question() if confirm is None else confirm)
        turn.confirm_only = confirm is not None
        turn.certainty = certainty
        try:
            return self._process_text(text, speak, turn)
        finally:
            turns.finish(turn)

    def _process_text(self, text: str, speak: bool, turn: Turn) -> str:
        timer = TurnTimer("text")
        gen = self.respond(text, timer, ack=speak and self.tts is not None, turn=turn)
        if speak and self.tts is not None:
            reply = self.tts.speak_stream(gen, on_first_audio=lambda: timer.mark("tts_first_audio"), turn=turn)
        else:
            reply = " ".join(gen)
        self._finish_turn(reply, timer, turn)
        if turn.silenced:
            return "Stopped that: a newer request came in." if turn.reason == SUPERSEDED else "Stopped."
        self._last_spoken = reply
        return hinglish_for_display(reply)     # the phone / API get Roman Hinglish, like the HUD

    def spoken_form(self, shown: str) -> str:
        """The reply as it was said (Hindi in Devanagari, for the Hindi voice) for text from process_text()."""
        raw = getattr(self, "_last_spoken", "") or ""
        return raw if raw and hinglish_for_display(raw) == shown else shown

    def _finish_turn(self, reply: str, timer: TurnTimer, turn: Turn) -> None:
        if turns.is_stale(turn):               # a newer turn owns the screen and the state now
            timer.finish(f"cancelled={turn.reason}")
            return
        route = self.router.last_route
        reply = hinglish_for_display(_ACK_TEXT.sub("", reply or ""))   # the acknowledgement was only spoken
        self.state.update(last_response=reply)
        self.state.add_message("assistant", reply)
        self.bus.broadcast("responding", {"text": reply, "route": route})
        timer.finish(f"route={route}")

    def _late_step(self, turn: Turn, name: str, result) -> None:
        """A step that was already running when its turn was replaced has finished: say so, since it did happen."""
        msg = f"From your earlier request: {result.message}"
        log.info("Late step of %r: %s", turn, msg)
        self.bus.broadcast("late_step", {"tool": name, "ok": result.ok, "message": msg})
        self.state.add_message("assistant", msg)
        self.session.add_turn("", msg, turn.id)
        tool = self.router.registry.get(name) if self.router is not None else None
        if self.tts is not None and tool is not None and tool.safety == Safety.CONFIRM:   # sent, deleted, ordered...
            threading.Thread(target=self.tts.speak, args=(msg,), kwargs={"priority": ALERT}, name="late-step",
                             daemon=True).start()

    def _state_changed(self, state: str, turn_id: int, tool: str) -> None:
        self.state.update(status=state, turn=turn_id, tool=tool)
        self.bus.broadcast("state", {"state": state, "turn": turn_id, "tool": tool})

    # ── voice loop ────────────────────────────

    def beep(self, freq: int | None = None) -> None:
        try:
            import sounddevice as sd
            b = self.cfg.beep
            f, d, v = freq or b.get("frequency", 880), b.get("duration", 0.08), b.get("volume", 0.4)
            t = np.linspace(0, d, int(16000 * d), endpoint=False)
            tone = (v * np.sin(2 * np.pi * f * t) * np.hanning(len(t))).astype(np.float32)
            with speech_queue.slot():
                sd.play(tone, 16000)
                sd.wait()
        except Exception as e:
            log.debug("beep failed: %s", e)

    def run_voice_loop(self) -> None:
        if not self.voice_enabled or self.detector is None:
            log.warning("Voice loop not started (%s). Use the HUD text box or POST /command.", self.last_error)
            while True:
                time.sleep(3600)
        log.info("Ready. Say 'Hey Jarvis' or double-clap.")
        while True:
            try:
                state_machine.mic(IDLE)
                trigger = self.detector.listen_for_wake_word(clap_enabled=self.cfg.activation.clap_detection)
                self.bus.broadcast("wake_detected", {"trigger": trigger})
                self._conversation()
            except KeyboardInterrupt:
                raise
            except Exception as e:  # the loop must never die
                log.exception("Voice loop error: %s", e)
                self.bus.broadcast("error", {"message": f"Voice loop recovered from: {e}"})
                audio_state.in_conversation = False
                time.sleep(1)

    def _conversation(self) -> None:
        """Two-way conversation: after the wake word, keep talking back and forth without it until the user
        goes quiet or says goodbye. The user can talk over a reply to interrupt it (core/barge_in.py); what
        they said then becomes the next turn directly."""
        from core import audio_capture
        from core.answers import certainty
        from core.audio_capture import record_speech
        a = self.cfg.audio
        conv = self.cfg.conversation
        groq = services.get_groq()
        audio_state.in_conversation = True
        quiet_s = 0.0          # silence since the user last said something
        unclear = 0            # utterances in a row that couldn't be made out
        asked = False          # Jarvis's last reply asked the user something
        heard = None           # audio already recorded by an interruption
        try:
            self.beep()
            while True:
                timer = TurnTimer("voice")
                state_machine.mic(LISTENING)
                if groq is not None:
                    groq.connect_early()             # ready by the time the user has finished speaking
                if heard is not None:
                    audio, heard = heard, None
                    pause = 0.0                      # an interruption doesn't report its pause
                else:
                    audio = record_speech(sample_rate=a.sample_rate, channels=a.channels, block_size=a.block_size,
                                          silence_threshold=self.silence_threshold, silence_duration=a.silence_duration,
                                          opening_pause=a.opening_pause, max_record_seconds=a.max_record_seconds,
                                          no_speech_timeout=a.no_speech_timeout)
                    pause = audio_capture.last_pause_s
                answers = self._open_question()        # what the user may just have answered
                timer.mark("record")
                if audio is None:
                    quiet_s += a.no_speech_timeout
                    waiting = asked or self.session.pending is not None
                    if quiet_s >= (conv.end_after_question_s if waiting else conv.end_after_silence_s):
                        break
                    continue
                state_machine.mic(THINKING)
                voice_check = None
                self.stt.redact = self.router is not None and self.router.expects_code(self.session)
                self.stt.expect_answer = self.session.pending is not None or asked
                text = self.stt.transcribe(audio)
                if self.stt.redact and text:      # the security code: also check it's the owner's voice
                    from core import voice_id
                    voice_check = voice_id.get().verify(audio) if voice_id.get().enrolled() else None
                timer.mark("stt")
                if not text and self.stt.last_unclear and answers is not None and not self.stt.redact:
                    said = self.router.unclear_answer(self.session)      # asked again once, then cancelled
                    if said:
                        self.state.add_message("assistant", said)
                        self.bus.broadcast("responding", {"text": said, "route": "confirm"})
                        self.tts.speak(said)
                        quiet_s = 0.0
                        continue
                if not text:
                    unclear += 1
                    if getattr(self.stt, "last_unclear", False) and unclear < 3:
                        # Speech was heard but not made out: say so, rather than silently listening again.
                        self.tts.speak(line("not_caught", current_address()))
                    if unclear >= 3:
                        break
                    continue
                quiet_s, unclear = 0.0, 0
                log.info("Heard: %s", self._shown(text))
                low = text.lower().strip(" .!?")
                if EXIT_RE.match(low):
                    self.bus.broadcast("transcribed", {"text": text})
                    dropped = self.session.take_pending()
                    if dropped is not None:
                        self.router._drop_pending(dropped)
                    farewell = {"hi": "ठीक है, ज़रूरत हो तो बुला लेना।",
                                "hinglish": "ठीक है, ज़रूरत हो तो बुला लेना।"}
                    self.tts.speak(farewell.get(detect_language(text), "Going quiet. Call me when you need me."))
                    break
                if STOP_RE.match(low) or (self.router is not None and self.router.is_kill(low)):
                    self.bus.broadcast("transcribed", {"text": text})
                    reply = self.kill()
                    if not STOP_RE.match(low):      # "Jarvis, stop": say what was halted
                        self.tts.speak(reply)
                    continue
                turn = self._begin("voice", text, answers)
                turn.voice_check = voice_check
                turn.certainty = certainty(getattr(self.stt, "last_confidence", None))
                state_machine.mic(LISTENING)          # shown again as soon as the turn is over
                gen = self.respond(text, timer, turn=turn)

                def first_audio():
                    timer.mark("tts_first_audio")
                    latency = sum(v for k, v in timer.stages.items() if k != "record")
                    log.info("Latency end-of-speech -> first audio: %.2fs (%.2fs counting the pause that ended the "
                             "recording)", latency, latency + pause)

                try:
                    reply, cut = self._speak_interruptible(gen, turn, on_first_audio=first_audio)
                    self._finish_turn(reply, timer, turn)
                finally:
                    turns.finish(turn)
                asked = cut is None and (reply or "").rstrip().endswith("?")
                if cut is not None:
                    self.bus.broadcast("interrupted", {"by": cut.kind})
                    if cut.kind == "speech":
                        heard = cut.audio
        finally:
            audio_state.in_conversation = False
            state_machine.mic(IDLE)
            self.beep(freq=440)

    def _speak_interruptible(self, sentences, turn: Turn, on_first_audio=None):
        """Speak a reply while listening for the user talking over it. Returns (spoken text, Interruption|None)."""
        monitor = self._barge_monitor(turn)
        if monitor is not None:
            monitor.start()
        try:
            reply = self.tts.speak_stream(sentences, on_first_audio=on_first_audio, turn=turn)
        finally:
            cut = monitor.finish() if monitor is not None else None
            if cut is not None and cut.kind == "stop":
                turn.cancel(STOP)
                dropped = self.session.take_pending()      # "stop" over the question is not a yes to it later
                if dropped is not None:
                    self.router._drop_pending(dropped)
        return reply, cut

    def _barge_monitor(self, turn: Turn):
        conv, a = self.cfg.conversation, self.cfg.audio
        if not conv.barge_in or self.tts is None:
            return None
        from core.barge_in import BargeInMonitor
        agent = getattr(self.router, "agent", None)

        def on_interrupt() -> None:
            turn.cancel(INTERRUPTED)
        return BargeInMonitor(
            self.tts, self.silence_threshold, sample_rate=a.sample_rate, block_size=a.block_size,
            echo_ratio=conv.barge_in_ratio, sustain_s=conv.barge_in_hold_s, silence_duration=a.silence_duration,
            opening_pause=a.opening_pause, max_record_seconds=a.max_record_seconds,
            is_stop=self._is_stop_word,
            # a task that has started doing things is never cut off between steps; say "Jarvis, stop" instead
            can_interrupt=lambda: agent is None or not agent.acting.is_set(),
            on_interrupt=on_interrupt)

    def _is_stop_word(self, audio) -> bool:
        """A short sound over the reply: was it "stop" / "ruko"? (Anything else and the reply resumes.)"""
        if self.stt is None:
            return False
        self.stt.redact, self.stt.expect_answer = False, True
        text = (self.stt.transcribe(audio) or "").lower().strip(" .!?")
        return bool(text) and bool(STOP_RE.match(text) or EXIT_RE.match(text))
