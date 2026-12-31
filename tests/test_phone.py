"""Jarvis from the phone (Telegram): voice notes, voice replies, screenshots, the security code kept out
of the chat, and doors / locks refused from a distance."""

import pytest

from core import security
from core.agent.registry import Safety, Tool, ToolRegistry, ToolResult
from core.session import PendingConfirmation, Session
from llm.router import collect
from skills.telegram_bot import TelegramBot
from tests.test_router import FakeGemini, make_router


class PhoneBot(TelegramBot):
    def __init__(self):
        super().__init__("token", "111")
        self.sent, self.photos, self.voices, self.deleted = [], [], [], []
        self._download_voice = lambda msg: b"OggS..."

    def send(self, text):
        self.sent.append(text)
        return True

    def send_photo(self, path, caption=""):
        self.photos.append(path)
        return True

    def send_voice(self, path):
        self.voices.append(path)
        return True

    def _delete(self, msg):
        self.deleted.append(msg["message_id"])


def _text(t, mid=5):
    return {"update_id": 1, "message": {"message_id": mid, "chat": {"id": 111}, "text": t}}


def _voice(mid=6, chat=111):
    return {"update_id": 2, "message": {"message_id": mid, "chat": {"id": chat},
                                        "voice": {"file_id": "abc", "file_size": 9000}}}


def test_voice_note_is_transcribed_and_answered_by_voice(tmp_path):
    bot, seen = PhoneBot(), []
    bot.transcribe = lambda audio: "turn off the bedroom light"
    mp3 = tmp_path / "r.mp3"
    mp3.write_bytes(b"x")
    bot.speak_to_file = lambda text: str(mp3)
    reply = bot.handle_update(_voice(), lambda t: seen.append(t) or "Bedroom light is off.")
    assert seen == ["turn off the bedroom light"]
    assert bot.sent == ["Heard: turn off the bedroom light", "Bedroom light is off."] and reply == "Bedroom light is off."
    assert bot.voices == [str(mp3)]


def test_typed_message_gets_no_voice_reply():
    bot = PhoneBot()
    bot.speak_to_file = lambda text: "x.mp3"
    bot.handle_update(_text("weather"), lambda t: "Sunny.")
    assert bot.voices == []


def test_voice_from_a_stranger_is_ignored():
    bot, seen = PhoneBot(), []
    bot.transcribe = lambda audio: seen.append("transcribed") or "unlock the door"
    assert bot.handle_update(_voice(chat=999), seen.append) is None and seen == [] and bot.sent == []


def test_unclear_voice_note_is_reported():
    bot, seen = PhoneBot(), []
    bot.transcribe = lambda audio: None
    assert bot.handle_update(_voice(), seen.append) is None and not seen
    assert "couldn't make out" in bot.sent[-1]


def test_screen_command_sends_a_screenshot():
    bot, seen = PhoneBot(), []
    bot.screenshot = lambda: "shot.jpg"
    for cmd in ("/screen", "send me a screenshot", "what's on my screen?"):
        bot.handle_update(_text(cmd), seen.append)
    assert seen == [] and bot.photos == ["shot.jpg"] * 3


def test_screenshot_after_a_screen_task():
    bot = PhoneBot()
    bot.screenshot = lambda: "shot.jpg"
    bot.wants_screenshot = lambda: True
    bot.handle_update(_text("send a message to amit saying hi"), lambda t: "Sent to amit on WhatsApp.")
    assert bot.photos == ["shot.jpg"]


def test_security_code_message_is_deleted_and_not_echoed():
    bot, seen = PhoneBot(), []
    bot.is_secret = lambda: True
    bot.transcribe = lambda audio: "4 8 1 5"
    bot.handle_update(_text("4815", mid=42), lambda t: seen.append(t) or "Done.")
    bot.handle_update(_voice(mid=43), lambda t: seen.append(t) or "Done.")
    assert bot.deleted == [42, 43] and seen == ["4815", "4 8 1 5"]
    assert not any("4 8 1 5" in m or "4815" in m for m in bot.sent)


# ── doors and locks are refused from the phone ──

@pytest.fixture
def pin(tmp_path, monkeypatch):
    monkeypatch.setattr(security, "PATH", tmp_path / "security.json")
    monkeypatch.setattr(security, "_ITER", 1000)
    security._fails.clear()
    monkeypatch.setattr(security, "_locked_until", 0.0)
    security.set_pin("4815")


def _door_router():
    reg = ToolRegistry()
    done = []
    reg.register(Tool("home_control", "", {"type": "object", "properties": {"device": {"type": "string"},
                                                                             "action": {"type": "string"}}},
                      lambda device, action: done.append((device, action)) or ToolResult(True, f"{device} {action}ed."),
                      safety=Safety.CONFIRM, confirm_text=lambda a: "Unlock it?"))
    return make_router(FakeGemini(), registry=reg), done


def _unlock_pending():
    return PendingConfirmation(prompt="Unlock?", steps=[{"tool": "home_control",
                                                         "args": {"device": "front door", "action": "unlock"}}],
                               results=[])


def test_unlock_from_the_phone_is_refused_even_with_the_code(pin):
    r, done = _door_router()
    s = Session()
    s.pending = _unlock_pending()
    r.remote = True
    out = collect(r.handle("four eight one five", s))
    assert "can't be opened from the phone" in out and done == []


def test_unlock_at_home_with_the_code_still_works(pin):
    r, done = _door_router()
    s = Session()
    s.pending = _unlock_pending()
    assert collect(r.handle("four eight one five", s)) and done == [("front door", "unlock")]


def test_phone_commands_are_marked_as_coming_from_the_phone():
    from core.assistant import Assistant
    from core.config import JarvisConfig
    from core.turn import bind, turns
    from tests.test_sync import Bus, State
    r, _ = _door_router()
    a, seen = Assistant(JarvisConfig(), Bus(), State()), []
    a.router = r

    def process(text, speak, turn):
        with bind(turn):
            seen.append(r._from_phone())
        return "ok"
    a._process_text = process
    a.process_text("hi", channel="phone")
    a.process_text("hi", channel="hud")
    assert seen == [True, False]


def test_stop_gets_through_while_a_phone_task_runs():
    import threading
    bot, release, seen = PhoneBot(), threading.Event(), []

    def handler(text):
        if text == "long task":
            release.wait(5)
        seen.append(text)
        return "ok"
    batches = [[], [dict(_text("long task"), update_id=1), dict(_text("Jarvis, stop"), update_id=2)]]

    def call(method, **kw):
        if batches:
            return batches.pop(0)
        bot._stop.wait(0.3)
        release.set()
        bot.stop()
        return []
    bot._call = call
    bot._poll(handler)
    for t in threading.enumerate():
        if t.name == "telegram-command":
            t.join(5)
    assert seen == ["Jarvis, stop", "long task"]


def test_a_voice_note_older_than_the_last_message_is_skipped():
    bot, seen = PhoneBot(), []
    bot.transcribe = lambda audio: "open notepad"
    bot._newest = 9
    assert bot.handle_update(_voice(), seen.append) is None
    assert seen == [] and "newer" in bot.sent[-1]
