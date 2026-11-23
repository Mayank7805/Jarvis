"""
core/agent/loop.py — Jarvis's thinking loop (think → act → observe → repeat).

One streamed Gemini call per turn, with every registered tool offered through native
function calling:

  * Plain conversation: the model just answers; sentences are spoken as they stream.
  * Tasks: the model says a one-line plan (spoken + shown in the HUD), calls tools, sees each
    result, and decides the next step from what actually happened — until it gives a final
    short report, hits the step/time limit, or is cancelled from the HUD.
  * CONFIRM tools pause the loop. The router stores the paused state in the session; a "yes"
    resumes exactly where it stopped, a "no" tells the model the user declined.

`run()` and `resume()` are generators of spoken sentences whose return value is an AgentResult
(use `result = yield from loop.run(...)`).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from core.agent.registry import Safety, ToolRegistry, ToolResult

log = logging.getLogger(__name__)

AGENT_RULES = """You can act on the user's Windows PC through the tools provided. Work like JARVIS:
- Decide yourself whether the request needs tools. Chat, opinions and general knowledge need none: just answer.
- For live facts (scores, prices, today's news, anything after your training) call web_lookup, never guess.
- For a task needing two or more actions, FIRST say one short sentence with your plan
  (e.g. "Opening Chrome, then I'll search the flight."), then call the tools.
- Call tools one step at a time when a step depends on an earlier result; independent steps may go together.
- Read every tool result. If something failed, try a different approach once; if it still fails, say what went wrong.
- Never claim you did something a tool did not confirm. Never invent tool names or arguments.
- Some tools ask the user for a spoken yes first; that is handled for you, just call them.
- When finished, give a short spoken report of what you did or found (no step-by-step narration, no markdown).
- To type into an editor you just opened (notepad, word, vs code), call new_document between open_app and type_text."""


@dataclass
class AgentResult:
    status: str                     # done | needs_confirmation | cancelled | limit | error
    used_tools: bool = False
    prompt: str = ""                # confirmation question when paused
    state: "AgentState | None" = None


@dataclass
class AgentState:
    contents: list                  # Gemini conversation for this task
    system: str
    lang: str = "en"
    max_sentences: int = 2
    steps: int = 0
    turn: int = 0
    model: str | None = None        # pinned after the first turn (see GeminiClient.stream_turn)
    started: float = field(default_factory=time.monotonic)
    pending: list = field(default_factory=list)       # remaining FunctionCalls; first awaits a yes
    responses: list = field(default_factory=list)     # function-response parts already produced this turn


class AgentLoop:
    def __init__(self, registry: ToolRegistry, gemini, event_cb: Callable[[str, dict], None] | None = None,
                 max_steps: int = 12, max_seconds: float = 90, thinking_budget: int | None = None) -> None:
        self.registry = registry
        self.gemini = gemini
        self.event_cb = event_cb or (lambda *a, **k: None)
        self.max_steps = max_steps
        self.max_seconds = max_seconds
        self.thinking_budget = thinking_budget
        self.cancel_event = threading.Event()
        self._tools = None

    # ── public ────────────────────────────────

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self, text: str, lang: str = "en", history: list[dict] | None = None, system: str = "",
            max_sentences: int = 2) -> Iterator[str]:
        self.cancel_event.clear()
        contents = self.gemini._contents(text, history)
        st = AgentState(contents=contents, system=f"{system}\n\n{AGENT_RULES}".strip(), lang=lang,
                        max_sentences=max_sentences)
        self.event_cb("agent_start", {"goal": text[:200]})
        return (yield from self._loop(st))

    def resume(self, st: AgentState, approved: bool) -> Iterator[str]:
        self.cancel_event.clear()
        st.started = time.monotonic()  # the wait for "yes" doesn't count against the time limit
        if not st.pending:
            return (yield from self._loop(st))
        first, rest = st.pending[0], st.pending[1:]
        st.pending = []
        if approved:
            res = self._call(st, first, confirmed=True)
        else:
            res = ToolResult(False, "The user said no, so this was not done. Do not retry it.")
            self.event_cb("agent_step_done", {"tool": first.name, "ok": False, "message": "declined"})
        st.responses.append(self._response_part(first, res))
        paused = yield from self._run_calls(st, rest)
        if paused is not None:
            return paused
        st.turn += 1
        return (yield from self._loop(st))

    # ── internals ─────────────────────────────

    def _tool_decls(self) -> list:
        if self._tools is None:
            from google.genai import types
            decls = []
            for t in self.registry.catalog():
                desc = t["description"] + (" (asks the user to confirm first)" if t["needs_confirmation"] else "")
                decls.append(types.FunctionDeclaration(name=t["name"], description=desc,
                                                       parameters_json_schema=t["parameters"]))
            self._tools = [types.Tool(function_declarations=decls)]
        return self._tools

    def _loop(self, st: AgentState) -> Iterator[str]:
        used_tools = st.steps > 0
        while True:
            if self.cancel_event.is_set():
                self.event_cb("agent_done", {"status": "cancelled"})
                yield "Stopped."
                return AgentResult("cancelled", used_tools)
            if st.steps >= self.max_steps or time.monotonic() - st.started > self.max_seconds:
                self.event_cb("agent_done", {"status": "limit"})
                yield "I've taken too many steps on this, so I've stopped here."
                return AgentResult("limit", used_tools)

            calls, spoken, n = [], [], 0
            for kind, val in self.gemini.stream_turn(st.contents, system=st.system, tools=self._tool_decls(),
                                                     thinking_budget=self.thinking_budget, prefer=st.model):
                if kind == "text":
                    if self.cancel_event.is_set():
                        continue
                    n += 1
                    if n <= st.max_sentences:
                        spoken.append(val)
                        yield val
                elif kind == "call":
                    calls.append(val)
                elif kind == "done":
                    st.contents.append(val)
                    st.model = st.model or getattr(self.gemini, "last_model_used", None)

            if spoken and calls:
                self.event_cb("agent_plan" if st.turn == 0 else "agent_thought", {"text": " ".join(spoken)})
            if not calls:
                self.event_cb("agent_done", {"status": "done", "steps": st.steps})
                return AgentResult("done", used_tools)

            used_tools = True
            st.responses = []
            paused = yield from self._run_calls(st, calls)
            if paused is not None:
                return paused
            st.turn += 1

    def _run_calls(self, st: AgentState, calls: list) -> Iterator[str]:
        """Execute calls in order. Returns an AgentResult if paused for confirmation, else None
        after appending the turn's function responses to the conversation."""
        from google.genai import types
        for i, fc in enumerate(calls):
            if self.cancel_event.is_set():
                res = ToolResult(False, "Cancelled by the user.")
                st.responses.append(self._response_part(fc, res))
                continue
            tool = self.registry.get(fc.name)
            args = dict(fc.args or {})
            if tool is not None and not self.registry.validate(fc.name, args) \
                    and tool.safety_for(args) == Safety.CONFIRM:
                prompt = tool.describe_confirmation(args)
                st.pending = list(calls[i:])
                self.event_cb("agent_step", {"index": st.steps, "tool": fc.name, "args": _safe_args(args),
                                             "status": "confirm"})
                yield prompt
                return AgentResult("needs_confirmation", True, prompt=prompt, state=st)
            res = self._call(st, fc)
            st.responses.append(self._response_part(fc, res))
        st.contents.append(types.Content(role="user", parts=st.responses))
        st.responses = []
        return None

    def _call(self, st: AgentState, fc, confirmed: bool = False) -> ToolResult:
        args = dict(fc.args or {})
        self.event_cb("agent_step", {"index": st.steps, "tool": fc.name, "args": _safe_args(args), "status": "running"})
        st.steps += 1
        res = self.registry.call(fc.name, args, confirmed=confirmed)
        if isinstance(res.data, dict) and res.data.get("needs_confirmation"):
            res = ToolResult(False, "Needs the user's confirmation, which was not given.")
        if res.ok and res.verified is False:
            res = ToolResult(True, res.message + " (Note: could not verify the window has focus.)", res.data, False)
        self.event_cb("agent_step_done", {"index": st.steps - 1, "tool": fc.name, "ok": res.ok,
                                          "message": (res.message or "")[:160]})
        log.info("agent step %d %s(%s) -> %s %s", st.steps, fc.name, _safe_args(args), res.ok, (res.message or "")[:120])
        return res

    @staticmethod
    def _response_part(fc, res: ToolResult):
        from google.genai import types
        payload: dict[str, Any] = {"ok": res.ok, "result": (res.message or "")[:2000]}
        return types.Part(function_response=types.FunctionResponse(id=getattr(fc, "id", None), name=fc.name,
                                                                   response=payload))


def _safe_args(args: dict) -> dict:
    out = {}
    for k, v in args.items():
        if any(s in k.lower() for s in ("password", "token", "secret")):
            out[k] = "***"
        elif isinstance(v, str) and len(v) > 80:
            out[k] = v[:80] + "…"
        else:
            out[k] = v
    return out
