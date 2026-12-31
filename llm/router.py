"""
llm/router.py — Decides how to answer each utterance. Yields spoken sentences.

Order (cheapest first):
  0. kill switch ("Jarvis, stop")              -> Router.kill(): halt, drop paused tasks, roll back
  1. pending confirmation ("yes" / "no")       -> resume or cancel the paused plan
  2. session control ("reset", "new conversation") and autonomy control: "why did you do that?",
     "undo that", "keep that skill", "discard that skill", "dry run: <task>"; a correction
     ("no, not like that") is stored as a high-priority lesson and then handled as a request
  3. UI commands (world dashboard, expand story, close, dark/minimal, coding mode)
  4. local planner (regex, offline, instant)    -> executor
  5. keyword skills (calculator, user skills), only when at least agent.confidence_threshold sure
  6. agent loop (core/agent/loop.py): Gemini decides itself whether to chat or act, plans,
     calls tools one step at a time, reads each result and adapts. Falls back to Ollama chat.
     (With the agent disabled: Gemini one-shot planner for actionable text -> executor.)
  7. conversation: Gemini stream -> Ollama stream -> apology
After every turn: session history, long-term memory, routine log.
"""

from __future__ import annotations

import logging
import re
import socket
import threading
import time
from typing import Iterator

from core.agent import autonomy, claims, send_guard
from core.agent.autonomy import Budget
from core.agent.executor import Executor, Outcome
from core.agent.loop import AgentLoop, AgentResult, autonomy_args as autonomy_args_safe
from core.agent.planner import GeminiPlanner, looks_actionable, parse_local
from core.persona import current_address, line
from core.session import PendingConfirmation, Session, place
from core.answers import LOW, UNKNOWN, read_answer
from core.stt import is_answer
from core.turn import TurnCancelled, current_turn, turns
from core.text import (detect_language, language_instruction, language_reminder, limit_sentences, parse_ordinal,
                       split_sentences)
from llm.gemini_client import GeminiUnavailable

log = logging.getLogger(__name__)

_RESET = re.compile(r"^(reset|clear (the )?(history|conversation|context)|new conversation|start over|forget (this|that) conversation)$", re.I)
_DASH_OPEN = re.compile(r"(what'?s|what is) (happening|going on) in the world|world (news|update|dashboard|briefing)|"
                        r"(show|open)( me)? (the )?(world )?(dashboard|news dashboard)|news briefing|"
                        r"duniya (mein|me) kya (ho raha|chal raha)|world intelligence", re.I)
_DASH_CLOSE = re.compile(r"^(close|close it|close (the )?(dashboard|world dashboard|news)|exit( dashboard)?|go back|"
                         r"back to (the )?hud|hide (the )?dashboard|dashboard band karo|band karo)$", re.I)
_EXPAND = re.compile(r"\b(tell me more|more about|expand|details?|elaborate|explain|open)\b.*\b(news|story|headline|article)\b|"
                     r"\b(news|story|headline|khabar)\b.*\b(ke baare mein|batao|explain)\b", re.I)
# the World Monitor is the HUD's own panel (map, routes, answers, news), never an app to launch
_MON_CLOSE = re.compile(r"\b(close|hide|minimi[sz]e|remove|band karo|hatao)\b( the| my)? world ?monitor\b|"
                        r"\bworld ?monitor\b.{0,12}\b(band|close|hide|off|hatao)\b", re.I)
_MON_OPEN = re.compile(r"\b(open|show|bring up|display|launch|start|kholo|dikhao|chalu)\b( me)?( the| my)? world ?monitor\b|"
                       r"\bworld ?monitor\b.{0,12}\b(kholo|dikhao|open|on|chalu)\b", re.I)
_UI_MODE = re.compile(r"\b(dark|minimal|normal|full|compact|focus) (mode|hud|view)\b|\b(hide|show) (the )?hud\b", re.I)
_CODING = re.compile(r"\b(coding|focus|do not disturb|dnd) mode\b|\bi'?m (going to )?cod(e|ing)\b", re.I)
# ── autonomy control ──
KILL_RE = re.compile(r"^(hey |ok |okay )?(jarvis[,.!]? +)?(stop|abort|halt|cancel|kill( switch)?|emergency stop|freeze)"
                     r"( (it|that|this|now|right now|everything|all|the task|what you'?re doing|immediately))*$|"
                     r"^(stop everything|abort mission|ruko sab|sab band karo|band karo sab)$", re.I)
_UNDO = re.compile(r"^(please )?(undo|roll ?back|revert|reverse)( (that|it|this|everything|all of it|the last (task|thing)|"
                   r"what you (just )?did))*$|^put (it|everything) back( (how|the way) it was)?$", re.I)
_WHY = re.compile(r"\bwhy (did|have|would) you\b|^why( (that|this))?$|\bexplain (what|why) you (did|just did)\b|"
                  r"\bwhat did you (just )?do\b|\bkyun kiya\b|\bkya kiya\b", re.I)
# "Why can't you open Netflix?" asks for the reason; it is not the command again. ("Why don't you play some music" is one.)
_WHY_NOT = re.compile(r"^(?:(?:but|and|so|then|ok|okay|jarvis|sorry)[, ]+)*(?:why|how come)\b.*?\b(?:can'?t|cannot|could ?n'?t|did ?n'?t|have ?n'?t|"
                      r"has ?n'?t|was ?n'?t|is ?n'?t|are ?n'?t|won'?t|does ?n'?t|not|unable|fail\w*)\b|^why not$|"
                      r"\b(?:kyu|kyun|kyon)\b.*\b(?:nahi|nahin|nai)\b|\b(?:nahi|nahin|nai)\b.*\b(?:kyu|kyun|kyon)\b", re.I)
_TRY_AGAIN = re.compile(r"\b(again|retry|phir se|dobara|fir se)\b", re.I)
_COMMON = {"why", "how", "come", "cant", "cannot", "couldnt", "didnt", "you", "the", "this", "that", "not", "open", "are", "isnt", "wont",
           "could", "can", "did", "was", "have", "for", "and", "kyu", "kyun", "nahi", "nahin", "your", "with", "show", "play"}
_KEEP_SKILL = re.compile(r"^(please )?(keep|save|approve) (that|the|this|your)( new)? skill( (called|named) (?P<name>[a-z0-9_ ]+))?$|"
                         r"^keep (the )?(?P<name2>[a-z0-9_]+) skill$", re.I)
_DROP_SKILL = re.compile(r"^(please )?(discard|delete|remove|drop|bin|forget) (that|the|this|your)( new)? skill$", re.I)
_DRY_RUN = re.compile(r"^(dry[ -]run|simulate|simulation|practice run|test run)[:,]?\s+(?P<task>.{4,})$|"
                      r"^what would you do (if i asked you )?to (?P<task2>.{4,})$", re.I)
_CORRECTION = re.compile(r"^(no+|nope|nahi|nah)\b[,.!]?\s+(?!thanks|thank|problem|worries|need|it'?s fine|that'?s fine)\S|"
                         r"\bnot like that\b|^that'?s (not|wrong)|^that is (not|wrong)|^wrong\b|"
                         r"\byou (got|did) (it|that) wrong\b|^i (said|meant|asked)\b|\bthat'?s not what i (meant|asked|wanted)\b|"
                         r"^(galat|aise nahi|ye nahi)\b", re.I)
_LEARNED = re.compile(r"\bwhat (have|did) you learn(ed|t)?\b|\bwhat do you know about (what|how) i like\b|"
                      r"\b(tumne )?kya seekha\b", re.I)
_RECENT_TASK_S = 15 * 60   # a correction / "why" refers to an autonomous task this recent

_DETAIL = re.compile(r"\b(in detail|detailed|explain|elaborate|step by step|tell me more|long answer|vistar se|detail mein)\b", re.I)


# Tools whose arguments need understanding, not regex slicing ("write a poem" ≠ type "a poem")
# ...and market actions, where a keyword ("bitcoin") says little about intent: "what's the trend on the
# chart, no prediction" or a correction mentioning Bitcoin must not fire a prediction.
_NEEDS_THINKING = {"type_text", "new_document", "email_draft", "draft_message", "web_search",
                   "market_predict", "market_watch_add", "market_watch_remove", "market_order", "market_close",
                   "market_report"}
_COMPOUND = re.compile(r"\b(and|then|after that|also|aur|phir|fir|uske baad|but|lekin|not|don'?t|nahi|mat)\b", re.I)
_MAX_SIMPLE_WORDS = 8   # longer utterances are conversation, not commands


# Things to look at belong in the HUD's World Monitor, not a browser window, unless the user names a browser.
_SHOW_IN_HUD = re.compile(r"\b(maps?|google maps|youtube|video|location|street ?view)\b", re.I)
_NAMES_BROWSER = re.compile(r"\b(chrome|browser|edge|firefox|brave)\b", re.I)
_OPENS_BROWSER = {"open_url", "open_app", "web_search", "find_files"}


def _is_simple_command(steps: list[dict], low: str) -> bool:
    if (steps and steps[0]["tool"] in _OPENS_BROWSER and _SHOW_IN_HUD.search(low)
            and not _NAMES_BROWSER.search(low)):
        return False   # let the agent show it in the World Monitor
    if steps and steps[0]["tool"] == "open_app" and " in " in str(steps[0]["args"].get("name", "")):
        return False   # "open youtube in chrome" is a site in a browser, not an app called that
    if steps and all(s["tool"] in ("home_control", "home_status", "tv_control", "tv_status", "tv_pair") for s in steps):
        return True    # appliance commands run instantly, even when the cloud models are rate-limited
    return (len(steps) == 1 and steps[0]["tool"] not in _NEEDS_THINKING and not _COMPOUND.search(low)
            and len(low.split()) <= _MAX_SIMPLE_WORDS)


class Connectivity:
    """Cached online check (a TCP connect to Gemini's host, ~30 ms)."""

    def __init__(self, ttl: float = 30) -> None:
        self.ttl = ttl
        self._value: bool | None = None
        self._at = 0.0

    def online(self) -> bool:
        if self._value is not None and time.monotonic() - self._at < self.ttl:
            return self._value
        try:
            socket.create_connection(("generativelanguage.googleapis.com", 443), timeout=1.5).close()
            self._value = True
        except OSError:
            self._value = False
        self._at = time.monotonic()
        return self._value

    def mark_offline(self) -> None:
        self._value, self._at = False, time.monotonic()


from core.learning import feedback_kind, strategy_of  # noqa: E402


class _TurnField:
    """A Router attribute about the turn in progress (route, tools used). A turn that has been replaced keeps
    writing to its own copy, so it can't change what the newer turn reports."""

    def __init__(self, default) -> None:
        self.default = default

    def __set_name__(self, owner, name) -> None:
        self.name = name

    def _home(self, obj) -> dict:
        t = current_turn()
        return t.__dict__ if turns.is_stale(t) else obj.__dict__

    def __get__(self, obj, owner=None):
        return self if obj is None else self._home(obj).get("_f_" + self.name, self.default)

    def __set__(self, obj, value) -> None:
        self._home(obj)["_f_" + self.name] = value


class Router:
    last_route = _TurnField("")
    _turn_tools = _TurnField(())
    _turn_outcome = _TurnField(None)

    def __init__(self, registry, gemini, ollama=None, memory=None, skills=None, event_bus=None,
                 user_name: str = "Mayank", agent_cfg=None) -> None:
        self.registry = registry
        self.gemini = gemini
        self.ollama = ollama
        self.memory = memory
        self.skills = skills
        self._last_failure: tuple[float, str, str] | None = None     # (when, the request, what was reported)
        self.bus = event_bus
        self.user_name = user_name
        self.net = Connectivity()
        self.gemini_planner = GeminiPlanner(registry, gemini) if gemini is not None and gemini.available else None
        self.executor = Executor(registry, planner=self.gemini_planner, event_cb=self._emit)
        self.agent: AgentLoop | None = None
        if (gemini is not None and gemini.available and callable(getattr(gemini, "stream_turn", None))
                and (agent_cfg is None or agent_cfg.enabled)):
            kw = {} if agent_cfg is None else {"budget": Budget.from_cfg(agent_cfg),
                                               "thinking_budget": agent_cfg.thinking_budget}
            self.agent = AgentLoop(registry, gemini, event_cb=self._emit, **kw)
        self.dry_run_default = bool(getattr(agent_cfg, "dry_run", False))
        from core.learning import Learner
        self.learner = Learner.from_memory(memory)      # rewards: what worked, what the user disliked
        self.skill_threshold = float(getattr(agent_cfg, "confidence_threshold", 0.6) if agent_cfg is not None else 0.6)
        # Last-chance pause before sends, deletes, orders and shutdowns (see _last_chance)
        self.hold_seconds = 0.0          # set from control.pause_before_send_s (Assistant._init_control)
        self.holding = threading.Event()
        self._hold_cancel = threading.Event()
        self.speech_stopped = None      # () -> bool: the reply was stopped (talked over with "stop")
        self.speech_busy = None         # () -> bool: the countdown line is still playing (or paused)

    def cancel(self) -> None:
        """Stop a running agent task at the next step (HUD STOP button), or a countdown."""
        self._hold_cancel.set()
        if self.agent is not None:
            self.agent.cancel()

    def takeover(self) -> None:
        """The user grabbed the mouse or keyboard while Jarvis was driving: stop, keep what was done."""
        self._hold_cancel.set()
        if self.agent is not None and self.agent.running.is_set():
            self.agent.cancel(rollback=False)
        self._emit("takeover", {})

    @staticmethod
    def is_kill(text: str) -> bool:
        return bool(KILL_RE.match((text or "").lower().strip(" .!?")))

    def kill(self, session: Session | None = None, running: bool | None = None) -> str:
        """Kill switch: halt the running task (it rolls itself back at its next step), drop a task that
        is waiting for a yes and roll that one back too. Safe to call from any thread, mid-turn."""
        task = (self.agent is not None and self.agent.running.is_set()) or self.holding.is_set()
        running = task or bool(running)          # running: the caller stopped a turn that had no task (a chat reply)
        self.cancel()
        undone, failed = [], []
        pending = session.take_pending() if session is not None else None
        if pending is not None:
            self._emit("confirm_closed", {"turn": pending.turn_id})
            st = pending.agent_state
            if st is not None and self.agent is not None:
                undone, failed = autonomy.rollback(st.journal)
                self.agent.audit.finish(st.audit, "cancelled", rolled_back=undone, rollback_failed=failed)
                self._emit("agent_done", {"status": "cancelled", "rolled_back": undone})
        self._emit("kill_switch", {"running": running, "undone": undone, "failed": failed})
        log.warning("Kill switch: running=%s paused=%s undone=%s", running, pending is not None, undone)
        if not running and pending is None:
            return line("nothing_running", current_address())
        msg = line("stopped", current_address())
        if undone:
            msg += f" I undid: {', '.join(undone)}."
        if failed:
            msg += f" I couldn't undo: {', '.join(failed)}."
        if task:
            msg += " Anything already reversible will be rolled back."
        return msg

    # ── helpers ───────────────────────────────

    def _emit(self, event: str, data: dict | None = None) -> None:
        if self.bus is not None:
            try:
                self.bus.broadcast(event, data or {})
            except Exception:
                pass

    def _gemini_ok(self) -> bool:
        return self.gemini is not None and self.gemini.available and self.net.online()

    def localize(self, text: str, lang: str) -> str:
        """Translate canned/tool English into the user's language (best effort)."""
        if lang == "en" or not text or not self._gemini_ok():
            return text
        try:
            return self.gemini.chat(f"Translate for speaking aloud, keep it short and natural. {language_instruction(lang)}\n"
                                    f"Text: {text}", history=[]).strip()
        except Exception:
            return text

    # ── main entry ────────────────────────────

    def handle(self, text: str, session: Session) -> Iterator[str]:
        text = (text or "").strip()
        if not text:
            return
        turn = current_turn()
        lang = detect_language(text)
        session.lang = lang
        reply_parts: list[str] = []
        self._turn_tools, self._turn_outcome = [], None
        secret = getattr(current_turn(), "secret", False) or self.is_code(text, session)
        if not secret:
            self.voice_check = None
        try:
            for sentence in self._route(text, session, lang):
                if sentence:
                    reply_parts.append(sentence)
                    yield sentence
        except TurnCancelled:
            log.info("%r ended early", turn)
        finally:
            reply = " ".join(reply_parts)
            if turn is not None and turn.cancelled.is_set() and not secret:
                # what was said stays in the conversation; nothing is learned from half a turn
                session.add_turn(text, reply, turn.id)
            elif secret:      # the security code: keep it out of history, memory and learning
                session.add_turn("[security code]", reply, turn.id if turn else None)
            else:
                session.add_turn(text, reply, turn.id if turn else None)
                self._after_turn(text, reply)
                self.learner.record(text, self.last_route or "", self._turn_tools, self._turn_outcome, reply)

    def _after_turn(self, text: str, reply: str) -> None:
        if self.memory is None:
            return

        def work():
            try:
                self.memory.save_turn(text, reply)
                if self.last_route in ("local_plan", "gemini_plan", "agent_task", "ui"):
                    self.memory.log_command(text)
            except Exception as e:
                log.debug("memory save failed: %s", e)
        threading.Thread(target=work, name="memory-save", daemon=True).start()

    @staticmethod
    def _checkpoint() -> None:
        """Leave now if this turn has been stopped or replaced."""
        t = current_turn()
        if t is not None:
            t.check()

    def _route(self, text: str, session: Session, lang: str) -> Iterator[str]:
        low = text.lower().strip(" .!?")

        # 0. kill switch (normally caught before the turn lock by Assistant.process_text)
        if KILL_RE.match(low):
            self.last_route = "kill"
            yield self.kill(session)
            return

        # 1. pending confirmation
        turn = current_turn()
        late_code = getattr(turn, "secret", False) and self._has_code(low)    # a code nobody is waiting for: no model sees it
        waiting = getattr(turn, "correcting", None)       # a send question this turn corrects (closed by open_turn)
        pending = session.take_pending()
        if pending is not None:
            answer = self._read(text, turn, pending)
            if answer == "yes" and not self._needs_code(pending):
                # Heard badly: not a yes. An engine that can't say how sure it is (Gemini): only the second time.
                sure = getattr(turn, "certainty", "")
                if sure == LOW or (sure == UNKNOWN and not pending.unclear):
                    answer = "unclear"
            if answer == "unclear":
                self.last_route = "confirm"
                yield self._ask_once_more(session, pending)
                return
            if answer in ("", "correction"):
                self._drop_pending(pending)
                if answer == "correction":
                    waiting = pending
                elif is_answer(low) or read_answer(text) == "yes" or late_code:
                    yield from self._nothing_to_confirm(lang)
                    return
            else:
                self._emit("confirm_closed", {"turn": pending.turn_id, "answered": True})
                guarded = self._needs_code(pending)
                if guarded and answer != "no":
                    answer, said = self._check_code(guarded, low, pending, session)
                    if said:
                        yield self.localize(said, lang)
                    if answer is None:          # wrong code, try again: the action stays pending
                        self.last_route = "confirm"
                        return
                if answer == "yes":
                    go = yield from self._last_chance(pending, lang)
                    if not go:
                        return
                if pending.agent_state is not None and self.agent is not None and answer in ("yes", "no"):
                    self.last_route = "agent"
                    yield from self._drive_agent(self.agent.resume(pending.agent_state, approved=answer == "yes"),
                                                 session, pending.lang)
                    return
                if answer == "yes":
                    self.last_route = "confirm"
                    yield from self._speak_outcome(self.executor.run(pending.steps, goal="", lang=pending.lang,
                                                                     confirmed_first=True, prior_messages=pending.results),
                                                   session, pending.lang)
                    return
                if answer == "no":
                    self.last_route = "confirm"
                    yield self.localize(line("cancelled", current_address()), lang)
                    return
        elif ((session.answer_closed and (is_answer(low) or read_answer(text) == "yes")) or getattr(turn, "confirm_only", False)
              or late_code):
            yield from self._nothing_to_confirm(lang)      # a yes to something already answered, stopped or replaced
            return

        # 1b. "no, to Rahul" / "yes but say 3 pm": the message is asked again with the correction, never sent as it was
        if waiting is not None:
            if self.agent is None or not self._gemini_ok():
                yield "Nothing was sent. Please tell me again who it's for and what to say."
                return
            name, args = self._pending_action(waiting)
            hint = (f"The user was just asked: \"{waiting.prompt}\" and did not say a plain yes, so NOTHING was sent. If their "
                    f"words correct the name or the text, call {name} again with the correction (it asks them again). "
                    "If they only want to stop, say it was not sent. Otherwise do what they ask now.")
            yield from self._agent_with_fallback(text, session, lang, hint=hint)
            return

        self._checkpoint()
        # 2. session control
        if _RESET.match(low):
            session.reset()
            self.last_route = "reset"
            yield self.localize("Fresh start. I've cleared our conversation.", lang)
            return

        # 2a. feedback on the last turn: the reward signal
        kind = feedback_kind(text)
        if kind is not None:
            self.last_route = "feedback"
            learned = self.learner.feedback(kind, text)
            addr = current_address()
            if kind == "criticism":
                yield self.localize(f"Sorry, {addr}. Noted. What should I have done instead?" if learned
                                    else f"Sorry, {addr}. What should I do differently?", lang)
            elif kind == "praise":
                yield self.localize(f"Thank you, {addr}. I'll do it that way again." if learned
                                    else f"Thank you, {addr}.", lang)
            else:
                yield self.localize(f"You're welcome, {addr}.", lang)
            return

        # 2a'. "why can't you open Netflix?": the reason, not another try
        why_not = bool(_WHY_NOT.search(low.replace("’", "'"))) and not _TRY_AGAIN.search(low)
        if why_not:
            reason = self._why_it_failed(low)
            if reason:
                self.last_route = "explain"
                yield self.localize(reason, lang)
                return

        # 2b. autonomy control: explanations, undo, generated skills, dry runs, corrections
        ctl = self._autonomy_command(text, low, session, lang)
        if ctl is not None:
            yield from ctl
            return

        # 3. UI commands
        ui = self._ui_command(low, session, lang)
        if ui is not None:
            self.last_route = "ui"
            yield from ui
            return

        # 4. local planner — instant path for simple commands. With the agent online, compound or
        # open-ended requests ("open notepad and write a poem") go to the agent so it can think.
        steps = None if why_not else parse_local(text, lang)
        if steps and self.agent is not None and self._gemini_ok() and \
                self.learner.avoid(text, strategy_of("local_plan", [st["tool"] for st in steps])):
            log.info("Skipping the shortcut %s: it earned bad rewards for requests like this", [st["tool"] for st in steps])
            steps = None
        if steps and (self.agent is None or _is_simple_command(steps, low) or not self._gemini_ok()):
            self.last_route = "local_plan"
            log.info("Local plan: %s", steps)
            yield from self._run_plan(steps, text, session, lang)
            return

        self._checkpoint()
        # 5. keyword skills
        if self.skills is not None:
            hit = self.skills.route_to_skill(text, min_confidence=self.skill_threshold)
            if hit:
                self.last_route = f"skill:{hit[0]}"
                self._emit("skill_matched", {"skill": hit[0]})
                yield self.localize(hit[1], lang)
                return

        # 6a. agent loop: the model decides whether to talk or act
        if self.agent is not None and self._gemini_ok():
            yield from self._agent_with_fallback(text, session, lang, hint=(
                "This is a question about why something isn't working: explain from what you know or can look up. Don't run "
                "the action itself again unless they ask you to.") if why_not else "")
            return

        # 6b. Gemini one-shot planner for actionable requests (agent disabled)
        if self.gemini_planner is not None and looks_actionable(text) and self._gemini_ok():
            try:
                steps, is_chat = self.gemini_planner.plan(text, lang=lang, context=self._context_hint(session))
            except Exception as e:
                log.warning("Gemini planner failed: %s", e)
                steps, is_chat = [], True
            if steps:
                self.last_route = "gemini_plan"
                log.info("Gemini plan: %s", steps)
                yield from self._run_plan(steps, text, session, lang)
                return

        # 7. conversation
        self.last_route = "chat"
        yield from self._chat(text, session, lang)

    # ── confirmations ─────────────────────────

    def _is_send(self, pending) -> bool:
        name, _args = self._pending_action(pending)
        return name in send_guard.SEND_TOOLS or "Send it?" in (pending.prompt or "")

    def _read(self, text: str, turn, pending: PendingConfirmation) -> str:
        """What this reply is to `pending`: yes | no | unclear | correction (core/answers.py), "code" when a security code
        is needed and may be in it, or "" for a new request, which cancels the question. It must come from the place
        that was asked, while that very question was open."""
        if pending.expired:
            return ""
        if turn is not None and pending.turn_id:
            if turn.answers != pending.turn_id or place(turn.channel) != place(pending.channel):
                return ""
        tool, args = self._pending_action(pending)
        kind = read_answer(text, tool, self._is_send(pending), str(args.get("contact") or args.get("to") or ""))
        if self._needs_code(pending) and kind != "no":
            from core import security
            low = text.lower().strip(" .!?")
            return "code" if is_answer(low) or len(security.spoken_digits(low)) >= 4 else ""
        return kind

    def open_turn(self, text: str, session: Session, turn) -> None:
        """Called as a turn starts: a new command closes the open question at once, before any other thread
        could still answer it."""
        with session.lock:
            pending = session.pending
            low = (text or "").lower().strip(" .!?")
            kind = self._read(text, turn, pending) if pending is not None else ""
            if pending is None or kind in ("yes", "no", "unclear", "code") or is_answer(low) or (
                    getattr(turn, "secret", False) and self._has_code(low)):
                return                       # handled (or refused) by _route
            session.take_pending()
        if turn is not None and kind == "correction":
            turn.correcting = pending
        self._drop_pending(pending)

    def _drop_pending(self, pending: PendingConfirmation) -> None:
        """The question is off the table. Steps already done stay done ("undo that" can take them back)."""
        log.info("Confirmation of turn %s dropped: %s", pending.turn_id, pending.prompt[:80])
        st = pending.agent_state
        if st is not None and self.agent is not None:
            self.agent.audit.finish(st.audit, "cancelled", why="not confirmed")
            self.agent._remember_finished(st)
        self._emit("confirm_closed", {"turn": pending.turn_id})

    def _ask(self, session: Session, pending: PendingConfirmation) -> bool:
        """Wait for a yes. The question closes itself when its time is up."""
        pending.secret = bool(self._needs_code(pending))
        if not session.ask(pending, current_turn()):
            return False

        self._close_in_time(session, pending)
        return True

    def _close_in_time(self, session: Session, pending: PendingConfirmation) -> None:
        def expire() -> None:
            if pending.expired and session.take_pending(only=pending) is not None:
                self._drop_pending(pending)
        t = threading.Timer(pending.ttl + 0.5, expire)
        t.daemon = True
        t.start()

    def _ask_once_more(self, session: Session, pending: PendingConfirmation) -> str:
        """An unclear reply to `pending` (already taken off the session): nothing runs. The same question once more,
        and after a second unclear reply it is cancelled. Fixed words: no model rewrites a confirmation."""
        turn = current_turn()
        if turn is not None and turn.cancelled.is_set():
            self._drop_pending(pending)
            return ""
        if pending.unclear:
            self._drop_pending(pending)
            return "I still didn't get a clear yes, so I've cancelled it."
        with session.lock:
            pending.unclear += 1
            pending.created = time.monotonic()
            session.pending, session.answer_closed = pending, False      # the same question: the HUD still shows it
        self._close_in_time(session, pending)
        return f"I need a clear yes or no. {pending.prompt}"

    def unclear_answer(self, session: Session) -> str:
        """The mic heard something while a question was open, but no words could be made out."""
        pending = session.take_pending()
        return self._ask_once_more(session, pending) if pending is not None else ""

    def _nothing_to_confirm(self, lang: str) -> Iterator[str]:
        self.last_route = "confirm"
        yield self.localize("Nothing is waiting for an answer here, so I haven't done anything. "
                            "Ask me again if you still want it.", lang)

    # ── agent ─────────────────────────────────

    def _start_agent(self, text: str, session: Session, lang: str, dry_run: bool | None = None, hint: str = ""):
        detail = bool(_DETAIL.search(text))
        extra = (language_instruction(lang) + (" The user asked for detail: up to 6 sentences is fine." if detail else "")
                 + "\n" + self._context_hint(session, with_history=False))
        if hint:
            extra += "\n" + hint
        learned = self.learner.guidance(text)
        if learned:
            extra += "\n" + learned
        lessons = self._lessons(text)
        if lessons:
            extra += ("\nLessons from similar earlier tasks (follow them; where the user corrected me, do it their "
                      "way):\n- " + "\n- ".join(lessons))
        system = self.gemini._system(self._memory_context(text), extra)
        return self.agent.run(text, lang=lang, history=session.get_history(), system=system,
                              max_sentences=6 if detail else 2,
                              dry_run=self.dry_run_default if dry_run is None else dry_run)

    def _agent_with_fallback(self, text: str, session: Session, lang: str, dry_run: bool | None = None,
                             hint: str = "") -> Iterator[str]:
        """Run the agent; if the language models fail before it says anything, fall back to offline chat;
        if they fail midway, say so instead of crashing."""
        spoke: list[str] = []
        try:
            for s in self._drive_agent(self._start_agent(text, session, lang, dry_run=dry_run, hint=hint), session, lang):
                spoke.append(s)
                yield s
            return
        except GeminiUnavailable as e:
            log.warning("Agent loop lost its language model: %s", e)
            if "getaddrinfo" in str(e) or "connect" in str(e).lower():
                self.net.mark_offline()
            if self.agent is not None and self.agent.audit.last(with_steps=False) is not None:
                task = self.agent.audit.last(with_steps=False)
                if task.get("outcome") == "running":
                    self.agent.audit.finish(task, "error", error=str(e)[:300])
            self._emit("agent_done", {"status": "error"})
            if spoke or dry_run:
                yield self.localize("My apologies, I lost my connection to the language model midway. "
                                    "Nothing further was done.", lang)
                return
        self.last_route = "chat"
        yield from self._chat(text, session, lang, use_gemini=False)

    def _last_chance(self, pending, lang: str) -> Iterator[str]:
        """After a yes to something that can't be taken back (a message, a delete, an order, a shutdown),
        announce it and wait a few seconds: "stop" (said over Jarvis), Escape twice or the HUD's Cancel
        still stops it. Returns True to go ahead. Not for phone commands: there is no way to see it."""
        name, args = self._pending_action(pending)
        st = getattr(pending, "agent_state", None)
        what = autonomy.hold_phrase(self.registry, name, args, getattr(st, "goal", "") or "")
        secs = float(self.hold_seconds or 0)
        if not what or secs <= 0 or self._from_phone():
            return True
        self._hold_cancel.clear()
        self.holding.set()
        stopped = self.speech_stopped or (lambda: False)
        busy = self.speech_busy or (lambda: False)
        was_stopped = bool(stopped())
        cancelled = False
        self._emit("countdown", {"what": what, "seconds": secs})
        try:
            yield self.localize(f"{what} in {secs:g} seconds. Say stop to cancel.", lang)
            start = quiet = time.monotonic()
            while True:
                turn = current_turn()
                if self._hold_cancel.is_set() or (turn is not None and turn.cancelled.is_set()) or (not was_stopped and stopped()):
                    cancelled = True
                    break
                now = time.monotonic()
                if busy():
                    quiet = now
                # the full pause, and the announcement finished with a moment to answer it
                if now - start >= secs and now - quiet >= 0.8:
                    break
                if now - start >= secs + 12:     # a stuck speaker never holds the action forever
                    break
                time.sleep(0.05)
        finally:
            self.holding.clear()
            self._emit("countdown_end", {"cancelled": cancelled})
        if not cancelled:
            return True
        log.info("Last-chance pause: %s cancelled", name)
        if st is not None and self.agent is not None:
            self.agent.audit.step(st.audit, tool=name, args=autonomy_args_safe(args), tier=3, reason=st.reason,
                                  ok=False, result="cancelled in the last-chance pause", declined=True)
            self.agent.audit.finish(st.audit, "cancelled")
            self._emit("agent_done", {"status": "cancelled"})
        self.last_route = "confirm"
        self._turn_outcome = "cancelled"
        yield self.localize("Cancelled. Nothing was sent." if name in ("whatsapp_send", "email_send",
                            "email_send_draft") else "Cancelled. Nothing was done.", lang)
        return False

    def _drive_agent(self, gen, session: Session, lang: str) -> Iterator[str]:
        """Speak an agent run's sentences, then record its outcome (pause for a yes, routes, lesson)."""
        result: AgentResult = yield from gen
        self.last_route = "agent_task" if result.used_tools else "agent_chat"
        steps = [st for st in ((result.audit or {}).get("steps") or []) if not st.get("simulated")]
        self._turn_tools = [st["tool"] for st in steps]
        status = "partial" if result.status == "done" and any(not st.get("ok") for st in steps) else result.status
        self._turn_outcome = status if status in ("done", "partial", "cancelled", "limit", "failed") else None
        self._emit("agent_result", {"status": result.status})
        turn = current_turn()
        if result.status == "needs_confirmation":
            pending = PendingConfirmation(prompt=result.prompt, steps=[], results=[], lang=lang,
                                          agent_state=result.state)
            if not self._ask(session, pending):  # stopped or replaced while asking: there is nothing to confirm
                self._drop_pending(pending)
                return
            refusal = self._remote_refusal(session.pending)
            if refusal:
                session.take_pending()
                yield self.localize(refusal, lang)
                return
            if self._needs_code(session.pending):
                yield self.localize("Please say your security code.", lang)
            self._emit("confirm_request", {"prompt": result.prompt, "turn": pending.turn_id})
        elif result.audit is not None:
            self._learn(result.audit)

    # ── autonomy control ──────────────────────

    def _lessons(self, text: str) -> list[str]:
        if self.memory is None or not hasattr(self.memory, "lessons_for"):
            return []
        try:
            return self.memory.lessons_for(text)
        except Exception as e:
            log.debug("lesson lookup failed: %s", e)
            return []

    def _learn(self, task: dict) -> None:
        """Store a finished task's lesson in long-term memory (background)."""
        lesson = autonomy.lesson_from(task)
        if not lesson or self.memory is None or not hasattr(self.memory, "save_lesson"):
            return
        threading.Thread(target=lambda: _quietly(self.memory.save_lesson, task["goal"], lesson),
                         name="lesson-save", daemon=True).start()

    def _recent_task(self) -> dict | None:
        if self.agent is None:
            return None
        task = self.agent.audit.last()
        if task is None:
            return None
        try:
            age = time.time() - time.mktime(time.strptime(task["started"], "%Y-%m-%dT%H:%M:%S"))
        except (KeyError, ValueError):
            return task
        return task if age <= _RECENT_TASK_S else None

    def _autonomy_command(self, text: str, low: str, session: Session, lang: str):
        """Explanations, undo, skill approval, dry runs and corrections. None = not one of these
        (a correction is recorded and still returns None, so the request is handled normally)."""
        addr = current_address()
        if self.agent is not None and _UNDO.match(low):
            self.last_route = "undo"
            undone, failed = self.agent.undo_last()
            self.learner.reward_last(-0.8, "the user undid it")
            if not undone and not failed:
                msg = f"There's nothing I can take back, {addr}. Only reversible steps of my last task can be undone."
            else:
                msg = (f"Undone: {', '.join(undone)}." if undone else "") + (
                    f" I couldn't undo: {', '.join(failed)}." if failed else "")
            self._emit("agent_rollback", {"undone": undone, "failed": failed})
            return iter([self.localize(msg.strip(), lang)])
        if _LEARNED.search(low):
            self.last_route = "learned"
            return iter([self.localize(self.learner.summary(), lang)])
        if self.agent is not None and _WHY.search(low):
            task = self._recent_task()
            if task is not None:
                self.last_route = "explain"
                return iter([self._explain(task, text, lang)])
        m = _KEEP_SKILL.match(low)
        if m:
            self.last_route = "skill_keep"
            name = (m.group("name") or m.group("name2") or "").strip().replace(" ", "_") or None
            return iter([self.localize(self._forge_call("keep", name), lang)])
        if _DROP_SKILL.match(low):
            self.last_route = "skill_discard"
            return iter([self.localize(self._forge_call("discard"), lang)])
        m = _DRY_RUN.match(text.strip())
        if m and self.agent is not None and self._gemini_ok():
            task_text = (m.group("task") or m.group("task2")).strip()
            self.last_route = "agent_dry_run"
            return self._agent_with_fallback(task_text, session, lang, dry_run=True)
        if _CORRECTION.search(low):
            self.learner.reward_last(-1.0, note=text)
            task = self._recent_task()
            if task is not None and self.memory is not None and hasattr(self.memory, "save_lesson"):
                lesson = autonomy.correction_lesson(task, text)
                log.info("Correction recorded as a high-priority lesson: %s", lesson[:160])
                threading.Thread(target=lambda: _quietly(self.memory.save_lesson, task["goal"], lesson, "high"),
                                 name="lesson-save", daemon=True).start()
                self._emit("lesson", {"kind": "correction", "text": lesson[:300]})
        return None

    # ── security code (core/security.py) ─────

    @staticmethod
    def _pending_action(pending) -> tuple[str, dict]:
        st = getattr(pending, "agent_state", None)
        if st is not None and getattr(st, "pending", None):
            fc = st.pending[0]
            return fc.name, dict(fc.args or {})
        if pending.steps:
            return pending.steps[0].get("tool", ""), dict(pending.steps[0].get("args") or {})
        return "", {}

    def expects_code(self, session: Session) -> bool:
        """The next utterance may be the security code: never log, show or store it."""
        p = session.pending
        return bool(p is not None and not p.expired and self._needs_code(p))

    @staticmethod
    def _has_code(text: str) -> bool:
        from core import security
        return len(security.spoken_digits(text)) >= 4

    def is_code(self, text: str, session: Session) -> bool:
        """Could these words be the security code? Also when it is said in the wrong place or a little too late."""
        if self.expects_code(session):
            return True
        late = session.pending or (session.closed if time.monotonic() - session.closed_at < 60 else None)
        return bool(late is not None and late.secret and self._has_code(text))

    def _needs_code(self, pending) -> str | None:
        from core import security
        return security.protected(*self._pending_action(pending))

    remote = False      # tests: pretend every command comes from the phone

    def _from_phone(self) -> bool:
        t = current_turn()
        return self.remote or (t is not None and t.channel == "phone")

    def _remote_refusal(self, pending) -> str | None:
        """Doors, locks and gates are never opened from the phone unless the user allowed it in settings."""
        if not self._from_phone() or pending is None or self._needs_code(pending) != "home security":
            return None
        from core.config import get_config
        if get_config().telegram.allow_remote_unlock:
            return None
        log.warning("Refused a door/lock action that came from the phone")
        return ("For safety, doors and locks can't be opened from the phone, "
                f"{current_address()}. That needs you at home, with your code and voice.")

    def _check_code(self, category: str, low: str, pending, session: Session) -> tuple[str | None, str]:
        """(answer, what to say): "yes" for the right code, "no" to cancel, None to keep waiting."""
        from core import security
        addr = current_address()
        refusal = self._remote_refusal(pending)
        if refusal:
            return "no", refusal
        if not security.has_pin():
            return "no", (f"For safety, {category} needs a security code, {addr}, and none is set yet. Run "
                          "'python -m core.security --set-pin' on the PC. I've cancelled it.")
        if not security.spoken_digits(low):
            self._ask_again(session, pending)
            return None, f"I need your security code for this, {addr}, not a yes. Say the code, or say no."
        result = security.verify(low)
        turn = current_turn()                               # set by the voice loop: (match, score)
        voice = getattr(turn, "voice_check", None) or getattr(self, "voice_check", None)
        self.voice_check = None                                # used once
        if result == "ok" and voice is not None and voice[0] is False:
            log.warning("Right security code, but not the owner's voice (score %.2f): refused", voice[1])
            self._emit("proactive_alert", {"type": "security", "severity": "warning",
                                           "message": "The right security code was said in a voice that isn't yours. Refused."})
            return "no", f"That didn't sound like you, {addr}. For safety I've cancelled it."
        if result == "ok":
            log.info("Security code accepted for %s", category)
            return "yes", ""
        if result == "locked":
            self._emit("proactive_alert", {"type": "security", "severity": "warning",
                                           "message": "Security code entered wrong 3 times: locked for 10 minutes."})
            return "no", f"Too many wrong codes, {addr}. {category.capitalize()} is locked for 10 minutes. Cancelled."
        self._ask_again(session, pending)      # wrong: give them another go
        return None, "That code isn't right. Say it again, or say no to cancel."

    def _ask_again(self, session: Session, pending: PendingConfirmation) -> None:
        if self._ask(session, pending):
            self._emit("confirm_request", {"prompt": pending.prompt, "turn": pending.turn_id})

    def _forge_call(self, action: str, name: str | None = None) -> str:
        try:
            from core.agent.skill_forge import get_forge
            forge = get_forge()
        except Exception as e:
            return f"My skill workshop isn't available: {e}"
        if action == "keep":
            return forge.keep(name).message
        target = forge.last_created or next((n for n, m in reversed(list(forge.index().items()))
                                             if m.get("status") == "probation"), None)
        if not target:
            return "There's no new skill to discard."
        return forge.discard(target).message

    def _why_it_failed(self, low: str) -> str:
        """What the tool itself reported when this was last tried, or "" when the question is about something else."""
        at, goal, said = self._last_failure or (0.0, "", "")
        if not said or time.monotonic() - at > _RECENT_TASK_S:
            return ""
        about = {w for w in re.findall(r"[^\W_]{3,}", low.replace("'", "").replace("’", ""))} - _COMMON
        known = set(re.findall(r"[^\W_]{3,}", f"{goal} {said}".lower()))
        if (about - {"work", "working", "happen", "happening", "fail", "failed"}) and not about & known:
            return ""
        return f"When I tried, this is what happened. {said}"

    def _explain(self, task: dict, question: str, lang: str) -> str:
        """Honest answer to "why did you do that?", from the audit record only."""
        record = autonomy.explain(task)
        self._emit("agent_explain", {"task": task.get("id"), "record": record[:4000]})
        if self._gemini_ok():
            try:
                reply = self.gemini.chat(
                    "The user asks about what you just did: \"" + question + "\"\n"
                    "Below is the exact audit record of that task, including the reason you gave at each step. "
                    "Answer honestly from this record only, in at most 3 short spoken sentences: what you did and why. "
                    "If the record shows a mistake, admit it plainly. If it doesn't say why, say you didn't record a "
                    "reason rather than inventing one. " + language_instruction(lang) + "\n\nAUDIT RECORD:\n" + record,
                    history=[]).strip()
                if reply:
                    return reply
            except Exception as e:
                log.debug("explain via model failed: %s", e)
        steps = task.get("steps") or []
        if not steps:
            return f"I answered without taking any action. The plan was: {'; '.join(task.get('plan') or ['none'])}."
        reasons = [s.get("reason") for s in steps if s.get("reason")]
        did = "; ".join(autonomy.describe_call(s["tool"], s.get("args") or {}) for s in steps[:4])
        return (f"I did: {did}." + (f" My reasoning at the time: {reasons[-1][:200]}" if reasons else
                                    " I didn't record a reason for it."))

    def _memory_context(self, text: str) -> str:
        if self.memory is None:
            return ""
        try:
            return self.memory.get_context(text)
        except Exception as e:
            log.debug("memory context failed: %s", e)
            return ""

    # ── plans ─────────────────────────────────

    def _run_plan(self, steps, goal, session, lang) -> Iterator[str]:
        # read_screen etc. answer in the user's language themselves
        outcome = self.executor.run(steps, goal=goal, lang=lang)
        self._turn_tools = [st["tool"] for st in steps]
        self._turn_outcome = {"done": "done", "partial": "partial", "failed": "failed"}.get(outcome.status)
        self._last_failure = (time.monotonic(), goal, outcome.speech) if self._turn_outcome in ("failed", "partial") else None
        yield from self._speak_outcome(outcome, session, lang)

    def _speak_outcome(self, outcome: Outcome, session: Session, lang: str) -> Iterator[str]:
        self._emit("agent_result", {"status": outcome.status, "speech": outcome.speech})
        if outcome.status == "needs_confirmation":
            pending = PendingConfirmation(prompt=outcome.speech, steps=outcome.pending_steps,
                                          results=outcome.done_messages, lang=lang)
            if not self._ask(session, pending):
                return
            self._emit("confirm_request", {"prompt": outcome.speech, "turn": pending.turn_id})
        speech = outcome.speech
        refusal = self._remote_refusal(session.pending) if outcome.status == "needs_confirmation" else None
        if refusal:
            session.take_pending()
            speech = refusal
        elif outcome.status == "needs_confirmation" and self._needs_code(session.pending):
            speech += " Please say your security code."
        # a question about a message, or how a send ended, is never reworded by a model
        exact = (outcome.status == "needs_confirmation" and session.pending is not None and self._is_send(session.pending)
                 ) or any(isinstance(r.data, dict) and r.data.get("send_stopped") for r in outcome.results)
        if lang != "en" and not exact and not any(r.data and isinstance(r.data, dict) and r.data.get("path") for r in outcome.results):
            speech = self.localize(speech, lang)
        for s in split_sentences(speech) or [speech]:
            yield s

    def _context_hint(self, session: Session, with_history: bool = True) -> str:
        try:
            from skills.system_control import _foreground_title
            title = _foreground_title()
        except Exception:
            title = ""
        hint = f"Now: {time.strftime('%A %d %B %Y, %H:%M')}. Foreground window: {title or 'unknown'}."
        if with_history:
            hist = session.get_history()[-4:]
            recent = " | ".join(f"{m['role']}: {m['content'][:80]}" for m in hist)
            hint += f" Recent conversation: {recent or 'none'}"
        return hint

    # ── UI ────────────────────────────────────

    def _ui_command(self, low: str, session: Session, lang: str):
        from core.services import services
        state = services.state
        if _MON_CLOSE.search(low):
            self._emit("monitor_panel", {"open": False})
            return iter([self.localize("World Monitor hidden.", lang)])
        if _MON_OPEN.search(low):
            self._emit("monitor_panel", {"open": True})
            rest = re.sub(r"\b(and|then|also|please|jarvis|now|hey|ok|okay|aur|phir)\b", " ", _MON_OPEN.sub(" ", low))
            if len(re.findall(r"\w+", rest)) < 3:      # just "open the world monitor"
                return iter([self.localize("The World Monitor is open.", lang)])
            return None                             # "open the world monitor and ...": panel opened, go on with the rest
        if _DASH_OPEN.search(low):
            return self._open_dashboard(lang)
        if state.get("dashboard_open") and _DASH_CLOSE.match(low):
            state["dashboard_open"] = False
            self._emit("close_dashboard")
            return iter([self.localize("Back to the HUD.", lang)])
        if _DASH_CLOSE.match(low) and low.startswith(("close dashboard", "close the dashboard", "hide")):
            self._emit("close_dashboard")
            return iter([self.localize("Dashboard closed.", lang)])
        if _EXPAND.search(low) or (state.get("dashboard_open") and re.search(r"\b(tell me more|more about|batao)\b", low)):
            idx = parse_ordinal(low)
            if idx is not None:
                return self._expand_story(idx, lang)
        m = _CODING.search(low)
        if m:
            on = not re.search(r"\b(off|stop|end|exit|disable|band|khatam)\b", low)
            state["coding_mode"] = on
            self._emit("ui_mode", {"mode": "minimal" if on else "normal", "coding_mode": on})
            msg = ("Coding mode on. I'll keep the HUD minimal and hold non-critical alerts." if on
                   else "Coding mode off. Alerts are back on.")
            return iter([self.localize(msg, lang)])
        m = _UI_MODE.search(low)
        if m:
            word = (m.group(1) or m.group(2) or "").lower()
            mode = {"dark": "dark", "minimal": "minimal", "compact": "minimal", "focus": "minimal", "hide": "hidden",
                    "show": "normal", "normal": "normal", "full": "normal"}.get(word, "normal")
            state["ui_mode"] = mode
            self._emit("ui_mode", {"mode": mode})
            return iter([self.localize(f"Switched to {mode} mode." if mode != "hidden" else "Hiding the HUD.", lang)])
        return None

    def _open_dashboard(self, lang: str):
        from core.services import services
        from skills.world_briefing import get_spoken_summary, get_world_data
        services.state["dashboard_open"] = True
        self._emit("open_dashboard")
        try:
            summary = get_spoken_summary(get_world_data())
        except Exception as e:
            log.warning("World data failed: %s", e)
            summary = "Here's the world dashboard. Some feeds are unavailable right now."
        yield self.localize(summary, lang)

    def _expand_story(self, idx: int, lang: str):
        from core.services import services
        from skills.world_briefing import summarize_article
        if not services.state.get("dashboard_open"):
            services.state["dashboard_open"] = True
            self._emit("open_dashboard")
        art, summary = summarize_article(idx, lang)
        if art is not None:
            self._emit("expand_news", {"index": idx, "summary": summary, "url": art.get("url", "")})
        for s in split_sentences(summary) or [summary]:
            yield s

    # ── conversation ──────────────────────────

    def _chat(self, text: str, session: Session, lang: str, use_gemini: bool = True) -> Iterator[str]:
        """Plain conversation. No tool runs here, so nothing may be claimed as done."""
        for s in self._chat_raw(text, session, lang, use_gemini):
            kind = claims.problem(s, [], text)
            if kind:
                log.warning("Not said, no tool did it: %s", s[:200])
                yield claims.honest([kind], [])
                return
            yield s

    def _chat_raw(self, text: str, session: Session, lang: str, use_gemini: bool = True) -> Iterator[str]:
        history = session.get_history()
        memory_context = self._memory_context(text)
        detail = bool(_DETAIL.search(text))
        extra = language_instruction(lang) + (" The user asked for detail: up to 6 sentences is fine." if detail else "")
        max_sentences = 6 if detail else 2

        if use_gemini and self._gemini_ok():
            try:
                n = 0
                for s in self.gemini.stream_chat(text + language_reminder(lang), history=history,
                                                 memory_context=memory_context, extra_system=extra):
                    n += 1
                    if n > max_sentences:
                        break
                    yield s
                if n:
                    return
            except GeminiUnavailable as e:
                log.warning("Gemini unavailable, falling back to Ollama: %s", e)
                if "getaddrinfo" in str(e) or "connect" in str(e).lower():
                    self.net.mark_offline()

        if self.ollama is not None:
            # The offline model's knowledge is years old: never let it state live facts as current.
            offline_extra = (extra + " You are offline with no internet access. If asked for a current price, rate, "
                             "score, news or anything that changes over time, say you can't check it right now "
                             "instead of giving a number from memory.")
            try:
                n = 0
                for s in self.ollama.stream_chat(text, history=history, memory_context=memory_context,
                                                 extra_system=offline_extra):
                    self._checkpoint()
                    n += 1
                    if n > max_sentences:
                        break
                    yield s
                if n:
                    return
            except TurnCancelled:
                raise
            except Exception as e:
                log.warning("Ollama failed too: %s", e)

        yield {"hi": "माफ़ कीजिए सर, अभी मेरा दिमाग़ offline है। थोड़ी देर बाद फिर कोशिश कीजिए।",
               "hinglish": "Sorry, अभी मेरा brain offline है। थोड़ी देर बाद try करो।"}.get(
            lang, "Sorry, I can't reach my language models right now. Check the internet or start Ollama.")


def _quietly(fn, *args) -> None:
    try:
        fn(*args)
    except Exception as e:
        log.debug("%s failed: %s", getattr(fn, "__name__", fn), e)


def collect(gen: Iterator[str]) -> str:
    return " ".join(s for s in gen if s)


__all__ = ["Router", "collect", "limit_sentences"]
