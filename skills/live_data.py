"""
skills/live_data.py — live_price: exact, timestamped prices straight from market data feeds,
with no language model involved (so no stale "training memory" numbers and no quota).

    crypto (BTC, ETH, ... / *USDT)   → Binance 24h ticker
    forex (USD/INR, EUR/USD, ...)    → Yahoo Finance  (USDINR=X)
    metals (gold, silver)            → Yahoo futures  (GC=F, SI=F)
    indices (Nifty, Sensex, S&P...)  → Yahoo         (^NSEI, ^BSESN, ^GSPC)
    stocks (AAPL, RELIANCE.NS ...)   → Yahoo
"""

from __future__ import annotations

import re
from datetime import datetime

import requests

from core.agent.registry import ToolResult

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_CRYPTO_QUOTES = ("USDT", "USDC", "FDUSD")

# Names people say → Yahoo tickers (checked before the market-symbol normaliser)
_YAHOO_NAMES = {
    "nifty": "^NSEI", "nifty 50": "^NSEI", "nifty50": "^NSEI", "bank nifty": "^NSEBANK", "banknifty": "^NSEBANK",
    "sensex": "^BSESN", "s&p": "^GSPC", "s&p 500": "^GSPC", "sp500": "^GSPC", "nasdaq": "^IXIC", "dow": "^DJI",
    "dow jones": "^DJI", "nikkei": "^N225", "ftse": "^FTSE", "dax": "^GDAXI",
    "gold": "GC=F", "xauusd": "GC=F", "silver": "SI=F", "xagusd": "SI=F", "crude": "CL=F", "crude oil": "CL=F",
    "oil": "CL=F", "brent": "BZ=F", "natural gas": "NG=F", "copper": "HG=F",
    # "the dollar" for a user in India means USD→INR
    "dollar": "USDINR=X", "usd": "USDINR=X", "us dollar": "USDINR=X", "1 usd": "USDINR=X", "dollar rupee": "USDINR=X",
    "rupee": "USDINR=X", "inr": "USDINR=X",
}
_UNITS = {"GC=F": " per troy ounce", "SI=F": " per troy ounce", "CL=F": " per barrel", "BZ=F": " per barrel"}


def _resolve(asset: str) -> tuple[str, str]:
    """Return (source, ticker)."""
    a = re.sub(r"\s+", " ", asset.strip().lower()).removesuffix(" price").removesuffix(" rate")
    if a in _YAHOO_NAMES:
        return "yahoo", _YAHOO_NAMES[a]
    from skills.market import normalize_symbol
    sym = normalize_symbol(a)
    if sym.endswith(_CRYPTO_QUOTES):
        return "binance", sym
    if sym in ("XAUUSD", "XAGUSD"):
        return "yahoo", {"XAUUSD": "GC=F", "XAGUSD": "SI=F"}[sym]
    if re.fullmatch(r"[A-Z]{6}", sym):
        return "yahoo", f"{sym}=X"
    if re.fullmatch(r"(BTC|ETH|SOL|XRP|DOGE|BNB|ADA|AVAX|DOT|LINK|LTC|TRX|SHIB|PEPE|TON|MATIC)", sym):
        return "binance", sym + "USDT"
    return "yahoo", asset.strip().upper()


def _fmt(x: float) -> str:
    if abs(x) >= 20:
        return f"{x:,.2f}"
    return f"{x:.4f}" if abs(x) >= 0.01 else f"{x:.8f}".rstrip("0")


def _binance(sym: str) -> dict:
    r = requests.get("https://api.binance.com/api/v3/ticker/24hr", params={"symbol": sym}, timeout=8)
    if r.status_code == 400:
        raise LookupError(f"Binance has no symbol {sym}")
    r.raise_for_status()
    d = r.json()
    return {"price": float(d["lastPrice"]), "change_pct": float(d["priceChangePercent"]),
            "high": float(d["highPrice"]), "low": float(d["lowPrice"]), "currency": "USDT",
            "time": datetime.fromtimestamp(d["closeTime"] / 1000), "source": "Binance", "period": "24 hours"}


def _yahoo(ticker: str) -> dict:
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                     params={"range": "1d", "interval": "5m"}, headers=_UA, timeout=8)
    if r.status_code == 404:
        raise LookupError(f"Yahoo Finance has no symbol {ticker}")
    r.raise_for_status()
    res = (r.json().get("chart", {}).get("result") or [None])[0]
    if not res:
        raise LookupError(f"no data for {ticker}")
    m = res["meta"]
    price = float(m["regularMarketPrice"])
    prev = m.get("chartPreviousClose") or m.get("previousClose") or price
    return {"price": price, "change_pct": (price - prev) / prev * 100 if prev else 0.0,
            "high": m.get("regularMarketDayHigh"), "low": m.get("regularMarketDayLow"),
            "currency": m.get("currency") or "", "time": datetime.fromtimestamp(m.get("regularMarketTime", 0)),
            "source": "Yahoo Finance", "period": "since previous close", "name": m.get("shortName") or ticker}


def live_price(asset: str) -> ToolResult:
    source, ticker = _resolve(asset)
    fetch = _binance if source == "binance" else _yahoo
    try:
        try:
            d = fetch(ticker)
        except requests.Timeout:
            d = fetch(ticker)          # feeds hiccup now and then; one retry
    except LookupError as e:
        return ToolResult(False, f"{e}. Try the exact ticker (e.g. RELIANCE.NS, AAPL, EURUSD, ETHUSDT).")
    except requests.RequestException as e:
        return ToolResult(False, f"The price feed didn't respond: {str(e)[:100]}")
    label = {"USDINR=X": "1 US dollar", "GC=F": "Gold", "SI=F": "Silver", "CL=F": "WTI crude",
             "BZ=F": "Brent crude"}.get(ticker, d.get("name") or ticker)
    if source == "binance":
        from skills.market import _say_symbol
        label = _say_symbol(ticker)
    cur = "points" if ticker.startswith("^") else         {"INR": "rupees", "USD": "US dollars", "USDT": "USDT"}.get(d["currency"], d["currency"])
    msg = (f"{label}: {_fmt(d['price'])} {cur}{_UNITS.get(ticker, '')} "
           f"({d['change_pct']:+.2f}% {d['period']})")
    if d.get("high") and d.get("low"):
        msg += f", day range {_fmt(float(d['low']))} to {_fmt(float(d['high']))}"
    msg += f". Source: {d['source']}, as of {d['time']:%d %b %Y %H:%M}."
    return ToolResult(True, msg, data={"ticker": ticker, **{k: v for k, v in d.items() if k != "time"}})
