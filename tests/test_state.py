"""One state for everything, one ordered event stream, and a HUD that shows exactly that."""

import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from core.agent.registry import Tool, ToolRegistry, ToolResult
from core.state import IDLE, LISTENING, THINKING, state_machine
from core.turn import STOP, SUPERSEDED, bind, turns

UI = Path(__file__).resolve().parent.parent / "ui"


@pytest.fixture
def seen():
    out = []
    state_machine.on_change = lambda state, turn, tool: out.append((state, tool) if tool else state)
    return out


@pytest.fixture
def ebus():
    from server.event_bus import event_bus
    event_bus.reset()
    yield event_bus
    event_bus.reset()


# ── the state machine ─────────────────────────

def test_the_state_follows_mic_turn_tool_and_voice(seen):
    state_machine.mic(LISTENING)
    state_machine.mic(THINKING)
    turn = turns.begin("voice")
    state_machine.mic(LISTENING)
    turn.begin_step("open_app")
    turn.end_step("open_app", ToolResult(True, "ok"))
    state_machine.voice_started()
    turn.answered = True
    state_machine.voice_ended()
    turns.finish(turn)
    state_machine.mic(IDLE)
    assert seen == ["listening", "thinking", "thinking", ("running_tool", "open_app"), "thinking", "speaking",
                    "listening", "idle"]       # thinking twice: transcribing, then the turn itself (it has an id)


def test_an_alert_shows_as_speaking_and_gives_the_state_back(seen):
    state_machine.voice_started()
    state_machine.voice_ended()
    assert seen == ["speaking", "idle"]


def test_a_stopped_turn_is_not_shown_as_working(seen):
    turn = turns.begin("hud")
    turn.begin_step("web_lookup")
    turn.cancel(STOP)
    assert seen[-1] == "idle"
    turn.end_step("web_lookup", ToolResult(True, "late"))
    turns.finish(turn)
    assert seen[-1] == "idle" and len(seen) == 3


def test_a_replaced_turn_cannot_change_the_state(seen):
    old = turns.begin("phone")
    old.begin_step("web_lookup")
    new = turns.begin("hud")
    assert old.reason == SUPERSEDED
    n = len(seen)
    old.end_step("web_lookup", ToolResult(True, "late"))
    turns.finish(old)
    assert len(seen) == n and state_machine._last == ("thinking", new.id, "")


def test_two_tools_at_once_stay_running_until_the_last_ends(seen):
    t = turns.begin("hud")
    t.begin_step("a"), t.begin_step("b"), t.end_step("a", ToolResult(True, ""))
    assert state_machine.state == "running_tool"
    t.end_step("b", ToolResult(True, ""))
    assert state_machine.state == "thinking"


def test_a_typed_spoken_command_reports_its_real_states():
    from tests.test_agent_loop import make
    from tests.test_sync import _assistant

    r, g, calls = make([[("call", "open_app", {"name": "notepad"})], [("text", "Notepad is open.")]])
    a = _assistant(r)
    r.bus = a.bus

    class Voice:            # marks the voice on air exactly while it "plays", like core/tts.py
        def speak_stream(self, sentences, on_first_audio=None, turn=None, **k):
            said = list(sentences)
            state_machine.voice_started()
            turn.answered = True
            state_machine.voice_ended()
            return " ".join(said)
    a.tts = Voice()
    a.process_text("please open notepad for me and tell me when", speak=True, channel="hud")
    states = [d["state"] for e, d in a.bus.events if e == "state"]
    assert calls and states == ["thinking", "running_tool", "thinking", "speaking", "idle"]
    assert not {"idle", "speaking", "thinking", "listening", "transcribing"} & set(a.bus.names())   # no second source


def test_a_spoken_conversation_reports_its_real_states(monkeypatch):
    """The voice loop with a fake mic, recogniser, model and voice: speak once, then stay quiet."""
    from core import audio_capture
    from core import tts as tts_mod
    from tests.test_agent_loop import make
    from tests.test_sync import _assistant
    monkeypatch.setattr(tts_mod, "_duck", lambda on: None)
    r, g, calls = make([[("call", "open_app", {"name": "notepad"})], [("text", "Notepad is open.")]])
    a = _assistant(r)
    r.bus = a.bus
    a.cfg.conversation.barge_in = False
    a.cfg.conversation.end_after_silence_s = 1
    a.beep = lambda freq=None: None
    a.tts = tts_mod.TTS()
    monkeypatch.setattr(a.tts, "_synthesize_parts", lambda loop, text, early_split, emit, voice: 0)
    monkeypatch.setattr(a.tts, "_sapi_speak", lambda text, u: time.sleep(0.05))
    mic = iter([b"speech"])
    monkeypatch.setattr(audio_capture, "record_speech", lambda **k: next(mic, None))

    class STT:
        redact = expect_answer = False

        def transcribe(self, audio):
            return "please open notepad for me and tell me when"
    a.stt = STT()
    a._conversation()
    states = [d["state"] for e, d in a.bus.events if e == "state"]
    assert calls == [("open_app", "notepad")]
    assert states == ["listening", "thinking", "thinking", "running_tool", "thinking", "speaking", "listening", "idle"]


def test_real_tts_marks_the_voice(monkeypatch, seen):
    from core import tts as tts_mod
    monkeypatch.setattr(tts_mod, "_duck", lambda on: None)
    t = tts_mod.TTS()
    monkeypatch.setattr(t, "_synthesize_parts", lambda loop, text, early_split, emit, voice: 0)
    monkeypatch.setattr(t, "_sapi_speak", lambda text, u: time.sleep(0.05))
    turn = turns.begin("hud")
    t.speak_stream(["Hello there."], turn=turn)
    turns.finish(turn)
    assert seen == ["thinking", "speaking", "idle"]


# ── the event stream ──────────────────────────

def test_late_events_of_a_replaced_turn_are_dropped(ebus):
    old = turns.begin("voice")
    with bind(old):
        ebus.broadcast("partial_response", {"text": "old"})
    turns.begin("hud")
    n = ebus.snapshot()["seq"]
    with bind(old):
        ebus.broadcast("partial_response", {"text": "late"})
        ebus.broadcast("monitor_view", {"url": "x"})
        ebus.broadcast("content_update", {"type": "weather", "payload": {}})
        assert ebus.snapshot()["seq"] == n
        ebus.broadcast("content_update", {"type": "timer", "payload": {}})     # that timer is really running
        ebus.broadcast("late_step", {"message": "Sent."})
    s = ebus.snapshot()
    assert s["seq"] == n + 2 and s["transcript"][-1]["text"] == "Sent."


def test_a_question_that_closed_is_not_in_the_snapshot(ebus):
    ebus.broadcast("confirm_request", {"prompt": "Delete it?", "turn": 3})
    assert [e["event"] for e in ebus.snapshot()["replay"]] == ["confirm_request"]
    ebus.broadcast("confirm_closed", {"turn": 3})
    assert ebus.snapshot()["replay"] == []


@pytest.fixture
def server(monkeypatch, ebus):
    from fastapi.testclient import TestClient
    import server.app as app_mod
    from tests.test_audio_and_server import client as _c  # noqa: F401 - same fake assistant shape

    class Fake:
        ready = threading.Event()
        started_at = time.time()
        voice_enabled, last_error, detector, router = True, "", None, None
        asked = []

        def process_text(self, text, speak=False, channel="api", confirm=None):
            self.asked.append((text, channel, confirm))
    fake = Fake()
    fake.asked = []
    monkeypatch.setattr(app_mod, "_assistant", fake)
    with TestClient(app_mod.app) as c:
        c.fake = fake
        yield c


def _until(ws, name):
    out = []
    while not out or out[-1]["event"] != name:
        out.append(json.loads(ws.receive_text()))
    return out


def test_events_arrive_in_order_from_many_threads(server, ebus):
    with server.websocket_connect("/ws") as ws:
        start = json.loads(ws.receive_text())["data"]["seq"]
        ts = [threading.Thread(target=lambda: [ebus.broadcast("content_update", {"i": i}) for i in range(100)])
              for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        ebus.broadcast("end")
        got = [e["seq"] for e in _until(ws, "end")]
    assert got == list(range(start + 1, got[-1] + 1)) and len(got) >= 801


def test_connecting_mid_stream_misses_and_repeats_nothing(server, ebus):
    stop = threading.Event()

    def chatter():
        while not stop.is_set():
            ebus.broadcast("content_update", {})
            time.sleep(0.0005)
    t = threading.Thread(target=chatter)
    t.start()
    try:
        for _ in range(10):
            with server.websocket_connect("/ws") as ws:
                since = json.loads(ws.receive_text())["data"]["seq"]
                assert [json.loads(ws.receive_text())["seq"] for _ in range(5)] == list(range(since + 1, since + 6))
    finally:
        stop.set()
        t.join()


def test_hud_clicks_are_not_commands(server, ebus):
    from core.services import services
    services.state["dashboard_open"] = True
    with server.websocket_connect("/ws") as ws:
        ws.receive_text()
        for action in ("close_dashboard", "close_monitor"):
            ws.send_text(json.dumps({"type": "ui", "action": action}))
        assert "close_dashboard" in [e["event"] for e in _until(ws, "monitor_close")]
        ws.send_text(json.dumps({"type": "confirm", "turn": 7, "answer": "yes"}))
        ws.send_text(json.dumps({"type": "confirm", "turn": 7, "answer": "delete everything"}))
        ws.send_text(json.dumps({"type": "ping"}))
        _until(ws, "pong")
        time.sleep(0.2)
    assert services.state["dashboard_open"] is False and server.fake.asked == [("yes", "hud", 7)]


# ── the HUD's own code, fed by the real bus ───

RUN = """
import { INITIAL, reduce } from "./src/hooks/events";
import { readFileSync } from "fs";
const { events, cuts } = JSON.parse(readFileSync(0, "utf8"));
const strip = (s: any) => JSON.parse(JSON.stringify(s, (k, v) => (k === "id" || k === "at" ? undefined : v)));
const run = (s: any, es: any[]) => es.reduce((a: any, e: any) => reduce(a, e), s);
const live = strip(run(INITIAL, [events[0], ...events.slice(1)]));
const views = cuts.map((c: any) => strip(run(INITIAL, [c, ...events.slice(1)])));    // resynced, then everything again
console.log(JSON.stringify({ live, views }));
"""


@pytest.mark.skipif(not (UI / "node_modules/esbuild").exists() or not shutil.which("node"), reason="HUD tools not installed")
def test_a_hud_that_reconnects_shows_what_one_that_never_left_shows(ebus, tmp_path):
    log = []

    class Manager:
        def publish(self, name, seq, msg):
            log.append(json.loads(msg))

    class Loop:
        def call_soon_threadsafe(self, f, *a):
            f(*a)
    health = {"ok": True, "voice": True}

    def hello():
        return json.loads(json.dumps({"event": "hello", "data": {**ebus.snapshot(), "health": health}}))
    log.append(hello())
    old = (ebus._loop, ebus._manager)
    ebus.set_loop(Loop()), ebus.set_manager(Manager())
    cuts = []
    story = [
        ("turn_start", {"turn": 1}), ("state", {"state": "thinking"}), ("transcribed", {"text": "delete a"}),
        ("agent_start", {"goal": "delete a"}), ("agent_plan", {"text": "I'll delete it."}),
        ("partial_response", {"text": "I'll delete it."}), ("monitor_view", {"url": "u", "title": "t"}),
        ("agent_step", {"index": 0, "tool": "delete_file", "status": "confirm"}),
        ("agent_result", {"status": "needs_confirmation"}), ("confirm_request", {"prompt": "Delete a?", "turn": 1}),
        ("responding", {"text": "Delete a?"}), ("state", {"state": "listening"}),
        ("turn_start", {"turn": 2, "answers": 1}), ("confirm_closed", {"turn": 1, "answered": True}),
        ("countdown", {"what": "Deleting it", "seconds": 3}), ("countdown_end", {}),
        ("state", {"state": "running_tool", "tool": "delete_file"}),
        ("agent_step", {"index": 0, "tool": "delete_file", "status": "running"}),
        ("agent_step_done", {"index": 0, "ok": True, "message": "Deleted."}),
        ("partial_response", {"text": "Deleted"}), ("partial_response", {"text": "it."}),
        ("turn_start", {"turn": 3}), ("transcribed", {"text": "dark mode"}), ("ui_mode", {"mode": "dark"}),
        ("late_step", {"message": "From your earlier request: Deleted.", "ok": True}),
        ("content_update", {"type": "timer", "payload": {"label": "tea"}}), ("open_dashboard", {}),
        ("responding", {"text": "Dark mode."}), ("state", {"state": "idle"}), ("monitor_close", {}),
    ]
    try:
        for name, data in story:
            ebus.broadcast(name, data)
            cuts.append(hello())
    finally:
        ebus.set_loop(old[0]), ebus.set_manager(old[1])
    src = UI / f"_test_{tmp_path.name}.ts"
    src.write_text(RUN, encoding="utf-8")
    try:
        subprocess.run([shutil.which("node"), "-e", "require('esbuild').buildSync({entryPoints:[process.argv[1]],"
                        "bundle:true,platform:'node',outfile:process.argv[2]})", str(src), str(tmp_path / "o.js")],
                       cwd=UI, check=True, timeout=60)
    finally:
        src.unlink()
    out = subprocess.run([shutil.which("node"), str(tmp_path / "o.js")], input=json.dumps({"events": log, "cuts": cuts}),
                         capture_output=True, text=True, encoding="utf-8", check=True, timeout=60).stdout
    got = json.loads(out)
    live = got["live"]
    assert live["status"] == "idle" and live["uiMode"] == "dark" and live["confirm"] is None and live["dashboardOpen"]
    assert live["agent"]["active"] is False and live["agent"]["steps"][0]["status"] == "ok"
    assert [t["text"] for t in live["transcript"]] == ["delete a", "Delete a?", "Deleted it.", "dark mode",
                                                       "From your earlier request: Deleted.", "Dark mode."]
    for i, view in enumerate(got["views"]):
        assert view == live, story[i]
