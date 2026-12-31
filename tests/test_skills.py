import json
from datetime import datetime

import pytest

from skills import calculator, dev_tools, email_skill, google_calendar, notes, screenshot, timer


# ── notes ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,intent", [
    ("read my notes", "read"), ("what are my notes", "read"), ("show me my notes", "read"),
    ("meri notes padho", "read"), ("notes", "read"),
    ("note down buy milk", "write"), ("take a note that rent is due", "write"), ("add a note call mom", "write"),
    ("write down the wifi password", "write"), ("clear all my notes", "clear"),
    ("open notepad and write hello", None), ("what's the weather", None),
])
def test_notes_intent(text, intent):
    assert notes.classify_notes_intent(text) == intent


def test_note_body_extraction():
    assert notes.extract_note_body("Take a note that the meeting moved to 5") == "the meeting moved to 5"
    assert notes.extract_note_body("note down buy milk.") == "buy milk"


def test_notes_roundtrip(tmp_path):
    f = tmp_path / "notes.txt"
    assert notes.read_notes(path=f).message == "You don't have any notes yet."
    assert notes.add_note("buy milk", path=f).verified
    notes.add_note("call mom", path=f)
    msg = notes.read_notes(path=f).message
    assert "buy milk; call mom" in msg
    notes.clear_notes(path=f)
    assert not f.exists() and list(tmp_path.glob("notes.*.bak"))


# ── calculator ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("q,answer", [
    ("what is 15 percent of 240", "That's 36."), ("calculate 12 times 8", "That's 96."),
    ("what's 10 divided by 4", "That's 2.5."), ("square root of 144", "That's 12."),
    ("2 to the power of 10", "That's 1,024."), ("5 plus 3 kitna hota hai", "That's 8."),
])
def test_calculator(q, answer):
    skill = calculator.CalculatorSkill()
    assert skill.can_handle(q)
    assert skill.execute(q) == answer


@pytest.mark.parametrize("q", ["what is the time", "what is 5th avenue", "who won in 2011", "set volume to 40"])
def test_calculator_ignores_non_math(q):
    assert not calculator.CalculatorSkill().can_handle(q)


def test_safe_eval_rejects_dangerous_input():
    for bad in ["__import__('os')", "9**9**9**9", "open('x')", "().__class__"]:
        with pytest.raises(Exception):
            calculator.safe_eval(bad)
    assert "divide by zero" in calculator.CalculatorSkill().execute("calculate 5 divided by 0")


# ── timer ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,secs", [
    ("set a timer for 5 minutes", 300), ("timer for 1 hour 30 minutes", 5400), ("90 seconds timer", 90),
    ("remind me in a minute", 60), ("2 and a half minutes", 150), ("10 minute ka timer lagao", 600),
])
def test_parse_duration(text, secs):
    assert timer.parse_duration(text) == secs


def test_timer_label():
    assert timer.extract_label("remind me in 10 minutes to stretch") == "stretch"
    assert timer.extract_label("set a timer for 5 minutes") == ""


# ── dev tools ─────────────────────────────────────────────────────────────

def test_git_status_summary():
    assert dev_tools.summarize_git_status("## main...origin/main\n") == "On main, working tree is clean."
    out = dev_tools.summarize_git_status("## dev...origin/dev [ahead 2]\n M a.py\n M b.py\n?? c.py\n")
    assert out == "On dev, 2 changed files, 1 untracked, 2 commits ahead."


def test_find_project_defaults_to_jarvis():
    name, p = dev_tools.find_project("jarvis")
    assert name == "jarvis" and p["path"]


# ── calendar ──────────────────────────────────────────────────────────────

def test_parse_when():
    now = datetime(2026, 11, 20, 10, 0)
    assert google_calendar.parse_when("tomorrow at 5 pm", now) == datetime(2026, 11, 21, 17, 0)
    assert google_calendar.parse_when("today 14:30", now) == datetime(2026, 11, 20, 14, 30)
    assert google_calendar.parse_when("kal 6 baje", now) == datetime(2026, 11, 21, 18, 0)
    assert google_calendar.parse_when("at 9am", now) == datetime(2026, 11, 21, 9, 0)  # already past today
    assert google_calendar.parse_when("sometime", now) is None


def test_describe_events():
    assert google_calendar.describe_events([]) == "Your calendar is clear today."
    ev = [{"summary": "Standup", "start": {"dateTime": "2026-11-20T09:30:00+05:30"}},
          {"summary": "Holiday", "start": {"date": "2026-11-20"}}]
    out = google_calendar.describe_events(ev)
    assert out.startswith("You have 2 events today: Standup at") and "Holiday all day" in out


def test_calendar_not_connected(tmp_path, monkeypatch):
    monkeypatch.setattr(google_calendar, "TOKEN_FILE", tmp_path / "token.json")
    res = google_calendar.schedule()
    assert not res.ok and "isn't connected" in res.message


# ── email ─────────────────────────────────────────────────────────────────

def test_resolve_recipient(tmp_path, monkeypatch):
    f = tmp_path / "contacts.json"
    f.write_text(json.dumps({"Rahul": "rahul@example.com"}), encoding="utf-8")
    monkeypatch.setattr(email_skill, "CONTACTS_FILE", f)
    assert email_skill.resolve_recipient("rahul") == "rahul@example.com"
    assert email_skill.resolve_recipient("priya at gmail dot com") == "priya@gmail.com"
    assert email_skill.resolve_recipient("unknown person") is None


def test_email_not_configured(monkeypatch):
    monkeypatch.delenv("GMAIL_ADDRESS", raising=False)
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
    assert not email_skill.send_email("a@b.com", "s", "b").ok
    assert "isn't set up" in email_skill.summarize_inbox().message


# ── screenshot / vision ───────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["read my screen", "solve the question on screen", "what's on my screen",
                                  "explain the error on my screen", "screen pe kya hai batao"])
def test_read_screen_regex(text):
    assert screenshot.READ_SCREEN_RE.search(text)


def test_vision_prompt():
    p = screenshot.build_vision_prompt("solve the question on my screen", "hinglish")
    assert "solve it" in p and "Hinglish" in p and "2 short sentences" in p
    assert "6 short sentences" in screenshot.build_vision_prompt("explain this in detail")


def test_read_screen_sends_image_to_vision(monkeypatch, tmp_path):
    from PIL import Image
    from core.services import services
    monkeypatch.setattr(screenshot, "SCREENSHOTS_DIR", tmp_path)
    monkeypatch.setattr(screenshot, "_grab", lambda: Image.new("RGB", (2000, 1000), "white"))
    seen = {}

    class G:
        def vision(self, data, prompt, mime_type):
            seen.update(size=len(data), prompt=prompt, mime=mime_type)
            return "The answer is 42."
    monkeypatch.setattr(services, "get_gemini", lambda: G())
    res = screenshot.read_screen("solve the question on my screen")
    assert res.ok and res.message == "The answer is 42."
    assert seen["mime"] == "image/jpeg" and seen["size"] > 0 and "solve" in seen["prompt"]
    assert list(tmp_path.glob("screenshot_*.png"))
