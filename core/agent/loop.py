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

Autonomy (core/agent/autonomy.py): every call gets a risk tier (0 read-only … 3 destructive);
tiers 2-3 pause for a yes, calls touching secrets are escalated to tier 2, a dry run executes only
tier-0 tools and simulates the rest, budgets (steps, time, model calls, files, retries in a row)
stop the task with a report, every step is audited with the model's reason, and the kill switch
rolls back what the tools recorded as reversible. `update_plan` lets the model show its live plan
(steps, current step, confidence, assumptions) in the HUD.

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

from core.agent import autonomy
from core.agent.autonomy import AuditTrail, Budget
from core.agent.registry import ToolRegistry, ToolResult
from llm.gemini_client import ToolCallRejected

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

AUTONOMY_RULES = """Open-ended requests (no single tool fits) — reason like a capable human assistant, never say
"I don't know how to do that":
- Work out what the user really wants beyond the literal words. For anything needing 3+ steps, first call
  update_plan with the sub-goals, your confidence (0-1) and any assumption; call it again as steps finish or
  the plan changes.
- Don't ask when a sensible assumption works: make it and say it in a few words ("Assuming the Downloads
  folder."). Ask exactly ONE short question, and stop, only if the action is irreversible or costly, or the
  readings differ a lot. Never ask two questions at once.
- Prefer the lowest-risk, reversible approach first: look before you change anything.
- Do one step, check its result against the sub-goal; if it failed, work out why and try a different way.
- No tool fits? Compose existing tools; load other groups with use_tools; look it up with web_lookup; as a last
  resort write a skill (use_tools build → create_skill, which tests it in a sandbox; then run_skill).
- Before your final report, check the original goal is actually met. Report in one or two sentences.
- Results starting with "DRY RUN" were simulated: describe what you would do; never claim it was done."""

UPDATE_PLAN = {
    "name": "update_plan",
    "description": "Show your plan for a multi-step task on the user's HUD: the sub-goals, which one you are on, "
                   "your confidence that the plan will meet the goal, and any assumption you made.",
    "parameters": {"type": "object", "additionalProperties": False, "required": ["steps"], "properties": {
        "steps": {"type": "array", "minItems": 1, "maxItems": 10, "items": {"type": "string"}},
        "current": {"type": "integer", "minimum": 0, "description": "index of the step in progress"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "assumptions": {"type": "string"}}},
}

_MAX_RESULT_CHARS = 3500       # one tool result in the model's context (~900 tokens)

_LIMIT_NAMES = {"steps": "step", "time": "time", "model_calls": "model-call (cost)", "files": "files-touched",
                "retries": "retry"}


# "Opening the calculator…", "I'll check…", "Let me look…" — an announced action, not an answer
_ANNOUNCES_ACTION = re.compile(r"^\s*(\w+,\s*)?(opening|launching|starting|checking|searching|looking|reading|"
                               r"clicking|typing|running|fetching|getting|finding|closing|navigating|going to|"
                               r"i'?ll|i will|i'?m going to|let me|one moment|on it|sure,? (i'?ll|let me|opening))\b",
                               re.I)


# A tool call the model wrote as text (imitating the portable history format) instead of calling it
_TEXT_CALL = re.compile(r"\[I called tool [\w.-]+ with .*?\]", re.S)
# Telling the user how to do it themselves, or asking permission for harmless work, instead of acting
_INSTRUCTS_USER = re.compile(
    r"\b(open (up )?(file explorer|task manager|settings|control panel|the start menu|powershell|a terminal)|"
    r"go to (settings|the|your)|navigate to|click (on )?(the|start)|in the search box|"
    r"you can (open|use|run|try|check|go|type|press|switch|enable|disable|delete|move)|you could|you should|"
    r"you may want to|i (would )?recommend (creating|opening|using|running|moving|deleting|closing|switching)|"
    r"if you'?d like me to|if you want me to|just let me know|let me know (which|if|what|how)|"
    r"shall i (go ahead|proceed|start)|would you like me to|"
    r"here'?s (a|an|your) (\w+ )?(plan|checklist|guide|list|step)|"
    r"could you (specify|tell me|clarify|confirm|let me know)|which (one|folder|files?|option) (do|would) you)\b",
    re.I)
_WANTS_ACTION = re.compile(
    r"\b(fix|organi[sz]e|clean|tidy|declutter|sort|find|figure out|check|make|prep|prepare|set (me )?up|"
    r"back ?up|free up|speed up|get rid|tell|remind|open|close|start|stop|turn|move|rename|delete|save|send|"
    r"create|schedule|play|show|download|install|update|optimi[sz]e|boost|kill|limit)\b", re.I)
_QUESTION_ONLY = re.compile(r"^\s*(how (do|can|should|to|does)|what (is|are|does|was)|why (is|are|does|do)|"
                            r"explain|can you explain|tell me about|who|when (is|was|did))\b", re.I)
# A final report that claims something was done (not allowed in a dry run)
_CLAIMS_DONE = re.compile(r"\b(i'?ve|i have|has been|have been|is now|are now|done|created|sent|moved|deleted|"
                          r"saved|backed up|removed|closed|installed|turned|set|started|muted|lowered|raised)\b",
                          re.I)


@dataclass
class AgentResult:
    status: str                     # done | needs_confirmation | cancelled | limit | error
    used_tools: bool = False
    prompt: str = ""                # confirmation question when paused
    state: "AgentState | None" = None
    audit: dict | None = None       # this task's audit record (core/agent/autonomy.py)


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
    dry_run: bool = False           # simulate everything above tier 0
    model_calls: int = 0
    files: set = field(default_factory=set)           # files created / changed / moved by this task
    failures: int = 0               # failed tool results in a row
    reason: str = ""                # what the model said in the turn that produced the current calls
    journal: list = field(default_factory=list)       # undo entries (autonomy.record_undo)
    audit: dict = field(default_factory=dict)
    spoken: list = field(default_factory=list)        # sentences already spoken (never say one twice)
    goal: str = ""
    wants_action: bool = False      # the request asks for something to be done, not explained
    nudged_instructions: bool = False
    nudged_text_call: bool = False


class AgentLoop:
    def __init__(self, registry: ToolRegistry, gemini, event_cb: Callable[[str, dict], None] | None = None,
                 max_steps: int = 12, max_seconds: float = 90, thinking_budget: int | None = None,
                 budget: Budget | None = None, audit: AuditTrail | None = None) -> None:
        self.registry = registry
        self.gemini = gemini
        self.event_cb = event_cb or (lambda *a, **k: None)
        self.budget = budget or Budget(max_steps=max_steps, max_seconds=max_seconds)
        self.thinking_budget = thinking_budget
        self.audit = audit or AuditTrail()
        self.cancel_event = threading.Event()
        self.running = threading.Event()
        self._tools: dict = {}
        # undo entries of the last task that finished (done or limit): "undo that" takes them back
        self.last_journal: list = []
        self.last_task: dict | None = None

    @property
    def max_steps(self) -> int:
        return self.budget.max_steps

    @property
    def max_seconds(self) -> float:
        return self.budget.max_seconds

    # ── public ────────────────────────────────

    def cancel(self) -> None:
        self.cancel_event.set()

    def undo_last(self) -> tuple[list[str], list[str]]:
        """Roll back what the last finished task recorded as reversible. Returns (undone, failed)."""
        journal, task = self.last_journal, self.last_task
        self.last_journal = []
        undone, failed = autonomy.rollback(journal)
        if task is not None and (undone or failed):
            task["rolled_back"] = list(task.get("rolled_back") or []) + undone
            self.audit._write(task, "undo", {"undone": undone, "failed": failed})
        return undone, failed

    def _remember_finished(self, st: AgentState) -> None:
        self.last_journal, self.last_task = st.journal, st.audit

    def run(self, text: str, lang: str = "en", history: list[dict] | None = None, system: str = "",
            max_sentences: int = 2, dry_run: bool = False) -> Iterator[str]:
        self.cancel_event.clear()
        from core.agent.toolsets import select_groups
        contents = self.gemini._contents(text, history)
        recent = " ".join(m["content"] for m in (history or [])[-4:] if m.get("role") == "user")
        rules = f"{AGENT_RULES}\n{AUTONOMY_RULES}"
        if dry_run:
            rules += ("\nTHIS IS A DRY RUN: only read-only tools really run; everything else returns a simulated "
                      "'DRY RUN' result. Plan and act as normal, then report what you WOULD do.")
        st = AgentState(contents=contents, system=f"{system}\n\n{rules}".strip(), lang=lang,
                        max_sentences=max_sentences, groups=select_groups(text, recent), dry_run=dry_run,
                        goal=text, wants_action=bool(_WANTS_ACTION.search(text)) and not _QUESTION_ONLY.match(text))
        st.audit = self.audit.start(text, dry_run)
        self.event_cb("agent_start", {"goal": text[:200], "dry_run": dry_run, "task": st.audit["id"],
                                      "budget": {"steps": self.budget.max_steps,
                                                 "model_calls": self.budget.max_model_calls}})
        return (yield from self._guarded(st))

    def resume(self, st: AgentState, approved: bool) -> Iterator[str]:
        self.cancel_event.clear()
        st.started = time.monotonic()  # the wait for "yes" doesn't count against the time limit
        if not st.pending:
            return (yield from self._guarded(st))
        first, rest = st.pending[0], st.pending[1:]
        st.pending = []
        self.running.set()
        try:
            if approved:
                res = self._call(st, first, confirmed=True)
            else:
                res = ToolResult(False, "The user said no, so this was not done. Do not retry it.")
                args = dict(first.args or {})
                self.event_cb("agent_step_done", {"tool": first.name, "ok": False, "message": "declined"})
                self.audit.step(st.audit, tool=first.name, args=autonomy_args(args),
                                tier=autonomy.tier_of(self.registry, first.name, args, st.goal), reason=st.reason,
                                ok=False, result="declined by the user", declined=True)
            st.responses.append(self._response_part(first, res))
            paused = yield from self._run_calls(st, rest)
        finally:
            self.running.clear()
        if paused is not None:
            return paused
        st.turn += 1
        return (yield from self._guarded(st))

    def _guarded(self, st: AgentState) -> Iterator[str]:
        """Run the loop with the task marked as running (the kill switch looks at this)."""
        self.running.set()
        try:
            result: AgentResult = yield from self._loop(st)
        finally:
            self.running.clear()
        result.audit = st.audit
        return result

    # ── internals ─────────────────────────────

    def _tool_decls(self, groups: set | None = None) -> list:
        """Declarations for these tool groups (None = every tool), plus use_tools when some are held back."""
        # keyed on the registry size too: a skill kept mid-session becomes a new tool
        key = (frozenset(groups) if groups is not None else None, len(self.registry.names()))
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
            decls.append(types.FunctionDeclaration(name=UPDATE_PLAN["name"], description=UPDATE_PLAN["description"],
                                                   parameters_json_schema=UPDATE_PLAN["parameters"]))
            self._tools[key] = [types.Tool(function_declarations=decls)]
        return self._tools[key]

    def _loop(self, st: AgentState) -> Iterator[str]:
        used_tools = st.steps > 0
        while True:
            if self.cancel_event.is_set():
                undone, failed = autonomy.rollback(st.journal)
                self.audit.finish(st.audit, "cancelled", rolled_back=undone, rollback_failed=failed)
                self.event_cb("agent_done", {"status": "cancelled", "rolled_back": undone})
                if undone:
                    self.event_cb("agent_rollback", {"undone": undone, "failed": failed})
                yield "Stopped." + (f" I undid: {', '.join(undone)}." if undone else "") + (
                    f" I couldn't undo: {', '.join(failed)}." if failed else "")
                return AgentResult("cancelled", used_tools)
            over = self._over_budget(st)
            if over:
                self.audit.finish(st.audit, "limit", limit=over, steps_used=st.steps, model_calls=st.model_calls)
                self._remember_finished(st)
                self.event_cb("agent_done", {"status": "limit", "limit": over})
                yield self._limit_report(st, over)
                return AgentResult("limit", used_tools)

            calls, spoken, said, held, n = [], [], [], [], 0
            wrote_call = False
            st.model_calls += 1
            try:
                for kind, val in self.gemini.stream_turn(st.contents, system=st.system,
                                                         tools=self._tool_decls(st.groups),
                                                         thinking_budget=self.thinking_budget, prefer=st.model):
                    if kind == "text":
                        if self.cancel_event.is_set():
                            continue
                        clean = _TEXT_CALL.sub("", val).strip()
                        wrote_call = wrote_call or clean != val.strip()
                        if not clean:
                            continue
                        said.append(clean)
                        n += 1
                        if n <= st.max_sentences and clean not in st.spoken:
                            # Hold back what may turn out wrong once the turn ends: advice instead of action
                            # (the model gets sent back to act), and claims in a dry run's report.
                            if (st.dry_run and st.steps > 0) or (
                                    st.wants_action and st.steps == 0 and _INSTRUCTS_USER.search(clean)):
                                held.append(clean)
                                continue
                            spoken.append(clean)
                            st.spoken.append(clean)
                            yield clean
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
            except ToolCallRejected as e:
                # The provider refused a malformed tool call. Tell the model and let it try again
                # (it counts as a failed attempt, so the retry budget still applies).
                self._tool_call_rejected(st, said, str(e))
                continue

            if said and calls:
                st.reason = " ".join(said)[:400]
            if spoken and calls:
                self.event_cb("agent_plan" if st.turn == 0 else "agent_thought", {"text": " ".join(spoken)})
            if not calls and wrote_call and not st.nudged_text_call:
                st.nudged_text_call = True
                self._nudge(st, said, "You wrote a tool call as text instead of calling the tool, so nothing happened. "
                                      "Make a real tool call now; don't repeat what you already said.")
                continue
            if not calls and held and st.wants_action and st.steps == 0 and not st.nudged_instructions:
                st.nudged_instructions = True
                self._nudge(st, said, "Don't tell the user how to do it, ask permission for harmless steps, or ask a "
                                      "question before you've looked: do it yourself with your tools, now. Look first "
                                      "with read-only tools (folders, calendar, email, notes, system, web), then act on "
                                      "a sensible assumption and state it; ask one question only if the action is "
                                      "irreversible or the readings differ a lot. Load more with "
                                      "use_tools (files, system, desktop, browser) if needed. Tools that are risky ask "
                                      "the user for a yes by themselves. Only if no tool can do it, say so in one "
                                      "sentence and do everything around it.")
                continue
            if not calls and not st.nudged and _ANNOUNCES_ACTION.search(" ".join(spoken)):
                # Lighter models sometimes say "Opening the calculator" and stop without calling a tool.
                from google.genai import types
                st.nudged = True
                st.contents.append(types.Content(role="user", parts=[types.Part.from_text(
                    text="You described an action but didn't call any tool. Call the tools now to actually do it; "
                         "don't repeat what you already said.")]))
                continue
            if not calls:
                if st.dry_run:
                    for h in held:
                        if not _CLAIMS_DONE.search(h):
                            yield h
                    summary = self._dry_run_summary(st)
                    if summary:
                        yield summary
                else:
                    for h in held:
                        yield h
                self.audit.finish(st.audit, "done", report=" ".join(said)[:400], steps_used=st.steps,
                                  model_calls=st.model_calls, files=sorted(st.files)[:50])
                self._remember_finished(st)
                self.event_cb("agent_done", {"status": "done", "steps": st.steps, "dry_run": st.dry_run})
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
            if fc.name == "update_plan":   # the model's live plan, for the HUD and the audit log
                self._show_plan(st, args)
                st.responses.append(self._response_part(fc, ToolResult(True, "Plan shown to the user. Carry on.")))
                continue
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
            tier = autonomy.tier_of(self.registry, fc.name, args, st.goal)
            if st.dry_run and tier > 0 and tool is not None:
                res = self._simulate(st, fc, args, tier)
                st.responses.append(self._response_part(fc, res))
                continue
            if autonomy.needs_yes(self.registry, fc.name, args, st.goal):
                secret = autonomy.sensitive_reason(args, fc.name)
                if tool.safety_for(args).value == "confirm":
                    prompt = tool.describe_confirmation(args)
                elif secret:
                    prompt = (f"That would touch sensitive data ({secret}). "
                              f"Shall I go ahead with {autonomy.describe_call(fc.name, args)}?")
                elif fc.name == "window_action":
                    prompt = f"Shall I close {args.get('title', 'that window')}? Anything unsaved there would be lost."
                else:
                    prompt = f"Shall I go ahead with {autonomy.describe_call(fc.name, args)}? It can't be undone."
                st.pending = list(calls[i:])
                self.event_cb("agent_step", {"index": st.steps, "tool": fc.name, "args": _safe_args(args),
                                             "status": "confirm", "tier": tier})
                self.audit.step(st.audit, tool=fc.name, args=autonomy_args(args), tier=tier, reason=st.reason,
                                ok=None, result="asked the user for a yes", awaiting_yes=True)
                yield prompt
                return AgentResult("needs_confirmation", True, prompt=prompt, state=st, audit=st.audit)
            res = self._call(st, fc)
            st.responses.append(self._response_part(fc, res))
        st.contents.append(types.Content(role="user", parts=st.responses))
        st.responses = []
        return None

    def _call(self, st: AgentState, fc, confirmed: bool = False) -> ToolResult:
        args = dict(fc.args or {})
        tier = autonomy.tier_of(self.registry, fc.name, args, st.goal)
        self.event_cb("agent_step", {"index": st.steps, "tool": fc.name, "args": _safe_args(args), "status": "running",
                                     "tier": tier})
        st.steps += 1
        autonomy.capture(st.journal)
        try:
            res = self.registry.call(fc.name, args, confirmed=confirmed)
        finally:
            autonomy.capture(None)
        if isinstance(res.data, dict) and res.data.get("needs_confirmation"):
            res = ToolResult(False, "Needs the user's confirmation, which was not given.")
        if res.ok and res.verified is False:
            res = ToolResult(True, res.message + " (Note: could not verify the window has focus.)", res.data, False)
        if isinstance(res.data, dict):
            st.files.update(str(f) for f in res.data.get("files_written") or [])
        st.failures = 0 if res.ok else st.failures + 1
        self.audit.step(st.audit, tool=fc.name, args=autonomy_args(args), tier=tier, reason=st.reason, ok=res.ok,
                        result=(res.message or "")[:300], confirmed=confirmed)
        self.event_cb("agent_step_done", {"index": st.steps - 1, "tool": fc.name, "ok": res.ok,
                                          "message": (res.message or "")[:160]})
        log.info("agent step %d %s(%s) -> %s %s", st.steps, fc.name, _safe_args(args), res.ok, (res.message or "")[:120])
        if not res.ok and 0 < st.failures <= self.budget.max_retries:
            res = ToolResult(False, f"{res.message} (Failed attempt {st.failures} of {self.budget.max_retries + 1} "
                                    "in a row: work out why, then try a different approach.)", res.data)
        return res

    @staticmethod
    def _nudge(st: AgentState, said: list[str], text: str) -> None:
        from google.genai import types
        if said and not (st.contents and getattr(st.contents[-1], "role", "") == "model"):
            st.contents.append(types.Content(role="model", parts=[types.Part.from_text(text=" ".join(said))]))
        st.contents.append(types.Content(role="user", parts=[types.Part.from_text(text=text)]))

    def _dry_run_summary(self, st: AgentState) -> str:
        steps = st.audit.get("steps", [])
        sim = [s for s in steps if s.get("simulated")]
        if not steps:
            return ""
        if not sim:
            return "That was a dry run, but every step was read-only, so nothing needed simulating."
        would = list(dict.fromkeys(autonomy.describe_call(s["tool"], s.get("args") or {})
                                   + (" (needs your yes)" if (s.get("tier") or 0) >= 2 else "") for s in sim))
        return f"Dry run, so nothing was changed. I would: {'; '.join(would[:8])}."

    def _tool_call_rejected(self, st: AgentState, said: list[str], error: str) -> None:
        from google.genai import types
        log.warning("tool call rejected by the provider: %s", error[:200])
        st.failures += 1
        hint = ("Call only tools you were given, with every required argument. If the tool you need isn't "
                "available, call use_tools to load its group first.")
        if said:
            st.contents.append(types.Content(role="model", parts=[types.Part.from_text(text=" ".join(said))]))
        st.contents.append(types.Content(role="user", parts=[types.Part.from_text(
            text=f"Your last tool call was rejected and nothing was executed: {error[:300]}. {hint} "
                 "Don't repeat what you already said; just make the corrected call.")]))
        self.audit.step(st.audit, tool="(rejected call)", args={}, tier=0, reason=st.reason, ok=False,
                        result=error[:300])
        self.event_cb("agent_thought", {"text": "Fixing a malformed tool call"})

    def _simulate(self, st: AgentState, fc, args: dict, tier: int) -> ToolResult:
        """Dry run: record what would happen instead of doing it."""
        what = autonomy.describe_call(fc.name, args)
        ask = " It would ask the user for a yes first." if autonomy.needs_yes(self.registry, fc.name, args, st.goal) else ""
        self.event_cb("agent_step", {"index": st.steps, "tool": fc.name, "args": _safe_args(args), "status": "running",
                                     "tier": tier, "simulated": True})
        st.steps += 1
        msg = f"DRY RUN: not executed. Would {what} (risk tier {tier}).{ask} Assume it succeeds and continue planning."
        self.audit.step(st.audit, tool=fc.name, args=autonomy_args(args), tier=tier, reason=st.reason, ok=True,
                        result="simulated", simulated=True)
        self.event_cb("agent_step_done", {"index": st.steps - 1, "tool": fc.name, "ok": True,
                                          "message": "simulated (dry run)", "simulated": True})
        return ToolResult(True, msg)

    def _show_plan(self, st: AgentState, args: dict) -> None:
        steps = [str(x)[:120] for x in (args.get("steps") or [])][:10]
        conf = args.get("confidence")
        conf = max(0.0, min(1.0, float(conf))) if isinstance(conf, (int, float)) else None
        current = args.get("current") if isinstance(args.get("current"), int) else 0
        assumptions = str(args.get("assumptions") or "")[:200]
        if not st.audit.get("plan") or st.audit["plan"] != steps or assumptions:
            self.audit.plan(st.audit, steps, assumptions, conf)
        if not st.reason and steps:
            st.reason = f"working on: {steps[min(current, len(steps) - 1)]}"
        elif steps:
            st.reason = (st.reason.split(" [step: ")[0] + f" [step: {steps[min(current, len(steps) - 1)]}]")[:400]
        self.event_cb("agent_plan_update", {"steps": steps, "current": current, "confidence": conf,
                                            "assumptions": assumptions})

    def _over_budget(self, st: AgentState) -> str:
        b = self.budget
        if st.steps >= b.max_steps:
            return "steps"
        if time.monotonic() - st.started > b.max_seconds:
            return "time"
        if st.model_calls >= b.max_model_calls:
            return "model_calls"
        if len(st.files) > b.max_files:
            return "files"
        if st.failures > b.max_retries:
            return "retries"
        return ""

    def _limit_report(self, st: AgentState, over: str) -> str:
        done = [s for s in st.audit.get("steps", []) if s.get("ok")]
        if over == "retries":
            last = next((s for s in reversed(st.audit.get("steps", [])) if s.get("ok") is False), None)
            why = f" The last error was: {last['result'][:120]}" if last else ""
            return (f"I've stopped: that failed {st.failures} times in a row, even trying different ways.{why}")
        return (f"I've stopped here: this task hit its {_LIMIT_NAMES[over]} limit after {st.steps} steps"
                + (f", with {len(done)} of them done." if done else ".") )

    @staticmethod
    def _response_part(fc, res: ToolResult):
        from google.genai import types
        msg = res.message or ""
        if len(msg) > _MAX_RESULT_CHARS:   # Groq's free tier refuses requests over ~8k tokens (413)
            msg = msg[:_MAX_RESULT_CHARS] + f" …(cut: {len(msg) - _MAX_RESULT_CHARS} more characters)"
        payload: dict[str, Any] = {"ok": res.ok, "result": msg}
        return types.Part(function_response=types.FunctionResponse(id=getattr(fc, "id", None), name=fc.name,
                                                                   response=payload))


def autonomy_args(args: dict) -> dict:
    return _safe_args(args)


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
