"""
skills/dev_tools.py — Developer automation for configured projects.

Projects come from config (skills.projects) plus every folder under
skills.projects_root. Commands are the user's own configured
start_command — never model-generated.
"""

from __future__ import annotations

import difflib
import logging
import os
import subprocess
from pathlib import Path

from core.agent.registry import ToolResult
from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)


def list_projects() -> dict[str, dict]:
    from core.config import get_config
    cfg = get_config().skills
    projects: dict[str, dict] = {"jarvis": {"path": str(PROJECT_ROOT), "start_command": "launch_jarvis.bat"}}
    root = getattr(cfg, "projects_root", None)
    if root:
        r = Path(os.path.expandvars(os.path.expanduser(root)))
        if r.exists():
            for d in r.iterdir():
                if d.is_dir() and not d.name.startswith("."):
                    projects.setdefault(d.name.lower(), {"path": str(d), "start_command": None})
    for name, p in cfg.projects.items():
        projects[name.lower()] = {"path": os.path.expanduser(p.path), "start_command": p.start_command}
    return projects


def find_project(name: str) -> tuple[str, dict] | None:
    projects = list_projects()
    n = (name or "").lower().replace("project", "").strip() or "jarvis"
    if n in projects:
        return n, projects[n]
    close = difflib.get_close_matches(n, projects.keys(), n=1, cutoff=0.6)
    if close:
        return close[0], projects[close[0]]
    partial = [k for k in projects if n in k or k in n]
    return (partial[0], projects[partial[0]]) if partial else None


def _missing(name: str) -> ToolResult:
    return ToolResult(False, f"I don't know a project called {name}. Add it under skills.projects in the config.")


def open_in_vscode(project: str = "jarvis") -> ToolResult:
    found = find_project(project)
    if not found:
        return _missing(project)
    name, p = found
    try:
        subprocess.Popen(["cmd", "/c", "code", p["path"]], creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as e:
        return ToolResult(False, f"I couldn't start VS Code: {e}")
    return ToolResult(True, f"Opening {name} in VS Code.")


def summarize_git_status(porcelain: str) -> str:
    lines = [l for l in porcelain.splitlines() if l.strip()]
    branch = "unknown branch"
    ahead = behind = ""
    if lines and lines[0].startswith("## "):
        head = lines.pop(0)[3:]
        branch = head.split("...")[0]
        if "ahead" in head:
            ahead = head.split("ahead ")[1].split("]")[0].split(",")[0]
        if "behind" in head:
            behind = head.split("behind ")[1].split("]")[0]
    modified = sum(1 for l in lines if not l.startswith("??"))
    untracked = sum(1 for l in lines if l.startswith("??"))
    parts = [f"On {branch}"]
    if not lines:
        parts.append("working tree is clean")
    else:
        if modified:
            parts.append(f"{modified} changed file{'s' if modified != 1 else ''}")
        if untracked:
            parts.append(f"{untracked} untracked")
    if ahead:
        parts.append(f"{ahead} commit{'s' if ahead != '1' else ''} ahead")
    if behind:
        parts.append(f"{behind} behind")
    return ", ".join(parts) + "."


def git_status(project: str = "jarvis") -> ToolResult:
    found = find_project(project)
    if not found:
        return _missing(project)
    name, p = found
    try:
        out = subprocess.run(["git", "status", "--porcelain", "-b"], cwd=p["path"], capture_output=True,
                             text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as e:
        return ToolResult(False, f"git failed: {e}")
    if out.returncode != 0:
        return ToolResult(False, f"{name} isn't a git repository.")
    return ToolResult(True, f"{name.title()}: {summarize_git_status(out.stdout)}", data=out.stdout)


def start_server(project: str = "jarvis") -> ToolResult:
    found = find_project(project)
    if not found:
        return _missing(project)
    name, p = found
    cmd = p.get("start_command")
    path = Path(p["path"])
    if not cmd:  # sensible defaults
        if (path / "package.json").exists():
            cmd = "npm run dev"
        elif (path / "manage.py").exists():
            cmd = "python manage.py runserver"
        else:
            return ToolResult(False, f"I don't know how to start {name}. Add a start_command for it in the config.")
    try:
        # The command string is from the user's own config file, not from a model.
        subprocess.Popen(f'start "{name}" cmd /k {cmd}', cwd=str(path), shell=True)
    except Exception as e:
        return ToolResult(False, f"I couldn't start {name}: {e}")
    return ToolResult(True, f"Starting {name} in a new terminal.")
