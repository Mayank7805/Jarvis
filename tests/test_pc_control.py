"""Phase 2 (PC control) logic that doesn't need a live desktop: safety tiers, model-switch
history, the "narrated but didn't act" nudge, and tool registration."""

import pytest
from google.genai import types

from core.agent.registry import Safety, ToolResult
from core.session import Session
from llm.gemini_client import flatten_tool_history
from llm.router import collect
from tests.test_agent_loop import ScriptedGemini, make


@pytest.mark.parametrize("cmd,tier", [
    ("tasklist", "safe"), ("git status", "safe"), ("ipconfig /all", "safe"), ("python -m pip list", "safe"),
    ("git status & del x", "confirm"), ("pip install requests", "confirm"), ("del notes.txt", "confirm"),
    ("type .env", "confirm"), ("dir > out.txt", "confirm"),
    ("format c:", "blocked"), ("diskpart", "blocked"), ("shutdown /s /t 0", "blocked"), ("rd /s /q C:\\", "blocked"),
])
def test_command_safety_tiers(cmd, tier):
    from skills.shell import classify
    assert classify(cmd).value == tier


def test_registry_applies_command_tiers():
    from core.agent.tools import build_registry
    reg = build_registry()
    assert reg.call("run_command", {"command": "format c:"}).message.endswith("blocked for safety.")
    res = reg.call("run_command", {"command": "pip install evil"})
    assert res.data == {"needs_confirmation": True} and "pip install evil" in res.message


def test_risky_clicks_need_confirmation_by_name_and_by_number():
    from skills import browser, ui_automation as ui
    assert browser.risky_click({"target": "Place order"}) == Safety.CONFIRM
    assert browser.risky_click({"target": "Wikipedia"}) == Safety.SAFE
    browser._b.labels = {3: "Send message", 4: "Inbox"}
    assert browser.risky_click({"target": "3"}) == Safety.CONFIRM
    assert browser.risky_click({"target": "4"}) == Safety.SAFE
    assert ui.risky_target({"target": "Delete"}) == Safety.CONFIRM
    assert ui.risky_target({"description": "the blue Pay now button"}) == Safety.CONFIRM
    assert ui.risky_target({"target": "Seven"}) == Safety.SAFE


def test_flatten_tool_history_makes_it_plain_text():
    fc = types.FunctionCall(name="open_app", args={"name": "notepad"}, id="x")
    contents = [
        types.Content(role="user", parts=[types.Part.from_text(text="open notepad")]),
        types.Content(role="model", parts=[types.Part.from_text(text="Opening."), types.Part(function_call=fc)]),
        types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            id="x", name="open_app", response={"ok": True, "result": "Opened Notepad."}))]),
    ]
    flat = flatten_tool_history(contents)
    assert all(p.text and not p.function_call and not p.function_response for c in flat for p in c.parts)
    assert "open_app" in flat[1].parts[1].text and "Opened Notepad." in flat[2].parts[0].text


def test_task_moving_to_another_model_flattens_history():
    r, g, calls = make([
        [("call", "open_app", {"name": "notepad"})],
        [("call", "type_text", {"text": "hi"})],
        [("text", "Done.")],
    ])
    models = iter(["model-a", "model-b", "model-b"])
    orig = g.stream_turn

    def stream_turn(*a, **k):
        for ev in orig(*a, **k):
            if ev[0] == "done":
                g.last_model_used = next(models)
            yield ev
    g.stream_turn = stream_turn
    s = Session()
    assert collect(r.handle("open notepad and check it", s)) == "Done."
    # turn 2 ran on model-b: from turn 3 on, model-a's call is plain text; only model-b's own call stays structured
    def structured(contents):
        return [p.function_call.name for c in contents for p in c.parts if p.function_call]
    assert structured(g.seen[1]) == ["open_app"]
    assert structured(g.seen[2]) == ["type_text"]
    assert any("open_app" in (p.text or "") for c in g.seen[2] for p in c.parts)


def test_narrating_without_acting_gets_one_nudge():
    r, g, calls = make([
        [("text", "Opening the calculator for you.")],
        [("call", "open_app", {"name": "calculator"})],
        [("text", "It's open.")],
    ])
    out = collect(r.handle("open the calculator and multiply", Session()))
    assert calls == [("open_app", "calculator")] and out.endswith("It's open.")
    nudge = g.seen[1][-1].parts[0].text
    assert "didn't call any tool" in nudge


def test_a_real_answer_is_not_nudged():
    r, g, calls = make([[("text", "Thirty-seven times twelve is 444.")]])
    assert collect(r.handle("what is 37 times 12", Session())) == "Thirty-seven times twelve is 444."
    assert len(g.seen) == 1


def test_new_tools_are_offered_to_the_agent():
    from core.agent.loop import AgentLoop
    from core.agent.tools import build_registry
    names = {d.name for d in AgentLoop(build_registry(), gemini=None)._tool_decls()[0].function_declarations}
    assert {"read_window", "click_element", "set_text", "click_on_screen", "list_windows", "window_action",
            "browser_open", "browser_read", "browser_click", "browser_type", "run_command", "top_processes"} <= names


def test_top_processes_groups_by_name():
    from core.agent.tools import top_processes
    res = top_processes("memory", 3)
    assert res.ok and len(res.data) <= 3 and all(v >= 0 for _, v in res.data)
