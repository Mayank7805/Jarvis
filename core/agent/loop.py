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
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from core.agent.registry import Safety, ToolRegistry, ToolResult

log = logging.getLogger(__name__)

AGENT_RULES = """You can act on the user's Windows PC through the tools provided. Work like JARVIS:
- Decide yourself whether the request needs tools. Chat, opinions and general knowledge need none: just answer.
Facts and honesty (most important):
- Your own knowledge of prices, rates, scores and news is out of date. Never state a current number from memory.
  Prices and exchange rates: live_price. Other live facts (fuel prices, scores, news): web_lookup.
  If the tools fail, say you couldn't check it right now. Do not guess.
- When you give a number, say where it came from and how recent it is, briefly (e.g. "92.9 rupees on Yahoo Finance, as of 9:48").
- When the user says you are wrong, check again with a tool before replying. If the check shows they are right,
  say so plainly and give the correct figure with its source. If it shows your figure was right, say so politely
  and give the evidence. Never just agree, and never invent an explanation (like "the parallel market rate") to
  make both numbers seem right.
- Never promise to "learn", "remember for next time" or "do better". You can't. Just get it right now.
- If a tool result conflicts with another source, say so and give both values with their sources.
- Charts and anything drawn on a page: open it with browser_open and look at it with browser_look. Page text
  alone can't show chart levels. Never describe support, resistance or trends you haven't seen.
- If the user explicitly says not to do something (e.g. "don't predict"), don't call that tool.
- For a task needing two or more actions, FIRST say one short sentence with your plan
  (e.g. "Opening Chrome, then I'll search the flight."), then call the tools.
- Call tools one step at a time when a step depends on an earlier result; independent steps may go together.
- Read every tool result. If something failed, try a different approach once; if it still fails, say what went wrong.
- Never claim you did something a tool did not confirm. Never invent tool names or arguments.
- Some tools ask the user for a spoken yes first; that is handled for you, just call them.
- Before calling tools say at most one short sentence (the plan), never the answer. Give the answer once, after
  you have the tool results. Never repeat something you already said in this task.
- When finished, give a short spoken report of what you did or found (no step-by-step narration, no markdown).
- To type into an editor you just opened (notepad, word, vs code), call new_document between open_app and type_text.
Be a capable assistant, not a helpdesk:
- Solve the problem with your tools instead of telling the user how to do it. If something needed is off or
  missing (e.g. location services), use the tool that turns it on (it asks the user for a yes), then finish the
  task. Only hand a step to the user when no tool can do it, and then do everything around it for them.
- Never answer "I can't" while a tool could do it. Never repeat the same refusal; try another way.
Showing things to the user:
- Show things INSIDE the World Monitor by default: my_location (where am I), show_on_map (places, "open Google
  Maps"), show_in_monitor (YouTube videos, map links, images). Open Chrome / an external browser (open_url,
  web_search, open_app chrome) only when the user explicitly says Chrome, browser or "open the website", or when
  show_in_monitor reports the site can't be embedded, and then ask first.
- Jarvis's own browser (browser_*) is for reading and analysing pages; it is hidden and mirrors to the monitor.
Trading (real money):
- Never offer, suggest or place an order unless the user clearly instructs you to place / execute / take a trade.
  "Should I buy?" is a question: answer with the analysis and your view, no order offer.
- If an utterance about buying or selling is unclear (e.g. "I get to buy it"), ask what they mean; don't act.
- Opinions come from the prediction service's indicator signal: say so briefly; it's not a guarantee.
Operating the PC:
- Desktop apps: open_app or window_action(focus), then read_window to see its numbered controls, then
  click_element / set_text by number. Read again after actions that change the window. If a control isn't
  listed, use click_on_screen with a clear description. read_screen answers questions about what is visible.
- Websites you need to read or use: browser_open, then browser_read, then browser_click / browser_type by
  number; read again after navigating. Use open_url / web_search only to simply show a page to the user.
- Never say you are doing something without calling the tool for it in the same reply.
- When the user wants a result from an app or page, read it back (read_window / browser_read / read_screen)
  and report what it actually shows, not what you expect it to show.
- Processes: top_processes. Commands: run_command for other system info or developer tasks; prefer simple
  read-only commands (tasklist, ipconfig, git status) over PowerShell one-liners.
- Never buy, pay, send, post, delete or submit anything unless the user clearly asked for exactly that.
- Don't stop to ask what to do next when the next step is obvious; finish the task."""


# "Opening the calculator…", "I'll check…", "Let me look…" — an announced action, not an answer
_ANNOUNCES_ACTION = re.compile(r"^\s*(\w+,\s*)?(opening|launching|starting|checking|searching|looking|reading|"
                               r"clicking|typing|running|fetching|getting|finding|closing|navigating|going to|"
                               r"i'?ll|i will|i'?m going to|let me|one moment|on it|sure,? (i'?ll|let me|opening))\b",
                               re.I)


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
    nudged: bool = False            # already told once to stop narrating and call the tools
    groups: set | None = None       # tool groups offered (core/agent/toolsets.py); None = all tools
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
        self._tools: dict = {}

    # ── public ────────────────────────────────

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self, text: str, lang: str = "en", history: list[dict] | None = None, system: str = "",
            max_sentences: int = 2) -> Iterator[str]:
        self.cancel_event.clear()
        from core.agent.toolsets import select_groups
        contents = self.gemini._contents(text, history)
        recent = " ".join(m["content"] for m in (history or [])[-4:] if m.get("role") == "user")
        st = AgentState(contents=contents, system=f"{system}\n\n{AGENT_RULES}".strip(), lang=lang,
                        max_sentences=max_sentences, groups=select_groups(text, recent))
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

    def _tool_decls(self, groups: set | None = None) -> list:
        """Declarations for these tool groups (None = every tool), plus use_tools when some are held back."""
        key = frozenset(groups) if groups is not None else None
        if key not in self._tools:
            from google.genai import types

            from core.agent.toolsets import GROUPS, USE_TOOLS, tool_names
            catalog = self.registry.catalog()
            names = set(tool_names(set(groups), [t["name"] for t in catalog])) if groups is not None else None
            decls = []
            for t in catalog:
                if names is not None and t["name"] not in names:
                    continue
                desc = t["description"] + (" (asks the user to confirm first)" if t["needs_confirmation"] else "")
                decls.append(types.FunctionDeclaration(name=t["name"], description=desc,
                                                       parameters_json_schema=t["parameters"]))
            if groups is not None and set(GROUPS) - set(groups):
                decls.append(types.FunctionDeclaration(name=USE_TOOLS["name"], description=USE_TOOLS["description"],
                                                       parameters_json_schema=USE_TOOLS["parameters"]))
            self._tools[key] = [types.Tool(function_declarations=decls)]
        return self._tools[key]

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
            for kind, val in self.gemini.stream_turn(st.contents, system=st.system, tools=self._tool_decls(st.groups),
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
                    used = getattr(self.gemini, "last_model_used", None)
                    if st.model and used and used != st.model:
                        # the task moved to another model: keep the history portable from now on
                        from llm.gemini_client import flatten_tool_history
                        st.contents[:] = flatten_tool_history(st.contents)
                    st.contents.append(val)
                    st.model = used or st.model

            if spoken and calls:
                self.event_cb("agent_plan" if st.turn == 0 else "agent_thought", {"text": " ".join(spoken)})
            if not calls and not st.nudged and _ANNOUNCES_ACTION.search(" ".join(spoken)):
                # Lighter models sometimes say "Opening the calculator" and stop without calling a tool.
                from google.genai import types
                st.nudged = True
                st.contents.append(types.Content(role="user", parts=[types.Part.from_text(
                    text="You described an action but didn't call any tool. Call the tools now to actually do it; "
                         "don't repeat what you already said.")]))
                continue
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
            args = dict(fc.args or {})
            if fc.name == "use_tools":   # the model asked for more tool groups: offer them from the next turn
                from core.agent.toolsets import GROUPS
                wanted = [g for g in (args.get("groups") or []) if g in GROUPS]
                st.groups = None if st.groups is None else st.groups | set(wanted)
                self.event_cb("agent_thought", {"text": f"Loading tools: {', '.join(wanted) or 'none'}"})
                st.responses.append(self._response_part(fc, ToolResult(
                    bool(wanted), f"Loaded: {', '.join(wanted)}. Those tools are available now." if wanted
                    else "Unknown group.")))
                continue
            tool = self.registry.get(fc.name)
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
        payload: dict[str, Any] = {"ok": res.ok, "result": (res.message or "")[:8000]}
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
