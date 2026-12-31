import threading
import time
from datetime import datetime, timedelta

import pytest

from core import briefing
from core.audio_state import audio_state
from core.speech import CRITICAL
from core.config import ProactiveCfg
from core.memory import JarvisMemory
from core.proactive_monitor import ProactiveMonitor


@pytest.fixture
def memory(tmp_path):
    return JarvisMemory(persist_dir=tmp_path / "mem")


def test_memory_stores_user_words_not_replies(memory):
    memory.save_turn("my favourite colour is teal", "Nice choice!")
    assert memory._col.count() == 1
    assert memory._col.get()["documents"] == ["my favourite colour is teal"]


def test_memory_recall_and_context(memory):
    memory.remember("fact", "my locker code is 4521")
    assert memory.recall("what is my locker code") == "my locker code is 4521"
    assert "4521" in memory.get_context("locker code?")


def test_memory_context_skips_identical_question(memory):
    memory.save_turn("what is the capital of japan", "x")
    assert memory.get_context("what is the capital of japan") == ""


def test_routine_learning(memory):
    now = datetime(2026, 11, 20, 9, 15)
    for d in (1, 2, 3):
        memory.log_command("Jarvis, git status", now - timedelta(days=d))
    memory.log_command("open spotify", now - timedelta(days=1))
    assert memory.routine_suggestion(now) == "git status"
    memory.log_command("git status", now)  # already done today -> no suggestion
    assert memory.routine_suggestion(now) is None
    assert memory.routine_suggestion(now.replace(hour=15)) is None


# ── proactive monitor ─────────────────────────────────────────────────────

class FakeTTS:
    def __init__(self):
        self.spoken = []

    def speak(self, text, priority=0):
        self.spoken.append(text)
        self.priority = priority


@pytest.fixture
def monitor(bus):
    audio_state.in_conversation = False
    audio_state.last_user_activity = 0
    return ProactiveMonitor(ProactiveCfg(), FakeTTS(), bus, "Mayank", "Delhi")


def test_alert_cooldown(monitor, bus):
    assert monitor.queue("ram_high", "RAM high", "warning")
    assert not monitor.queue("ram_high", "RAM high again", "warning")
    assert [e for e in bus.names() if e == "proactive_alert"] == ["proactive_alert"]


def test_alert_is_spoken_when_idle(monitor):
    monitor.queue("ram_high", "RAM high", "warning")
    monitor.flush()
    assert monitor.tts.spoken == ["RAM high"]


def test_never_interrupts_conversation(monitor):
    monitor.queue("ram_high", "RAM high", "warning")
    audio_state.in_conversation = True
    try:
        monitor.flush()
        assert monitor.tts.spoken == []
    finally:
        audio_state.in_conversation = False
    monitor.flush()
    assert monitor.tts.spoken == ["RAM high"]


def test_critical_alert_goes_through_but_not_over_a_turn(monitor):
    audio_state.in_conversation = True
    monitor.queue("battery_critical", "Battery critical", "critical")
    monitor.flush()
    # the speech queue holds a CRITICAL back until the reply (or the user) is done: tests/test_sync.py
    assert monitor.tts.spoken == ["Battery critical"] and monitor.tts.priority == CRITICAL
    audio_state.in_conversation = False


def test_coding_mode_banner_only(monitor, bus):
    from core.services import services
    services.state["coding_mode"] = True
    monitor.queue("ram_high", "RAM high", "warning")
    monitor.flush()
    assert monitor.tts.spoken == [] and "proactive_alert" in bus.names()


def test_stale_alerts_are_dropped(monitor):
    monitor.queue("routine", "suggestion", "info", ttl=0.01)
    time.sleep(0.05)
    monitor.flush()
    assert monitor.tts.spoken == []


def test_briefing_once_per_day(tmp_path, monkeypatch):
    monkeypatch.setattr(briefing, "STATE_FILE", tmp_path / "g.json")
    morning = datetime(2026, 11, 20, 8, 0)
    assert not briefing.should_brief(9, morning)   # too early
    assert briefing.should_brief(5, morning)
    briefing.mark_briefed(morning.date())
    assert not briefing.should_brief(5, morning + timedelta(hours=3))
    assert briefing.should_brief(5, morning + timedelta(days=1))
