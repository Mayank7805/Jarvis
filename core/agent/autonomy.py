"""
core/agent/autonomy.py — Guardrails for Jarvis acting on its own (the open-world fallback).

  * Risk tiers for every tool call:
        0  read-only (search, read, observe)              act freely
        1  reversible, low impact (open apps, notes)      act, then report
        2  sensitive (send, spend, system config,         plan shown, needs a "yes"
           generated code outside the sandbox,
           anything touching sensitive data)
        3  destructive / irreversible (delete, power      a "yes" every time, never pre-approved
           off, real-money orders, risky clicks)
    Tiers 2 and 3 map to the registry's CONFIRM safety; this module adds the tier number (for the
    HUD, the audit log and dry runs) and escalates calls that touch secrets to tier 2.
  * Undo journal: tools record how to reverse what they did; the kill switch rolls a task back.
  * Audit trail: every autonomous step with the model's stated reason, so "why did you do that?"
    gets an honest answer. Written to data/logs/autonomy.jsonl (logger "jarvis.autonomy").
  * Lessons: a short record of each task (goal, what worked, what failed), stored in long-term
    memory and shown to the model the next time a similar request comes up.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from core.agent.registry import Safety, ToolRegistry

log = logging.getLogger(__name__)
audit_log = logging.getLogger("jarvis.autonomy")

# ── tiers ────────────────────────────────────────────────────────────────

READ_ONLY = {
    "live_price", "web_lookup", "system_info", "top_processes", "read_screen", "recall_fact", "weather", "news",
    "list_windows", "read_window", "browser_open", "browser_read", "browser_look", "browser_nav", "email_summary",
    "calendar_today", "read_notes", "git_status", "market_predict", "market_watchlist", "market_report",
    "market_positions", "wait", "my_location", "list_skills", "list_folder", "largest_files", "network_usage",
    "tv_status",
}
DESTRUCTIVE = {"delete_file", "clear_notes", "market_order", "market_close"}
_RISKY_CLICKS = {"click_element", "click_on_screen", "browser_click"}

# Files that hold secrets: keys, tokens, browser logins, password vaults
_SECRET_FILES = re.compile(
    r"(^|[\\/\s\"'])\.env\b|browser_profile|login data|\bcookies\b|credentials?\.json|token[\w-]*\.json|"
    r"\.ssh\b|id_rsa|id_ed25519|\.pem\b|\.pfx\b|\.kdbx\b|wallet\.dat|microsoft\\(credentials|protect)\b",
    re.I)
# Typing these into a field means handling credentials
_CREDENTIAL_FIELDS = re.compile(r"password|passcode|\bpin\b|\botp\b|\bcvv\b|card number|api[_ -]?key|secret|"
                                r"private[_ -]?key|seed phrase", re.I)
_TYPING_TOOLS = {"browser_type", "set_text", "type_text"}


def sensitive_reason(args: dict, tool: str = "") -> str:
    """Non-empty when a call touches secrets: a secrets file, or typing into a credentials field."""
    for k, v in args.items():
        if any(s in k.lower() for s in ("password", "token", "secret")):
            return f"the {k} field"
        if not isinstance(v, str):
            continue
        m = _SECRET_FILES.search(v)
        if m:
            return f"'{m.group(0).strip()}'"
        if tool in _TYPING_TOOLS and k == "target":
            m = _CREDENTIAL_FIELDS.search(v)
            if m:
                return f"a {m.group(0).lower()} field"
    return ""


# The user's own words asked for closing something (then closing a window is just doing as told)
_ASKED_TO_CLOSE = re.compile(r"\b(close|quit|exit|shut|kill|band karo|band kar)\b", re.I)


def tier_of(registry: ToolRegistry, name: str, args: dict, goal: str = "") -> int:
    """Risk tier of a call. `goal` is the user's request: closing a window loses unsaved work, so the
    agent may only do it unasked-for with a yes (tier 2); when the user asked to close, it's tier 1."""
    tool = registry.get(name)
    if tool is None:
        return 0                                   # unknown tool: the registry refuses it anyway
    if name == "window_action" and args.get("action") == "close":
        return 1 if _ASKED_TO_CLOSE.search(goal or "") else 2
    safety = tool.safety_for(args)
    if safety == Safety.BLOCKED:
        return 3
    if name == "power":
        return 3 if args.get("action") in ("shutdown", "restart") else (2 if args.get("action") == "sleep" else 1)
    if name == "run_command":
        return 0 if safety == Safety.SAFE else 2
    if name == "run_skill":
        return 0 if args.get("sandbox", True) else (2 if safety == Safety.CONFIRM else 1)
    if name == "clipboard":
        return 0 if args.get("action") == "read" else 1
    if name == "find_files":
        return 0 if args.get("open_best") is False else 1
    if safety == Safety.CONFIRM:
        if name in DESTRUCTIVE or name in _RISKY_CLICKS or (name in _TYPING_TOOLS and sensitive_reason(args, name)):
            return 3
        return 2
    if sensitive_reason(args, name):
        return 2
    return 0 if name in READ_ONLY else 1


def needs_yes(registry: ToolRegistry, name: str, args: dict, goal: str = "") -> bool:
    tool = registry.get(name)
    if tool is None or registry.validate(name, args):
        return False                               # invalid calls fail without asking
    return tool.safety_for(args) == Safety.CONFIRM or tier_of(registry, name, args, goal) >= 2


# ── last-chance pause ────────────────────────────────────────────────────
# After the "yes", these wait a few seconds before running, so a misheard yes (or a change of mind)
# can still be stopped: "stop", Escape twice, or the HUD's Cancel. Only actions that can't be taken
# back once done: messages leave, files go, money moves, the PC goes off.

_SENDS = {"whatsapp_send": "Sending it", "email_send": "Sending the email", "email_send_draft": "Sending the email"}
_HOLD_VERBS = {"delete_file": "Deleting it", "clear_notes": "Clearing your notes",
               "market_order": "Placing the order", "market_close": "Closing the position"}


def hold_phrase(registry: ToolRegistry, name: str, args: dict, goal: str = "") -> str:
    """What to announce before a pause ("Sending it"), or "" when this action runs straight away."""
    if name in _SENDS:
        return _SENDS[name]
    if name in _HOLD_VERBS:
        return _HOLD_VERBS[name]
    if name == "power" and args.get("action") in ("shutdown", "restart"):
        return "Shutting down" if args.get("action") == "shutdown" else "Restarting"
    if name in _RISKY_CLICKS and tier_of(registry, name, args, goal) >= 3:
        return "Clicking it"
    tool = registry.get(name)
    if tool is not None and tool.guarded and tool.safety_for(args) == Safety.CONFIRM:
        return "Sending it"
    return ""


def describe_call(name: str, args: dict) -> str:
    values = [v for v in args.values() if not isinstance(v, bool)]       # "(True)" says nothing
    arg = next((str(v) for v in values if isinstance(v, str) and v.strip()), "") or next(
        (str(v) for v in values if isinstance(v, (int, float))), "")
    return name.replace("_", " ") + (f" ({arg[:60]})" if arg else "")


# ── budgets ──────────────────────────────────────────────────────────────

@dataclass
class Budget:
    max_steps: int = 25
    max_seconds: float = 180
    max_model_calls: int = 20      # the free tiers bill per request: this is the cost limit
    max_files: int = 20            # distinct files created / changed / moved by one task
    max_retries: int = 3           # consecutive failed attempts before giving up on a sub-goal

    @classmethod
    def from_cfg(cls, cfg) -> "Budget":
        if cfg is None:
            return cls()
        return cls(max_steps=cfg.max_steps, max_seconds=cfg.max_seconds,
                   max_model_calls=getattr(cfg, "max_model_calls", 20), max_files=getattr(cfg, "max_files", 20),
                   max_retries=getattr(cfg, "max_retries", 3))


# ── undo journal (thread-local so tools can record without plumbing) ─────

_current = threading.local()


@dataclass
class UndoEntry:
    what: str
    undo: Callable[[], Any]


def capture(journal: list | None) -> None:
    """Route record_undo() calls on this thread into `journal` (None = stop capturing)."""
    _current.journal = journal


def record_undo(what: str, undo: Callable[[], Any]) -> None:
    """Called by a tool after a reversible change, e.g. record_undo("volume back to 40", lambda: ...)."""
    journal = getattr(_current, "journal", None)
    if journal is not None:
        journal.append(UndoEntry(what, undo))


def rollback(journal: list) -> tuple[list[str], list[str]]:
    """Undo newest first. Returns (undone, failed) descriptions."""
    undone, failed = [], []
    while journal:
        entry = journal.pop()
        try:
            out = entry.undo()
            ok = getattr(out, "ok", True) if out is not None else True
            (undone if ok else failed).append(entry.what)
        except Exception as e:
            log.warning("rollback of %s failed: %s", entry.what, e)
            failed.append(entry.what)
    return undone, failed


# ── audit trail ──────────────────────────────────────────────────────────

class AuditTrail:
    """Keeps the recent autonomous tasks in memory and appends every event to autonomy.jsonl."""

    def __init__(self, keep: int = 10) -> None:
        self.keep = keep
        self.tasks: list[dict] = []
        self._lock = threading.Lock()

    def start(self, goal: str, dry_run: bool) -> dict:
        task = {"id": uuid.uuid4().hex[:10], "goal": goal[:300], "dry_run": dry_run,
                "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "plan": [], "assumptions": "", "steps": [],
                "outcome": "running", "rolled_back": []}
        with self._lock:
            self.tasks = (self.tasks + [task])[-self.keep:]
        self._write(task, "start", {"goal": task["goal"], "dry_run": dry_run})
        return task

    def plan(self, task: dict, steps: list[str], assumptions: str, confidence: float | None) -> None:
        task["plan"], task["assumptions"], task["confidence"] = steps, assumptions, confidence
        self._write(task, "plan", {"steps": steps, "assumptions": assumptions, "confidence": confidence})

    def step(self, task: dict, **info) -> None:
        task["steps"].append(info)
        self._write(task, "step", info)

    def finish(self, task: dict, outcome: str, **extra) -> None:
        task["outcome"] = outcome
        task.update(extra)
        self._write(task, "end", {"outcome": outcome, **extra})

    def last(self, with_steps: bool = True) -> dict | None:
        with self._lock:
            for t in reversed(self.tasks):
                if t["steps"] or not with_steps:
                    return t
        return None

    @staticmethod
    def _write(task: dict, event: str, data: dict) -> None:
        try:
            audit_log.info(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task["id"], "event": event,
                                       **data}, ensure_ascii=False, default=str))
        except Exception:
            pass


def explain(task: dict) -> str:
    """Plain account of a task from its audit record (used when no model is available, and as the
    model's source of truth for "why did you do that?")."""
    lines = [f"Request: {task['goal']}" + (" (dry run, nothing was executed)" if task.get("dry_run") else "")]
    if task.get("assumptions"):
        lines.append(f"Assumptions I made: {task['assumptions']}")
    if task.get("plan"):
        lines.append("Plan: " + "; ".join(task["plan"]))
    for i, s in enumerate(task["steps"], 1):
        how = "simulated" if s.get("simulated") else ("ok" if s.get("ok") else "failed")
        lines.append(f"Step {i}: {describe_call(s['tool'], s.get('args') or {})}, tier {s.get('tier')}, {how}"
                     + (f", user approved" if s.get("confirmed") else "")
                     + f". Reason given: {s.get('reason') or 'none recorded'}. Result: {s.get('result', '')[:120]}")
    lines.append(f"Outcome: {task.get('outcome')}")
    if task.get("rolled_back"):
        lines.append("Rolled back: " + ", ".join(task["rolled_back"]))
    return "\n".join(lines)


# ── lessons ──────────────────────────────────────────────────────────────

def lesson_from(task: dict) -> str:
    """One short lesson from a finished task, or "" when there is nothing worth keeping."""
    steps = [s for s in task["steps"] if not s.get("simulated")]
    if not steps or task.get("dry_run"):
        return ""
    worked = [describe_call(s["tool"], s.get("args") or {}) for s in steps if s.get("ok")]
    failed = [f"{describe_call(s['tool'], s.get('args') or {})}: {s.get('result', '')[:80]}"
              for s in steps if not s.get("ok")]
    parts = [f"Task '{task['goal'][:120]}' ended {task['outcome']}."]
    if worked:
        parts.append("Worked: " + "; ".join(dict.fromkeys(worked))[:300] + ".")
    if failed:
        parts.append("Failed: " + "; ".join(failed)[:300] + ".")
    if task.get("assumptions"):
        parts.append(f"Assumed: {task['assumptions'][:120]}.")
    return " ".join(parts)


def correction_lesson(task: dict | None, said: str) -> str:
    if task is None:
        return f"The user corrected me: '{said[:200]}'. Follow that next time."
    did = "; ".join(describe_call(s["tool"], s.get("args") or {}) for s in task["steps"][:6]) or "answered directly"
    return (f"For requests like '{task['goal'][:120]}', the user rejected my approach ({did[:200]}) "
            f"and said: '{said[:200]}'. Do it their way next time.")


