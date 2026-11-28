"""
llm/router.py — Decides how to answer each utterance. Yields spoken sentences.

Order (cheapest first):
  1. pending confirmation ("yes" / "no")       -> resume or cancel the paused plan
  2. session control ("reset", "new conversation")
  3. UI commands (world dashboard, expand story, close, dark/minimal, coding mode)
  4. local planner (regex, offline, instant)    -> executor
  5. keyword skills (calculator, user skills)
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

from core.agent.executor import Executor, Outcome, classify_confirmation
from core.agent.loop import AgentLoop, AgentResult
from core.agent.planner import GeminiPlanner, looks_actionable, parse_local
from core.session import PendingConfirmation, Session
from core.text import detect_language, language_instruction, limit_sentences, parse_ordinal, split_sentences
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
_UI_MODE = re.compile(r"\b(dark|minimal|normal|full|compact|focus) (mode|hud|view)\b|\b(hide|show) (the )?hud\b", re.I)
_CODING = re.compile(r"\b(coding|focus|do not disturb|dnd) mode\b|\bi'?m (going to )?cod(e|ing)\b", re.I)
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


class Router:
    def __init__(self, registry, gemini, ollama=None, memory=None, skills=None, event_bus=None,
                 user_name: str = "Mayank", agent_cfg=None) -> None:
        self.registry = registry
        self.gemini = gemini
        self.ollama = ollama
        self.memory = memory
        self.skills = skills
        self.bus = event_bus
        self.user_name = user_name
        self.net = Connectivity()
        self.gemini_planner = GeminiPlanner(registry, gemini) if gemini is not None and gemini.available else None
        self.executor = Executor(registry, planner=self.gemini_planner, event_cb=self._emit)
        self.agent: AgentLoop | None = None
        if (gemini is not None and gemini.available and callable(getattr(gemini, "stream_turn", None))
                and (agent_cfg is None or agent_cfg.enabled)):
            kw = {} if agent_cfg is None else {"max_steps": agent_cfg.max_steps, "max_seconds": agent_cfg.max_seconds,
                                               "thinking_budget": agent_cfg.thinking_budget}
            self.agent = AgentLoop(registry, gemini, event_cb=self._emit, **kw)
        self.last_route = ""

    def cancel(self) -> None:
        """Stop a running agent task at the next step (HUD STOP button)."""
        if self.agent is not None:
            self.agent.cancel()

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
        lang = detect_language(text)
        session.lang = lang
        reply_parts: list[str] = []
        try:
            for sentence in self._route(text, session, lang):
                if sentence:
                    reply_parts.append(sentence)
                    yield sentence
        finally:
            reply = " ".join(reply_parts)
            session.add_turn(text, reply)
            self._after_turn(text, reply)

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

    def _route(self, text: str, session: Session, lang: str) -> Iterator[str]:
        low = text.lower().strip(" .!?")

        # 1. pending confirmation
        pending = session.pending
        if pending is not None:
            session.pending = None
            if not pending.expired:
                answer = classify_confirmation(low)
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
                    yield self.localize("Okay, cancelled.", lang)
                    return
            # anything else: drop the pending action and treat as a new request

        # 2. session control
        if _RESET.match(low):
            session.reset()
            self.last_route = "reset"
            yield self.localize("Fresh start. I've cleared our conversation.", lang)
            return

        # 3. UI commands
        ui = self._ui_command(low, session, lang)
        if ui is not None:
            self.last_route = "ui"
            yield from ui
            return

        # 4. local planner — instant path for simple commands. With the agent online, compound or
        # open-ended requests ("open notepad and write a poem") go to the agent so it can think.
        steps = parse_local(text, lang)
        if steps and (self.agent is None or _is_simple_command(steps, low) or not self._gemini_ok()):
            self.last_route = "local_plan"
            log.info("Local plan: %s", steps)
            yield from self._run_plan(steps, text, session, lang)
            return

        # 5. keyword skills
        if self.skills is not None:
            hit = self.skills.route_to_skill(text)
            if hit:
                self.last_route = f"skill:{hit[0]}"
                self._emit("skill_matched", {"skill": hit[0]})
                yield self.localize(hit[1], lang)
                return

        # 6a. agent loop: the model decides whether to talk or act
        if self.agent is not None and self._gemini_ok():
            spoke: list[str] = []
            try:
                for s in self._drive_agent(self._start_agent(text, session, lang), session, lang):
                    spoke.append(s)
                    yield s
                return
            except GeminiUnavailable as e:
                log.warning("Agent loop lost Gemini: %s", e)
                if "getaddrinfo" in str(e) or "connect" in str(e).lower():
                    self.net.mark_offline()
                if spoke:
                    yield self.localize("Sorry, I lost my connection to the cloud midway.", lang)
                    return
            self.last_route = "chat"
            yield from self._chat(text, session, lang, use_gemini=False)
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

    # ── agent ─────────────────────────────────

    def _start_agent(self, text: str, session: Session, lang: str):
        detail = bool(_DETAIL.search(text))
        extra = (language_instruction(lang) + (" The user asked for detail: up to 6 sentences is fine." if detail else "")
                 + "\n" + self._context_hint(session, with_history=False))
        system = self.gemini._system(self._memory_context(text), extra)
        return self.agent.run(text, lang=lang, history=session.get_history(), system=system,
                              max_sentences=6 if detail else 2)

    def _drive_agent(self, gen, session: Session, lang: str) -> Iterator[str]:
        """Speak an agent run's sentences, then record its outcome (pause for a yes, routes)."""
        result: AgentResult = yield from gen
        self.last_route = "agent_task" if result.used_tools else "agent_chat"
        self._emit("agent_result", {"status": result.status})
        if result.status == "needs_confirmation":
            session.pending = PendingConfirmation(prompt=result.prompt, steps=[], results=[], lang=lang,
                                                  agent_state=result.state)
            self._emit("confirm_request", {"prompt": result.prompt})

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
        yield from self._speak_outcome(outcome, session, lang)

    def _speak_outcome(self, outcome: Outcome, session: Session, lang: str) -> Iterator[str]:
        self._emit("agent_result", {"status": outcome.status, "speech": outcome.speech})
        if outcome.status == "needs_confirmation":
            session.pending = PendingConfirmation(prompt=outcome.speech, steps=outcome.pending_steps,
                                                  results=outcome.done_messages, lang=lang)
            self._emit("confirm_request", {"prompt": outcome.speech})
        speech = outcome.speech
        if lang != "en" and not any(r.data and isinstance(r.data, dict) and r.data.get("path") for r in outcome.results):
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
        history = session.get_history()
        memory_context = self._memory_context(text)
        detail = bool(_DETAIL.search(text))
        extra = language_instruction(lang) + (" The user asked for detail: up to 6 sentences is fine." if detail else "")
        max_sentences = 6 if detail else 2

        if use_gemini and self._gemini_ok():
            try:
                n = 0
                for s in self.gemini.stream_chat(text, history=history, memory_context=memory_context, extra_system=extra):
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
                    n += 1
                    if n > max_sentences:
                        break
                    yield s
                if n:
                    return
            except Exception as e:
                log.warning("Ollama failed too: %s", e)

        yield {"hi": "माफ़ कीजिए, अभी मेरा दिमाग़ ऑफ़लाइन है। थोड़ी देर बाद फिर कोशिश करें।",
               "hinglish": "Sorry, abhi mera brain offline hai. Thodi der baad try karo."}.get(
            lang, "Sorry, I can't reach my language models right now. Check the internet or start Ollama.")


def collect(gen: Iterator[str]) -> str:
    return " ".join(s for s in gen if s)


__all__ = ["Router", "collect", "limit_sentences"]
