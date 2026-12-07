import pytest

from core.agent.registry import Safety, Tool, ToolRegistry, ToolResult
from core.session import Session
from llm.gemini_client import GeminiUnavailable
from llm.router import Router, collect


class FakeGemini:
    available = True

    def __init__(self, replies=None, fail=False):
        self.replies = replies or ["Paris is the capital.", "It is lovely.", "Third sentence.", "Fourth."]
        self.fail = fail
        self.seen_history = []
        self.seen_system = []

    def stream_chat(self, text, history=None, memory_context="", extra_system=""):
        self.seen_history.append(list(history or []))
        self.seen_system.append(extra_system)
        if self.fail:
            raise GeminiUnavailable("quota")
        yield from self.replies

    def chat(self, prompt, history=None, **kw):
        if self.fail:
            raise GeminiUnavailable("quota")
        return "TRANSLATED"

    def generate_json(self, prompt, system=None, schema=None):
        return {"steps": [], "chat": True}


class FakeOllama:
    def __init__(self, fail=False):
        self.fail = fail
        self.called = 0

    def stream_chat(self, text, history=None, memory_context="", extra_system=""):
        self.called += 1
        if self.fail:
            raise ConnectionError("not running")
        yield "Offline answer."


def make_router(gemini=None, ollama=None, bus=None, registry=None):
    reg = registry or ToolRegistry()
    if registry is None:
        reg.register(Tool("power", "", {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]},
                          lambda action: ToolResult(True, f"{action} done"), safety=Safety.CONFIRM,
                          confirm_text=lambda a: f"Really {a['action']}?"))
        reg.register(Tool("set_volume", "", {"type": "object", "properties": {"level": {"type": "integer"}, "action": {"type": "string"}}},
                          lambda level=None, action=None: ToolResult(True, f"Volume set to {level} percent.")))
    r = Router(reg, gemini, ollama, memory=None, skills=None, event_bus=bus)
    r.net.online = lambda: True
    return r


def test_chat_limits_to_two_sentences():
    r = make_router(FakeGemini())
    assert collect(r.handle("what is the capital of france", Session())) == "Paris is the capital. It is lovely."


def test_detail_request_allows_more_sentences():
    r = make_router(FakeGemini())
    out = collect(r.handle("explain in detail why paris is the capital", Session()))
    assert out.count(".") == 4


def test_history_persists_across_turns_without_duplicates():
    g = FakeGemini()
    r = make_router(g)
    s = Session()
    collect(r.handle("what is the capital of france", s))
    collect(r.handle("and its population?", s))
    second_history = g.seen_history[1]
    assert [m["role"] for m in second_history] == ["user", "assistant"]
    assert second_history[0]["content"] == "what is the capital of france"
    assert len(s.history) == 4


def test_reply_language_instruction_follows_user():
    g = FakeGemini()
    r = make_router(g)
    collect(r.handle("mujhe ek joke sunao yaar", Session()))
    assert "Hinglish" in g.seen_system[0]


def test_gemini_failure_falls_back_to_ollama():
    o = FakeOllama()
    r = make_router(FakeGemini(fail=True), o)
    assert collect(r.handle("tell me something", Session())) == "Offline answer."
    assert o.called == 1


def test_offline_skips_gemini_entirely():
    g, o = FakeGemini(), FakeOllama()
    r = make_router(g, o)
    r.net.online = lambda: False
    assert collect(r.handle("tell me something", Session())) == "Offline answer."
    assert g.seen_history == []


def test_everything_down_gives_apology_not_crash():
    r = make_router(FakeGemini(fail=True), FakeOllama(fail=True))
    out = collect(r.handle("tell me something", Session()))
    assert "can't reach" in out


def test_confirmation_flow_yes(bus):
    r = make_router(FakeGemini(), bus=bus)
    s = Session()
    assert collect(r.handle("shutdown the computer", s)) == "Really shutdown?"
    assert s.pending is not None and "confirm_request" in bus.names()
    assert collect(r.handle("yes", s)) == "shutdown done."
    assert s.pending is None


def test_confirmation_flow_no_and_unrelated():
    r = make_router(FakeGemini())
    s = Session()
    collect(r.handle("restart the computer", s))
    assert "cancelled" in collect(r.handle("no", s)).lower()
    collect(r.handle("restart the computer", s))
    # an unrelated utterance drops the pending action and is answered normally
    assert collect(r.handle("what is the capital of france", s)).startswith("Paris")
    assert s.pending is None


def test_local_plan_runs_without_llm():
    r = make_router(None)
    assert collect(r.handle("set volume to 30", Session())) == "Volume set to 30 percent."
    assert r.last_route == "local_plan"


def test_reset_clears_history():
    r = make_router(FakeGemini())
    s = Session()
    collect(r.handle("what is the capital of france", s))
    collect(r.handle("reset", s))
    assert s.history[-2]["content"] == "reset" and len(s.history) == 2


def test_ui_commands(bus, monkeypatch):
    import skills.world_briefing as wb
    monkeypatch.setattr(wb, "get_world_data", lambda: {"news": [{"title": "Big story", "url": "u"}], "markets": {}, "weather": {}})
    monkeypatch.setattr(wb, "summarize_article", lambda idx, lang="en": ({"url": "u2"}, "Summary of story two."))
    r = make_router(FakeGemini(), bus=bus)
    s = Session()
    assert "Big story" in collect(r.handle("what's happening in the world", s))
    assert collect(r.handle("tell me more about the second news", s)) == "Summary of story two."
    assert ("expand_news", {"index": 1, "summary": "Summary of story two.", "url": "u2"}) in bus.events
    assert collect(r.handle("close", s)) == "Back to the HUD."
    assert bus.names()[:1] == ["open_dashboard"] and "close_dashboard" in bus.names()
    collect(r.handle("coding mode on", s))
    from core.services import services
    assert services.state["coding_mode"] is True
    collect(r.handle("switch to dark mode", s))
    assert ("ui_mode", {"mode": "dark"}) in bus.events


def test_close_only_means_dashboard_when_open():
    r = make_router(FakeGemini())
    from core.services import services
    services.state["dashboard_open"] = False
    collect(r.handle("close", Session()))
    assert r.last_route != "ui"


def test_world_monitor_is_a_panel_not_an_app(bus):
    r = make_router(FakeGemini(), bus=bus)
    out = collect(r.handle("Open the world monitor.", Session()))
    assert r.last_route == "ui" and "World Monitor" in out
    assert ("monitor_panel", {"open": True}) in bus.events
    collect(r.handle("hide the world monitor", Session()))
    assert ("monitor_panel", {"open": False}) in bus.events
    bus.events.clear()
    collect(r.handle("open the world monitor and tell me the bitcoin price", Session()))
    assert ("monitor_panel", {"open": True}) in bus.events and r.last_route != "ui"   # the rest still gets answered


def test_open_app_world_monitor_opens_the_panel(monkeypatch):
    from skills import app_launcher
    monkeypatch.setattr(app_launcher, "resolve_app", lambda n: (_ for _ in ()).throw(AssertionError("searched apps")))
    assert app_launcher.open_app("world monitor").ok
