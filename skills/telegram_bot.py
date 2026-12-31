"""
skills/telegram_bot.py — Jarvis on your phone via a Telegram bot.

  * Alerts: market signals (and other configured alert kinds) are pushed to your phone.
  * Daily report: a market report at telegram.daily_report_hour.
  * Commands: message the bot like you talk to Jarvis ("BTC ka 4h prediction batao",
    "market report"), typed or as a voice note. Actions that need confirmation are confirmed by
    replying "yes" (or saying it).
  * Voice notes are transcribed (Groq Whisper) and answered with a voice note as well as text.
  * /screen (or "send me a screenshot") sends the PC's screen; after a task on the PC's screen a
    screenshot of the result is sent automatically.
  * The security code: the message carrying it is deleted from the chat as soon as it is read.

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

import re

import requests

log = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/{method}"
_MAX_LEN = 4000  # Telegram limit is 4096 characters
_SHORTCUTS = {"/report": "market report", "/watchlist": "show my watchlist"}
_SCREEN = re.compile(r"^(/screen\b|/screenshot\b|(send|show) (me )?(a |the |my )?(screen ?shot|screen)\b|"
                     r"screen ?shot( please| bhejo)?$|what'?s on (my|the) screen\??$)", re.I)
_HELP = ("I'm Jarvis, running on your PC. Message me or send a voice note, like you talk to me:\n"
         "- Send a message to Amit saying come by 10:30\n- Turn off the bedroom light\n"
         "- BTC ka 4 hour prediction batao\n- /screen  see the PC's screen\n"
         "- /report  market report\n- /watchlist  your watchlist\n"
         "Actions that need confirmation: reply (or say) yes or no.")


class TelegramBot:
    def __init__(self, token: str, chat_id: str, poll_timeout_s: int = 30) -> None:
        self.token = token
        self.chat_id = str(chat_id)
        self.poll_timeout_s = poll_timeout_s
        self._offset = 0
        self._newest = 0                 # update id after the newest message received
        self._stop = threading.Event()
        # optional hooks, wired in main.py (all None = text only, as before)
        self.transcribe: Callable[[bytes], str | None] | None = None   # voice note (OGG/Opus) -> text
        self.speak_to_file: Callable[[str], str | None] | None = None  # reply -> mp3 path
        self.screenshot: Callable[[], object] | None = None           # -> image path or None
        self.is_secret: Callable[[], bool] | None = None              # Jarvis is waiting for the security code
        self.wants_screenshot: Callable[[], bool] | None = None       # the last command worked on the screen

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

    def _upload(self, method: str, field: str, path, **params) -> bool:
        try:
            with open(path, "rb") as f:
                r = requests.post(_API.format(token=self.token, method=method),
                                  data={"chat_id": self.chat_id, **params}, files={field: f}, timeout=60)
            ok = r.ok and r.json().get("ok")
            if not ok:
                log.warning("Telegram %s failed: %s", method, r.text[:200])
            return bool(ok)
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram %s failed: %s", method, e)
            return False

    def send_photo(self, path, caption: str = "") -> bool:
        return self._upload("sendPhoto", "photo", path, caption=caption[:1000])

    def send_voice(self, path) -> bool:
        return self._upload("sendVoice", "voice", path)      # Telegram plays MP3 voice notes too

    def _download_voice(self, msg: dict) -> bytes | None:
        media = msg.get("voice") or msg.get("audio") or {}
        if not media.get("file_id") or int(media.get("file_size") or 0) > 20_000_000:
            return None
        info = self._call("getFile", file_id=media["file_id"])
        r = requests.get(f"https://api.telegram.org/file/bot{self.token}/{info['file_path']}", timeout=30)
        r.raise_for_status()
        return r.content

    def _delete(self, msg: dict) -> None:
        try:
            self._call("deleteMessage", chat_id=self.chat_id, message_id=msg.get("message_id"))
        except Exception as e:  # noqa: BLE001
            log.warning("Couldn't delete the message with the security code: %s", e)
            self.send("I couldn't delete your code message; please delete it from this chat yourself.")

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
                self._offset = self._newest = upd["update_id"] + 1
                # each on its own thread: "Jarvis, stop" (or a newer request) must get through during a task
                threading.Thread(target=self.handle_update, args=(upd, handler), name="telegram-command",
                                 daemon=True).start()

    def handle_update(self, upd: dict, handler: Callable[[str], str]) -> str | None:
        msg = upd.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        is_voice = bool(msg.get("voice") or msg.get("audio"))
        if not text and not is_voice:
            return None
        if chat != self.chat_id:
            log.warning("Telegram: ignored message from unauthorised chat %s", chat)
            return None
        secret = bool(self.is_secret and self.is_secret())
        if is_voice:
            text = self._voice_text(msg, secret)
            if text is None:
                return None
            if self._newest > upd.get("update_id", 0) + 1:      # typed something while this was transcribed
                self.send("I skipped that voice note: you've sent something newer.")
                return None
        if secret:
            self._delete(msg)                 # the code must not stay in the chat history
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/help"):
            reply = _HELP
        elif _SCREEN.match(text.strip()):
            shot = self.screenshot() if self.screenshot else None
            if shot and self.send_photo(shot, caption="Your PC's screen right now."):
                return "[screenshot]"
            reply = "I couldn't take a screenshot just now."
        else:
            text = _SHORTCUTS.get(cmd, text)
            log.info("Telegram command: %s", "[security code]" if secret else text)
            try:
                reply = handler(text) or "Done."
            except Exception as e:  # noqa: BLE001
                log.exception("Telegram command failed")
                reply = f"That failed: {e}"
        self.send(reply)
        if is_voice and self.speak_to_file:
            path = self.speak_to_file(reply)
            if path:
                self.send_voice(path)
                try:
                    os.remove(path)
                except OSError:
                    pass
        if self.wants_screenshot and self.screenshot and self.wants_screenshot():
            shot = self.screenshot()
            if shot:
                self.send_photo(shot, caption="Result on your PC.")
        return reply

    def _voice_text(self, msg: dict, secret: bool) -> str | None:
        if self.transcribe is None:
            self.send("Voice notes aren't set up on the PC (Groq speech-to-text is needed). Please type it.")
            return None
        try:
            audio = self._download_voice(msg)
            text = self.transcribe(audio) if audio else None
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram voice note failed: %s", e)
            text = None
        if not text:
            self.send("I couldn't make out that voice note. Try again, or type it.")
            return None
        if not secret:
            self.send(f"Heard: {text}")
        return text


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
