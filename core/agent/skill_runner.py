"""
core/agent/skill_runner.py — Runs one generated skill in a separate, guarded Python process.

Started by core/agent/skill_forge.py as:
    python -I -X utf8 skill_runner.py <test|sandbox|real> <skill.py> <args-json> <sandbox-dir>

A Python audit hook is installed before the skill is imported. It cannot be removed from inside
the process, and it refuses:
    always     starting processes, os.system, loading native code through ctypes, the registry,
               reading or writing secrets (.env, browser logins, keys, tokens), deleting files
               outside the temp folder, overwriting an existing file
    sandbox    + any network access, os.startfile, writing anywhere except the sandbox folder
    (test mode = sandbox)
API keys are also stripped from the environment by the parent. This guards against a model's
mistakes; it is not a security boundary against deliberately hostile code, which is why a real run
of an unapproved skill still needs the user's "yes".

The last line of stdout is a JSON result: {"ok", "result" | "tests", "files", "blocked", "output"}.
"""

import io
import json
import os
import re
import sys
import tempfile
import traceback

MODE, SKILL, ARGS, BOX = sys.argv[1], sys.argv[2], sys.argv[3], os.path.realpath(sys.argv[4])
SANDBOXED = MODE in ("test", "sandbox")
TEMP = os.path.realpath(tempfile.gettempdir())
HOME = os.path.realpath(os.path.expanduser("~"))
JARVIS = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
WINDOWS = os.path.realpath(os.environ.get("WINDIR", r"C:\Windows"))
SECRET = re.compile(r"(^|[\\/])\.env$|browser_profile|login data|[\\/]cookies$|credentials?\.json|"
                    r"token[\w-]*\.json|[\\/]\.ssh[\\/]|id_rsa|id_ed25519|\.pem$|\.pfx$|\.kdbx$|wallet\.dat|"
                    r"\\microsoft\\credentials|\\microsoft\\protect", re.I)

written: list[str] = []
blocked: list[str] = []


class Refused(PermissionError):
    pass


def _refuse(what: str) -> None:
    blocked.append(what)
    raise Refused(f"Blocked by the skill sandbox: {what}")


def _real(path) -> str:
    if isinstance(path, int):
        return ""
    if isinstance(path, bytes):
        path = path.decode("utf-8", "replace")
    try:
        return os.path.realpath(os.fspath(path))
    except Exception:
        return str(path)


def _under(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path.lower(), root.lower()]) == root.lower()
    except ValueError:
        return False


def _check_write(path: str, overwrite_ok: bool = False) -> None:
    if not path:
        return
    if SECRET.search(path):
        _refuse(f"writing a sensitive file ({os.path.basename(path)})")
    if _under(path, BOX):
        return
    if SANDBOXED:
        _refuse(f"writing outside the sandbox ({path})")
    if _under(path, JARVIS) or _under(path, WINDOWS) or not (_under(path, HOME) or _under(path, TEMP)):
        _refuse(f"writing to a protected place ({path})")
    if os.path.exists(path) and not overwrite_ok and not _under(path, TEMP) and path not in written:
        _refuse(f"overwriting an existing file ({path})")


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _hook(event: str, args: tuple) -> None:
    if event == "open":
        path, mode, flags = _real(args[0]), args[1], args[2]
        if not path:
            return
        if SECRET.search(path):
            _refuse(f"reading or writing a sensitive file ({os.path.basename(path)})")
        writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            mode is None and isinstance(flags, int) and flags & _WRITE_FLAGS)
        if writing:
            append_only = isinstance(mode, str) and "a" in mode and "+" not in mode
            _check_write(path, overwrite_ok=append_only)
            written.append(path)
    elif event in ("subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork",
                   "os.forkpty", "os.kill", "_winapi.CreateProcess", "os.putenv"):
        _refuse(f"starting other programs ({event})")
    elif event == "os.startfile":
        if SANDBOXED:
            _refuse("opening files or apps (os.startfile) in the sandbox")
    elif event.startswith(("ctypes.dlopen", "ctypes.dlsym", "ctypes.call_function", "winreg.")):
        _refuse(f"native or registry access ({event})")
    elif event in ("os.remove", "os.rmdir", "shutil.rmtree"):
        path = _real(args[0])
        if not (_under(path, BOX) or _under(path, TEMP)):
            _refuse(f"deleting {path} (deleting needs Jarvis's delete tool and your yes)")
    elif event == "os.rename":
        src, dst = _real(args[0]), _real(args[1])
        if SECRET.search(src):
            _refuse(f"moving a sensitive file ({os.path.basename(src)})")
        if SANDBOXED and not _under(src, BOX):
            _refuse(f"moving files outside the sandbox ({src})")
        _check_write(dst)
        written.append(dst)
    elif event.startswith("socket.") and SANDBOXED:
        _refuse("network access in the sandbox")


def main() -> None:
    out = io.StringIO()
    real_stdout = sys.stdout
    sys.addaudithook(_hook)
    result: dict = {"ok": False}
    try:
        args = json.loads(ARGS or "{}")
        sys.stdout = out
        import importlib.util
        spec = importlib.util.spec_from_file_location("generated_skill", SKILL)
        mod = importlib.util.module_from_spec(spec)
        mod.SANDBOX_DIR = BOX
        spec.loader.exec_module(mod)
        mod.SANDBOX_DIR = BOX
        if MODE == "test":
            tests = [(n, f) for n, f in vars(mod).items() if n.startswith("test_") and callable(f)]
            report = []
            for name, fn in tests:
                try:
                    fn()
                    report.append({"test": name, "ok": True})
                except Exception as e:
                    report.append({"test": name, "ok": False, "error": f"{type(e).__name__}: {e}"[:300]})
            result = {"ok": bool(tests) and all(r["ok"] for r in report), "tests": report}
            if not tests:
                result["error"] = "no test_ functions found"
        else:
            value = mod.run(**args)
            if not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False, default=str)
            result = {"ok": True, "result": value[:6000]}
    except Exception as e:
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"[:500],
                  "trace": traceback.format_exc(limit=3)[-800:]}
    finally:
        sys.stdout = real_stdout
    result.update(files=sorted(set(p for p in written if not _under(p, TEMP) or _under(p, BOX)))[:50],
                  blocked=blocked[:10], output=out.getvalue()[-1500:])
    real_stdout.write("\n" + json.dumps(result, ensure_ascii=False, default=str) + "\n")
    real_stdout.flush()


if __name__ == "__main__":
    main()
