"""Telegram bot: only the owner's chat is obeyed, shortcuts, daily report scheduling."""

from datetime import date, datetime

from skills import telegram_bot
from skills.telegram_bot import TelegramBot


class RecordingBot(TelegramBot):
    def __init__(self):
        super().__init__("token", "111")
        self.sent = []

    def send(self, text):
        self.sent.append(text)
        return True


def _upd(chat, text):
    return {"update_id": 1, "message": {"chat": {"id": chat}, "text": text}}


def test_owner_command_runs_and_replies():
    bot, seen = RecordingBot(), []
    reply = bot.handle_update(_upd(111, "BTC ka prediction batao"), lambda t: seen.append(t) or "Bearish, 68 percent.")
    assert seen == ["BTC ka prediction batao"]
    assert reply == "Bearish, 68 percent." and bot.sent == [reply]


def test_stranger_is_ignored():
    bot, seen = RecordingBot(), []
    assert bot.handle_update(_upd(999, "shutdown the computer"), seen.append) is None
    assert seen == [] and bot.sent == []


def test_shortcuts_and_help():
    bot, seen = RecordingBot(), []
    bot.handle_update(_upd(111, "/report"), lambda t: seen.append(t) or "ok")
    bot.handle_update(_upd(111, "/watchlist@JarvisBot"), lambda t: seen.append(t) or "ok")
    assert seen == ["market report", "show my watchlist"]
    bot.handle_update(_upd(111, "/help"), seen.append)
    assert "Message me like you talk to me" in bot.sent[-1]


def test_handler_error_is_reported_not_raised():
    bot = RecordingBot()
    def boom(_):
        raise RuntimeError("predictor down")
    bot.handle_update(_upd(111, "market report"), boom)
    assert "predictor down" in bot.sent[-1]


def test_daily_report_due_once_per_day(tmp_path):
    p = tmp_path / "state.json"
    assert not telegram_bot.daily_report_due(21, datetime(2026, 11, 21, 20, 59), p)
    assert telegram_bot.daily_report_due(21, datetime(2026, 11, 21, 21, 0), p)
    telegram_bot.mark_daily_report(date(2026, 11, 21), p)
    assert not telegram_bot.daily_report_due(21, datetime(2026, 11, 21, 23, 0), p)
    assert telegram_bot.daily_report_due(21, datetime(2026, 11, 22, 21, 5), p)
