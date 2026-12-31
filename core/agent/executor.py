"""
core/agent/executor.py — Plan -> execute -> verify loop.

For each step:
  * CONFIRM tools pause the plan and return a question; the rest of the plan
    resumes after a spoken "yes" (see Session.pending).
  * failures are retried once (for flaky UI tools), then the Gemini planner is
    asked for a corrected plan for the remaining goal (max one re-plan).
  * verification: open_app must confirm its window before we type into it;
    otherwise we stop rather than type into the wrong window.
Returns a one-sentence spoken report.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from core.agent.registry import ToolRegistry, ToolResult

log = logging.getLogger(__name__)

RETRYABLE = {"open_app", "type_text", "press_keys", "read_screen", "play_music", "set_volume", "weather", "news"}
# Tools whose message IS the answer (read it out verbatim rather than summarising)
INFORMATIONAL = {"read_screen", "read_notes", "weather", "news", "system_info", "email_summary", "calendar_today",
                 "git_status", "clipboard", "recall_fact", "draft_message", "email_draft"}
_FOCUS_DEPENDENT = {"type_text", "press_keys"}


@dataclass
class Outcome:
    status: str                      # "done" | "partial" | "failed" | "needs_confirmation" | "cancelled"
    speech: str
    results: list[ToolResult] = field(default_factory=list)
    pending_steps: list[dict] = field(default_factory=list)
    done_messages: list[str] = field(default_factory=list)


def compose_report(messages: list[str]) -> str:
    """Join step messages into one sentence: 'Opened Notepad and typed it.'"""
    msgs = [m.strip().rstrip(".") for m in messages if m and m.strip()]
    if not msgs:
        return "Done."
    if len(msgs) == 1:
        return msgs[0] + "."
    # lower-case the first letter of later parts unless it's an acronym ("VS Code")
    lowered = [msgs[0]] + [(m[0].lower() + m[1:]) if len(m) > 1 and m[1].islower() else m for m in msgs[1:]]
    return ", ".join(lowered[:-1]) + " and " + lowered[-1] + "."


class Executor:
    def __init__(self, registry: ToolRegistry, planner=None, event_cb=None) -> None:
        self.registry = registry
        self.planner = planner          # GeminiPlanner or None (offline)
        self.event_cb = event_cb or (lambda *a, **k: None)

    def run(self, steps: list[dict], goal: str = "", lang: str = "en", confirmed_first: bool = False,
            prior_messages: list[str] | None = None) -> Outcome:
        messages = list(prior_messages or [])
        results: list[ToolResult] = []
        info_answers: list[str] = []
        replanned = False
        i = 0
        steps = [dict(s) for s in steps]
        while i < len(steps):
            step = steps[i]
            tool, args = step["tool"], dict(step.get("args") or {})
            self.event_cb("agent_step", {"index": i, "total": len(steps), "tool": tool, "args": _safe_args(args)})
            res = self.registry.call(tool, args, confirmed=(confirmed_first and i == 0))

            if isinstance(res.data, dict) and res.data.get("cancelled"):      # this turn was stopped or replaced
                return Outcome("cancelled", compose_report(messages) if messages else "Cancelled.", results,
                               done_messages=messages)
            if isinstance(res.data, dict) and res.data.get("needs_confirmation"):
                return Outcome("needs_confirmation", res.message, results, steps[i:], messages)

            if isinstance(res.data, dict) and res.data.get("send_stopped"):   # never retried, never re-planned
                done = f"{compose_report(messages)} " if messages else ""
                return Outcome("failed", done + res.message, [*results, res], done_messages=messages)

            if not res.ok and tool in RETRYABLE:
                log.info("Retrying %s after: %s", tool, res.message)
                res = self.registry.call(tool, args, confirmed=(confirmed_first and i == 0))
                if isinstance(res.data, dict) and res.data.get("cancelled"):
                    return Outcome("cancelled", compose_report(messages) if messages else "Cancelled.", results,
                                   done_messages=messages)

            # Verification gate: don't type/press into a window we couldn't confirm.
            nxt = steps[i + 1]["tool"] if i + 1 < len(steps) else None
            if res.ok and res.verified is False and nxt in _FOCUS_DEPENDENT | {"new_document"}:
                res = ToolResult(False, f"I opened {args.get('name', 'the app')} but couldn't confirm its window, "
                                        "so I didn't type anything")
            if tool == "new_document" and not res.ok:
                results.append(res)
                failure = res.message.rstrip(".")
                return Outcome("partial" if messages else "failed",
                               (f"{compose_report(messages)[:-1]}, but {failure[0].lower() + failure[1:]}." if messages
                                else failure + "."), results, done_messages=messages)

            results.append(res)
            if res.ok:
                if tool in INFORMATIONAL:
                    info_answers.append(res.message)
                elif res.message:
                    messages.append(res.message)
                i += 1
                continue

            # Failure: try one re-plan for the remaining goal
            if self.planner is not None and not replanned and goal:
                replanned = True
                try:
                    new_steps, _ = self.planner.plan(goal, lang=lang, error=f"step '{tool}' failed: {res.message}. "
                                                     f"Already done: {'; '.join(messages) or 'nothing'}")
                except Exception as e:
                    log.warning("Re-plan failed: %s", e)
                    new_steps = []
                if new_steps and new_steps != steps[i:] and not _same_call(new_steps[0], step):
                    log.info("Re-planned remaining steps: %s", new_steps)
                    steps = steps[:i] + new_steps
                    continue
            failure = res.message.rstrip(".")
            if messages:
                return Outcome("partial", f"{compose_report(messages)[:-1]}, but {failure[0].lower() + failure[1:]}.",
                               results, done_messages=messages)
            return Outcome("failed", failure + ".", results, done_messages=messages)

        speech = " ".join(info_answers)
        if messages:
            report = compose_report(messages)
            speech = f"{report} {speech}".strip() if speech else report
        return Outcome("done", speech or "Done.", results, done_messages=messages)


def _same_call(a: dict, b: dict) -> bool:
    """The same tool with the same values, perhaps under other names (app= / value=): trying it again won't help."""
    def values(s: dict) -> list[str]:
        return sorted(str(v).lower() for v in (s.get("args") or {}).values())
    return a.get("tool") == b.get("tool") and values(a) == values(b)


def _safe_args(args: dict) -> dict:
    return {k: (v[:80] + "..." if isinstance(v, str) and len(v) > 80 else v) for k, v in args.items()}


def classify_confirmation(text: str) -> str | None:
    """"yes" / "no" when the whole reply is one (core/answers.py), else None."""
    from core.answers import read_answer
    kind = read_answer(text)
    return kind if kind in ("yes", "no") else None
