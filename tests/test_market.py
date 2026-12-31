"""Market integration: symbol/timeframe parsing, routing, predictor contract, watchlist alerts."""

import pytest

from core.agent.planner import parse_local
from skills.market import (Prediction, PredictorError, Watchlist, check_watchlist, find_asset, find_timeframe,
                           normalize_symbol, normalize_timeframe)


@pytest.mark.parametrize("raw,expected", [
    ("bitcoin", "BTCUSDT"), ("BTC", "BTCUSDT"), ("EUR/USD", "EURUSD"), ("eur usd", "EURUSD"),
    ("gold", "XAUUSD"), ("ETHUSDT", "ETHUSDT"), ("btc-usdt", "BTCUSDT"), ("pound", "GBPUSD"),
])
def test_normalize_symbol(raw, expected):
    assert normalize_symbol(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("4 hour", "4h"), ("4h", "4h"), ("char ghante", "4h"), ("daily", "1d"), ("15 minute", "15m"),
    ("fifteen minutes", "15m"), ("hour", "1h"), ("", "1h"), (None, "1h"), ("7 hours", "1h"), ("weekly", "1w"),
])
def test_normalize_timeframe(raw, expected):
    assert normalize_timeframe(raw, "1h") == expected


def test_find_asset_and_timeframe():
    assert find_asset("btc ka 4 hour prediction batao") == "BTCUSDT"
    assert find_asset("is eur/usd bullish today") == "EURUSD"
    assert find_asset("gold ka trend kya hai") == "XAUUSD"
    assert find_asset("open notepad") is None
    assert find_timeframe("btc ka 4 hour prediction") == "4h"
    assert find_timeframe("gold daily chart") == "1d"
    assert find_timeframe("btc prediction") is None


@pytest.mark.parametrize("text,tool,args", [
    ("Bitcoin ka 4 hour chart pe prediction batao, bullish hai ya bearish?", "market_predict",
     {"symbol": "BTCUSDT", "timeframe": "4h"}),
    ("Is EUR/USD bullish?", "market_predict", {"symbol": "EURUSD"}),
    ("gold ka trend kya hai", "market_predict", {"symbol": "XAUUSD"}),
    ("what's the price of ethereum", "live_price", {"asset": "ETHUSDT"}),   # a price, not a prediction
    ("watch bitcoin on the 4 hour chart", "market_watch_add", {"symbol": "BTCUSDT", "timeframe": "4h"}),
    ("add gold to my watchlist", "market_watch_add", {"symbol": "XAUUSD"}),
    ("remove gold from my watchlist", "market_watch_remove", {"symbol": "XAUUSD"}),
    ("show my watchlist", "market_watchlist", {}),
    ("give me the market report", "market_report", {}),
])
def test_market_routing(text, tool, args):
    assert parse_local(text) == [{"tool": tool, "args": args}]


def test_non_market_text_not_routed_to_market():
    for text in ("open notepad", "tell me a joke", "mujhe sona hai", "what is the weather in delhi"):
        steps = parse_local(text) or []
        assert not any(s["tool"].startswith("market") for s in steps), text


def test_prediction_contract_parsing():
    p = Prediction.from_json({"symbol": "BTCUSDT", "timeframe": "4h", "signal": "Bearish", "confidence": 68,
                              "price": 91250, "reason": "below 50 EMA"})
    assert p.signal == "bearish" and p.confidence == pytest.approx(0.68)
    assert "bearish, 68 percent" in p.spoken() and "below 50 EMA" in p.spoken()
    with pytest.raises(PredictorError):
        Prediction.from_json({"signal": "up", "confidence": 0.5})


class FakeClient:
    def __init__(self, answers):
        self.answers = answers

    def predict(self, symbol, timeframe):
        sig, conf = self.answers[symbol]
        return Prediction(symbol, timeframe, sig, conf)


def test_watchlist_alerts_on_strong_and_flip(tmp_path):
    wl = Watchlist(tmp_path / "wl.json")
    wl.add("BTCUSDT", "4h")
    wl.add("EURUSD", "1h")
    assert not wl.add("BTCUSDT", "4h")  # no duplicates

    # first pass: BTC strong -> alert; EUR weak -> none
    alerts = check_watchlist(FakeClient({"BTCUSDT": ("bullish", 0.8), "EURUSD": ("bearish", 0.55)}), wl, 0.7, now=1000)
    assert len(alerts) == 1 and "Bitcoin" in alerts[0]

    # same strong signal again soon -> no repeat
    assert check_watchlist(FakeClient({"BTCUSDT": ("bullish", 0.8), "EURUSD": ("bearish", 0.55)}), wl, 0.7, now=2000) == []

    # EUR flips bearish -> bullish (even at low confidence) -> alert
    alerts = check_watchlist(FakeClient({"BTCUSDT": ("bullish", 0.8), "EURUSD": ("bullish", 0.5)}), wl, 0.7, now=3000)
    assert len(alerts) == 1 and "flipped from bearish to bullish" in alerts[0]

    assert wl.remove("EURUSD") == 1
    assert [i["symbol"] for i in wl.items()] == ["BTCUSDT"]


@pytest.mark.parametrize("text,tool,args", [
    ("buy bitcoin", "market_order", {"symbol": "BTCUSDT", "side": "buy"}),
    ("sell 0.5 eur usd", "market_order", {"symbol": "EURUSD", "side": "sell", "size": 0.5}),
    ("gold becho 2 lots", "market_order", {"symbol": "XAUUSD", "side": "sell", "size": 2.0}),
    ("show my open positions", "market_positions", {}),
    ("close my bitcoin position", "market_close", {"symbol": "BTCUSDT"}),
])
def test_trade_routing(text, tool, args):
    assert parse_local(text) == [{"tool": tool, "args": args}]


@pytest.mark.parametrize("text", ["should I buy bitcoin", "bitcoin buy or sell", "is it a good time to buy gold"])
def test_trade_questions_are_predictions_not_orders(text):
    steps = parse_local(text)
    assert steps and steps[0]["tool"] == "market_predict"


def test_take_this_trade_uses_last_prediction():
    from core.services import services
    services.state["last_prediction"] = {"symbol": "BTCUSDT", "signal": "bearish", "stop_loss": 92800.0,
                                         "take_profit": 88000.0}
    try:
        assert parse_local("take this trade") == [{"tool": "market_order", "args": {
            "symbol": "BTCUSDT", "side": "sell", "stop_loss": 92800.0, "take_profit": 88000.0}}]
        services.state["last_prediction"] = {"symbol": "BTCUSDT", "signal": "neutral"}
        assert parse_local("take this trade") is None
    finally:
        services.state.pop("last_prediction", None)


def test_orders_need_confirmation_only_when_trading_enabled(monkeypatch):
    from core.agent.registry import Safety
    from core.agent.tools import build_registry
    from core.config import get_config
    reg = build_registry()
    tool = reg.get("market_order")
    monkeypatch.setattr(get_config().market, "trading_enabled", False)
    res = reg.call("market_order", {"symbol": "BTCUSDT", "side": "buy"})
    assert not res.ok and "turned off" in res.message
    monkeypatch.setattr(get_config().market, "trading_enabled", True)
    assert tool.safety_for({}) == Safety.CONFIRM
    res = reg.call("market_order", {"symbol": "BTCUSDT", "side": "buy", "stop_loss": 90000})
    assert res.data == {"needs_confirmation": True}
    assert "BUY order on Bitcoin" in res.message and "stop loss 90,000" in res.message


def test_stub_paper_trading(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from predictor_stub import server
    monkeypatch.setattr(server, "_PAPER", tmp_path / "paper.json")
    prices = iter([100.0, 110.0])
    monkeypatch.setattr(server, "_price", lambda symbol: next(prices))
    c = TestClient(server.app)
    r = c.post("/order", json={"symbol": "btcusdt", "side": "buy", "size": 2})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["mode"] == "paper"
    pos = c.get("/positions").json()["positions"]
    assert pos[0]["symbol"] == "BTCUSDT" and pos[0]["pnl"] == 20.0
    assert c.post("/close", json={"symbol": "BTCUSDT"}).json()["ok"]
    assert c.post("/close", json={"symbol": "BTCUSDT"}).json()["ok"] is False
    assert c.post("/order", json={"symbol": "BTCUSDT", "side": "hold"}).status_code == 400


def test_watchlist_skips_unreachable_predictor(tmp_path):
    class Down:
        def predict(self, *_):
            raise PredictorError("not running")
    wl = Watchlist(tmp_path / "wl.json")
    wl.add("BTCUSDT", "1h")
    assert check_watchlist(Down(), wl, 0.7) == []
