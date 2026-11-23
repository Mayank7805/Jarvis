"""
skills/telegram_bot.py — Jarvis on your phone via a Telegram bot.

  * Alerts: market signals (and other configured alert kinds) are pushed to your phone.
  * Daily report: a market report at telegram.daily_report_hour.
  * Commands: message the bot like you talk to Jarvis ("BTC ka 4h prediction batao",
    "market report"). Actions that need confirmation are confirmed by replying "yes".

Security: only messages from TELEGRAM_CHAT_ID are obeyed; anything else is ignored and logged.

Setup (one time):
  1. In Telegram, message @BotFather -> /newbot -> copy the token into .env as TELEGRAM_BOT_TOKEN.
  2. Send any message to your new bot.
  3. Run:  venv\\Scripts\\python -m skills.telegram_bot --setup
     It prints your chat id; put it in .env as TELEGRAM_CHAT_ID. It then sends a test message.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Callable

import requests

log = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/{method}"
_MAX_LEN = 4000  # Telegram limit is 4096 characters
_SHORTCUTS = {"/report": "market report", "/watchlist": "show my watchlist"}
_HELP = ("I'm Jarvis. Message me like you talk to me, for example:\n"
         "- BTC ka 4 hour prediction batao\n- Is EUR/USD bullish?\n- Watch gold on the daily chart\n"
         "- /report  market report\n- /watchlist  your watchlist\n"
         "Actions that need confirmation: reply yes or no.")


class TelegramBot:
    def __init__(self, token: str, chat_id: str, poll_timeout_s: int = 30) -> None:
        self.token = token
        self.chat_id = str(chat_id)
        self.poll_timeout_s = poll_timeout_s
        self._offset = 0
        self._stop = threading.Event()

    @classmethod
    def from_env(cls) -> "TelegramBot | None":
        token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
        return cls(token, chat) if token and chat else None

    def _call(self, method: str, http_timeout: float = 15, **params):
        """`params` are Telegram API parameters (including Telegram's own long-poll `timeout`)."""
        r = requests.post(_API.format(token=self.token, method=method), json=params, timeout=http_timeout)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data.get('description', r.status_code)}")
        return data["result"]

    # ── outgoing ──────────────────────────────

    def send(self, text: str) -> bool:
        """Send a message to the owner. Never raises (alerts must not crash the caller)."""
        text = (text or "").strip()
        if not text:
            return False
        try:
            for i in range(0, len(text), _MAX_LEN):
                self._call("sendMessage", chat_id=self.chat_id, text=text[i:i + _MAX_LEN],
                           disable_web_page_preview=True)
            return True
        except Exception as e:  # noqa: BLE001 - network, bad token, blocked bot
            log.warning("Telegram send failed: %s", e)
            return False

    # ── incoming ──────────────────────────────

    def start(self, handler: Callable[[str], str]) -> None:
        threading.Thread(target=self._poll, args=(handler,), name="telegram", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _skip_backlog(self) -> None:
        """Don't replay commands sent while Jarvis was off (e.g. an old 'shutdown')."""
        try:
            pending = self._call("getUpdates", offset=-1, timeout=0)
            if pending:
                self._offset = pending[-1]["update_id"] + 1
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram backlog skip failed: %s", e)

    def _poll(self, handler: Callable[[str], str]) -> None:
        self._skip_backlog()
        log.info("Telegram bot listening (chat %s)", self.chat_id)
        backoff = 5
        while not self._stop.is_set():
            try:
                updates = self._call("getUpdates", http_timeout=self.poll_timeout_s + 10, offset=self._offset,
                                     allowed_updates=["message"], timeout=self.poll_timeout_s)
                backoff = 5
            except Exception as e:  # noqa: BLE001 - offline: retry with backoff
                log.debug("Telegram poll error: %s", e)
                if self._stop.wait(backoff):
                    return
                backoff = min(backoff * 2, 300)
                continue
            for upd in updates:
                self._offset = upd["update_id"] + 1
                self.handle_update(upd, handler)

    def handle_update(self, upd: dict, handler: Callable[[str], str]) -> str | None:
        msg = upd.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        if not text:
            return None
        if chat != self.chat_id:
            log.warning("Telegram: ignored message from unauthorised chat %s", chat)
            return None
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/help"):
            reply = _HELP
        else:
            text = _SHORTCUTS.get(cmd, text)
            log.info("Telegram command: %s", text)
            try:
                reply = handler(text) or "Done."
            except Exception as e:  # noqa: BLE001
                log.exception("Telegram command failed")
                reply = f"That failed: {e}"
        self.send(reply)
        return reply


# ── daily report bookkeeping ─────────────────────────────────────────────

def _state_path() -> Path:
    from core.config import PROJECT_ROOT
    return PROJECT_ROOT / "data" / "telegram_state.json"


def daily_report_due(hour: int, now: datetime | None = None, path: Path | None = None) -> bool:
    now = now or datetime.now()
    path = path or _state_path()
    if now.hour < hour:
        return False
    try:
        last = json.loads(path.read_text(encoding="utf-8")).get("last_report")
    except (OSError, ValueError):
        last = None
    return last != now.date().isoformat()


def mark_daily_report(day: date | None = None, path: Path | None = None) -> None:
    path = path or _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"last_report": (day or date.today()).isoformat()}), encoding="utf-8")


def build_daily_report() -> str:
    from skills import market
    lines = [f"Jarvis daily report - {datetime.now():%d %b, %I:%M %p}"]
    res = market.market_report()
    lines.append(res.message)
    return "\n\n".join(lines)


# ── one-time setup CLI ───────────────────────────────────────────────────

def _setup() -> int:
    from dotenv import load_dotenv
    from core.config import PROJECT_ROOT
    load_dotenv(PROJECT_ROOT / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        print("TELEGRAM_BOT_TOKEN is not set in .env. Create a bot with @BotFather first.")
        return 1
    bot = TelegramBot(token, os.getenv("TELEGRAM_CHAT_ID") or "0")
    try:
        me = bot._call("getMe")
        updates = bot._call("getUpdates", timeout=0)
    except Exception as e:  # noqa: BLE001
        print(f"Telegram error: {e}")
        return 1
    print(f"Bot: @{me.get('username')}")
    chats = {}
    for u in updates:
        c = (u.get("message") or {}).get("chat") or {}
        if c.get("id"):
            chats[str(c["id"])] = c.get("first_name") or c.get("title") or ""
    if not chats:
        print(f"No messages yet. Send any message to @{me.get('username')} in Telegram, then run this again.")
        return 1
    for cid, name in chats.items():
        print(f"Chat id: {cid}  ({name})")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not chat:
        print("\nAdd this line to .env, then run --setup again to send a test message:")
        print(f"TELEGRAM_CHAT_ID={next(iter(chats))}")
        return 0
    ok = TelegramBot(token, chat).send("Jarvis is connected. Send /help to see what I can do.")
    print("Test message sent." if ok else "Sending the test message failed; check TELEGRAM_CHAT_ID.")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--setup" in sys.argv:
        sys.exit(_setup())
    print(__doc__)
