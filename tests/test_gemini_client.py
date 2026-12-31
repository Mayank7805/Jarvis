import pytest

from llm.gemini_client import GeminiClient, GeminiUnavailable, parse_json_loose


class Resp:
    def __init__(self, text):
        self.text = text


class Chunk:
    def __init__(self, text):
        self.text = text


class FakeModels:
    def __init__(self, behaviour):
        self.behaviour = behaviour  # model -> Exception | str
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        b = self.behaviour[model]
        if isinstance(b, Exception):
            raise b
        return Resp(b)

    def generate_content_stream(self, model, contents, config):
        self.calls.append(model)
        b = self.behaviour[model]
        if isinstance(b, Exception):
            raise b
        return [Chunk(p) for p in b.split("|")]


def client_with(behaviour):
    g = GeminiClient(models=list(behaviour), api_key="test")
    fake = type("C", (), {})()
    fake.models = FakeModels(behaviour)
    g._client = fake
    return g, fake.models


def test_dead_model_is_skipped_for_the_session():
    g, m = client_with({"old": RuntimeError("404 NOT_FOUND no longer available"), "new": "hi"})
    assert g.chat("x") == "hi"
    assert g.chat("y") == "hi"
    assert m.calls == ["old", "new", "new"]
    assert g.last_model_used == "new"


def test_quota_error_cools_down_and_falls_through():
    g, m = client_with({"a": RuntimeError("429 RESOURCE_EXHAUSTED"), "b": "ok"})
    assert g.chat("x") == "ok"
    assert g.chat("x") == "ok"
    assert m.calls == ["a", "b", "b"]  # 'a' is cooling down on the second call


def test_all_models_failing_raises_unavailable():
    g, _ = client_with({"a": RuntimeError("503 UNAVAILABLE"), "b": TimeoutError("timed out")})
    with pytest.raises(GeminiUnavailable):
        g.chat("x")


def test_stream_falls_through_before_first_sentence():
    g, m = client_with({"a": RuntimeError("500"), "b": "Hello there. How| are you?"})
    assert list(g.stream_chat("x")) == ["Hello there.", "How are you?"]
    assert m.calls == ["a", "b"]


def test_missing_key_is_unavailable():
    g = GeminiClient(models=["m"], api_key="")
    g._api_key = None
    assert not g.available
    with pytest.raises(GeminiUnavailable):
        g.chat("x")


def test_parse_json_loose():
    assert parse_json_loose('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_loose('Sure! {"steps": []} hope that helps') == {"steps": []}
    with pytest.raises(ValueError):
        parse_json_loose("no json here")
