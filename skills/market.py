"""
skills/market.py — Forex / crypto predictions from an external prediction service.

Jarvis does not predict anything itself. It calls your prediction service over HTTP
(contract: docs/PREDICTOR_API.md) and turns the answer into speech, alerts and a watchlist:

    GET {predictor_url}/predict?symbol=BTCUSDT&timeframe=4h
    -> {"symbol", "timeframe", "signal": bullish|bearish|neutral, "confidence": 0..1,
        "price"?, "reason"?, "entry"?, "stop_loss"?, "take_profit"?}

Symbols are normalised so speech like "bitcoin", "euro dollar" or "gold" works.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from core.agent.registry import ToolResult

log = logging.getLogger(__name__)

# ── symbol / timeframe normalisation ─────────────────────────────────────

_ALIASES = {
    "bitcoin": "BTCUSDT", "btc": "BTCUSDT",
    "ethereum": "ETHUSDT", "ether": "ETHUSDT", "eth": "ETHUSDT",
    "solana": "SOLUSDT", "sol": "SOLUSDT",
    "ripple": "XRPUSDT", "xrp": "XRPUSDT",
    "dogecoin": "DOGEUSDT", "doge": "DOGEUSDT",
    "bnb": "BNBUSDT", "binance coin": "BNBUSDT",
    "cardano": "ADAUSDT", "ada": "ADAUSDT",
    "gold": "XAUUSD", "sona": "XAUUSD", "xau": "XAUUSD",
    "silver": "XAGUSD", "chandi": "XAGUSD", "xag": "XAGUSD",
    "euro": "EURUSD", "euro dollar": "EURUSD", "fiber": "EURUSD",
    "pound": "GBPUSD", "cable": "GBPUSD", "pound dollar": "GBPUSD",
    "yen": "USDJPY", "dollar yen": "USDJPY",
    "aussie": "AUDUSD", "kiwi": "NZDUSD", "loonie": "USDCAD", "swissy": "USDCHF",
    "dollar rupee": "USDINR", "rupee": "USDINR",
}
_CURRENCIES = {"usd", "eur", "gbp", "jpy", "aud", "nzd", "cad", "chf", "inr", "xau", "xag", "usdt", "usdc", "btc", "eth"}

_TIMEFRAMES = {"1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"}
_TF_UNITS = {"m": "m", "min": "m", "mins": "m", "minute": "m", "minutes": "m", "minat": "m",
             "h": "h", "hr": "h", "hrs": "h", "hour": "h", "hours": "h", "ghanta": "h", "ghante": "h",
             "d": "d", "day": "d", "days": "d", "din": "d", "w": "w", "week": "w", "weeks": "w", "hafta": "w"}
_TF_WORDS = {"daily": "1d", "weekly": "1w", "hourly": "1h", "one": "1", "four": "4", "five": "5",
             "fifteen": "15", "thirty": "30", "ek": "1", "char": "4", "chaar": "4", "panch": "5", "pandrah": "15"}


def normalize_symbol(text: str) -> str:
    """'bitcoin' -> BTCUSDT, 'EUR/USD' / 'eur usd' -> EURUSD, 'gold' -> XAUUSD, 'BTC-USDT' -> BTCUSDT."""
    t = (text or "").strip().lower()
    t = re.sub(r"\s+", " ", t)
    if t in _ALIASES:
        return _ALIASES[t]
    compact = re.sub(r"[^a-z0-9]", "", t)
    if compact in _ALIASES:
        return _ALIASES[compact]
    parts = [p for p in re.split(r"[^a-z0-9]+", t) if p]
    if len(parts) == 2 and all(p in _CURRENCIES for p in parts):
        return (parts[0] + parts[1]).upper()
    return compact.upper()


def normalize_timeframe(text: str | None, default: str = "1h") -> str:
    """'4 hour' / '4h' / 'char ghante' -> 4h, 'daily' -> 1d, '15 minute' -> 15m."""
    if not text:
        return default
    t = text.strip().lower()
    for word, rep in _TF_WORDS.items():
        t = re.sub(rf"\b{word}\b", rep, t)
    t = t.replace("-", " ")
    if t in _TIMEFRAMES:
        return t
    m = re.search(r"(\d+)\s*([a-z]+)", t)
    if m and m.group(2) in _TF_UNITS:
        tf = m.group(1) + _TF_UNITS[m.group(2)]
    elif t in _TF_UNITS:               # bare "hour", "day", "week"
        tf = "1" + _TF_UNITS[t]
    else:
        return default
    return tf if tf in _TIMEFRAMES else default


_ALIAS_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, _ALIASES), key=len, reverse=True)) + r")\b")
_PAIR_RE = re.compile(r"\b([a-z]{3})\s*[/\-]?\s*([a-z]{3,4})\b")
_TICKER_RE = re.compile(r"\b([a-z0-9]{2,10}(?:usdt|usdc))\b")
_TF_RE = re.compile(r"\b(\d+|one|four|five|fifteen|thirty|ek|char|chaar|panch|pandrah)\s*-?\s*"
                    r"(m|mins?|minutes?|minat|h|hrs?|hours?|ghanta|ghante|d|days?|din|w|weeks?|hafta)\b"
                    r"|\b(daily|weekly|hourly)\b")


def find_asset(text: str) -> str | None:
    """First tradable asset mentioned in free text ('btc ka 4h trend' -> BTCUSDT), or None."""
    t = (text or "").lower()
    for m in _PAIR_RE.finditer(t):
        a, b = m.group(1), m.group(2)
        if a != b and a in _CURRENCIES and b in _CURRENCIES:
            return (a + b).upper()
    m = _TICKER_RE.search(t)
    if m:
        return m.group(1).upper()
    m = _ALIAS_RE.search(t)
    return _ALIASES[m.group(1)] if m else None


def find_timeframe(text: str) -> str | None:
    m = _TF_RE.search((text or "").lower())
    if not m:
        return None
    tf = normalize_timeframe(m.group(0), default="")
    return tf or None


# ── predictor client ─────────────────────────────────────────────────────

class PredictorError(RuntimeError):
    pass


@dataclass
class Prediction:
    symbol: str
    timeframe: str
    signal: str
    confidence: float
    price: float | None = None
    reason: str = ""
    entry: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None

    @classmethod
    def from_json(cls, d: dict) -> "Prediction":
        signal = str(d.get("signal", "")).lower()
        if signal not in ("bullish", "bearish", "neutral"):
            raise PredictorError(f"predictor returned an unknown signal: {d.get('signal')!r}")
        try:
            conf = float(d.get("confidence", 0))
        except (TypeError, ValueError) as e:
            raise PredictorError("predictor returned a non-numeric confidence") from e
        if conf > 1:  # tolerate 0-100
            conf /= 100
        num = lambda k: float(d[k]) if d.get(k) is not None else None  # noqa: E731
        return cls(symbol=str(d.get("symbol", "")), timeframe=str(d.get("timeframe", "")), signal=signal,
                   confidence=max(0.0, min(1.0, conf)), price=num("price"), reason=str(d.get("reason") or ""),
                   entry=num("entry"), stop_loss=num("stop_loss"), take_profit=num("take_profit"))

    def spoken(self, detail: bool = True) -> str:
        pct = round(self.confidence * 100)
        s = f"{_say_symbol(self.symbol)} on the {_say_tf(self.timeframe)} chart looks {self.signal}, {pct} percent confidence"
        if self.price is not None:
            s += f", price {_fmt(self.price)}"
        s += "."
        if detail and self.reason:
            s += f" {self.reason.rstrip('.')}."
        if detail and self.stop_loss is not None and self.take_profit is not None:
            s += f" Stop loss {_fmt(self.stop_loss)}, target {_fmt(self.take_profit)}."
        return s


def _fmt(x: float) -> str:
    return f"{x:,.0f}" if abs(x) >= 1000 else (f"{x:.2f}" if abs(x) >= 10 else f"{x:.4f}")


_SPOKEN = {"BTCUSDT": "Bitcoin", "ETHUSDT": "Ethereum", "SOLUSDT": "Solana", "XRPUSDT": "XRP",
           "DOGEUSDT": "Dogecoin", "BNBUSDT": "BNB", "ADAUSDT": "Cardano", "XAUUSD": "Gold", "XAGUSD": "Silver"}


def _say_symbol(sym: str) -> str:
    if sym in _SPOKEN:
        return _SPOKEN[sym]
    if len(sym) == 6 and sym.isalpha():
        return f"{sym[:3]} {sym[3:]}"
    return sym


def _say_tf(tf: str) -> str:
    m = re.fullmatch(r"(\d+)([mhdw])", tf or "")
    if not m:
        return tf
    unit = {"m": "minute", "h": "hour", "d": "day", "w": "week"}[m.group(2)]
    return f"{m.group(1)} {unit}" if m.group(1) != "1" else {"m": "1 minute", "h": "hourly", "d": "daily", "w": "weekly"}[m.group(2)]


class PredictorClient:
    def __init__(self, base_url: str, timeout_s: float = 15) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    def _request(self, method: str, path: str, **kw):
        import requests
        try:
            r = requests.request(method, f"{self.base_url}{path}", timeout=self.timeout_s, **kw)
        except requests.ConnectionError as e:
            raise PredictorError(f"prediction service is not running at {self.base_url}") from e
        except requests.Timeout as e:
            raise PredictorError("prediction service timed out") from e
        if r.status_code == 404 and path in ("/order", "/positions", "/close"):
            raise PredictorError("your prediction service has no trading endpoint yet")
        if r.status_code != 200:
            detail = ""
            try:
                detail = r.json().get("detail") or r.json().get("error") or ""
            except (ValueError, AttributeError):
                pass
            raise PredictorError(f"prediction service error {r.status_code} {detail}".strip())
        try:
            return r.json()
        except ValueError as e:
            raise PredictorError("prediction service returned invalid JSON") from e

    def order(self, **order) -> dict:
        data = self._request("POST", "/order", json={k: v for k, v in order.items() if v is not None})
        if not isinstance(data, dict) or not data.get("ok", False):
            raise PredictorError((data or {}).get("message") or "order rejected")
        return data

    def positions(self) -> list[dict]:
        data = self._request("GET", "/positions")
        return data.get("positions", []) if isinstance(data, dict) else []

    def close(self, symbol: str) -> dict:
        data = self._request("POST", "/close", json={"symbol": symbol})
        if not isinstance(data, dict) or not data.get("ok", False):
            raise PredictorError((data or {}).get("message") or "close rejected")
        return data

    def predict(self, symbol: str, timeframe: str) -> Prediction:
        data = self._request("GET", "/predict", params={"symbol": symbol, "timeframe": timeframe})
        p = Prediction.from_json(data)
        p.symbol = p.symbol or symbol
        p.timeframe = p.timeframe or timeframe
        return p


# ── watchlist ────────────────────────────────────────────────────────────

class Watchlist:
    """Persisted list of {symbol, timeframe} plus the last signal seen for each (for flip alerts)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {"items": []}
        except (OSError, ValueError):
            return {"items": []}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def items(self) -> list[dict]:
        with self._lock:
            return list(self._load().get("items", []))

    def add(self, symbol: str, timeframe: str) -> bool:
        with self._lock:
            data = self._load()
            items = data.setdefault("items", [])
            if any(i["symbol"] == symbol and i["timeframe"] == timeframe for i in items):
                return False
            items.append({"symbol": symbol, "timeframe": timeframe, "last_signal": None, "last_alert": 0})
            self._save(data)
            return True

    def remove(self, symbol: str) -> int:
        with self._lock:
            data = self._load()
            before = len(data.get("items", []))
            data["items"] = [i for i in data.get("items", []) if i["symbol"] != symbol]
            self._save(data)
            return before - len(data["items"])

    def update(self, symbol: str, timeframe: str, **fields) -> None:
        with self._lock:
            data = self._load()
            for i in data.get("items", []):
                if i["symbol"] == symbol and i["timeframe"] == timeframe:
                    i.update(fields)
            self._save(data)


def check_watchlist(client: PredictorClient, watchlist: Watchlist, alert_confidence: float,
                    now: float | None = None, realert_s: float = 4 * 3600) -> list[str]:
    """Run predictions for every watched pair. Returns alert messages for:
    a signal flip (bullish <-> bearish), or a new strong signal (>= alert_confidence)
    not already alerted in the last `realert_s` seconds."""
    now = now or time.time()
    alerts = []
    for item in watchlist.items():
        sym, tf = item["symbol"], item["timeframe"]
        try:
            p = client.predict(sym, tf)
        except PredictorError as e:
            log.warning("Watchlist %s %s: %s", sym, tf, e)
            continue
        prev = item.get("last_signal")
        flipped = prev in ("bullish", "bearish") and p.signal in ("bullish", "bearish") and p.signal != prev
        strong = (p.signal != "neutral" and p.confidence >= alert_confidence
                  and (p.signal != prev or now - item.get("last_alert", 0) >= realert_s))
        fields = {"last_signal": p.signal, "last_confidence": p.confidence, "last_checked": now}
        if flipped or strong:
            lead = f"Market alert: {_say_symbol(sym)} flipped from {prev} to {p.signal}. " if flipped else "Market alert: "
            alerts.append(lead + p.spoken(detail=True))
            fields["last_alert"] = now
        watchlist.update(sym, tf, **fields)
    return alerts


# ── shared instances + tool functions ────────────────────────────────────

_client: PredictorClient | None = None
_watchlist: Watchlist | None = None


def _get() -> tuple[PredictorClient, Watchlist, object]:
    global _client, _watchlist
    from core.config import PROJECT_ROOT, get_config
    cfg = get_config().market
    if _client is None:
        _client = PredictorClient(cfg.predictor_url, cfg.timeout_s)
    if _watchlist is None:
        p = Path(cfg.watchlist_file)
        _watchlist = Watchlist(p if p.is_absolute() else PROJECT_ROOT / p)
    return _client, _watchlist, cfg


def predict(symbol: str, timeframe: str = "") -> ToolResult:
    client, _, cfg = _get()
    sym, tf = normalize_symbol(symbol), normalize_timeframe(timeframe, cfg.default_timeframe)
    try:
        p = client.predict(sym, tf)
    except PredictorError as e:
        return ToolResult(False, f"I couldn't get a prediction for {_say_symbol(sym)}: {e}.")
    from core.services import services
    services.state["last_prediction"] = dict(p.__dict__)   # for "take this trade"
    return ToolResult(True, p.spoken(), data=p.__dict__)


# ── trading (every order needs a "yes"; see core/agent/tools.py) ─────────

def trading_enabled() -> bool:
    from core.config import get_config
    return get_config().market.trading_enabled


def describe_order(args: dict) -> str:
    side = str(args.get("side", "")).upper()
    s = f"Place a {side} order on {_say_symbol(normalize_symbol(args.get('symbol', '')))}"
    if args.get("size"):
        s += f", size {args['size']:g}"
    if args.get("stop_loss") is not None:
        s += f", stop loss {_fmt(float(args['stop_loss']))}"
    if args.get("take_profit") is not None:
        s += f", target {_fmt(float(args['take_profit']))}"
    return s + "? Say yes to confirm."


def check_order_levels(side: str, stop_loss: float | None, take_profit: float | None) -> str | None:
    """A buy's stop must be below its target, a sell's above. Returns the problem, or None if fine.
    (A bearish prediction's levels pasted onto a buy order would otherwise go through.)"""
    if stop_loss is None or take_profit is None:
        return None
    s = side.lower()
    if s == "buy" and stop_loss >= take_profit:
        return (f"Those levels are for a sell, not a buy: stop loss {_fmt(stop_loss)} is above the target "
                f"{_fmt(take_profit)}. For a buy the stop goes below the entry and the target above it.")
    if s == "sell" and stop_loss <= take_profit:
        return (f"Those levels are for a buy, not a sell: stop loss {_fmt(stop_loss)} is below the target "
                f"{_fmt(take_profit)}. For a sell the stop goes above the entry and the target below it.")
    return None


def place_order(symbol: str, side: str, size: float | None = None, stop_loss: float | None = None,
                take_profit: float | None = None) -> ToolResult:
    bad = check_order_levels(side, stop_loss, take_profit)
    if bad:
        return ToolResult(False, bad)
    if not trading_enabled():
        return ToolResult(False, "Trading is turned off. Set market trading_enabled to true in the config to allow orders.")
    client, _, _ = _get()
    sym = normalize_symbol(symbol)
    try:
        res = client.order(symbol=sym, side=side.lower(), size=size, stop_loss=stop_loss, take_profit=take_profit)
    except PredictorError as e:
        return ToolResult(False, f"The order was not placed: {e}.")
    mode = f" ({res['mode']} account)" if res.get("mode") else ""
    msg = res.get("message") or f"{side.capitalize()} order placed on {_say_symbol(sym)}{mode}."
    return ToolResult(True, msg, data=res)


def take_last_trade() -> dict | None:
    """Order args built from the last prediction ('take this trade'), or None if there's nothing to take."""
    from core.services import services
    p = services.state.get("last_prediction")
    if not p or p.get("signal") not in ("bullish", "bearish"):
        return None
    args = {"symbol": p["symbol"], "side": "buy" if p["signal"] == "bullish" else "sell"}
    for k in ("stop_loss", "take_profit"):
        if p.get(k) is not None:
            args[k] = p[k]
    return args


def positions() -> ToolResult:
    client, _, _ = _get()
    try:
        pos = client.positions()
    except PredictorError as e:
        return ToolResult(False, f"I couldn't read your positions: {e}.")
    if not pos:
        return ToolResult(True, "You have no open positions.")
    parts = []
    for p in pos:
        s = f"{str(p.get('side', '')).capitalize()} {_say_symbol(str(p.get('symbol', '')))}"
        if p.get("pnl") is not None:
            pnl = float(p["pnl"])
            s += f", {'up' if pnl >= 0 else 'down'} {abs(pnl):,.2f}"
        parts.append(s)
    return ToolResult(True, f"{len(pos)} open position{'s' if len(pos) != 1 else ''}: " + "; ".join(parts) + ".",
                      data=pos)


def close_position(symbol: str) -> ToolResult:
    if not trading_enabled():
        return ToolResult(False, "Trading is turned off in the config.")
    client, _, _ = _get()
    sym = normalize_symbol(symbol)
    try:
        res = client.close(sym)
    except PredictorError as e:
        return ToolResult(False, f"I couldn't close {_say_symbol(sym)}: {e}.")
    return ToolResult(True, res.get("message") or f"Closed your {_say_symbol(sym)} position.", data=res)


def watch_add(symbol: str, timeframe: str = "") -> ToolResult:
    _, wl, cfg = _get()
    sym, tf = normalize_symbol(symbol), normalize_timeframe(timeframe, cfg.default_timeframe)
    added = wl.add(sym, tf)
    every = cfg.watch_interval_min
    if not added:
        return ToolResult(True, f"{_say_symbol(sym)} {_say_tf(tf)} is already on your watchlist.")
    now = ""
    try:  # seed the current signal so the HUD shows it and the first flip is detected
        client, _, _ = _get()
        p = client.predict(sym, tf)
        wl.update(sym, tf, last_signal=p.signal, last_confidence=p.confidence, last_checked=time.time())
        now = f" Right now it's {p.signal}, {round(p.confidence * 100)} percent."
    except PredictorError:
        pass
    return ToolResult(True, f"Watching {_say_symbol(sym)} on the {_say_tf(tf)} chart.{now} I'll check every {every} "
                            f"minutes and tell you if it flips or turns strongly bullish or bearish.")


def watch_remove(symbol: str) -> ToolResult:
    _, wl, _ = _get()
    sym = normalize_symbol(symbol)
    n = wl.remove(sym)
    return ToolResult(n > 0, f"Removed {_say_symbol(sym)} from your watchlist." if n
                      else f"{_say_symbol(sym)} isn't on your watchlist.")


def watch_show() -> ToolResult:
    _, wl, _ = _get()
    items = wl.items()
    if not items:
        return ToolResult(True, "Your watchlist is empty.")
    parts = []
    for i in items:
        s = f"{_say_symbol(i['symbol'])} {_say_tf(i['timeframe'])}"
        if i.get("last_signal"):
            s += f" ({i['last_signal']})"
        parts.append(s)
    return ToolResult(True, "You're watching " + ", ".join(parts) + ".", data=items)


def market_report() -> ToolResult:
    client, wl, _ = _get()
    items = wl.items()
    if not items:
        return ToolResult(True, "Your watchlist is empty. Say, for example, watch Bitcoin on the 4 hour chart.")
    lines, results = [], []
    for i in items:
        try:
            p = client.predict(i["symbol"], i["timeframe"])
            lines.append(p.spoken(detail=False))
            results.append(p.__dict__)
            wl.update(i["symbol"], i["timeframe"], last_signal=p.signal, last_confidence=p.confidence,
                      last_checked=time.time())
        except PredictorError as e:
            lines.append(f"{_say_symbol(i['symbol'])}: unavailable ({e}).")
    return ToolResult(True, " ".join(lines), data=results)
