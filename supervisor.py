"""
supervisor.py — Keeps the Jarvis backend alive.

    venv\\Scripts\\python supervisor.py

* starts main.py and restarts it if it crashes (backoff 2 s -> 60 s)
* watchdog: if /health stops answering for ~90 s while the process is alive
  (hung), it is killed and restarted
* does NOT restart on exit code 0 (clean), 2 (bad config) or 3 (already running)
* logs to data/logs/supervisor.log
"""

from __future__ import annotations

import logging
import subprocess
import sys
import time
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHON = ROOT / "venv" / "Scripts" / "python.exe"
HEALTH_URL = "http://127.0.0.1:8765/health"
NO_RESTART = {0: "clean exit", 2: "invalid config", 3: "already running"}
STARTUP_GRACE_S = 180   # model loading can take a while on first run
HEALTH_EVERY_S = 30
HEALTH_FAILS_BEFORE_KILL = 3

(ROOT / "data" / "logs").mkdir(parents=True, exist_ok=True)
log = logging.getLogger("supervisor")
log.setLevel(logging.INFO)
_h = RotatingFileHandler(ROOT / "data" / "logs" / "supervisor.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_h)
log.addHandler(logging.StreamHandler(sys.stdout))


def healthy(timeout: float = 5) -> bool:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def run_once(args: list[str]) -> int:
    cmd = [str(PYTHON if PYTHON.exists() else sys.executable), str(ROOT / "main.py"), *args]
    log.info("Starting backend: %s", " ".join(cmd))
    proc = subprocess.Popen(cmd, cwd=ROOT)
    started = time.monotonic()
    fails = 0
    try:
        while True:
            try:
                return proc.wait(timeout=HEALTH_EVERY_S)
            except subprocess.TimeoutExpired:
                pass
            if time.monotonic() - started < STARTUP_GRACE_S:
                continue
            if healthy():
                fails = 0
                continue
            fails += 1
            log.warning("Health check failed (%d/%d)", fails, HEALTH_FAILS_BEFORE_KILL)
            if fails >= HEALTH_FAILS_BEFORE_KILL:
                log.error("Backend is unresponsive — killing it for a restart")
                proc.kill()
                proc.wait(10)
                return -9
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise


def main() -> int:
    args = sys.argv[1:]
    backoff = 2.0
    crashes: list[float] = []
    while True:
        t0 = time.monotonic()
        try:
            code = run_once(args)
        except KeyboardInterrupt:
            log.info("Supervisor stopped by user.")
            return 0
        if code in NO_RESTART:
            log.info("Backend exited (%s: %s) — not restarting.", code, NO_RESTART[code])
            return code
        uptime = time.monotonic() - t0
        crashes = [c for c in crashes if time.monotonic() - c < 300] + [time.monotonic()]
        if uptime > 600:
            backoff = 2.0  # it ran fine for a while; this is a fresh failure
        log.error("Backend exited with code %s after %.0fs — restarting in %.0fs", code, uptime, backoff)
        if len(crashes) >= 5:
            log.error("5 crashes in 5 minutes — pausing 5 minutes. Check data/logs/jarvis.log")
            time.sleep(300)
            crashes.clear()
        else:
            time.sleep(backoff)
        backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    sys.exit(main())
