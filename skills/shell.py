"""
skills/shell.py — run_command: let the agent run Windows commands, with three tiers.

  SAFE     read-only commands from an allowlist with no chaining/redirection
           (tasklist, ipconfig, git status, pip list, ...): run straight away
  CONFIRM  anything else: the exact command is read out and needs a "yes"
  BLOCKED  destructive system commands (format, diskpart, bcdedit, wiping a drive...)

Output is captured (60 s timeout) and trimmed for the model. Generated scripts are still never
executed: the old run_shell / run_python tools stay blocked.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from core.agent.registry import Safety, ToolResult

_META = re.compile(r"[&|;<>^`\n\r]|\$\(")

# first word (+ optional sub-command) → read-only
_READ_ONLY = [
    r"tasklist\b", r"ipconfig\b", r"systeminfo\b", r"hostname\b", r"whoami\b", r"ver\b", r"where\b",
    r"ping\b", r"tracert\b", r"nslookup\b", r"netstat\b", r"getmac\b", r"dir\b", r"tree\b",
    r"nvidia-smi\b", r"wmic\s+(cpu|os|memorychip|diskdrive|logicaldisk|path)\b.*\bget\b", r"driverquery\b",
    r"git\s+(status|log|diff|branch|remote|show|stash list)\b", r"python\s+--version\b", r"py\s+--version\b",
    r"(python -m )?pip\s+(list|show|--version|freeze)\b", r"node\s+--version\b", r"npm\s+(ls|list|--version|outdated)\b",
    r"winget\s+(list|search|show)\b", r"powercfg\s+/(batteryreport|list|query)\b", r"echo\b",
]
_READ_ONLY_RE = re.compile(r"^\s*(" + "|".join(_READ_ONLY) + r")", re.I)

_DESTRUCTIVE = re.compile(
    r"\b(format\s+[a-z]:|diskpart|bcdedit|cipher\s+/w|vssadmin\s+delete|wbadmin\s+delete|reg\s+delete\s+hklm|"
    r"takeown\s+/f\s+c:\\windows|icacls\s+c:\\windows|sfc\b|dism\b.*\b/remove|shutdown\b|"
    r"(rd|rmdir)\s+/s\s+/q\s+[a-z]:\\?\s*$|del\s+/[a-z\s/]*[a-z]:\\\*|remove-item\s+.*-recurse.*[a-z]:\\\s*$)",
    re.I)


def classify(command: str) -> Safety:
    if _DESTRUCTIVE.search(command):
        return Safety.BLOCKED
    if _READ_ONLY_RE.match(command) and not _META.search(command):
        return Safety.SAFE
    return Safety.CONFIRM


def run_command(command: str, cwd: str = "") -> ToolResult:
    if classify(command) == Safety.BLOCKED:   # registry also blocks; defence in depth
        return ToolResult(False, "That command is blocked for safety.")
    work_dir = Path(cwd).expanduser() if cwd else Path.home()
    if not work_dir.is_dir():
        return ToolResult(False, f"The folder {cwd} doesn't exist.")
    try:
        p = subprocess.run(["cmd", "/c", command], cwd=str(work_dir), capture_output=True, timeout=60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return ToolResult(False, "The command took longer than 60 seconds, so I stopped it.")
    out = (p.stdout or b"").decode("utf-8", "replace") + (p.stderr or b"").decode("utf-8", "replace")
    out = re.sub(r"\n\s*\n+", "\n", out).strip()
    if len(out) > 3500:
        out = out[:1800] + "\n...\n" + out[-1500:]
    return ToolResult(p.returncode == 0, f"exit code {p.returncode}\n{out or '(no output)'}")


def describe(args: dict) -> str:
    return f"Run this command: {args.get('command', '')}?"
