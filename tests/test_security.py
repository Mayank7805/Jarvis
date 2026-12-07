"""Security code for trades and unlocking (core/security.py) and how the router asks for it."""

import pytest

from core import security
from core.agent.registry import Safety, Tool, ToolRegistry, ToolResult
from core.session import PendingConfirmation, Session
from llm.router import collect
from tests.test_router import FakeGemini, make_router


@pytest.fixture(autouse=True)
def pin_file(tmp_path, monkeypatch):
    monkeypatch.setattr(security, "PATH", tmp_path / "security.json")
    monkeypatch.setattr(security, "_ITER", 1000)          # fast hashing in tests
    security._fails.clear()
    monkeypatch.setattr(security, "_locked_until", 0.0)
    return tmp_path / "security.json"


@pytest.mark.parametrize("said, digits", [
    ("1 2 3 4", "1234"), ("1234", "1234"), ("one two three four", "1234"), ("ek do teen char", "1234"),
    ("my code is 4 8 1 5", "4815"), ("yes", ""), ("nine oh one one", "9011"),
])
def test_spoken_codes(said, digits):
    assert security.spoken_digits(said) == digits


def test_only_a_hash_is_stored_and_three_wrong_codes_lock(pin_file):
    security.set_pin("4815")
    assert "4815" not in pin_file.read_text()
    assert security.verify("four eight one five") == "ok"
    assert security.verify("1111") == "wrong" and security.verify("2222") == "wrong"
    assert security.verify("3333") == "locked"
    assert security.verify("4815") == "locked"               # even the right code, for 10 minutes
    with pytest.raises(ValueError):
        security.set_pin("12")


def test_what_needs_the_code():
    assert security.protected("market_order", {"symbol": "BTC", "side": "buy"}) == "trading"
    assert security.protected("market_close", {}) == "trading"
    assert security.protected("home_control", {"device": "front door", "action": "unlock"}) == "home security"
    assert security.protected("home_control", {"device": "garage", "action": "open"}) == "home security"
    assert security.protected("home_control", {"device": "front door", "action": "lock"}) is None
    assert security.protected("home_control", {"device": "curtains", "action": "open"}) is None
    assert security.protected("home_control", {"device": "geyser", "action": "on"}) is None   # a plain yes
    assert security.protected("power", {"action": "shutdown"}) is None


def _router_with_order():
    reg = ToolRegistry()
    placed = []
    reg.register(Tool("market_order", "", {"type": "object", "properties": {"symbol": {"type": "string"},
                                                                             "side": {"type": "string"}}},
                      lambda symbol, side: placed.append((symbol, side)) or ToolResult(True, f"{side} {symbol} placed."),
                      safety=Safety.CONFIRM, confirm_text=lambda a: "Place it?"))
    return make_router(FakeGemini(), registry=reg), placed


def _pending():
    return PendingConfirmation(prompt="Buy BTC?", steps=[{"tool": "market_order", "args": {"symbol": "BTC", "side": "buy"}}],
                               results=[])


def test_a_trade_needs_the_code_not_a_yes():
    security.set_pin("4815")
    r, placed = _router_with_order()
    s = Session()
    s.pending = _pending()
    assert "not a yes" in collect(r.handle("yes", s)) and not placed and s.pending is not None
    assert "isn't right" in collect(r.handle("1 1 1 1", s)) and not placed and s.pending is not None
    assert "placed" in collect(r.handle("four eight one five", s)) and placed == [("BTC", "buy")]


def test_no_still_cancels_and_no_code_set_refuses():
    r, placed = _router_with_order()
    s = Session()
    s.pending = _pending()
    assert "none is set" in collect(r.handle("yes", s)) and not placed       # no code set: refused
    security.set_pin("4815")
    s.pending = _pending()
    collect(r.handle("no", s))
    assert not placed and s.pending is None


def test_the_code_is_never_stored():
    security.set_pin("4815")
    r, _ = _router_with_order()
    s = Session()
    s.pending = _pending()
    assert r.expects_code(s)
    collect(r.handle("4 8 1 5", s))
    history = " ".join(m["content"] for m in s.get_history())
    assert "4 8 1 5" not in history and "[security code]" in history
    assert r.learner.last is None                                            # not an experience either


def test_voice_id_is_a_second_lock():
    security.set_pin("4815")
    r, placed = _router_with_order()
    s = Session()
    s.pending = _pending()
    r.voice_check = (False, 0.41)                       # someone else said the right code
    assert "didn't sound like you" in collect(r.handle("4 8 1 5", s)) and not placed
    s.pending = _pending()
    r.voice_check = (None, 0.0)                         # can't tell (short, noisy): the code decides
    assert "placed" in collect(r.handle("4 8 1 5", s))
    s.pending = _pending()
    r.voice_check = (True, 0.93)
    assert "not a yes" in collect(r.handle("yes", s))   # the owner's voice alone is not enough


def test_voice_verdicts(monkeypatch):
    import numpy as np
    from core import voice_id
    v = voice_id.VoiceID()
    monkeypatch.setattr(voice_id.VoiceID, "enrolled", staticmethod(lambda: True))
    monkeypatch.setattr(v, "_ensure", lambda wait_s: True)
    monkeypatch.setattr(v, "voiceprint", lambda: np.array([1.0, 0.0]))
    speech = (0.1 * np.sin(np.arange(32000) / 3)).astype(np.float32)      # 2 s of "speech"
    for vec, verdict in [([0.95, 0.31], True), ([0.5, 0.87], False), ([0.8, 0.6], None)]:
        monkeypatch.setattr(v, "embed", lambda a, vec=vec: np.array(vec))
        assert v.verify(speech)[0] is verdict
    monkeypatch.setattr(v, "embed", lambda a: np.array([0.5, 0.87]))
    assert v.verify(speech[:8000])[0] is None           # 0.5 s: too short to call it someone else
