"""
llm/brain.py — One "brain" over several providers, tried in order (Groq first, then Gemini).

Exposes the same interface the router and agent loop use on a single client (stream_turn,
stream_chat, chat, generate_json, _contents, _system, available, last_model_used), so nothing
upstream changes. A provider is skipped when it fails before producing any output; once a
reply has started, a failure is passed up (the router apologises rather than repeating itself).

Vision, Google-grounded search and the old JSON planner's prompts stay on Gemini directly
(services.get_gemini()); this brain is for conversation and the agent loop.
"""

from __future__ import annotations

import logging
from typing import Iterator

from core.turn import current_turn
from llm.gemini_client import GeminiClient, GeminiUnavailable

log = logging.getLogger(__name__)


class Brain:
    def __init__(self, providers: list) -> None:
        self.providers = [p for p in providers if p is not None and p.available]
        self.last_model_used: str | None = None
        # system prompt / history helpers come from the first provider (all share the same format)
        self.system_prompt = self.providers[0].system_prompt if self.providers else ""

    @property
    def available(self) -> bool:
        return bool(self.providers)

    @property
    def models(self) -> list[str]:
        out = []
        for p in self.providers:
            prefix = f"{p.prefix}:" if getattr(p, "prefix", "") else ""
            out += [prefix + m for m in p.models]
        return out

    _contents = staticmethod(GeminiClient._contents)

    def _system(self, memory_context: str, extra_system: str) -> str:
        return GeminiClient._system(self, memory_context, extra_system)

    def _order(self, prefer: str | None) -> list:
        if not prefer:
            return list(self.providers)
        def owns(p) -> bool:
            prefix = getattr(p, "prefix", "")
            if prefix:
                return prefer.startswith(prefix + ":")
            return not any(prefer.startswith(getattr(q, "prefix", "") + ":") for q in self.providers
                           if getattr(q, "prefix", ""))
        first = [p for p in self.providers if owns(p)]
        return first + [p for p in self.providers if p not in first]

    def _run(self, method: str, *args, order_hint: str | None = None, **kw) -> Iterator:
        errors = []
        turn = current_turn()
        for p in self._order(order_hint):
            yielded = False
            if turn is not None:
                turn.check()                 # a cancelled turn asks no further model
            try:
                for item in getattr(p, method)(*args, **kw):
                    if turn is not None:
                        turn.check()
                    yielded = True
                    if isinstance(item, tuple) and item and item[0] == "done":
                        # the agent loop reads this while the turn is still open: set it before "done"
                        self.last_model_used = p.last_model_used
                    yield item
                self.last_model_used = p.last_model_used
                return
            except GeminiUnavailable as e:
                if yielded:
                    raise
                log.warning("%s unavailable for %s: %s", type(p).__name__, method, str(e)[:160])
                errors.append(str(e)[:160])
        raise GeminiUnavailable(" | ".join(errors) or "no language model configured")

    def stream_turn(self, contents: list, system: str, tools: list, thinking_budget: int | None = None,
                    prefer: str | None = None) -> Iterator[tuple]:
        # A task stays with the provider that started it (prefer = "groq:<model>" or a Gemini model);
        # each provider also uses prefer to pick its model and, for Gemini, to make the history portable.
        return self._run("stream_turn", contents, system=system, tools=tools, thinking_budget=thinking_budget,
                         prefer=prefer, order_hint=prefer)

    def stream_chat(self, prompt: str, history: list[dict] | None = None, memory_context: str = "",
                    extra_system: str = "") -> Iterator[str]:
        return self._run("stream_chat", prompt, history=history, memory_context=memory_context,
                         extra_system=extra_system)

    def chat(self, prompt: str, history: list[dict] | None = None, **kw) -> str:
        return " ".join(self.stream_chat(prompt, history, **kw)).strip()

    def generate_json(self, prompt: str, system: str | None = None, schema: dict | None = None):
        errors = []
        for p in self.providers:
            try:
                out = p.generate_json(prompt, system=system, schema=schema)
                self.last_model_used = p.last_model_used
                return out
            except (GeminiUnavailable, ValueError) as e:
                errors.append(str(e)[:120])
        raise GeminiUnavailable(" | ".join(errors) or "no language model configured")
