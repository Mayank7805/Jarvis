"""
core/agent/registry.py — JSON-schema tool registry with safety levels.

    SAFE     run immediately
    CONFIRM  needs a spoken "yes" first (delete, shutdown, send email/message, ...)
    BLOCKED  never runs (raw shell, generated code) — the call is refused and logged

Every call (including refused ones) is appended to data/logs/tools.jsonl.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

import jsonschema  # already installed (chromadb dependency); pinned in requirements.txt

from core.turn import current_turn

log = logging.getLogger(__name__)
tool_log = logging.getLogger("jarvis.tools")


class Safety(str, Enum):
    SAFE = "safe"
    CONFIRM = "confirm"
    BLOCKED = "blocked"


@dataclass
class ToolResult:
    ok: bool
    message: str                 # short, speakable summary ("Opened Notepad.")
    data: Any = None
    verified: bool | None = None  # None = no verification possible


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    func: Callable[..., ToolResult | str] | None
    safety: Safety = Safety.SAFE
    # Optional: decide safety per-call (e.g. lock=SAFE, shutdown=CONFIRM)
    safety_fn: Callable[[dict], Safety] | None = None
    confirm_text: Callable[[dict], str] | None = None
    examples: list[str] = field(default_factory=list)

    def safety_for(self, args: dict) -> Safety:
        return self.safety_fn(args) if self.safety_fn else self.safety

    def describe_confirmation(self, args: dict) -> str:
        if self.confirm_text:
            return self.confirm_text(args)
        return f"Should I run {self.name.replace('_', ' ')}?"


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        # Tools that act take turns: a step still finishing for a cancelled request never overlaps the next one's
        self._acting = threading.RLock()

    def register(self, tool: Tool) -> Tool:
        jsonschema.Draft7Validator.check_schema(tool.parameters)
        self._tools[tool.name] = tool
        return tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def catalog(self, include_blocked: bool = False) -> list[dict]:
        """Compact tool list for the planner prompt."""
        out = []
        for t in self._tools.values():
            if t.safety == Safety.BLOCKED and not include_blocked:
                continue
            out.append({"name": t.name, "description": t.description, "parameters": t.parameters,
                        "needs_confirmation": t.safety == Safety.CONFIRM})
        return out

    def validate(self, name: str, args: dict) -> str | None:
        tool = self._tools.get(name)
        if tool is None:
            return f"unknown tool '{name}'"
        try:
            jsonschema.validate(args, tool.parameters)
        except jsonschema.ValidationError as e:
            return f"bad arguments for {name}: {e.message}"
        return None

    def call(self, name: str, args: dict | None = None, confirmed: bool = False) -> ToolResult:
        args = dict(args or {})
        t0 = time.perf_counter()
        status, result = "ok", None
        try:
            status, result = self._call(name, args, confirmed)
        except Exception as e:  # a tool must never take down the voice loop
            log.exception("Tool %s crashed", name)
            status, result = "error", ToolResult(False, f"{name.replace('_', ' ')} failed: {e}")
        finally:
            try:
                tool_log.info(json.dumps({
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "tool": name, "args": _redact(args),
                    "status": status, "ms": round((time.perf_counter() - t0) * 1000),
                    "message": result.message[:200] if result else "",
                }, ensure_ascii=False, default=str))
            except Exception:
                pass
        return result

    def _call(self, name: str, args: dict, confirmed: bool) -> tuple[str, ToolResult]:
        err = self.validate(name, args)
        if err:
            return "invalid", ToolResult(False, err)
        tool = self._tools[name]
        safety = tool.safety_for(args)
        if safety == Safety.BLOCKED or tool.func is None:
            return "blocked", ToolResult(False, f"{name.replace('_', ' ')} is blocked for safety.")
        if safety == Safety.CONFIRM and not confirmed:
            return "needs_confirmation", ToolResult(False, tool.describe_confirmation(args),
                                                    data={"needs_confirmation": True})
        turn = current_turn()
        locked = self._wait_to_act(name, turn)
        try:
            # The last thing before the tool runs: has this turn been stopped or replaced?
            if turn is not None and not turn.begin_step(name):
                return "cancelled", ToolResult(False, "Cancelled before it started.", data={"cancelled": True})
            result = None
            try:
                out = tool.func(**args)
                result = out if isinstance(out, ToolResult) else ToolResult(True, str(out))
            finally:
                if turn is not None:
                    turn.end_step(name, result or ToolResult(False, f"{name.replace('_', ' ')} failed."))
        finally:
            if locked:
                self._acting.release()
        return ("ok" if result.ok else "failed"), result

    def _wait_to_act(self, name: str, turn) -> bool:
        from core.agent.autonomy import READ_ONLY     # autonomy imports this module
        if name in READ_ONLY:
            return False
        while not self._acting.acquire(timeout=0.05):
            if turn is not None and turn.cancelled.is_set():
                return False                          # begin_step() refuses it
        return True


def _redact(args: dict) -> dict:
    out = {}
    for k, v in args.items():
        if any(s in k.lower() for s in ("password", "token", "secret")):
            out[k] = "***"
        elif isinstance(v, str) and len(v) > 300:
            out[k] = v[:300] + "..."
        else:
            out[k] = v
    return out
