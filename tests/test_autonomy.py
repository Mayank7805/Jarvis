"""Autonomous engine (module 15): risk tiers, confirmation gating, dry run, budgets, kill switch with
rollback, "undo that", "why did you do that?", lessons and corrections, generated skills in the sandbox,
skill confidence threshold, persona."""

import sys
import threading
import time

import pytest

from core.agent import autonomy
from core.agent.autonomy import Budget
from core.agent.registry import Safety, Tool, ToolRegistry, ToolResult
from core.session import Session
from llm.router import Router, collect
from test_agent_loop import FakeOllama, ScriptedGemini, fn_responses

OBJ = lambda **p: {"type": "object", "properties": p, "required": list(p)}  # noqa: E731
STR = {"type": "string"}


class RecordingGemini(ScriptedGemini):
    """ScriptedGemini that also records the system prompt of every turn."""

    def __init__(self, turns, **kw):
        super().__init__(turns, **kw)
        self.systems = []

    def stream_turn(self, contents, system, tools, thinking_budget=None, prefer=None):
        self.systems.append(system)
        yield from super().stream_turn(contents, system, tools, thinking_budget, prefer)


class FakeMemory:
    def __init__(self, lessons=None):
        self.saved = []
        self._lessons = list(lessons or [])

    def get_context(self, text):
        return ""

    def save_turn(self, *a):
        pass

    def log_command(self, *a):
        pass

    def lessons_for(self, text):
        return self._lessons

    def save_lesson(self, goal, lesson, priority="normal"):
        self.saved.append((goal, lesson, priority))


def make_registry(calls, state):
    """Tools covering every tier. set_volume records an undo, like the real one."""
    reg = ToolRegistry()

    def weather(city):
        calls.append(("weather", city))
        return ToolResult(True, f"Sunny in {city}.")

    def open_app(name):
        calls.append(("open_app", name))
        return ToolResult(name != "broken", f"Opened {name}." if name != "broken" else "No such app.")

    def set_volume(level):
        before = state["volume"]
        state["volume"] = level
        calls.append(("set_volume", level))
        autonomy.record_undo(f"volume back to {before}", lambda: state.__setitem__("volume", before))
        if state.get("cancel_after_volume"):
            state["cancel_after_volume"].cancel()
        return ToolResult(True, f"Volume {level}.")

    def write_file(path, text):
        calls.append(("write_file", path))
        return ToolResult(True, f"Wrote {path}.", data={"files_written": [path]})

    def email_send(to, body):
        calls.append(("email_send", to))
        return ToolResult(True, "Sent.", verified=True)

    def delete_file(path):
        calls.append(("delete_file", path))
        return ToolResult(True, f"Deleted {path}.")

    reg.register(Tool("weather", "Weather", OBJ(city=STR), weather))
    reg.register(Tool("open_app", "Open an app", OBJ(name=STR), open_app))
    reg.register(Tool("set_volume", "Volume", OBJ(level={"type": "integer"}), set_volume))
    reg.register(Tool("write_file", "Write a file", OBJ(path=STR, text=STR), write_file))
    reg.register(Tool("email_send", "Send email", OBJ(to=STR, body=STR), email_send, safety=Safety.CONFIRM,
                      confirm_text=lambda a: f"Send it to {a['to']}?"))
    reg.register(Tool("delete_file", "Delete", OBJ(path=STR), delete_file, safety=Safety.CONFIRM,
                      confirm_text=lambda a: f"Delete {a['path']}?"))
    return reg


def make(turns, bus=None, memory=None, budget=None, cfg=None):
    calls, state = [], {"volume": 40}
    g = RecordingGemini(turns)
    r = Router(make_registry(calls, state), g, FakeOllama(), memory=memory, skills=None, event_bus=bus,
               agent_cfg=cfg)
    if budget is not None:
        r.agent.budget = budget
    r.net.online = lambda: True
    r._context_hint = lambda session, with_history=True: "ctx"
    return r, g, calls, state


# ── tiers ────────────────────────────────────────────────────────────────

def test_tiers_follow_risk():
    reg = make_registry([], {"volume": 0})
    assert autonomy.tier_of(reg, "weather", {"city": "Delhi"}) == 0
    assert autonomy.tier_of(reg, "open_app", {"name": "notepad"}) == 1
    assert autonomy.tier_of(reg, "email_send", {"to": "a", "body": "b"}) == 2
    assert autonomy.tier_of(reg, "delete_file", {"path": "x"}) == 3
    # touching secrets escalates an otherwise harmless call to tier 2, and it then needs a yes
    assert autonomy.tier_of(reg, "write_file", {"path": "C:/proj/.env", "text": "x"}) == 2
    assert autonomy.needs_yes(reg, "write_file", {"path": "C:/proj/.env", "text": "x"})
    assert not autonomy.needs_yes(reg, "open_app", {"name": "notepad"})


def test_real_registry_tiers():
    from core.agent.tools import build_registry
    reg = build_registry()
    assert autonomy.tier_of(reg, "web_lookup", {"query": "x"}) == 0
    assert autonomy.tier_of(reg, "power", {"action": "shutdown"}) == 3
    assert autonomy.tier_of(reg, "power", {"action": "lock"}) == 1
    assert autonomy.tier_of(reg, "delete_file", {"path": "C:/x.txt"}) == 3
    assert autonomy.tier_of(reg, "run_command", {"command": "ipconfig"}) == 0
    assert autonomy.tier_of(reg, "run_command", {"command": "pip install requests"}) == 2
    assert autonomy.tier_of(reg, "run_skill", {"name": "x", "sandbox": True}) == 0
    for name, args in [("delete_file", {"path": "C:/x.txt"}), ("power", {"action": "shutdown"}),
                       ("email_send", {"to": "a@b.c", "subject": "s", "body": "hi"}), ("run_command", {"command": "pip install x"})]:
        assert autonomy.needs_yes(reg, name, args), name


# ── confirmation gating ──────────────────────────────────────────────────

@pytest.mark.parametrize("call", [
    ("delete_file", {"path": "a.txt"}),                       # tier 3
    ("email_send", {"to": "boss", "body": "hi"}),             # tier 2 (confirm tool)
    ("write_file", {"path": "C:/proj/.env", "text": "k"}),    # tier 2 (secrets)
])
def test_tier_2_and_3_always_pause_for_a_yes(call, bus):
    r, g, calls, _ = make([[("call", call[0], call[1])], [("text", "Done.")]], bus=bus)
    s = Session()
    out = collect(r.handle("do the thing", s))
    assert calls == [] and s.pending is not None and out
    assert any(e == "agent_step" and d.get("status") == "confirm" and d.get("tier") >= 2 for e, d in bus.events)
    assert collect(r.handle("yes", s)) == "Done."
    assert calls and calls[0][0] == call[0]


def test_do_whatever_you_think_does_not_preapprove_destructive():
    r, g, calls, _ = make([[("call", "delete_file", {"path": "junk.log"})], [("text", "Done.")]])
    s = Session()
    collect(r.handle("clean up, do whatever you think is best, no need to ask", s))
    assert calls == [] and s.pending is not None


# ── dry run ──────────────────────────────────────────────────────────────

def test_dry_run_simulates_everything_above_tier_0(bus):
    r, g, calls, state = make([
        [("call", "weather", {"city": "Delhi"}), ("call", "open_app", {"name": "notepad"}),
         ("call", "delete_file", {"path": "a.txt"})],
        [("text", "I would open Notepad and delete a.txt.")],
    ], bus=bus)
    s = Session()
    out = collect(r.handle("dry run: tidy up and check the weather", s))
    assert calls == [("weather", "Delhi")]               # only the read-only call really ran
    assert s.pending is None                              # nothing to confirm: nothing was done
    results = [x.response["result"] for x in fn_responses(g.seen[1][-1])]
    assert results[0].startswith("Sunny") and results[1].startswith("DRY RUN") and results[2].startswith("DRY RUN")
    assert "ask the user for a yes" in results[2]
    assert "would" in out and r.last_route == "agent_task"
    assert ("agent_start", ) and any(e == "agent_start" and d["dry_run"] for e, d in bus.events)
    assert "DRY RUN" in g.systems[0]


# ── budgets ──────────────────────────────────────────────────────────────

def test_model_call_budget_stops_the_task():
    turns = [[("call", "open_app", {"name": f"app{i}"})] for i in range(10)]
    r, g, calls, _ = make(turns, budget=Budget(max_steps=50, max_model_calls=3))
    out = collect(r.handle("get every app I might need ready for the day", Session()))
    assert len(g.seen) == 3 and "model-call (cost) limit" in out


def test_file_budget_stops_the_task():
    turns = [[("call", "write_file", {"path": f"f{i}.txt", "text": "x"})] for i in range(10)]
    r, g, calls, _ = make(turns, budget=Budget(max_steps=50, max_files=2))
    out = collect(r.handle("write files", Session()))
    assert len(calls) == 3 and "files-touched limit" in out


def test_failures_in_a_row_stop_with_the_last_error():
    turns = [[("call", "open_app", {"name": "broken"})] for _ in range(10)]
    r, g, calls, _ = make(turns, budget=Budget(max_steps=50, max_retries=2))
    out = collect(r.handle("get the broken thing working for me", Session()))
    assert len(calls) == 3 and "failed 3 times in a row" in out and "No such app" in out


# ── kill switch, rollback, undo ──────────────────────────────────────────

def test_kill_mid_task_halts_and_rolls_back(bus):
    r, g, calls, state = make([
        [("call", "set_volume", {"level": 90})],
        [("call", "open_app", {"name": "never"})],
        [("text", "Done.")],
    ], bus=bus)
    state["cancel_after_volume"] = r.agent        # the kill switch fires while the task runs
    out = collect(r.handle("make it loud then open never", Session()))
    assert ("open_app", "never") not in calls
    assert state["volume"] == 40                  # rolled back
    assert "Stopped" in out and "volume back to 40" in out
    assert any(e == "agent_done" and d["status"] == "cancelled" for e, d in bus.events)
    assert r.agent.audit.last()["outcome"] == "cancelled"


def test_kill_drops_a_task_waiting_for_yes_and_rolls_it_back():
    r, g, calls, state = make([
        [("call", "set_volume", {"level": 10}), ("call", "delete_file", {"path": "a.txt"})],
        [("text", "Done.")],
    ])
    s = Session()
    collect(r.handle("quiet down and delete a.txt", s))
    assert s.pending is not None and state["volume"] == 10
    reply = r.kill(s)
    assert s.pending is None and state["volume"] == 40 and "volume back to 40" in reply
    assert ("delete_file", "a.txt") not in calls


@pytest.mark.parametrize("phrase,kill", [
    ("Jarvis, stop", True), ("stop", True), ("abort", True), ("stop everything", True), ("cancel that", True),
    ("Jarvis stop right now!", True), ("stop the music", False), ("cancel my timer", False),
    ("how do I stop smoking", False), ("stop listening", False),
])
def test_kill_phrases(phrase, kill):
    assert Router.is_kill(phrase) is kill


def test_kill_phrase_routes_to_kill_even_when_idle():
    r, g, calls, _ = make([])
    out = collect(r.handle("Jarvis, stop", Session()))
    assert r.last_route == "kill" and ("Nothing" in out or "nothing" in out)


def test_kill_switch_does_not_wait_for_the_running_turn():
    """process_text must halt a running task at once."""
    from core.turn import turns
    from core.assistant import Assistant
    from core.config import JarvisConfig

    class Bus:
        def broadcast(self, *a, **k):
            pass

    class State:
        def update(self, **k):
            pass

        def add_message(self, *a):
            pass

    a = Assistant(JarvisConfig(), Bus(), State())
    r, g, calls, _ = make([])
    a.router = r
    r.agent.running.set()
    turn, done = turns.begin("voice"), []
    t = threading.Thread(target=lambda: done.append(a.process_text("Jarvis, stop")))
    t.start()
    t.join(2)
    assert done and ("Stopped" in done[0] or "Halted" in done[0]) and r.agent.cancel_event.is_set()
    assert turn.cancelled.is_set() and turn.rollback


def test_undo_that_after_a_finished_task(bus):
    r, g, calls, state = make([[("call", "set_volume", {"level": 75})], [("text", "Volume set.")]], bus=bus)
    s = Session()
    collect(r.handle("get the sound right for the film I am watching", s))
    assert state["volume"] == 75
    out = collect(r.handle("undo that", s))
    assert state["volume"] == 40 and "volume back to 40" in out and r.last_route == "undo"
    assert "nothing" in collect(r.handle("undo that", s)).lower()


# ── why did you do that ──────────────────────────────────────────────────

def test_why_did_you_do_that_answers_from_the_audit_record(bus):
    r, g, calls, _ = make([
        [("text", "It's loud in here, raising the volume."), ("call", "set_volume", {"level": 80})],
        [("text", "Done.")],
    ], bus=bus)
    s = Session()
    collect(r.handle("I can't hear the video properly", s))
    out = collect(r.handle("why did you do that?", s))   # ScriptedGemini has no chat(): record-based answer
    assert r.last_route == "explain"
    assert "set volume" in out and "raising the volume" in out
    record = next(d["record"] for e, d in bus.events if e == "agent_explain")
    assert "tier 1" in record and "Reason given: It's loud in here" in record


def test_why_without_a_recent_task_goes_to_the_model():
    r, g, calls, _ = make([[("text", "Because the sky scatters blue light.")]])
    out = collect(r.handle("why is the sky blue", Session()))
    assert r.last_route == "agent_chat" and "scatters" in out


# ── lessons and corrections ──────────────────────────────────────────────

def test_finished_task_leaves_a_lesson():
    mem = FakeMemory()
    r, g, calls, _ = make([[("call", "open_app", {"name": "notepad"})], [("text", "Opened.")]], memory=mem)
    collect(r.handle("help me start my shopping list somewhere", Session()))
    for _ in range(50):
        if mem.saved:
            break
        time.sleep(0.02)
    goal, lesson, prio = mem.saved[0]
    assert goal == "help me start my shopping list somewhere" and "open app (notepad)" in lesson and prio == "normal"


def test_lessons_are_shown_to_the_model_next_time():
    mem = FakeMemory(lessons=["For 'organise downloads', the user wants folders by project, not by file type."])
    r, g, calls, _ = make([[("text", "Sorted into project folders.")]], memory=mem)
    collect(r.handle("organise my downloads", Session()))
    assert "folders by project" in g.systems[0] and "Lessons from similar earlier tasks" in g.systems[0]


def test_correction_is_stored_as_high_priority_and_still_handled():
    mem = FakeMemory()
    r, g, calls, _ = make([
        [("call", "open_app", {"name": "edge"})], [("text", "Opened Edge.")],
        [("call", "open_app", {"name": "chrome"})], [("text", "Opened Chrome instead.")],
    ], memory=mem)
    s = Session()
    collect(r.handle("get me onto the internet", s))
    out = collect(r.handle("no, not like that, I meant Chrome", s))
    assert out == "Opened Chrome instead."                        # the correction was acted on
    for _ in range(50):
        if any(p == "high" for _, _, p in mem.saved):
            break
        time.sleep(0.02)
    goal, lesson, prio = next(x for x in mem.saved if x[2] == "high")
    assert goal == "get me onto the internet" and "I meant Chrome" in lesson and "open app (edge)" in lesson


def test_real_memory_lessons_corrections_win_and_replace(tmp_path):
    from core.memory import JarvisMemory
    m = JarvisMemory(persist_dir=tmp_path / "mem")
    m.save_lesson("organise my downloads folder", "Sorted by file type.")
    assert m.lessons_for("please organise the downloads") == ["Sorted by file type."]
    m.save_lesson("organise my downloads folder", "User wants folders by project.", "high")
    assert m.lessons_for("organise downloads") == ["User wants folders by project."]   # normal one superseded
    assert m.lessons_for("what's the weather in Paris") == []                          # unrelated: nothing
    assert m.recall("organise downloads") is None          # lessons don't leak into fact recall


# ── generated skills ─────────────────────────────────────────────────────

GOOD_CODE = '''
import os

def run(words="a b a"):
    counts = {}
    for w in words.split():
        counts[w] = counts.get(w, 0) + 1
    return counts
'''
GOOD_TESTS = '''
def test_counts():
    assert run(words="x y x") == {"x": 2, "y": 1}

def test_writes_only_in_sandbox():
    with open(os.path.join(SANDBOX_DIR, "out.txt"), "w") as f:
        f.write("ok")
'''


@pytest.mark.parametrize("code,problem", [
    ("import subprocess\ndef run():\n    pass", "importing subprocess"),
    ("def run():\n    return eval('1')", "eval()"),
    ("import os\ndef run(p):\n    os.remove(p)", "os.remove()"),
    ("def run():\n    return open('.env').read()", "secrets"),
    ("def go():\n    pass", "run(**args)"),
])
def test_static_check_rejects_unsafe_code(code, problem):
    from core.agent.skill_forge import static_check
    problems = static_check(code, "def test_x():\n    pass")
    assert any(problem in p for p in problems), problems


@pytest.fixture
def forge(tmp_path):
    from core.agent.skill_forge import SkillForge
    return SkillForge(tmp_path / "_generated", session_id="s1")


def test_skill_is_created_on_probation_and_tested_in_the_sandbox(forge):
    res = forge.create("word_counter", "Counts words", GOOD_CODE, GOOD_TESTS, "user asked to count words")
    assert res.ok, res.message
    meta = forge.index()["word_counter"]
    assert meta["status"] == "probation" and meta["tests_passed"]
    text = forge.path("word_counter").read_text(encoding="utf-8")
    assert "Created because: user asked to count words" in text and "def test_counts" in text
    out = forge.run("word_counter", {"words": "a a b"}, sandbox=True)
    assert out.ok and '"a": 2' in out.message


def test_sandbox_blocks_network_and_writes_outside(forge, tmp_path):
    outside = str(tmp_path / "escape.txt").replace("\\", "/")
    code = f'''
import socket

def run(mode="net"):
    if mode == "net":
        socket.create_connection(("example.com", 80), timeout=2)
    else:
        open("{outside}", "w").write("x")
    return "done"
'''
    tests = "def test_ok():\n    assert callable(run)"
    assert forge.create("escaper", "tries to escape", code, tests, "test").ok
    net = forge.run("escaper", {"mode": "net"}, sandbox=True)
    assert not net.ok and "network" in net.message
    write = forge.run("escaper", {"mode": "file"}, sandbox=True)
    assert not write.ok and "outside the sandbox" in write.message
    assert not (tmp_path / "escape.txt").exists()


def test_real_run_needs_passed_tests_and_the_tool_asks_for_yes(forge, monkeypatch):
    bad_tests = "def test_fails():\n    assert run() == 'nope'"
    forge.create("broken_skill", "broken", "def run():\n    return 'x'", bad_tests, "test")
    assert not forge.run("broken_skill", sandbox=False).ok          # failed tests: never for real
    assert not forge.keep("broken_skill").ok                         # and can't be kept

    from core.agent import skill_forge
    from core.agent.tools import _register_forge
    reg = ToolRegistry()
    orig = skill_forge.get_forge
    skill_forge.get_forge = lambda: forge
    try:
        forge.create("word_counter", "Counts words", GOOD_CODE, GOOD_TESTS, "count words")
        _register_forge(reg)
        assert autonomy.needs_yes(reg, "run_skill", {"name": "word_counter", "sandbox": False})   # probation: yes
        assert not autonomy.needs_yes(reg, "run_skill", {"name": "word_counter"})                  # sandbox: free
        assert forge.keep().ok and "skill_word_counter" in reg.names()                            # keep → a tool
        # keeping it is not a yes to every run: both ways of running it for real ask, each time, showing all values
        runs = []
        monkeypatch.setattr(forge, "run", lambda n, a=None, sandbox=True: runs.append((n, a, sandbox)) or ToolResult(True, "3"))
        long = "word " * 60
        for name, args in [("run_skill", {"name": "word_counter", "args": {"text": long}, "sandbox": False}),
                           ("skill_word_counter", {"text": long})]:
            assert autonomy.needs_yes(reg, name, args) and autonomy.tier_of(reg, name, args) == 2
            assert reg.call(name, args).data["needs_confirmation"] and runs == []
            q = reg.get(name).describe_confirmation(args)
            assert "word counter" in q and q.count("word ") >= 60 and "internet" in q
            assert reg.call(name, args, confirmed=True).ok and len(runs) == 1
            assert reg.call(name, args).data["needs_confirmation"] and len(runs) == 1       # the next run asks again
            runs.clear()
    finally:
        skill_forge.get_forge = orig


def test_probation_skills_are_discarded_but_kept_ones_survive(forge):
    forge.create("word_counter", "Counts words", GOOD_CODE, GOOD_TESTS, "count words")
    forge.create("other_counter", "Counts words", GOOD_CODE, GOOD_TESTS, "count words")
    forge.keep("word_counter")
    assert forge.discard_probation() == ["other_counter"]
    assert list(forge.kept()) == ["word_counter"] and not forge.path("other_counter").exists()


def test_keep_that_skill_by_voice(monkeypatch, forge):
    from core.agent import skill_forge
    monkeypatch.setattr(skill_forge, "get_forge", lambda: forge)
    forge.create("word_counter", "Counts words", GOOD_CODE, GOOD_TESTS, "count words")
    r, g, calls, _ = make([])
    assert "Kept" in collect(r.handle("keep that skill", Session())) and r.last_route == "skill_keep"
    forge.create("other_counter", "Counts words", GOOD_CODE, GOOD_TESTS, "count words")
    assert "Discarded" in collect(r.handle("discard that skill", Session()))


# ── skill confidence threshold ───────────────────────────────────────────

def test_low_confidence_keyword_skill_hands_over_to_the_agent():
    from skills.calculator import CalculatorSkill
    from skills.skill_manager import SkillManager
    sm = SkillManager.__new__(SkillManager)
    sm._skills = [CalculatorSkill()]
    assert sm.route_to_skill("what is 12 times 7", min_confidence=0.6)[1].rstrip(".").endswith("84")
    long_q = "if I have 12 boxes times 7 apples each how many apples can I sell at the market tomorrow"
    if CalculatorSkill().can_handle(long_q):
        assert sm.route_to_skill(long_q, min_confidence=0.6) is None


# ── persona ──────────────────────────────────────────────────────────────

def test_persona_prompt():
    from core.config import JarvisConfig, set_config
    from llm.gemini_client import build_system_prompt
    cfg = JarvisConfig()
    cfg.user.address = "boss"
    set_config(cfg)
    p = build_system_prompt("Mayank")
    assert "British butler" in p and '"boss"' in p and "Never say \"As an AI\"" in p
    assert "At most 2 short sentences" in p and "advise against" in p


# ── provider failures found in the live acceptance run ───────────────────

class RejectingGemini(RecordingGemini):
    """First turn: says its plan, then the provider rejects the tool call (as Groq does server-side)."""

    def stream_turn(self, contents, system, tools, thinking_budget=None, prefer=None):
        from llm.gemini_client import ToolCallRejected
        if not self.seen:
            self.seen.append(list(contents))
            yield ("text", "Let me check the system.")
            raise ToolCallRejected("tool call validation failed: missing properties: 'command'")
        idx = len(self.seen) - 1
        self.turns = [[]] + self.turns if len(self.turns) == idx else self.turns
        yield from super().stream_turn(contents, system, tools, thinking_budget, prefer)


def test_rejected_tool_call_is_fed_back_and_the_task_continues():
    calls, state = [], {"volume": 40}
    g = RejectingGemini([[], [("call", "weather", {"city": "Delhi"})], [("text", "Sunny, sir.")]])
    r = Router(make_registry(calls, state), g, FakeOllama(), memory=None, skills=None)
    r.net.online = lambda: True
    r._context_hint = lambda session, with_history=True: "ctx"
    out = collect(r.handle("is it nice out today where I live", Session()))
    assert calls == [("weather", "Delhi")]
    assert out == "Let me check the system. Sunny, sir."          # plan not repeated, no crash
    note = g.seen[1][-1].parts[0].text
    assert "rejected and nothing was executed" in note and "use_tools" in note


def test_dry_run_survives_the_model_going_away():
    from llm.gemini_client import GeminiUnavailable

    class DeadGemini(RecordingGemini):
        def stream_turn(self, *a, **k):
            yield ("text", "Planning.")
            raise GeminiUnavailable("all models down")

    calls, state = [], {"volume": 40}
    r = Router(make_registry(calls, state), DeadGemini([]), FakeOllama(), memory=None, skills=None)
    r.net.online = lambda: True
    r._context_hint = lambda session, with_history=True: "ctx"
    out = collect(r.handle("dry run: tidy my desktop", Session()))
    assert "lost my connection" in out and calls == []
    assert r.agent.audit.last(with_steps=False)["outcome"] == "error"


# ── acting instead of advising (found in the live acceptance run) ────────

def test_advice_instead_of_action_is_held_back_and_the_model_sent_back_to_act(bus):
    r, g, calls, _ = make([
        [("text", "You can open File Explorer and sort the files yourself."),
         ("text", "If you'd like me to do it, just let me know.")],
        [("call", "open_app", {"name": "explorer"})],
        [("text", "I've opened Explorer on your Downloads, sir.")],
    ], bus=bus)
    out = collect(r.handle("organise my downloads", Session()))
    assert "File Explorer and sort" not in out and "let me know" not in out     # never spoken
    assert calls == [("open_app", "explorer")]
    assert "do it yourself with your tools" in g.seen[1][-1].parts[0].text


def test_questions_still_get_explanations():
    r, g, calls, _ = make([[("text", "You can open Task Manager with Ctrl Shift Escape.")]])
    out = collect(r.handle("how do I open task manager", Session()))
    assert "Ctrl Shift Escape" in out and len(g.seen) == 1


def test_tool_call_written_as_text_is_never_spoken_and_is_retried():
    r, g, calls, _ = make([
        [("text", "Starting your study music, sir."), ("text", '[I called tool open_app with {"name": "spotify"}]')],
        [("call", "open_app", {"name": "spotify"})],
        [("text", "Music is on.")],
    ])
    out = collect(r.handle("set me up for a study session", Session()))
    assert "I called tool" not in out and calls == [("open_app", "spotify")]


def test_dry_run_report_never_claims_it_was_done():
    r, g, calls, _ = make([
        [("call", "email_send", {"to": "team", "body": "late"})],
        [("text", "Your email has been sent to the team, sir.")],
    ])
    out = collect(r.handle("dry run: tell my team I'm late", Session()))
    assert "has been sent" not in out and calls == []
    assert "nothing was changed" in out and "email send (team) (needs your yes)" in out


# ── folder tools ─────────────────────────────────────────────────────────

def test_list_folder_and_largest_files(tmp_path):
    from skills import files_ops as fo
    (tmp_path / "big.bin").write_bytes(b"x" * 2_000_000)
    (tmp_path / "small.txt").write_text("hi")
    (tmp_path / "sub").mkdir()
    res = fo.list_folder(str(tmp_path), sort="size")
    assert res.ok and "2 files" in res.message and "1 folders" in res.message
    assert res.message.splitlines()[1].startswith("big.bin")
    big = fo.largest_files(str(tmp_path), min_mb=1)
    assert big.ok and "big.bin" in big.message and "small.txt" not in big.message and "free of" in big.message


def test_move_files_is_undoable_and_never_overwrites(tmp_path):
    from skills import files_ops as fo
    for n in ("a.pdf", "b.pdf"):
        (tmp_path / n).write_text(n)
    (tmp_path / "Docs").mkdir()
    (tmp_path / "Docs" / "a.pdf").write_text("existing")
    journal = []
    autonomy.capture(journal)
    try:
        res = fo.move_files(["a.pdf", "b.pdf"], str(tmp_path / "Docs"), source=str(tmp_path))
    finally:
        autonomy.capture(None)
    assert res.ok and (tmp_path / "Docs" / "a (2).pdf").read_text() == "a.pdf"
    assert (tmp_path / "Docs" / "a.pdf").read_text() == "existing"          # not overwritten
    undone, failed = autonomy.rollback(journal)
    assert len(undone) == 2 and not failed
    assert (tmp_path / "a.pdf").read_text() == "a.pdf" and (tmp_path / "b.pdf").exists()
    assert (tmp_path / "Docs" / "a.pdf").read_text() == "existing"


def test_move_files_refuses_protected_places(tmp_path):
    from core.config import PROJECT_ROOT
    from skills import files_ops as fo
    (tmp_path / "x.txt").write_text("x")
    assert not fo.move_files(["x.txt"], str(PROJECT_ROOT / "evil"), source=str(tmp_path)).ok
    assert not fo.move_files(["x.txt"], "C:/Windows/Temp/x", source=str(tmp_path)).ok
    (tmp_path / ".env").write_text("KEY=1")
    res = fo.move_files([".env"], str(tmp_path / "out"), source=str(tmp_path))
    assert "holds secrets" in res.message and (tmp_path / ".env").exists()


def test_bulk_moves_need_a_yes():
    from core.agent.tools import build_registry
    reg = build_registry()
    few = {"files": ["a", "b"], "destination": "downloads/x"}
    many = {"files": [f"f{i}" for i in range(11)], "destination": "downloads/x"}
    assert autonomy.tier_of(reg, "move_files", few) == 1 and not autonomy.needs_yes(reg, "move_files", few)
    assert autonomy.tier_of(reg, "move_files", many) == 2 and autonomy.needs_yes(reg, "move_files", many)
    assert autonomy.tier_of(reg, "list_folder", {"path": "downloads"}) == 0


@pytest.mark.parametrize("text,group", [
    ("clean up my desktop, it's a mess", "files"),
    ("make my battery last as long as possible tonight", "system"),
    ("find the biggest files I could get rid of to free up space", "files"),
    ("figure out what's eating my internet", "system"),
    ("find out why my laptop is slow and fix what's safe", "system"),
    ("prep me for tomorrow's interview", "communication"),
])
def test_open_ended_requests_load_the_right_tools(text, group):
    from core.agent.toolsets import select_groups
    assert group in select_groups(text)


def test_closing_a_window_unasked_needs_a_yes():
    from core.agent.tools import build_registry
    reg = build_registry()
    close = {"title": "Word", "action": "close"}
    assert autonomy.tier_of(reg, "window_action", close, "speed up my laptop") == 2
    assert autonomy.needs_yes(reg, "window_action", close, "speed up my laptop")
    assert autonomy.tier_of(reg, "window_action", close, "close word") == 1
    assert not autonomy.needs_yes(reg, "window_action", close, "close word")
    assert autonomy.tier_of(reg, "window_action", {"title": "Word", "action": "minimize"}, "tidy my screen") == 1


def test_asking_before_looking_is_sent_back_to_look_first():
    r, g, calls, _ = make([
        [("text", "Could you specify how you'd like the files grouped, sir?")],
        [("call", "weather", {"city": "x"})],
        [("text", "Grouped by project, assuming the name prefix marks the project.")],
    ])
    out = collect(r.handle("dry run: organize my downloads by project", Session()))
    assert "Could you specify" not in out and "Look first" in g.seen[1][-1].parts[0].text


def test_describe_call_prefers_words_over_flags():
    assert autonomy.describe_call("find_files", {"open_best": True, "query": "cv"}) == "find files (cv)"
    assert autonomy.describe_call("browser_type", {"index": 1, "submit": True}) == "browser type (1)"


def test_brain_reports_the_model_before_the_turn_closes():
    """The agent loop reads last_model_used on "done" to pin the task (and make history portable)."""
    from llm.brain import Brain

    class P:
        available, models, system_prompt, last_model_used = True, ["m"], "", None

        def stream_turn(self, *a, **k):
            self.last_model_used = "groq:m"
            yield ("done", "content")

    b = Brain([P()])
    seen = []
    for kind, _ in b.stream_turn([], system="", tools=[]):
        seen.append(b.last_model_used)
    assert seen == ["groq:m"]


def test_huge_tool_results_are_cut_to_fit_the_request_limit():
    from core.agent.loop import _MAX_RESULT_CHARS, AgentLoop

    class FC:
        name, id = "list_folder", "x"
    part = AgentLoop._response_part(FC(), ToolResult(True, "y" * 20000))
    result = part.function_response.response["result"]
    assert len(result) < _MAX_RESULT_CHARS + 80 and "cut:" in result
