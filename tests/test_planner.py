import pytest

from core.agent.planner import looks_actionable, parse_local


def tools(steps):
    return [s["tool"] for s in steps] if steps else None


@pytest.mark.parametrize("text,expected", [
    # compound commands are split into ordered steps, with a blank-document guard for editors
    ("open notepad and type hello", [("open_app", {"name": "notepad"}), ("new_document", {"app": "notepad"}),
                                     ("type_text", {"text": "hello"})]),
    ("Jarvis, open notepad and type Hello, world", [("open_app", {"name": "notepad"}), ("new_document", {"app": "notepad"}),
                                                    ("type_text", {"text": "Hello, world"})]),
    ("open notepad and type hello and press enter", [("open_app", {"name": "notepad"}), ("new_document", {"app": "notepad"}),
                                                     ("type_text", {"text": "hello", "press_enter": True})]),
    ("notepad kholo aur hello likho", [("open_app", {"name": "notepad"}), ("new_document", {"app": "notepad"}),
                                       ("type_text", {"text": "hello"})]),
    ("set volume to 40 then play lofi beats", [("set_volume", {"level": 40}), ("play_music", {"query": "lofi beats"})]),
    ("open chrome and search for python tutorials", [("open_app", {"name": "chrome"}),
                                                     ("web_search", {"query": "python tutorials"})]),
    ("take a screenshot and then lock the pc", [("take_screenshot", {}), ("power", {"action": "lock"})]),
])
def test_compound_commands(text, expected):
    steps = parse_local(text)
    assert [(s["tool"], s["args"]) for s in steps] == expected


@pytest.mark.parametrize("text,tool,args", [
    ("play tom and jerry", "play_music", {"query": "tom and jerry"}),
    ("search for salt and pepper on youtube", "web_search", {"query": "salt and pepper", "site": "youtube"}),
    ("type hello and goodbye", "type_text", {"text": "hello and goodbye"}),
    ("note down buy milk and eggs", "add_note", {"text": "buy milk and eggs"}),
])
def test_and_inside_free_text_is_not_split(text, tool, args):
    steps = parse_local(text)
    assert len(steps) == 1 and steps[0]["tool"] == tool and steps[0]["args"] == args


@pytest.mark.parametrize("text,tool", [
    ("read my notes", "read_notes"),
    ("what are my notes", "read_notes"),
    ("note down call mom", "add_note"),
    ("take a note that the meeting moved", "add_note"),
    ("open notepad", "open_app"),           # must NOT be treated as notes
    ("read my screen", "read_screen"),
    ("solve the question on my screen", "read_screen"),
    ("what's on my screen?", "read_screen"),
    ("take a screenshot", "take_screenshot"),
    ("set a timer for 5 minutes", "set_timer"),
    ("remind me in 10 minutes to stretch", "set_timer"),
    ("volume badhao", "set_volume"),
    ("mute", "set_volume"),
    ("brightness 70", "set_brightness"),
    ("lock the pc", "power"),
    ("shutdown the computer", "power"),
    ("cancel shutdown", "power"),
    ("git status", "git_status"),
    ("open jarvis project in vs code", "open_project"),
    ("start the jarvis server", "start_project"),
    ("pull up my ML notes", "find_files"),
    ("check my emails", "email_summary"),
    ("draft an email to rahul about the meeting tomorrow", "email_draft"),
    ("send it", "email_send_draft"),
    ("what's on my calendar today", "calendar_today"),
    ("draft a message to priya saying I'll be late", "draft_message"),
    ("open youtube", "open_url"),
    ("what's the weather in Mumbai", "weather"),
    ("battery kitni hai", "system_info"),
    ("how much ram is free", "system_info"),
    ("latest news on cricket", "news"),
    ("news", "news"),
    ("cricket ki news batao", "news"),
    ("what's my cpu usage", "system_info"),
    ("pause music", "music_control"),
    ("remember that my locker code is 4521", "remember_fact"),
])
def test_single_intents(text, tool):
    steps = parse_local(text)
    assert steps and steps[0]["tool"] == tool, steps


@pytest.mark.parametrize("text", [
    "what is the meaning of life", "tell me a joke", "how are you", "who won the world cup in 2011",
    "explain transformers in detail",
])
def test_conversation_is_not_planned(text):
    assert parse_local(text) is None


def test_timer_args():
    steps = parse_local("remind me in 10 minutes to stretch")
    assert steps[0]["args"] == {"seconds": 600.0, "label": "stretch"}


def test_shutdown_with_music_is_not_power():
    steps = parse_local("turn off the music")
    assert not steps or steps[0]["tool"] != "power"


def test_looks_actionable():
    assert looks_actionable("could you close all chrome windows")
    assert looks_actionable("spotify pe gaana bajao")
    assert not looks_actionable("what is the capital of france")
