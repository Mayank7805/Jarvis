"""
core/agent/skill_forge.py — Jarvis writes the capability it is missing (self-extension).

When no tool can do a job, the agent may write a small Python skill:

    skills/_generated/<name>.py     docstring with "Created because: <request>", a run(**args)
                                    function, and test_* functions
    skills/_generated/index.json    description, parameters, status, tests result, session

Life cycle
    create  static check (no eval/exec, no process starts, no deletes, no secrets) → saved on
            *probation* → its tests run at once in the sandbox (core/agent/skill_runner.py)
    run     sandbox=True: in the sandbox, freely. Real run of a probation skill: only after its tests
            passed, and only with the user's "yes" (tier 2). Real runs still refuse deletes,
            overwrites, process starts and secrets.
    keep    "keep that skill" → status kept; it becomes a normal tool (skill_<name>) from then on
    discard probation skills are removed when the session ends (and at the next start, in case
            Jarvis crashed)
"""

from __future__ import annotations

import ast
import atexit
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from core.agent.registry import ToolResult
from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)

GENERATED_DIR = PROJECT_ROOT / "skills" / "_generated"
RUNNER = Path(__file__).with_name("skill_runner.py")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")

_BANNED_IMPORTS = {"subprocess", "ctypes", "_ctypes", "winreg", "_winreg", "_winapi", "multiprocessing", "pty",
                   "signal", "importlib", "code", "codeop", "pickle", "marshal"}
_BANNED_CALLS = {"eval", "exec", "compile", "__import__", "breakpoint", "input"}
_BANNED_ATTRS = {("os", "system"), ("os", "popen"), ("os", "remove"), ("os", "unlink"), ("os", "rmdir"),
                 ("os", "removedirs"), ("os", "kill"), ("os", "execv"), ("os", "execl"), ("os", "spawnl"),
                 ("os", "spawnv"), ("os", "_exit"), ("shutil", "rmtree"), ("os", "putenv")}
_BANNED_METHODS = {"unlink", "rmdir", "rmtree"}
_SECRET_TEXT = re.compile(r"\.env\b|browser_profile|login data|credentials\.json|token\.json|\.ssh|id_rsa|"
                          r"GROQ_API_KEY|GEMINI_API_KEY|TELEGRAM_BOT_TOKEN|GMAIL_APP_PASSWORD", re.I)
_SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|_PASS\b", re.I)


def static_check(code: str, tests: str) -> list[str]:
    """Problems that stop a skill from being saved (empty = fine)."""
    problems = []
    try:
        tree = ast.parse(code + "\n\n" + tests)
        code_tree = ast.parse(code)
    except SyntaxError as e:
        return [f"syntax error: {e.msg} (line {e.lineno})"]
    if not any(isinstance(n, ast.FunctionDef) and n.name == "run" for n in code_tree.body):
        problems.append("the code must define a top-level function run(**args)")
    if not any(isinstance(n, ast.FunctionDef) and n.name.startswith("test_") for n in ast.parse(tests).body):
        problems.append("tests must define at least one test_ function")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            for m in mods:
                if m.split(".")[0] in _BANNED_IMPORTS:
                    problems.append(f"importing {m} is not allowed")
        elif isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id in _BANNED_CALLS:
                problems.append(f"calling {f.id}() is not allowed")
            if isinstance(f, ast.Attribute):
                if isinstance(f.value, ast.Name) and (f.value.id, f.attr) in _BANNED_ATTRS:
                    problems.append(f"{f.value.id}.{f.attr}() is not allowed (deleting, killing or starting "
                                    "processes needs Jarvis's own tools)")
                elif f.attr in _BANNED_METHODS:
                    problems.append(f".{f.attr}() is not allowed: deleting needs Jarvis's delete tool and a yes")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _SECRET_TEXT.search(node.value):
            problems.append(f"the code refers to secrets ({_SECRET_TEXT.search(node.value).group(0)})")
    return list(dict.fromkeys(problems))


class SkillForge:
    def __init__(self, directory: Path = GENERATED_DIR, session_id: str | None = None) -> None:
        self.dir = Path(directory)
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self._lock = threading.RLock()
        self.last_created: str | None = None
        self.on_kept = None          # callback(name) → register the kept skill as a tool

    # ── index ─────────────────────────────

    @property
    def _index_path(self) -> Path:
        return self.dir / "index.json"

    def index(self) -> dict:
        try:
            return json.loads(self._index_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_index(self, idx: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self._index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(idx, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._index_path)

    def path(self, name: str) -> Path:
        return self.dir / f"{name}.py"

    def kept(self) -> dict:
        return {n: m for n, m in self.index().items() if m.get("status") == "kept" and self.path(n).exists()}

    # ── life cycle ────────────────────────

    def create(self, name: str, description: str, code: str, tests: str, created_because: str,
               parameters: dict | None = None) -> ToolResult:
        name = (name or "").strip().lower()
        if not NAME_RE.match(name):
            return ToolResult(False, "Skill name must be 3-40 lowercase letters, digits or underscores.")
        with self._lock:
            idx = self.index()
            if idx.get(name, {}).get("status") == "kept":
                return ToolResult(False, f"A kept skill called {name} already exists; choose another name.")
            problems = static_check(code, tests)
            if problems:
                return ToolResult(False, "Not saved. Fix these and call create_skill again: " + "; ".join(problems))
            if parameters is not None:
                try:
                    import jsonschema
                    jsonschema.Draft7Validator.check_schema(parameters)
                except Exception as e:
                    return ToolResult(False, f"Not saved: parameters is not a valid JSON schema ({e}).")
            existed = self.path(name).exists()
            self.dir.mkdir(parents=True, exist_ok=True)
            header = (f'"""\n{description.strip()}\n\nCreated because: {created_because.strip()}\n'
                      f'Created: {time.strftime("%Y-%m-%d %H:%M")} by Jarvis (status in index.json)\n"""\n\n')
            body = (header + code.strip() + "\n\n\n# ── tests (run in the sandbox before any real run) ──\n\n"
                    + tests.strip() + "\n")
            self.path(name).write_text(body, encoding="utf-8")
            idx[name] = {"description": description.strip()[:300], "created_because": created_because.strip()[:300],
                         "parameters": parameters or {"type": "object"}, "status": "probation",
                         "session": self.session_id, "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                         "tests_passed": False}
            self._save_index(idx)
            self.last_created = name
        if not existed:
            from core.agent.autonomy import record_undo
            record_undo(f"remove the new skill {name}", lambda: self.discard(name))
        report = self.test(name)
        status = "passed" if report.ok else "FAILED"
        return ToolResult(report.ok, f"Saved skill {name} on probation. Sandbox tests {status}: {report.message}",
                          data={"name": name, "tests_passed": report.ok,
                                "files_written": [str(self.path(name))]})

    def test(self, name: str) -> ToolResult:
        if not self.path(name).exists():
            return ToolResult(False, f"No skill called {name}.")
        out = self._execute(name, "test", {}, timeout=30)
        tests = out.get("tests") or []
        ok = bool(out.get("ok"))
        with self._lock:
            idx = self.index()
            if name in idx:
                idx[name]["tests_passed"] = ok
                self._save_index(idx)
        detail = ", ".join(f"{t['test']} {'ok' if t['ok'] else 'failed: ' + t.get('error', '')}" for t in tests)
        detail = detail or out.get("error", "no result")
        if out.get("blocked"):
            detail += ". Sandbox blocked: " + "; ".join(out["blocked"][:3])
        return ToolResult(ok, detail[:1500], data=out)

    def run(self, name: str, args: dict | None = None, sandbox: bool = True) -> ToolResult:
        meta = self.index().get(name)
        if meta is None or not self.path(name).exists():
            return ToolResult(False, f"No skill called {name}. Use list_skills to see them.")
        if not sandbox and meta.get("status") != "kept" and not meta.get("tests_passed"):
            return ToolResult(False, f"{name} hasn't passed its sandbox tests, so it can't run for real yet. "
                                     "Fix it with create_skill first.")
        out = self._execute(name, "sandbox" if sandbox else "real", args or {}, timeout=30 if sandbox else 90)
        where = "in the sandbox" if sandbox else "for real"
        if not out.get("ok"):
            msg = f"{name} failed {where}: {out.get('error', 'unknown error')}"
            if out.get("blocked"):
                msg += ". Blocked: " + "; ".join(out["blocked"][:3])
            return ToolResult(False, msg[:2000], data={"files_written": out.get("files", [])})
        msg = f"{name} ran {where}. Result: {out.get('result', '')}"
        if out.get("files"):
            msg += f" Files written: {', '.join(out['files'][:10])}"
        if out.get("blocked"):
            msg += ". Blocked along the way: " + "; ".join(out["blocked"][:3])
        return ToolResult(True, msg[:6000], data={"files_written": [] if sandbox else out.get("files", [])})

    def keep(self, name: str | None = None) -> ToolResult:
        with self._lock:
            idx = self.index()
            name = name or self.last_created or next(
                (n for n, m in reversed(list(idx.items())) if m.get("status") == "probation"), None)
            if not name or name not in idx:
                return ToolResult(False, "There's no new skill to keep.")
            if idx[name]["status"] == "kept":
                return ToolResult(True, f"{name} is already kept.")
            if not idx[name].get("tests_passed"):
                return ToolResult(False, f"{name} hasn't passed its sandbox tests yet, so I won't keep it.")
            idx[name]["status"] = "kept"
            idx[name]["kept"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._save_index(idx)
        if self.on_kept:
            try:
                self.on_kept(name)
            except Exception as e:
                log.warning("registering kept skill %s failed: %s", name, e)
        return ToolResult(True, f"Kept. {name.replace('_', ' ')} is now one of my skills.")

    def discard(self, name: str) -> ToolResult:
        with self._lock:
            idx = self.index()
            idx.pop(name, None)
            self._save_index(idx)
            try:
                self.path(name).unlink(missing_ok=True)
            except OSError as e:
                return ToolResult(False, f"Couldn't remove {name}: {e}")
            if self.last_created == name:
                self.last_created = None
        return ToolResult(True, f"Discarded the skill {name}.")

    def discard_probation(self, only_other_sessions: bool = False) -> list[str]:
        """Remove probation skills (all, or those left by earlier sessions)."""
        gone = []
        for name, meta in list(self.index().items()):
            if meta.get("status") != "kept" and (not only_other_sessions or meta.get("session") != self.session_id):
                self.discard(name)
                gone.append(name)
        return gone

    def listing(self) -> ToolResult:
        idx = self.index()
        if not idx:
            return ToolResult(True, "No generated skills yet.")
        lines = [f"{n} ({m['status']}{', tests passed' if m.get('tests_passed') else ', tests not passed'}): "
                 f"{m['description']}" for n, m in idx.items()]
        return ToolResult(True, "; ".join(lines)[:3000])

    # ── execution ─────────────────────────

    def _execute(self, name: str, mode: str, args: dict, timeout: float) -> dict:
        env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
        env["PYTHONIOENCODING"] = "utf-8"
        with tempfile.TemporaryDirectory(prefix="jarvis_skill_") as box:
            cwd = box if mode in ("test", "sandbox") else str(Path.home())
            try:
                p = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(RUNNER), mode, str(self.path(name)),
                                    json.dumps(args), box], cwd=cwd, env=env, capture_output=True, timeout=timeout,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": f"took longer than {timeout:.0f} seconds, so it was stopped"}
        lines = (p.stdout or b"").decode("utf-8", "replace").strip().splitlines()
        try:
            return json.loads(lines[-1])
        except (IndexError, json.JSONDecodeError):
            err = (p.stderr or b"").decode("utf-8", "replace").strip()[-500:]
            return {"ok": False, "error": err or f"the runner exited with code {p.returncode}"}


_forge: SkillForge | None = None
_forge_lock = threading.Lock()


def get_forge() -> SkillForge:
    """Process-wide forge. Probation skills from earlier sessions are discarded on first use,
    and this session's are discarded when Jarvis exits."""
    global _forge
    with _forge_lock:
        if _forge is None:
            _forge = SkillForge()
            try:
                gone = _forge.discard_probation(only_other_sessions=True)
                if gone:
                    log.info("Discarded unapproved skills from the last session: %s", ", ".join(gone))
            except Exception as e:
                log.warning("probation cleanup failed: %s", e)
            atexit.register(lambda: _forge.discard_probation())
        return _forge
