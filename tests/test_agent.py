import json
import logging

import pytest

from core.agent.executor import Executor, classify_confirmation, compose_report
from core.agent.registry import Safety, Tool, ToolRegistry, ToolResult


def schema(**props):
    return {"type": "object", "additionalProperties": False, "required": list(props),
            "properties": {k: {"type": v} for k, v in props.items()}}


@pytest.fixture
def calls():
    return []


@pytest.fixture
def registry(calls):
    r = ToolRegistry()

    def rec(name, result=None):
        def f(**kw):
            calls.append((name, kw))
            return result(**kw) if callable(result) else (result or ToolResult(True, f"{name} done"))
        return f

    r.register(Tool("open_app", "", schema(name="string"), rec("open_app", lambda name: ToolResult(True, f"Opened {name}", verified=True))))
    r.register(Tool("type_text", "", schema(text="string"), rec("type_text", lambda text: ToolResult(True, "Typed it"))))
    r.register(Tool("delete_file", "", schema(path="string"), rec("delete_file"), safety=Safety.CONFIRM,
                    confirm_text=lambda a: f"Delete {a['path']}?"))
    r.register(Tool("run_shell", "", schema(command="string"), None, safety=Safety.BLOCKED))
    r.register(Tool("weather", "", schema(), rec("weather", lambda: ToolResult(True, "It's 27 degrees."))))
    return r


def test_registry_validates_args(registry, calls):
    res = registry.call("open_app", {"nam": "x"})
    assert not res.ok and "bad arguments" in res.message and calls == []
    assert "unknown tool" in registry.call("nope", {}).message


def test_blocked_tool_never_runs(registry):
    res = registry.call("run_shell", {"command": "del C:\\"})
    assert not res.ok and "blocked" in res.message


def test_confirm_tool_requires_confirmation(registry, calls):
    res = registry.call("delete_file", {"path": "a.txt"})
    assert not res.ok and res.data == {"needs_confirmation": True} and calls == []
    assert registry.call("delete_file", {"path": "a.txt"}, confirmed=True).ok
    assert calls == [("delete_file", {"path": "a.txt"})]


def test_tool_exception_is_contained(caplog):
    r = ToolRegistry()

    def boom():
        raise RuntimeError("kaput")
    r.register(Tool("boom", "", schema(), boom))
    res = r.call("boom", {})
    assert not res.ok and "kaput" in res.message


def test_every_call_is_logged(registry, caplog):
    with caplog.at_level(logging.INFO, logger="jarvis.tools"):
        registry.call("open_app", {"name": "notepad"})
        registry.call("run_shell", {"command": "x"})
    rows = [json.loads(r.getMessage()) for r in caplog.records if r.name == "jarvis.tools"]
    assert [(r["tool"], r["status"]) for r in rows] == [("open_app", "ok"), ("run_shell", "blocked")]


def test_executor_runs_steps_in_order(registry, calls):
    out = Executor(registry).run([{"tool": "open_app", "args": {"name": "Notepad"}},
                                  {"tool": "type_text", "args": {"text": "hi"}}])
    assert out.status == "done"
    assert [c[0] for c in calls] == ["open_app", "type_text"]
    assert out.speech == "Opened Notepad and typed it."


def test_executor_pauses_for_confirmation_and_resumes(registry, calls):
    ex = Executor(registry)
    steps = [{"tool": "open_app", "args": {"name": "Explorer"}}, {"tool": "delete_file", "args": {"path": "a.txt"}},
             {"tool": "type_text", "args": {"text": "x"}}]
    out = ex.run(steps)
    assert out.status == "needs_confirmation" and out.speech == "Delete a.txt?"
    assert [c[0] for c in calls] == ["open_app"]
    resumed = ex.run(out.pending_steps, confirmed_first=True, prior_messages=out.done_messages)
    assert resumed.status == "done"
    assert [c[0] for c in calls] == ["open_app", "delete_file", "type_text"]


def test_executor_retries_flaky_tool_once():
    attempts = []
    r = ToolRegistry()

    def flaky(name):
        attempts.append(1)
        return ToolResult(len(attempts) > 1, "Opened it" if len(attempts) > 1 else "window not found")
    r.register(Tool("open_app", "", schema(name="string"), flaky))
    out = Executor(r).run([{"tool": "open_app", "args": {"name": "x"}}])
    assert out.status == "done" and len(attempts) == 2


def test_executor_replans_after_failure(registry, calls):
    r = registry
    r.register(Tool("broken", "", schema(), lambda: ToolResult(False, "no such thing")))

    class Planner:
        def __init__(self):
            self.errors = []

        def plan(self, goal, lang="en", error="", context=""):
            self.errors.append(error)
            return [{"tool": "weather", "args": {}}], False
    p = Planner()
    out = Executor(r, planner=p).run([{"tool": "broken", "args": {}}], goal="how hot is it")
    assert out.status == "done" and "27 degrees" in out.speech
    assert "broken" in p.errors[0]


def test_unverified_window_blocks_typing(calls):
    r = ToolRegistry()
    r.register(Tool("open_app", "", schema(name="string"), lambda name: ToolResult(True, "Launched", verified=False)))
    r.register(Tool("type_text", "", schema(text="string"), lambda text: calls.append("typed") or ToolResult(True, "Typed")))
    out = Executor(r).run([{"tool": "open_app", "args": {"name": "x"}}, {"tool": "type_text", "args": {"text": "hi"}}])
    assert out.status == "failed" and "didn't type" in out.speech and calls == []


def test_new_document_failure_stops_before_typing(calls):
    r = ToolRegistry()
    r.register(Tool("open_app", "", schema(name="string"), lambda name: ToolResult(True, "Opened Notepad", verified=True)))
    r.register(Tool("new_document", "", schema(app="string"), lambda app: ToolResult(False, "couldn't open a blank document")))
    r.register(Tool("type_text", "", schema(text="string"), lambda text: calls.append("typed") or ToolResult(True, "Typed")))
    out = Executor(r).run([{"tool": "open_app", "args": {"name": "notepad"}},
                           {"tool": "new_document", "args": {"app": "notepad"}},
                           {"tool": "type_text", "args": {"text": "hi"}}])
    assert out.status == "partial" and calls == []
    assert out.speech.startswith("Opened Notepad, but")


def test_informational_results_are_spoken_verbatim(registry):
    out = Executor(registry).run([{"tool": "weather", "args": {}}])
    assert out.speech == "It's 27 degrees."


def test_compose_report():
    assert compose_report(["Opened Notepad.", "Typed it."]) == "Opened Notepad and typed it."
    assert compose_report(["Volume set to 40 percent.", "Playing X.", "Saved."]) == \
        "Volume set to 40 percent, playing X and saved."
    assert compose_report(["Opened Chrome.", "VS Code started."]) == "Opened Chrome and VS Code started."


@pytest.mark.parametrize("text,expected", [
    ("yes", "yes"), ("Yeah go ahead", "yes"), ("haan kar do", "yes"), ("ji haan", "yes"), ("confirm", "yes"),
    ("no", "no"), ("cancel", "no"), ("nahi", "no"), ("mat karo", "no"), ("what time is it", None),
])
def test_classify_confirmation(text, expected):
    assert classify_confirmation(text) == expected
