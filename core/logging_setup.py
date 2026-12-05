"""
core/logging_setup.py — Rotating file logs + console output.

Files (all under data/logs/, rotated at 2 MB x 5 backups):
    jarvis.log   — everything at INFO+
    timings.log  — per-turn latency breakdown (one line per turn)
    tools.jsonl  — every agent tool call (written by core.agent.registry)
    autonomy.jsonl — every autonomous task: plan, steps with tier and reason, outcome, rollbacks
"""

from __future__ import annotations

import logging
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from core.config import PROJECT_ROOT

LOG_DIR = PROJECT_ROOT / "data" / "logs"
_configured = False


def _handler(name: str, fmt: str) -> RotatingFileHandler:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(LOG_DIR / name, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    h.setFormatter(logging.Formatter(fmt))
    return h


def setup_logging(level: int = logging.INFO) -> None:
    global _configured
    if _configured:
        return
    _configured = True

    # Windows consoles default to cp1252; avoid UnicodeEncodeError on emoji/Hindi.
    for stream in (sys.stdout, sys.stderr):
        if stream and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(_handler("jarvis.log", "%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"))
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S"))
    root.addHandler(console)

    timings = logging.getLogger("jarvis.timings")
    timings.setLevel(logging.INFO)
    timings.addHandler(_handler("timings.log", "%(asctime)s %(message)s"))

    tools = logging.getLogger("jarvis.tools")
    tools.setLevel(logging.INFO)
    tools.addHandler(_handler("tools.jsonl", "%(message)s"))
    tools.propagate = False

    autonomy = logging.getLogger("jarvis.autonomy")   # audit trail of autonomous tasks ("why did you do that?")
    autonomy.setLevel(logging.INFO)
    autonomy.addHandler(_handler("autonomy.jsonl", "%(message)s"))
    autonomy.propagate = False

    # Quiet noisy libraries
    for noisy in ("httpx", "httpcore", "urllib3", "chromadb", "google_genai", "uvicorn.access", "asyncio",
                  "faster_whisper", "pypdf", "comtypes"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    # Never let an exception in a background thread vanish silently
    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        logging.getLogger("jarvis.thread").error(
            "Unhandled exception in thread %s", args.thread.name if args.thread else "?",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    threading.excepthook = _thread_hook
