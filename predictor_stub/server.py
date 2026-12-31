"""
predictor_stub/server.py — STAND-IN prediction service so Jarvis works end to end
before the real algorithm is ready. Replace it with your own service that implements
the same contract (docs/PREDICTOR_API.md); Jarvis needs no changes.

The signal here is a simple indicator vote (EMA 20/50 trend, RSI 14, MACD histogram).
It is a placeholder, not a trading strategy.

Run:   venv\\Scripts\\python -m predictor_stub.server        (listens on 127.0.0.1:8800)
Data:  crypto from Binance public klines, forex/metals from Yahoo Finance. No API keys.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
import requests
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

app = FastAPI(title="Jarvis predictor stub")

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w")
_CRYPTO_QUOTES = ("USDT", "USDC", "BUSD", "FDUSD")
_YAHOO_SPECIAL = {"XAUUSD": "GC=F", "XAGUSD": "SI=F"}
_YAHOO_IV = {"1m": ("1m", "5d"), "5m": ("5m", "30d"), "15m": ("15m", "30d"), "30m": ("30m", "30d"),
             "1h": ("60m", "60d"), "4h": ("60m", "180d"), "1d": ("1d", "2y"), "1w": ("1wk", "10y")}


def _closes_binance(symbol: str, tf: str) -> np.ndarray:
    r = requests.get("https://api.binance.com/api/v3/klines",
                     params={"symbol": symbol, "interval": tf, "limit": 300}, timeout=10)
    if r.status_code == 400:
        raise HTTPException(404, f"unknown crypto symbol {symbol}")
    r.raise_for_status()
    return np.array([float(k[4]) for k in r.json()])


def _closes_yahoo(symbol: str, tf: str) -> np.ndarray:
    ticker = _YAHOO_SPECIAL.get(symbol, f"{symbol}=X")
    interval, rng = _YAHOO_IV[tf]
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                     params={"interval": interval, "range": rng}, headers=_UA, timeout=10)
    if r.status_code == 404:
        raise HTTPException(404, f"unknown symbol {symbol}")
    r.raise_for_status()
    res = (r.json().get("chart", {}).get("result") or [None])[0]
    if not res:
        raise HTTPException(404, f"no data for {symbol}")
    closes = np.array([c for c in res["indicators"]["quote"][0]["close"] if c is not None], dtype=float)
    if tf == "4h":  # Yahoo has no 4h bars; group 1h bars in fours
        n = len(closes) // 4 * 4
        closes = closes[len(closes) - n:].reshape(-1, 4)[:, -1]
    return closes


def _ema(x: np.ndarray, n: int) -> np.ndarray:
    a, out = 2 / (n + 1), np.empty_like(x)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def _rsi(x: np.ndarray, n: int = 14) -> float:
    d = np.diff(x[-(n * 5):])
    up, down = np.clip(d, 0, None), np.clip(-d, 0, None)
    au, ad = _ema(up, n)[-1], _ema(down, n)[-1]
    return 100.0 if ad == 0 else 100 - 100 / (1 + au / ad)


@app.get("/health")
def health():
    return {"ok": True, "name": "predictor-stub"}


@app.get("/predict")
def predict(symbol: str = Query(..., min_length=3), timeframe: str = "1h"):
    symbol, tf = symbol.upper(), timeframe.lower()
    if tf not in _TIMEFRAMES:
        raise HTTPException(400, f"timeframe must be one of {', '.join(_TIMEFRAMES)}")
    crypto = symbol.endswith(_CRYPTO_QUOTES)
    try:
        closes = _closes_binance(symbol, tf) if crypto else _closes_yahoo(symbol, tf)
    except HTTPException:
        raise
    except requests.RequestException as e:
        raise HTTPException(502, f"market data unavailable: {e}") from e
    if len(closes) < 60:
        raise HTTPException(422, "not enough price history")

    price = float(closes[-1])
    ema20, ema50 = _ema(closes, 20), _ema(closes, 50)
    macd = _ema(closes, 12) - _ema(closes, 26)
    hist = macd - _ema(macd, 9)
    rsi = _rsi(closes)

    votes, why = 0, []
    if ema20[-1] > ema50[-1]:
        votes += 1; why.append("20 EMA above 50 EMA")
    else:
        votes -= 1; why.append("20 EMA below 50 EMA")
    if price > ema20[-1]:
        votes += 1; why.append("price above 20 EMA")
    else:
        votes -= 1; why.append("price below 20 EMA")
    if hist[-1] > 0:
        votes += 1; why.append("MACD momentum positive")
    else:
        votes -= 1; why.append("MACD momentum negative")
    if rsi > 70:
        votes -= 1; why.append(f"RSI overbought at {rsi:.0f}")
    elif rsi < 30:
        votes += 1; why.append(f"RSI oversold at {rsi:.0f}")
    else:
        why.append(f"RSI {rsi:.0f}")

    signal = "bullish" if votes >= 2 else "bearish" if votes <= -2 else "neutral"
    confidence = round(min(0.9, 0.45 + 0.12 * abs(votes)), 2)

    out = {"symbol": symbol, "timeframe": tf, "signal": signal, "confidence": confidence,
           "price": round(price, 5), "reason": ", ".join(why[:3]), "generated_at": int(time.time())}
    if signal != "neutral":  # illustrative levels: 1.5x / 3x the recent average bar range
        atr = float(np.mean(np.abs(np.diff(closes[-15:]))))
        sgn = 1 if signal == "bullish" else -1
        out.update(entry=round(price, 5), stop_loss=round(price - sgn * 1.5 * atr, 5),
                   take_profit=round(price + sgn * 3 * atr, 5))
    return out


# ── paper trading (the stub never touches a real account) ────────────────

_PAPER = Path(__file__).resolve().parent.parent / "data" / "paper_positions.json"


def _load_paper() -> list[dict]:
    try:
        return json.loads(_PAPER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save_paper(positions: list[dict]) -> None:
    _PAPER.parent.mkdir(parents=True, exist_ok=True)
    _PAPER.write_text(json.dumps(positions, indent=2), encoding="utf-8")


def _price(symbol: str) -> float:
    closes = _closes_binance(symbol, "1m") if symbol.endswith(_CRYPTO_QUOTES) else _closes_yahoo(symbol, "5m")
    return float(closes[-1])


class Order(BaseModel):
    symbol: str
    side: str
    size: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None


class Close(BaseModel):
    symbol: str


@app.post("/order")
def order(o: Order):
    side = o.side.lower()
    if side not in ("buy", "sell"):
        raise HTTPException(400, "side must be buy or sell")
    symbol = o.symbol.upper()
    try:
        price = _price(symbol)
    except requests.RequestException as e:
        raise HTTPException(502, f"market data unavailable: {e}") from e
    positions = _load_paper()
    pos = {"id": f"P{int(time.time() * 1000)}", "symbol": symbol, "side": side, "size": o.size or 1.0,
           "entry": price, "stop_loss": o.stop_loss, "take_profit": o.take_profit, "opened_at": int(time.time())}
    positions.append(pos)
    _save_paper(positions)
    return {"ok": True, "order_id": pos["id"], "mode": "paper", "price": price,
            "message": f"Paper {side} order filled on {symbol} at {price:,.5g}."}


@app.get("/positions")
def positions():
    out = []
    for p in _load_paper():
        try:
            now = _price(p["symbol"])
            pnl = (now - p["entry"]) * p["size"] * (1 if p["side"] == "buy" else -1)
        except requests.RequestException:
            now, pnl = None, None
        out.append({**p, "price": now, "pnl": None if pnl is None else round(pnl, 5)})
    return {"positions": out, "mode": "paper"}


@app.post("/close")
def close(c: Close):
    symbol = c.symbol.upper()
    positions = _load_paper()
    keep = [p for p in positions if p["symbol"] != symbol]
    if len(keep) == len(positions):
        return {"ok": False, "message": f"No open position on {symbol}."}
    _save_paper(keep)
    return {"ok": True, "mode": "paper", "message": f"Closed paper position on {symbol}."}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8800, log_level="warning")
