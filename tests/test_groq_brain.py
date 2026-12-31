"""Groq as the main brain: message/tool conversion, streamed tool calls, model cooldown,
provider fallback, and the per-request tool groups that keep requests small."""

import json

import pytest
from google.genai import types

from llm.brain import Brain
from llm.gemini_client import GeminiUnavailable
from llm.groq_client import GroqClient, to_openai_messages, to_openai_tools


def test_contents_convert_to_openai_messages_with_tool_round_trip():
    fc = types.FunctionCall(name="open_app", args={"name": "notepad"}, id="call_1")
    contents = [
        types.Content(role="user", parts=[types.Part.from_text(text="open notepad")]),
        types.Content(role="model", parts=[types.Part.from_text(text="Opening."), types.Part(function_call=fc)]),
        types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            id="call_1", name="open_app", response={"ok": True, "result": "Opened Notepad."}))]),
    ]
    msgs = to_openai_messages(contents, system="SYS")
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool"]
    assert msgs[2]["tool_calls"][0]["function"] == {"name": "open_app", "arguments": '{"name": "notepad"}'}
    assert msgs[3]["tool_call_id"] == "call_1" and json.loads(msgs[3]["content"])["ok"] is True


def test_gemini_calls_without_ids_get_matching_ids():
    fc = types.FunctionCall(name="weather", args={})
    contents = [types.Content(role="model", parts=[types.Part(function_call=fc)]),
                types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
                    name="weather", response={"ok": True}))])]
    msgs = to_openai_messages(contents)
    assert msgs[0]["tool_calls"][0]["id"] == msgs[1]["tool_call_id"]


def test_tool_declarations_convert():
    decl = types.FunctionDeclaration(name="x", description="d", parameters_json_schema={"type": "object", "properties": {}})
    assert to_openai_tools([types.Tool(function_declarations=[decl])]) == [
        {"type": "function", "function": {"name": "x", "description": "d", "parameters": {"type": "object", "properties": {}}}}]


class FakeResp:
    def __init__(self, status=200, lines=(), text="", headers=None):
        self.status_code, self._lines, self.text, self.headers = status, lines, text, headers or {}
        self.ok = status < 400
        self.encoding = None

    def iter_lines(self, decode_unicode=True):
        yield from self._lines


def sse(*chunks):
    return [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]


def test_stream_turn_yields_sentences_tool_calls_and_cools_down_on_429(monkeypatch):
    import llm.groq_client as gc
    calls = []

    def post(url, json=None, headers=None, timeout=None, stream=None):
        calls.append(json["model"])
        if json["model"] == "m1":
            return FakeResp(429, text="Rate limit reached", headers={"retry-after": "7"})
        return FakeResp(lines=sse(
            {"choices": [{"delta": {"content": "Opening it now. "}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "open_app", "arguments": '{"na'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'me": "calc"}'}}]}}]},
        ))
    monkeypatch.setattr(gc._session, "post", post)
    g = GroqClient(models=["m1", "m2"], api_key="k")
    out = list(g.stream_turn([types.Content(role="user", parts=[types.Part.from_text(text="hi")])], "sys", []))
    kinds = [k for k, _ in out]
    assert kinds == ["text", "call", "done"]
    assert out[0][1] == "Opening it now."                       # odd spaces cleaned for speech
    assert out[1][1].name == "open_app" and dict(out[1][1].args) == {"name": "calc"}
    assert calls == ["m1", "m2"] and g.last_model_used == "groq:m2"
    assert g._candidates() == ["m2"]                              # m1 cooling down for 7 s


class FakeProvider:
    def __init__(self, name, fail=False, groq=False):
        self.name, self.fail = name, fail
        self.available, self.models, self.system_prompt = True, [name], "SYS"
        self.last_model_used = None
        if groq:
            self.__class__ = type("GroqClient", (FakeProvider,), {"prefix": "groq"})

    def stream_turn(self, contents, system, tools, thinking_budget=None, prefer=None):
        if self.fail:
            raise GeminiUnavailable(f"{self.name} down")
        self.last_model_used = self.name
        yield ("text", f"from {self.name}")
        yield ("done", None)

    def stream_chat(self, *a, **k):
        if self.fail:
            raise GeminiUnavailable("down")
        yield f"chat {self.name}"


def test_brain_falls_back_to_the_next_provider():
    b = Brain([FakeProvider("groq", fail=True, groq=True), FakeProvider("gemini")])
    assert [v for k, v in b.stream_turn([], "s", []) if k == "text"] == ["from gemini"]
    assert b.last_model_used == "gemini"
    assert list(b.stream_chat("hi")) == ["chat gemini"]


def test_brain_all_down_raises():
    b = Brain([FakeProvider("a", fail=True), FakeProvider("b", fail=True)])
    with pytest.raises(GeminiUnavailable):
        list(b.stream_turn([], "s", []))


def test_brain_keeps_a_task_on_the_provider_that_started_it():
    groq, gem = FakeProvider("groq", groq=True), FakeProvider("gemini")
    b = Brain([gem, groq])
    assert [v for k, v in b.stream_turn([], "s", [], prefer="groq:x") if k == "text"] == ["from groq"]


def test_brain_skips_unconfigured_providers():
    assert Brain([None, FakeProvider("gemini")]).models == ["gemini"]
    assert not Brain([None]).available


@pytest.mark.parametrize("text,expected", [
    ("what is 2 plus 2", {"core"}),
    ("open the calculator and multiply", {"core", "desktop"}),
    ("look at the bitcoin chart on tradingview", {"core", "browser", "market"}),
    ("email rahul about tomorrow's meeting", {"core", "communication"}),
])
def test_tool_groups_follow_the_request(text, expected):
    from core.agent.toolsets import select_groups
    assert select_groups(text) == expected


def test_small_requests_offer_use_tools_and_it_loads_more(monkeypatch):
    from core.agent.loop import AgentLoop
    from core.agent.tools import build_registry
    loop = AgentLoop(build_registry(), gemini=None)
    names = {d.name for d in loop._tool_decls({"core"})[0].function_declarations}
    assert "use_tools" in names and "live_price" in names and "browser_open" not in names
    assert "update_plan" in names
    assert len(names - {"use_tools", "update_plan"}) < 25   # real tools only: the meta-tools are tiny


def test_use_tools_call_widens_the_next_turn():
    from tests.test_agent_loop import make
    r, g, calls = make([
        [("call", "use_tools", {"groups": ["browser"]})],
        [("text", "Four.")],
    ])
    from core.session import Session
    from llm.router import collect
    collect(r.handle("what is 2 plus 2 and tell me more", Session()))
    resp = [p.function_response for c in g.seen[1] for p in c.parts if p.function_response][0]
    assert resp.name == "use_tools" and "browser" in resp.response["result"]


def test_brain_routes_by_provider_prefix():
    groq, gem = FakeProvider("groq", groq=True), FakeProvider("gemini")
    extra = FakeProvider("openrouter")
    extra.prefix = "openrouter"
    b = Brain([groq, extra, gem])
    assert [v for k, v in b.stream_turn([], "s", [], prefer="openrouter:meta/llama:free") if k == "text"] == ["from openrouter"]
    assert [v for k, v in b.stream_turn([], "s", [], prefer="gemini-2.5-flash") if k == "text"] == ["from gemini"]


def test_extra_providers_come_from_env(monkeypatch):
    from llm.groq_client import extra_providers
    for k in ("CEREBRAS_API_KEY", "OPENROUTER_API_KEY", "EXTRA_LLM_KEY", "EXTRA_LLM_URL", "EXTRA_LLM_MODELS",
              "CEREBRAS_MODELS"):
        monkeypatch.delenv(k, raising=False)
    assert extra_providers(system_prompt="s") == []
    monkeypatch.setenv("CEREBRAS_API_KEY", "k")
    monkeypatch.setenv("CEREBRAS_MODELS", "gpt-oss-120b")
    monkeypatch.setenv("EXTRA_LLM_KEY", "k2")
    monkeypatch.setenv("EXTRA_LLM_URL", "http://localhost:20128/v1/")
    monkeypatch.setenv("EXTRA_LLM_MODELS", "a, b")
    got = {c.prefix: (c.api_url, c.models) for c in extra_providers(system_prompt="s")}
    assert got == {"cerebras": ("https://api.cerebras.ai/v1", ["gpt-oss-120b"]),
                   "extra": ("http://localhost:20128/v1", ["a", "b"])}


def test_extra_provider_posts_to_its_own_url(monkeypatch):
    from llm import groq_client
    seen = {}

    class R:
        status_code, ok, text, headers = 200, True, "", {}

    def post(url, json=None, headers=None, **kw):
        seen.update(url=url, body=json, auth=headers["Authorization"])
        return R()
    monkeypatch.setattr(groq_client._session, "post", post)
    c = groq_client.OpenAICompatClient("cerebras", "https://api.cerebras.ai/v1", "X_KEY", ["gpt-oss-120b"],
                                       api_key="secret", system_prompt="s")
    c._post("gpt-oss-120b", {"messages": []}, stream=False)
    assert seen["url"] == "https://api.cerebras.ai/v1/chat/completions" and seen["auth"] == "Bearer secret"
    assert "reasoning_effort" not in seen["body"]      # Groq-only extras aren't sent elsewhere


# ── speed: models with room first, one kept connection ──

def _limits(left, reset="30s"):
    return {"x-ratelimit-remaining-tokens": str(left), "x-ratelimit-limit-tokens": "8000",
            "x-ratelimit-reset-tokens": reset}


def test_a_model_without_room_is_not_tried_first(monkeypatch):
    import llm.groq_client as gc
    calls = []

    def post(url, json=None, **kw):
        calls.append(json["model"])
        return FakeResp(lines=sse({"choices": [{"delta": {"content": "Hi."}}]}),
                        headers=_limits(300 if json["model"] == "m1" else 7000))
    monkeypatch.setattr(gc._session, "post", post)
    g = GroqClient(models=["m1", "m2"], api_key="k")
    ask = lambda: list(g.stream_turn([types.Content(role="user", parts=[types.Part.from_text(text="hi")])], "sys", []))  # noqa: E731
    ask(), ask()
    assert calls == ["m1", "m2"]                 # m1 said it had 300 tokens left
    g._room["m1"] = (300, 8000, 30, gc.time.monotonic() - 31)     # a full minute's worth is back
    ask()
    assert calls[-1] == "m1"


def test_when_no_model_has_room_all_are_still_tried_in_order():
    g = GroqClient(models=["m1", "m2"], api_key="k")
    g._note_room("m1", _limits(0)), g._note_room("m2", _limits(0))
    assert g._roomy_first(["m1", "m2"], {"messages": [], "max_tokens": 700}) == ["m1", "m2"]


def test_reset_times_are_read():
    from llm.groq_client import _seconds
    assert [_seconds(x) for x in ("7.66s", "1m2.5s", "340ms", "")] == [7.66, 62.5, 0.34, 0]


def test_a_dropped_connection_is_asked_again_once_but_other_failures_are_not(monkeypatch):
    import requests

    import llm.groq_client as gc
    tries = []

    def post(url, **kw):
        tries.append(url)
        raise requests.exceptions.ConnectionError(errors[0])
    monkeypatch.setattr(gc._session, "post", post)
    for errors, n in ((["('Connection aborted.', RemoteDisconnected())"], 2), (["getaddrinfo failed"], 1)):
        tries.clear()
        with pytest.raises(requests.exceptions.ConnectionError):
            gc._post("u")
        assert len(tries) == n


def test_the_connection_is_opened_early_only_after_a_pause(monkeypatch):
    import threading

    import llm.groq_client as gc
    opened = threading.Semaphore(0)
    seen = []
    monkeypatch.setattr(gc._session, "get", lambda url, **kw: (seen.append(url), opened.release()))
    g = GroqClient(models=["m1"], api_key="k")
    g._used_at = gc.time.monotonic() - 60
    g.connect_early(), g.connect_early()
    assert opened.acquire(timeout=2) and seen == ["https://api.groq.com/openai/v1/models"]
