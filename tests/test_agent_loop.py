"""Agent loop: think → act → observe, confirmation pause/resume, cancel, limits, fallbacks."""

import pytest
from google.genai import types

from core.agent.registry import Safety, Tool, ToolRegistry, ToolResult
from core.session import Session
from llm.gemini_client import GeminiClient, GeminiUnavailable
from llm.router import Router, collect


class ScriptedGemini:
    """Plays back one scripted turn per stream_turn call; records what the model was shown."""
    available = True

    def __init__(self, turns, fail_at=None):
        self.turns = list(turns)
        self.seen = []              # contents (copied) per call
        self.fail_at = fail_at

    _contents = staticmethod(GeminiClient._contents)

    def _system(self, memory_context, extra):
        return "SYSTEM " + extra

    def stream_turn(self, contents, system, tools, thinking_budget=None, prefer=None):
        idx = len(self.seen)
        self.seen.append(list(contents))
        if self.fail_at is not None and idx >= self.fail_at:
            raise GeminiUnavailable("quota")
        parts = []
        for ev in self.turns[idx]:
            if ev[0] == "text":
                parts.append(types.Part.from_text(text=ev[1]))
                yield ("text", ev[1])
            else:
                fc = types.FunctionCall(name=ev[1], args=ev[2], id=f"c{idx}-{len(parts)}")
                parts.append(types.Part(function_call=fc))
                yield ("call", fc)
        yield ("done", types.Content(role="model", parts=parts))

    # router's fallback chat path
    def stream_chat(self, *a, **k):
        yield "Chat answer."


class FakeOllama:
    def stream_chat(self, *a, **k):
        yield "Offline answer."


def registry(calls):
    reg = ToolRegistry()

    def open_app(name):
        calls.append(("open_app", name))
        return ToolResult(name != "broken", f"Opened {name}." if name != "broken" else "No app called broken.")

    def type_text(text):
        calls.append(("type_text", text))
        return ToolResult(True, "Typed it.")

    def delete_file(path):
        calls.append(("delete_file", path))
        return ToolResult(True, f"Deleted {path}.")

    obj = lambda **p: {"type": "object", "properties": p, "required": list(p)}  # noqa: E731
    reg.register(Tool("open_app", "Open an app", obj(name={"type": "string"}), open_app))
    reg.register(Tool("type_text", "Type text", obj(text={"type": "string"}), type_text))
    reg.register(Tool("delete_file", "Delete", obj(path={"type": "string"}), delete_file, safety=Safety.CONFIRM,
                      confirm_text=lambda a: f"Delete {a['path']}?"))
    return reg


def make(turns, bus=None, fail_at=None, agent_cfg=None):
    calls = []
    g = ScriptedGemini(turns, fail_at=fail_at)
    r = Router(registry(calls), g, FakeOllama(), memory=None, skills=None, event_bus=bus, agent_cfg=agent_cfg)
    r.net.online = lambda: True
    r._context_hint = lambda session, with_history=True: "ctx"
    return r, g, calls


def fn_responses(content):
    return [p.function_response for p in content.parts if p.function_response]


def test_plain_question_is_answered_without_tools():
    r, g, calls = make([[("text", "Paris."), ("text", "Lovely city."), ("text", "Too much.")]])
    assert collect(r.handle("capital of france?", Session())) == "Paris. Lovely city."
    assert calls == [] and r.last_route == "agent_chat"


def test_multi_step_task_observes_each_result(bus):
    r, g, calls = make([
        [("text", "Opening Notepad, then typing."), ("call", "open_app", {"name": "notepad"})],
        [("call", "type_text", {"text": "hello"})],
        [("text", "Done, it's typed in Notepad.")],
    ], bus=bus)
    out = collect(r.handle("open notepad and write hello", Session()))
    assert out == "Opening Notepad, then typing. Done, it's typed in Notepad."
    assert calls == [("open_app", "notepad"), ("type_text", "hello")]
    # the second model turn saw the first tool's result
    resp = fn_responses(g.seen[1][-1])
    assert resp[0].name == "open_app" and resp[0].response == {"ok": True, "result": "Opened notepad."}
    assert resp[0].id == "c0-1"
    assert ("agent_plan", {"text": "Opening Notepad, then typing."}) in bus.events
    assert "agent_step_done" in bus.names() and r.last_route == "agent_task"


def test_failure_is_reported_back_so_the_model_can_adapt():
    r, g, calls = make([
        [("call", "open_app", {"name": "broken"})],
        [("call", "open_app", {"name": "notepad"})],
        [("text", "Couldn't find it, so I opened Notepad instead.")],
    ])
    collect(r.handle("open broken and check it works", Session()))
    assert fn_responses(g.seen[1][-1])[0].response["ok"] is False
    assert calls[-1] == ("open_app", "notepad")


def test_confirmation_pauses_and_yes_resumes_in_place(bus):
    r, g, calls = make([
        [("call", "delete_file", {"path": "a.txt"})],
        [("text", "Deleted it.")],
    ], bus=bus)
    s = Session()
    assert collect(r.handle("delete a.txt", s)) == "Delete a.txt?"
    assert calls == [] and s.pending is not None and "confirm_request" in bus.names()
    assert collect(r.handle("yes", s)) == "Deleted it."
    assert calls == [("delete_file", "a.txt")] and s.pending is None


def test_no_tells_the_model_it_was_declined():
    r, g, calls = make([
        [("call", "delete_file", {"path": "a.txt"})],
        [("text", "Okay, I left it alone.")],
    ])
    s = Session()
    collect(r.handle("delete a.txt", s))
    assert collect(r.handle("no", s)) == "Okay, I left it alone."
    assert calls == []
    assert fn_responses(g.seen[1][-1])[0].response["ok"] is False


def test_step_limit_stops_runaway_loops():
    from core.config import AgentCfg
    turns = [[("call", "open_app", {"name": f"app{i}"})] for i in range(10)]
    r, g, calls = make(turns, agent_cfg=AgentCfg(max_steps=3))
    out = collect(r.handle("open all my apps and arrange them", Session()))
    assert len(calls) == 3 and "stopped" in out


def test_cancel_stops_before_the_next_step():
    r, g, calls = make([
        [("call", "open_app", {"name": "notepad"})],
        [("call", "type_text", {"text": "x"})],
        [("text", "Done.")],
    ])
    orig = r.registry.call

    def call_then_cancel(*a, **k):
        res = orig(*a, **k)
        r.cancel()
        return res
    r.registry.call = call_then_cancel
    assert collect(r.handle("open notepad and type", Session())) == "Stopped."
    assert calls == [("open_app", "notepad")]


def test_gemini_down_before_speaking_falls_back_to_ollama():
    r, g, calls = make([], fail_at=0)
    assert collect(r.handle("tell me something", Session())) == "Offline answer."


def test_gemini_breaking_mid_task_apologises():
    r, g, calls = make([[("text", "Opening it."), ("call", "open_app", {"name": "notepad"})]], fail_at=1)
    out = collect(r.handle("open notepad and more", Session()))
    assert out.startswith("Opening it.") and "lost my connection" in out


def test_local_fast_path_still_skips_the_model():
    r, g, calls = make([])
    r.registry.register(Tool("set_volume", "", {"type": "object", "properties": {"level": {"type": "integer"}}},
                             lambda level=None, action=None: ToolResult(True, f"Volume {level}.")))
    assert collect(r.handle("set volume to 30", Session())) == "Volume 30."
    assert g.seen == []


def test_open_ended_writing_goes_to_agent_not_regex():
    r, g, calls = make([
        [("call", "open_app", {"name": "notepad"})],
        [("call", "type_text", {"text": "Rain taps the glass..."})],
        [("text", "Wrote you a rain poem in Notepad.")],
    ])
    collect(r.handle("open notepad and write a poem about rain", Session()))
    assert calls[-1] == ("type_text", "Rain taps the glass...")


def test_agent_disabled_uses_old_path():
    from core.config import AgentCfg
    r, g, calls = make([], agent_cfg=AgentCfg(enabled=False))
    assert r.agent is None


def test_real_tool_registry_converts_to_gemini_declarations():
    from core.agent.loop import AgentLoop
    from core.agent.tools import build_registry
    loop = AgentLoop(build_registry(), gemini=None)
    decls = loop._tool_decls()[0].function_declarations
    names = {d.name for d in decls}
    assert {"open_app", "web_lookup", "read_screen"} <= names
    assert "run_shell" not in names
