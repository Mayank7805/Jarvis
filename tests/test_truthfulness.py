"""Fixes from the 24 Nov conversation: stale prices, ungrounded search answers, caving to
corrections, regex hijacking long sentences, and the offline model guessing live facts."""

from types import SimpleNamespace

import pytest

from core.agent.planner import parse_local
from core.session import Session
from llm.gemini_client import GeminiClient, GeminiUnavailable
from llm.router import _is_simple_command, collect


# ── live_price: exact feeds, correct routing per asset ──────────────────

@pytest.mark.parametrize("asset,source,ticker", [
    ("USD", "yahoo", "USDINR=X"), ("1 usd", "yahoo", "USDINR=X"), ("dollar", "yahoo", "USDINR=X"),
    ("bitcoin", "binance", "BTCUSDT"), ("ETH", "binance", "ETHUSDT"), ("gold", "yahoo", "GC=F"),
    ("XAUUSD", "yahoo", "GC=F"), ("nifty", "yahoo", "^NSEI"), ("EUR/USD", "yahoo", "EURUSD=X"),
    ("RELIANCE.NS", "yahoo", "RELIANCE.NS"),
])
def test_price_sources(asset, source, ticker):
    from skills.live_data import _resolve
    assert _resolve(asset) == (source, ticker)


def test_live_price_message_has_value_source_and_time(monkeypatch):
    import skills.live_data as ld

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"chart": {"result": [{"meta": {"regularMarketPrice": 92.9, "chartPreviousClose": 92.5,
                                                    "currency": "INR", "regularMarketTime": 1795493912}}]}}
    monkeypatch.setattr(ld.requests, "get", lambda *a, **k: Resp())
    r = ld.live_price("USD")
    assert r.ok and "92.90 rupees" in r.message and "Yahoo Finance" in r.message and "as of" in r.message


@pytest.mark.parametrize("text,asset", [
    ("what is the current 1 USD price", "1 usd"), ("dollar rate kya hai", "dollar"), ("bitcoin price", "BTCUSDT"),
    ("nifty kitna hai", "nifty"), ("gold ka bhav", "XAUUSD"),
])
def test_price_questions_skip_the_model(text, asset):
    assert parse_local(text) == [{"tool": "live_price", "args": {"asset": asset}}]


@pytest.mark.parametrize("text", ["what is the petrol price in delhi", "what is the bitcoin trend on the chart",
                                  "bitcoin 4 hour prediction"])
def test_non_price_questions_are_not_priced(text):
    steps = parse_local(text)
    assert not steps or steps[0]["tool"] != "live_price"


# ── regex fast path must not hijack conversation ─────────────────────────

def test_long_correction_mentioning_bitcoin_goes_to_the_agent():
    text = ("the bitcoin price is currently at the resistance point but on the tradingview graph i have seen "
            "it is in the middle value so you are telling me wrong")
    steps = parse_local(text)
    assert steps is None or not _is_simple_command(steps, text)


@pytest.mark.parametrize("text", ["what is the bitcoin trend on the chart", "watch bitcoin on the 4-hour chart",
                                  "don't predict, just tell me the bitcoin price"])
def test_market_intents_go_to_the_agent_when_online(text):
    steps = parse_local(text)
    assert steps is None or not _is_simple_command(steps, text.lower())


def test_short_plain_commands_stay_instant():
    assert _is_simple_command([{"tool": "set_volume", "args": {}}], "set volume to 30")
    assert _is_simple_command([{"tool": "live_price", "args": {}}], "dollar rate")


# ── web_lookup only accepts answers that really searched ─────────────────

def _resp(text, searched):
    gm = SimpleNamespace(web_search_queries=["q"] if searched else None,
                         grounding_chunks=[SimpleNamespace(web=SimpleNamespace(title="moneycontrol.com"))] if searched else None)
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(grounding_metadata=gm)])


def test_unsearched_answer_is_rejected_and_next_model_used(monkeypatch):
    g = GeminiClient(models=["a", "b"], api_key="x")
    answers = {"a": _resp("84.27 rupees as of today", searched=False), "b": _resp("92.9 rupees", searched=True)}
    monkeypatch.setattr(g, "generate", lambda q, system=None, chain=None, **k: answers[chain[0]])
    out = g.search_and_answer("usd inr")
    assert out.startswith("92.9") and "moneycontrol.com" in out


def test_no_searched_answer_raises(monkeypatch):
    g = GeminiClient(models=["a"], api_key="x")
    monkeypatch.setattr(g, "generate", lambda q, system=None, chain=None, **k: _resp("84.27", searched=False))
    with pytest.raises(GeminiUnavailable):
        g.search_and_answer("usd inr")


def test_web_lookup_failure_tells_the_agent_not_to_guess(monkeypatch):
    from core.agent import tools
    from core.services import services

    class G:
        def search_and_answer(self, q):
            raise GeminiUnavailable("quota")
    monkeypatch.setattr(services, "get_gemini", lambda: G())
    from skills import research          # the other providers are unavailable too, whatever this PC has set up
    research._off_until.clear()
    for name in ("tavily", "ddgs"):
        monkeypatch.setitem(research.PROVIDERS, name, lambda q: (_ for _ in ()).throw(LookupError("not set up")))
    r = tools.web_lookup("petrol price delhi")
    assert not r.ok and "Do not answer from memory" in r.message


# ── offline fallback never states live facts ────────────────────────────

def test_offline_model_is_told_it_has_no_internet():
    from tests.test_router import FakeGemini, make_router

    class Ollama:
        seen = ""
        def stream_chat(self, text, history=None, memory_context="", extra_system=""):
            Ollama.seen = extra_system
            yield "I can't check that right now."
    r = make_router(FakeGemini(fail=True), Ollama())
    collect(r.handle("what is the dollar to rupee situation today", Session()))
    assert "no internet access" in Ollama.seen


def test_agent_rules_cover_corrections_and_promises():
    from core.agent.loop import rules_for
    AGENT_RULES = rules_for(None, True)
    assert "check again with a tool" in AGENT_RULES and "Never promise" in AGENT_RULES
    assert "browser_look" in AGENT_RULES and "live_price" in AGENT_RULES
