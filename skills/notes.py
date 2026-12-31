"""
skills/notes.py — Timestamped notes with explicit read vs write intents.

Intent detection is in `classify_notes_intent()`:
    "read my notes" / "what are my notes" / "meri notes padho"   -> read
    "note down buy milk" / "take a note ..." / "add a note ..."  -> write
    "open notepad and ..." / "remember that ..."                 -> None (not notes)
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from core.agent.registry import ToolResult
from core.config import PROJECT_ROOT

NOTES_FILE = PROJECT_ROOT / "data" / "notes.txt"

_READ = re.compile(
    r"\b(read|show|list|tell me|what are|what're|what's in|open|check|recite|padho|sunao|dikhao|batao)\b"
    r".{0,25}\bnotes?\b|\bnotes?\b.{0,20}\b(padho|sunao|dikhao|batao|kya hai|kya hain)\b|^(my )?notes\??$",
    re.I,
)
_WRITE = re.compile(
    r"^(please\s+)?(note down|note that|note:|note\s|take (a|this) note|make a note|add (a )?note|write down|jot down"
    r"|add to (my )?notes|save (a )?note|note karo|note kar lo|likh lo)",
    re.I,
)
_WRITE_PREFIX = re.compile(
    r"^(please\s+)?(note down|note that|note:|note|take (a|this) note( that)?|make a note( that)?( of)?|add (a )?note( that)?"
    r"|write down|jot down|add to (my )?notes|save (a )?note( that)?|note karo|note kar lo|likh lo)[\s:,-]*",
    re.I,
)
_CLEAR = re.compile(r"\b(clear|delete|erase|remove) (all )?(my )?notes\b", re.I)


def classify_notes_intent(text: str) -> str | None:
    t = text.strip().lower()
    if re.search(r"\bnotepad\b", t):
        return None
    if _CLEAR.search(t):
        return "clear"
    if _WRITE.search(t):
        return "write"
    if _READ.search(t):
        return "read"
    return None


def extract_note_body(text: str) -> str:
    body = _WRITE_PREFIX.sub("", text.strip(), count=1).strip()
    return body.rstrip(".").strip()


def add_note(text: str, path: Path = NOTES_FILE) -> ToolResult:
    text = (text or "").strip()
    if not text:
        return ToolResult(False, "What should the note say?")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.now():%Y-%m-%d %H:%M}] {text}\n")
    return ToolResult(True, f"Noted: {text}.", verified=path.read_text(encoding="utf-8").rstrip().endswith(text))


def read_notes(count: int = 5, path: Path = NOTES_FILE) -> ToolResult:
    if not path.exists():
        return ToolResult(True, "You don't have any notes yet.", data=[])
    lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return ToolResult(True, "You don't have any notes yet.", data=[])
    recent = [re.sub(r"^\[[^\]]*\]\s*", "", ln).rstrip(" .") for ln in lines[-count:]]
    if len(recent) == 1:
        return ToolResult(True, f"You have one note: {recent[0]}.", data=recent)
    spoken = "; ".join(recent)
    return ToolResult(True, f"Your last {len(recent)} notes: {spoken}.", data=recent)


def clear_notes(path: Path = NOTES_FILE) -> ToolResult:
    if path.exists():
        backup = path.with_suffix(f".{datetime.now():%Y%m%d%H%M%S}.bak")
        path.rename(backup)
    return ToolResult(True, "All notes cleared. I kept a backup copy.")
