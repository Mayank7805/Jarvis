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

from core.agent import autonomy, claims, send_guard
from core.agent.autonomy import AuditTrail, Budget
from core.agent.registry import ToolRegistry, ToolResult
from core.turn import STOP, TAKEOVER, Turn, TurnCancelled, bind, current_turn
from llm.gemini_client import ToolCallRejected

log = logging.getLogger(__name__)

AGENT_RULES = """You act on the user's Windows PC and home through the tools. Chat and general knowledge need no tools.
Facts:
- Never state a current price, rate, score or news fact from memory. Prices/rates: live_price. Other live facts:
  web_lookup. If tools fail, say you couldn't check; don't guess. Every number you give says its source and
  time, briefly (e.g. "46,500 dollars on Binance, as of 11:39").
- If the user says you're wrong, check again with a tool before replying, then say plainly who was right, with
  the source. Never just agree or invent an explanation. Never promise to learn or do better.
- Charts: browser_open then browser_look; never describe levels you haven't seen.
Acting:
- Solve it with your tools instead of telling the user how. If something is off (e.g. location), turn it on
  with its tool, then finish. Never say "I can't" while a tool could do it.
- Two or more actions: first one short plan sentence, then the tools. Read every result; if one failed try
  another way once, then say what went wrong. Say sent / checked / changed / shown only for what a tool did in
  this turn; route figures only from directions, called now. Never invent tools.
- Confirmations are handled for you: just call the tool. Don't ask what to do next when it's obvious.
- Give the answer once, after the results: a short spoken report, no markdown, no step narration.
Showing:
- The World Monitor is your own HUD panel, not an app (never open_app it). Show things in the World Monitor by default
  (show_in_monitor, my_location, maps). Research yourself (web_lookup) and give the answer; routes: directions;
  places nearby: nearby_places. Never send the user to Google or Chrome; open a browser only if they say so."""

TRADING_RULES = """Trading (real money): Never offer, suggest or place an order unless the user clearly tells you to
place / execute a trade. "Should I buy?" is a question: give the analysis and view, no order offer. If a buy/sell
utterance is unclear, ask. Views come from the prediction service's signal: say so; no guarantee."""

PC_RULES = """Operating apps and sites:
- Desktop apps: open_app or window_action(focus), read_window for numbered controls, then click_element /
  set_text by number; read again after changes; click_on_screen if a control isn't listed. To type into a new
  editor: open_app, new_document, type_text(window=...).
- WhatsApp messages: whatsapp_send(contact, message) does the whole send, asks once and checks the chat; WhatsApp
  can't be driven by hand. A corrected name or text: call it again with the correction.
- Sites: browser_open, browser_read, then browser_click / browser_type by number. Never browser_open a search
  engine (captcha): use web_lookup. Report what the app or page actually shows, read back.
- Never buy, pay, send, post, delete or submit anything the user didn't clearly ask for."""

AUTONOMY_RULES = """Multi-step tasks: work out what the user really wants. 3+ steps: call update_plan (sub-goals,
confidence, assumptions) and update it as you go. Make sensible assumptions and say them briefly; ask ONE short
question only if the action is irreversible or costly. Look before you change; prefer reversible steps; check each
result against the goal. No tool fits: combine tools, use_tools for more, web_lookup, or as a last resort write a
skill (use_tools build, create_skill). Results starting "DRY RUN" were simulated: never claim they were done."""


TV_RULES = """The TV on this WiFi: tv_control / tv_status / tv_pair. "On the TV" / "TV pe" means the TV, never the PC, a
browser or the World Monitor; so do Netflix, Prime Video, Hotstar etc. unless the user names the PC or a browser.
A title on an app: tv_control(action="watch", value=title, app=app). A YouTube video or song: action="youtube".
Not paired yet: tv_pair, then ask the user for the code on the TV screen and call tv_pair(code=...)."""


def rules_for(groups, task: bool) -> str:
    """The rules a request needs: the base always, the rest only when its tools are offered."""
    parts = [AGENT_RULES]
    if groups is None or "market" in groups:
        parts.append(TRADING_RULES)
    if groups is None or {"desktop", "browser"} & set(groups):
        parts.append(PC_RULES)
    if groups is None or "tv" in groups:
        parts.append(TV_RULES)
    if task:
        parts.append(AUTONOMY_RULES)
    return "\n".join(parts)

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
    task: bool = True               # multi-step task: offer update_plan (plain questions don't need it)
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
    wins: list = field(default_factory=list)          # claims.Win: tools that succeeded in this turn
    nudged_claim: bool = False      # already told once that it claimed something no tool did
    turn_token: Turn | None = None  # the user's turn this run works for: its cancel flag stops the run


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
        # The newest run. Each run keeps its own turn (cancel flag) and its own running / acting flags, so an
        # older run that is still winding down can neither be revived by a newer one nor disturb it.
        self._turn = Turn("direct")
        self.running = threading.Event()
        # set once a tool has run in the current task: from then on the user talking over Jarvis
        # must not cut the task off between steps (core/barge_in.py); a plain chat reply stays interruptible
        self.acting = threading.Event()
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

    def cancel(self, rollback: bool = True) -> None:
        """Stop at the next step. rollback=False (the user grabbed the mouse): keep what was done.
        A later cancel that asks for a rollback (kill switch) still gets one."""
        self._turn.cancel(STOP if rollback else TAKEOVER, rollback)

    @property
    def cancel_event(self) -> threading.Event:
        return self._turn.cancelled

    @property
    def rollback_on_cancel(self) -> bool:
        """What the newest run does when it is cancelled (True unless a takeover said to leave things alone)."""
        return self._turn.rollback or not self._turn.cancelled.is_set()

    def _adopt(self, st: AgentState) -> None:
        """This run belongs to the turn bound to this thread (or to one of its own when called directly)."""
        st.turn_token = current_turn() or Turn("direct")
        if st.turn_token.id >= self._turn.id:
            self._turn, self.running, self.acting = st.turn_token, threading.Event(), threading.Event()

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
        from core.agent.toolsets import select_groups
        from core.text import language_reminder
        contents = self.gemini._contents(text + language_reminder(lang), _trim_history(history))
        recent = " ".join(m["content"] for m in (history or [])[-4:] if m.get("role") == "user")
        groups = select_groups(text, recent)
        # a task (vs a question or chat) gets the multi-step rules and the plan tool
        task = bool(_WANTS_ACTION.search(text)) and not _QUESTION_ONLY.match(text) and len(text.split()) > 5
        rules = rules_for(groups, task)
        if dry_run:
            rules += ("\nTHIS IS A DRY RUN: only read-only tools really run; everything else returns a simulated "
                      "'DRY RUN' result. Plan and act as normal, then report what you WOULD do.")
        st = AgentState(contents=contents, system=f"{system}\n\n{rules}".strip(), lang=lang,
                        max_sentences=max_sentences, groups=groups, dry_run=dry_run, task=task,
                        goal=text, wants_action=bool(_WANTS_ACTION.search(text)) and not _QUESTION_ONLY.match(text))
        self._adopt(st)
        st.audit = self.audit.start(text, dry_run)
        self.event_cb("agent_start", {"goal": text[:200], "dry_run": dry_run, "task": st.audit["id"],
                                      "budget": {"steps": self.budget.max_steps,
                                                 "model_calls": self.budget.max_model_calls}})
        return (yield from self._guarded(st))

    def resume(self, st: AgentState, approved: bool) -> Iterator[str]:
        self._adopt(st)
        st.started = time.monotonic()  # the wait for "yes" doesn't count against the time limit
        if not st.pending:
            return (yield from self._guarded(st))
        first, rest = st.pending[0], st.pending[1:]
        st.pending = []
        running, acting = self.running, self.acting
        running.set()
        try:
            if approved:
                res = self._call(st, first, confirmed=True)
            else:
                args = dict(first.args or {})
                res = ToolResult(False, "The user said no, so this was not done. Do not retry it.")
                if send_guard.is_send(first.name, args):        # a no to sending ends it: no other route
                    res = ToolResult(False, "Okay, I haven't sent it.", {"send_stopped": True})
                self.event_cb("agent_step_done", {"tool": first.name, "ok": False, "message": "declined"})
                self.audit.step(st.audit, tool=first.name, args=autonomy_args(args),
                                tier=autonomy.tier_of(self.registry, first.name, args, st.goal), reason=st.reason,
                                ok=False, result="declined by the user", declined=True)
            st.responses.append(self._response_part(first, res))
            paused = (yield from self._send_stopped(st, res)) or (yield from self._run_calls(st, rest))
        finally:
            running.clear()
            acting.clear()
        if paused is not None:
            return paused
        st.turn += 1
        return (yield from self._guarded(st))

    def _guarded(self, st: AgentState) -> Iterator[str]:
        """Run the loop with the task marked as running (the kill switch looks at this)."""
        running, acting = self.running, self.acting
        running.set()
        try:
            result: AgentResult = yield from self._loop(st)
        finally:
            running.clear()
            acting.clear()
        result.audit = st.audit
        return result

    # ── internals ─────────────────────────────

    def _tool_decls(self, groups: set | None = None, task: bool = True) -> list:
        """Declarations for these tool groups (None = every tool), plus use_tools when some are held back."""
        # keyed on the registry size too: a skill kept mid-session becomes a new tool
        key = (frozenset(groups) if groups is not None else None, len(self.registry.names()), task)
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
                                                       parameters_json_schema=_compact_schema(t["parameters"])))
            if groups is not None and set(GROUPS) - set(groups):
                decls.append(types.FunctionDeclaration(name=USE_TOOLS["name"], description=USE_TOOLS["description"],
                                                       parameters_json_schema=USE_TOOLS["parameters"]))
            if task:
                decls.append(types.FunctionDeclaration(name=UPDATE_PLAN["name"], description=UPDATE_PLAN["description"],
                                                       parameters_json_schema=UPDATE_PLAN["parameters"]))
            self._tools[key] = [types.Tool(function_declarations=decls)]
        return self._tools[key]

    def _loop(self, st: AgentState) -> Iterator[str]:
        used_tools = st.steps > 0
        while True:
            if st.turn_token.cancelled.is_set():
                if not st.turn_token.rollback:       # taken over, or a newer request: leave things as they are
                    took_over = st.turn_token.reason == TAKEOVER
                    self.audit.finish(st.audit, "cancelled", taken_over=took_over, why=st.turn_token.reason,
                                      steps_used=st.steps)
                    self._remember_finished(st)      # "undo that" can still take the steps back
                    self.event_cb("agent_done", {"status": "cancelled", "taken_over": took_over})
                    if took_over:
                        yield "Okay, it's all yours. I've stopped."
                    return AgentResult("cancelled", used_tools)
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
            doubts, after = [], []            # claims no tool backs, and what was said after one
            wrote_call = False
            st.model_calls += 1
            try:
                for kind, val in self.gemini.stream_turn(st.contents, system=st.system,
                                                         tools=self._tool_decls(st.groups, st.task),
                                                         thinking_budget=self.thinking_budget, prefer=st.model):
                    if kind == "text":
                        if st.turn_token.cancelled.is_set():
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
                            wrong = "" if st.dry_run else claims.problem(clean, st.wins, st.goal)
                            if wrong or doubts:
                                doubts.append(wrong or "claim")
                                after.append(clean)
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
            except TurnCancelled:
                continue                     # handled at the top of the loop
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
            if doubts and not calls:
                log.warning("Not said, no tool did it: %s", " ".join(after)[:300])
                said = [x for x in said if x not in after]
                if not st.nudged_claim:
                    st.nudged_claim = True
                    st.contents.append(types_user(claims.NUDGE))
                    continue
                line = claims.honest(doubts, st.wins)
                said.append(line)
                yield line
            if not calls and not doubts and held and st.wants_action and st.steps == 0 and not st.nudged_instructions:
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
            if not calls and not doubts and not st.nudged and _ANNOUNCES_ACTION.search(" ".join(spoken)):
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
                        if not claims.problem(h, st.wins, st.goal):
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
            if st.turn_token.cancelled.is_set():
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
                asked = args.get("groups") or []
                asked = [asked] if isinstance(asked, str) else asked
                wanted = [g for g in asked if g in GROUPS]
                new = set(wanted) - (st.groups or set())
                st.groups = None if st.groups is None else st.groups | set(wanted)
                st.task = True
                extra = "\n".join(r for g, r in (("market", TRADING_RULES), ("desktop", PC_RULES), ("browser", PC_RULES))
                                  if g in new)
                self.event_cb("agent_thought", {"text": f"Loading tools: {', '.join(wanted) or 'none'}"})
                st.responses.append(self._response_part(fc, ToolResult(
                    bool(wanted), (f"Loaded: {', '.join(wanted)}. Those tools are available now."
                                   + (f"\n{extra}" if extra else "")) if wanted else
                    "Say which groups, e.g. use_tools(groups=[\"desktop\"]). Groups: " + ", ".join(sorted(GROUPS)))))
                continue
            tool = self.registry.get(fc.name)
            tier = autonomy.tier_of(self.registry, fc.name, args, st.goal)
            if st.dry_run and tier > 0 and tool is not None:
                res = self._simulate(st, fc, args, tier)
                st.responses.append(self._response_part(fc, res))
                continue
            blocked = tool is not None and tool.guarded and (send_guard.check(fc.name, args) or _OK).refuse
            if not blocked and autonomy.needs_yes(self.registry, fc.name, args, st.goal):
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
            ended = yield from self._send_stopped(st, res)
            if ended is not None:
                return ended
        st.contents.append(types.Content(role="user", parts=st.responses))
        st.responses = []
        return None

    def _send_stopped(self, st: AgentState, res: ToolResult) -> Iterator[str]:
        """A send was refused, declined or couldn't be confirmed: say so and end the task here. The model gets no
        further turn, so it can neither try another way nor call it sent."""
        if not (isinstance(res.data, dict) and res.data.get("send_stopped")):
            return None
        self.audit.finish(st.audit, "failed", report=res.message, steps_used=st.steps, model_calls=st.model_calls,
                          why="send stopped")
        self._remember_finished(st)
        self.event_cb("agent_done", {"status": "failed", "steps": st.steps})
        yield res.message
        return AgentResult("failed", True)

    def _call(self, st: AgentState, fc, confirmed: bool = False) -> ToolResult:
        args = dict(fc.args or {})
        tier = autonomy.tier_of(self.registry, fc.name, args, st.goal)
        self.event_cb("agent_step", {"index": st.steps, "tool": fc.name, "args": _safe_args(args), "status": "running",
                                     "tier": tier})
        self.acting.set()
        st.steps += 1
        autonomy.capture(st.journal)
        try:
            with bind(st.turn_token):        # the registry checks this turn's cancel flag right before the tool runs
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
        if res.ok:
            st.wins.append(claims.Win(fc.name, res.message or "", res.verified))
        self.audit.step(st.audit, tool=fc.name, args=autonomy_args(args), tier=tier, reason=st.reason, ok=res.ok,
                        result=(res.message or "")[:300], confirmed=confirmed)
        self.event_cb("agent_step_done", {"index": st.steps - 1, "tool": fc.name, "ok": res.ok,
                                          "message": (res.message or "")[:160]})
        log.info("agent step %d %s(%s) -> %s %s", st.steps, fc.name, _safe_args(args), res.ok, (res.message or "")[:120])
        if not res.ok and not (isinstance(res.data, dict) and res.data.get("send_stopped")) and 0 < st.failures <= self.budget.max_retries:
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


_OK = send_guard.Verdict()


def types_user(text: str):
    from google.genai import types
    return types.Content(role="user", parts=[types.Part.from_text(text=text)])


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


def _compact_schema(schema):
    """The tool schema as sent to the model, without what costs tokens and tells it nothing
    (additionalProperties, minLength 1). The registry still validates calls against the full schema."""
    if isinstance(schema, dict):
        return {k: _compact_schema(v) for k, v in schema.items()
                if k != "additionalProperties" and not (k == "minLength" and v == 1)}
    if isinstance(schema, list):
        return [_compact_schema(v) for v in schema]
    return schema


_HISTORY_TURNS = 6          # messages of earlier conversation sent with a task
_HISTORY_CHARS = 300        # per message; old tool reports and long answers are cut


def _trim_history(history: list[dict] | None) -> list[dict]:
    """Recent conversation for the model: the last few messages, each cut short. Every turn re-sends the
    history, so this is a large share of each request's tokens."""
    out = []
    for m in (history or [])[-_HISTORY_TURNS:]:
        c = m.get("content") or ""
        out.append({**m, "content": c if len(c) <= _HISTORY_CHARS else c[:_HISTORY_CHARS].rsplit(" ", 1)[0] + " …"})
    return out
