"""whatsapp_send after the yes, against a fake WhatsApp window. No real app is opened and no message is sent."""

import sys
import threading

import pytest

from core.agent.registry import ToolResult
from core.agent.send_guard import question
from skills import system_control as sc, ui_automation as ua, whatsapp as wa

TEXT = "Are you coming after 2 p.m.?"


class Rect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom

    def height(self):
        return self.bottom - self.top


class Ctl:
    def __init__(self, kind, name, rect, value=None, app=None):
        self.kind, self.app, self._value = kind, app, value
        self.element_info = type("Info", (), {"name": name, "rectangle": Rect(*rect)})()

    @property
    def iface_value(self):
        if self._value is None:
            raise AttributeError("no value")
        return type("V", (), {"CurrentValue": self._value})()

    def set_focus(self):
        self.app.focus = "box"


class FakeWhatsApp:
    """A window like the real one: chat list on the left, conversation right, message box at the bottom."""

    def __init__(self, opens="Amit Mehra", draft="", labelled=True, delivers=True, pending=False, slow=0):
        self.opens, self.draft, self.labelled, self.delivers = opens, draft, labelled, delivers
        self.pending, self.slow = pending, slow
        self.chat, self.bubbles, self.log, self.focus, self.title = None, [], [], None, "WhatsApp"
        self.before_enter = None
        self.FAILSAFE = True

    # keyboard (stands in for pyautogui)
    def hotkey(self, *k):
        self.log.append("+".join(k))
        if k == ("ctrl", "f"):
            self.focus = "search"

    def write(self, text, interval=0):
        self.log.append(("type", text))
        if self.focus == "box":
            self.draft += text

    def press(self, key):
        self.log.append(key)
        if key != "enter":
            return
        if self.focus == "search":
            self.chat, self.focus = self.opens, "box"
        elif self.focus == "box" and self.draft and self.delivers:
            self.bubbles.append(self.draft)
            self.draft = ""

    # the window (stands in for pywinauto)
    def window_text(self):
        return self.title

    def rectangle(self):
        return Rect(0, 0, 1200, 800)

    def descendants(self, control_type):
        if self.slow > 0:
            self.slow -= 1
            return []
        all_ = [Ctl("Edit", "Search or start a new chat", (50, 60, 350, 90), ""),
                Ctl("DataItem", f"{self.opens} {TEXT}", (50, 100, 350, 160)),          # the list previews messages
                Ctl("Text", TEXT, (60, 130, 340, 150))]
        if self.chat:
            all_ += [Ctl("Button", self.chat, (420, 20, 800, 60)),
                     Ctl("Edit", f"Type a message to {self.chat}" if self.labelled else "Type a message",
                         (450, 740, 1100, 780), self.draft, self)]
            all_ += [Ctl("Text", b, (500, 200 + 40 * i, 900, 230 + 40 * i)) for i, b in enumerate(self.bubbles)]
            if self.pending and self.bubbles:
                all_.append(Ctl("Image", "Pending", (900, 220, 910, 230)))
        return [c for c in all_ if c.kind == control_type]


@pytest.fixture
def app(monkeypatch, tmp_path):
    clock = [0.0]

    def make(**kw):
        a = FakeWhatsApp(**kw)
        monkeypatch.setitem(sys.modules, "pyautogui", a)
        monkeypatch.setattr(ua, "_find_window", lambda t=None: a)
        monkeypatch.setattr(ua._worker, "call", lambda fn, timeout=0: fn())
        monkeypatch.setattr(sc, "_foreground_title", lambda: a.title)

        def link(url):
            a.log.append(url)
            a.chat, a.focus = a.opens, "box"
            if "&text=" in url:
                from urllib.parse import unquote
                a.draft = unquote(url.split("&text=")[1])
        monkeypatch.setattr(wa.os, "startfile", link, raising=False)
        return a

    def sleep(s):
        clock[0] += s
    monkeypatch.setattr(wa.time, "sleep", sleep)
    monkeypatch.setattr(wa.time, "monotonic", lambda: clock.__setitem__(0, clock[0] + 0.01) or clock[0])
    monkeypatch.setattr(wa, "PHONES_FILE", tmp_path / "none.json")
    monkeypatch.setattr(wa, "_front", lambda timeout=0: True)
    monkeypatch.setattr(sc, "focus_window", lambda t, timeout=0: True)
    monkeypatch.setattr("skills.app_launcher.open_app", lambda name: ToolResult(True, "ok"))
    return make


def test_the_right_chat_is_sent_once_and_seen(app):
    a = app()
    r = wa.whatsapp_send("amit mehra", TEXT)
    assert r.ok and r.verified is True and "Sent to Amit Mehra" in r.message
    assert a.bubbles == [TEXT]


def test_the_chat_may_take_a_while_to_open(app):
    a = app(slow=9)
    assert wa.whatsapp_send("Amit Mehra", TEXT).verified is True and a.bubbles == [TEXT]


def test_an_unlabelled_box_uses_the_name_at_the_top(app):
    assert app(labelled=False) and wa.whatsapp_send("Amit Mehra", TEXT).verified is True


@pytest.mark.parametrize("asked,opened", [("Amit Mehra", "Amit Sharma"), ("Amit", "Amit Mehra"), ("Amit Mehra", "Amit"),
                                          ("9876543210", "+91 98765 43211"), ("Mom", "Mom's Kitty Group")])
def test_another_chat_is_never_sent_to(app, asked, opened):
    a = app(opens=opened)
    r = wa.whatsapp_send(asked, TEXT)
    assert not r.ok and r.data["send_stopped"] and a.bubbles == []
    assert opened in r.message and "didn't send" in r.message
    if not asked.isdigit():
        assert a.draft == ""                       # not even typed there


def test_a_wrong_chat_with_an_unlabelled_box_is_not_sent(app):
    a = app(opens="Amit Sharma", labelled=False)
    r = wa.whatsapp_send("Amit Mehra", TEXT)
    assert not r.ok and "couldn't read whose chat" in r.message and a.bubbles == []


def test_a_number_uses_the_link_and_is_checked(app):
    a = app(opens="+91 98765 43210")
    r = wa.whatsapp_send("9876543210", TEXT)
    assert r.verified is True and a.bubbles == [TEXT] and ("type", TEXT) not in a.log
    assert a.log[0].startswith("whatsapp://send?phone=919876543210&text=")


def test_text_left_by_an_earlier_try_is_not_doubled(app):
    a = app(draft=TEXT)
    assert wa.whatsapp_send("Amit Mehra", TEXT).verified is True and a.bubbles == [TEXT]


@pytest.mark.parametrize("draft,message", [("something else", TEXT), ("❤️", "😀"), ("see you at 3", "see you at 2")])
def test_someone_elses_draft_is_left_alone(app, draft, message):
    a = app(draft=draft)
    r = wa.whatsapp_send("Amit Mehra", message)
    assert not r.ok and a.draft == draft and a.bubbles == []


def test_unseen_is_not_called_sent(app):
    a = app(delivers=False)
    r = wa.whatsapp_send("Amit Mehra", TEXT)
    assert not r.ok and "couldn't confirm" in r.message and a.log.count("enter") == 2     # search, then one try


def test_still_pending_is_not_called_sent(app):
    assert app(pending=True)
    assert "couldn't confirm" in wa.whatsapp_send("Amit Mehra", TEXT).message


def test_a_stop_before_enter_means_no_enter(app, monkeypatch):
    a = app()
    turn = type("T", (), {"cancelled": threading.Event()})()
    monkeypatch.setattr("core.turn.current_turn", lambda: turn)
    write = a.write

    def stop_while_typing(text, interval=0):
        write(text)
        if text == TEXT:
            turn.cancelled.set()
    a.write = stop_while_typing
    r = wa.whatsapp_send("Amit Mehra", TEXT)
    assert not r.ok and "Nothing was sent" in r.message and a.bubbles == []


def test_the_chat_changing_while_typing_stops_it(app):
    a = app()
    write = a.write

    def switch(text, interval=0):
        write(text)
        if text == TEXT:
            a.chat = "Boss"
    a.write = switch
    r = wa.whatsapp_send("Amit Mehra", TEXT)
    assert not r.ok and "Boss" in r.message and a.bubbles == []


def test_check_types_nothing_in_the_chat(app):
    a = app()
    out = wa.check("Amit Mehra")
    assert "yes" in out and ("type", TEXT) not in a.log and a.draft == "" and a.bubbles == []


def test_the_question_is_the_exact_text():
    assert wa.confirm_text({"contact": "Amit Mehra", "message": TEXT}) == f"To Amit Mehra: {TEXT} Send it?"
    assert question("A", "see you") == "To A: see you. Send it?"
    assert question("A", "wait...") == "To A: wait... Send it?"
    assert "x" * 900 in question("A", "x" * 900)
