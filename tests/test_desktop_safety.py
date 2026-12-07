"""Desktop automation failures seen in the 2026-12-07 log: typing into Jarvis's own window, a slow
WhatsApp read freezing every later click, and "send a message" only drafting."""

from __future__ import annotations

import sys
import threading
import time
import types

import pytest

from core.agent.registry import Safety, ToolResult
from skills import system_control as sc
from skills import ui_automation as ua
from skills import whatsapp as wa


class FakeKeys:
    FAILSAFE = True

    def __init__(self):
        self.log = []

    def write(self, text, interval=0):
        self.log.append(("write", text))

    def press(self, key):
        self.log.append(("press", key))

    def hotkey(self, *keys):
        self.log.append(("hotkey", keys))


@pytest.fixture
def keys(monkeypatch):
    k = FakeKeys()
    monkeypatch.setitem(sys.modules, "pyautogui", k)
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    return k


# ── type_text ──

@pytest.mark.parametrize("title", ["J.A.R.V.I.S — HUD", "Jarvis HUD", "J A R V I S", "jarvis"])
def test_jarvis_titles_are_recognised(title):
    assert sc.is_jarvis_title(title)


@pytest.mark.parametrize("title", ["WhatsApp", "Untitled - Notepad", ""])
def test_other_titles_are_not_jarvis(title):
    assert not sc.is_jarvis_title(title)


def test_type_text_refuses_the_hud(keys, monkeypatch):
    monkeypatch.setattr(sc, "_foreground_title", lambda: "J.A.R.V.I.S — HUD")
    r = sc.type_text("you can come to play", press_enter=True)
    assert not r.ok and keys.log == []


def test_type_text_focuses_the_named_window_first(keys, monkeypatch):
    focused = []
    monkeypatch.setattr(sc, "focus_window", lambda t, timeout=0: focused.append(t) or True)
    monkeypatch.setattr(sc, "_foreground_title", lambda: "WhatsApp")
    r = sc.type_text("hi", press_enter=True, window="WhatsApp")
    assert r.ok and focused == ["WhatsApp"]
    assert keys.log == [("write", "hi"), ("press", "enter")]


def test_type_text_stops_if_the_window_wont_focus(keys, monkeypatch):
    monkeypatch.setattr(sc, "focus_window", lambda t, timeout=0: False)
    r = sc.type_text("hi", window="WhatsApp")
    assert not r.ok and keys.log == []


def test_no_enter_if_focus_moved_while_typing(keys, monkeypatch):
    titles = iter(["Notepad", "J.A.R.V.I.S — HUD"])
    monkeypatch.setattr(sc, "_foreground_title", lambda: next(titles))
    r = sc.type_text("hello", press_enter=True)
    assert not r.ok and ("press", "enter") not in keys.log


# ── UIA worker ──

def test_uia_worker_recovers_after_a_stuck_job():
    w = ua._UIAWorker()
    release = threading.Event()
    r = w.call(lambda: release.wait(5), timeout=0.2)
    assert isinstance(r, ToolResult) and not r.ok
    t0 = time.monotonic()
    assert w.call(lambda: 42, timeout=2) == 42      # a fresh thread, not stuck behind the slow job
    assert time.monotonic() - t0 < 1
    release.set()


class Node:
    def __init__(self, kids=0, delay=0.0):
        self.n, self.delay = kids, delay
        self.element_info = types.SimpleNamespace(control_type="Pane", name="", rectangle=None)

    def children(self):
        time.sleep(self.delay)
        return [Node(self.n, self.delay) for _ in range(self.n)]


def test_snapshot_stops_at_its_budget():
    t0 = time.monotonic()
    ua._snapshot(Node(kids=3, delay=0.01), budget_s=0.3)   # endless tree
    assert time.monotonic() - t0 < 1.5


# ── WhatsApp ──

def test_whatsapp_send_needs_confirmation():
    from core.agent.tools import build_registry
    tool = build_registry().get("whatsapp_send")
    assert tool.safety is Safety.CONFIRM
    assert "Nikhil" in tool.confirm_text({"contact": "Nikhil", "message": "come to play"})


@pytest.mark.parametrize("text,contact,message", [
    ("type a message to nikhil that you can come to play", "nikhil", "you can come to play"),
    ("send a whatsapp message to rahul saying i'm late", "rahul", "i'm late"),
    ("whatsapp mom that dinner is ready", "mom", "dinner is ready"),
    ("send a message to 9876543210 saying hi", "9876543210", "hi"),
])
def test_planner_routes_messages_to_whatsapp(text, contact, message):
    from core.agent.planner import parse_clause
    step = parse_clause(text)
    assert step == {"tool": "whatsapp_send", "args": {"contact": contact, "message": message}}


def test_drafting_still_drafts():
    from core.agent.planner import parse_clause
    assert parse_clause("draft a message to nikhil saying thanks")["tool"] == "draft_message"


def test_phone_for(monkeypatch, tmp_path):
    monkeypatch.setattr(wa, "PHONES_FILE", tmp_path / "p.json")
    assert wa.phone_for("98765 43210") == "919876543210"
    assert wa.phone_for("Nikhil") is None
    assert wa.save_contact("Nikhil", "+91 98765 43210").ok
    assert wa.phone_for("nikhil") == "919876543210"


def test_send_by_number_uses_the_deep_link(keys, monkeypatch):
    opened = []
    monkeypatch.setattr(wa.os, "startfile", lambda u: opened.append(u), raising=False)
    monkeypatch.setattr(wa, "_front", lambda timeout=0: True)
    monkeypatch.setattr(wa.time, "sleep", lambda s: None)
    monkeypatch.setattr(sc, "_foreground_title", lambda: "WhatsApp")
    r = wa.whatsapp_send("9876543210", "you can come to play")
    assert r.ok
    assert opened == ["whatsapp://send?phone=919876543210&text=you%20can%20come%20to%20play"]
    assert keys.log == [("press", "enter")]


def test_unverified_chat_is_typed_but_not_sent(keys, monkeypatch, tmp_path):
    monkeypatch.setattr(wa, "PHONES_FILE", tmp_path / "none.json")
    monkeypatch.setattr("skills.app_launcher.open_app", lambda name: ToolResult(True, "ok"))
    monkeypatch.setattr(wa, "_front", lambda timeout=0: True)
    monkeypatch.setattr(wa, "_chat_shows", lambda name: False)
    monkeypatch.setattr(wa.time, "sleep", lambda s: None)
    monkeypatch.setattr(sc, "focus_window", lambda t, timeout=0: True)
    monkeypatch.setattr(sc, "_foreground_title", lambda: "WhatsApp")
    r = wa.whatsapp_send("Nikhil", "you can come to play")
    assert not r.ok and "didn't press send" in r.message
    assert ("write", "you can come to play") in keys.log
    assert keys.log[-1] != ("press", "enter")


def test_verified_chat_is_sent(keys, monkeypatch, tmp_path):
    monkeypatch.setattr(wa, "PHONES_FILE", tmp_path / "none.json")
    monkeypatch.setattr("skills.app_launcher.open_app", lambda name: ToolResult(True, "ok"))
    monkeypatch.setattr(wa, "_front", lambda timeout=0: True)
    monkeypatch.setattr(wa, "_chat_shows", lambda name: True)
    monkeypatch.setattr(wa.time, "sleep", lambda s: None)
    monkeypatch.setattr(sc, "focus_window", lambda t, timeout=0: True)
    monkeypatch.setattr(sc, "_foreground_title", lambda: "WhatsApp")
    assert wa.whatsapp_send("Nikhil", "you can come to play").ok
    assert keys.log[-2:] == [("write", "you can come to play"), ("press", "enter")]


# ── use_tools without groups no longer breaks the provider call ──

def test_use_tools_groups_not_required():
    from core.agent.toolsets import USE_TOOLS
    assert "groups" not in USE_TOOLS["parameters"].get("required", [])


# ── spoken yes/no while a confirmation is pending (07 Dec: "Yes!" -0.69 and "Yes." -0.82 were dropped) ──

def _groq(text, conf):
    return {"text": text, "segments": [{"text": text, "avg_logprob": conf, "compression_ratio": 1.0}]}


@pytest.mark.parametrize("text,conf", [(" Yes!", -0.69), (" Yes.", -0.82), ("Haan ji", -1.2), ("Send it.", -0.9),
                                       ("No, cancel.", -1.0), ("4 7 1 9", -1.1)])
def test_short_answers_kept_when_expected(text, conf):
    from core.stt import _accept_groq
    assert _accept_groq(_groq(text, conf), expect_answer=True)[0]


def test_short_answers_still_filtered_otherwise():
    from core.stt import _accept_groq
    assert _accept_groq(_groq(" Yes!", -0.69))[0] is None


@pytest.mark.parametrize("text", ["Thank you for watching.", "I'm sure it's all about it."])
def test_noise_is_not_an_answer(text):
    from core.stt import _accept_groq
    assert _accept_groq(_groq(text, -0.7), expect_answer=True)[0] is None


def test_spoken_yes_is_a_confirmation():
    from core.agent.executor import classify_confirmation
    assert classify_confirmation("Yes!") == "yes" and classify_confirmation("Send it.") == "yes"


@pytest.mark.parametrize("text", ["I request you to open WhatsApp and type a message to Amit that come by 10.30 am.",
                                  "And type a message to Amit that come by 10.30 am."])
def test_polite_or_continued_requests_still_route_to_whatsapp(text):
    from core.agent.planner import parse_local
    steps = parse_local(text)
    assert steps and steps[-1] == {"tool": "whatsapp_send", "args": {"contact": "amit", "message": "come by 10.30 am"}}
