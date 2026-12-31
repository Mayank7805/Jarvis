# Prediction service API

Jarvis doesn't make market predictions itself. It sends an HTTP request to a separate prediction service. Any language works: Python, Node, a MetaTrader bridge or anything else. The service must answer the request below. Until your algorithm is ready, [`predictor_stub/server.py`](../predictor_stub/server.py) fills this role with a simple indicator vote.

Jarvis finds the service through `market.predictor_url` in `config/jarvis.yaml` (default `http://127.0.0.1:8800`).

## `GET /predict?symbol=<SYMBOL>&timeframe=<TF>`

Jarvis normalises speech before it calls the service, so you always receive clean values:

| Spoken | `symbol` sent |
|---|---|
| "bitcoin", "BTC" | `BTCUSDT` |
| "ethereum", "ETH" | `ETHUSDT` |
| "EUR/USD", "euro dollar" | `EURUSD` |
| "gold", "sona" | `XAUUSD` |
| "pound" | `GBPUSD` |

`timeframe` is always one of `1m 5m 15m 30m 1h 4h 1d 1w`. "char ghante" becomes `4h` and "daily" becomes `1d`.

### Response `200`

```json
{
  "symbol": "BTCUSDT",
  "timeframe": "4h",
  "signal": "bearish",
  "confidence": 0.68,
  "price": 91250.5,
  "reason": "RSI divergence, below 50 EMA",
  "entry": 91250,
  "stop_loss": 92800,
  "take_profit": 88000
}
```

| Field | Required | Notes |
|---|---|---|
| `signal` | yes | `bullish`, `bearish` or `neutral` (any case) |
| `confidence` | yes | `0`–`1`. `0`–`100` is also accepted |
| `symbol`, `timeframe` | no | Echo the request. If omitted, Jarvis fills them in |
| `price` | no | Spoken as "price 91,250" |
| `reason` | no | One short phrase. Jarvis reads it aloud, so keep it short |
| `entry`, `stop_loss`, `take_profit` | no | Jarvis speaks the stop loss and target when both are present |

Extra fields are ignored, so you can add your own.

### Errors

Return a non-200 status with `{"detail": "..."}`. Jarvis reads the detail out, for example *"I couldn't get a prediction for XYZ: prediction service error 404 unknown symbol"*. Use `404` for an unknown symbol, `400` for a bad timeframe and `502` when your data source is down.

The request times out after `market.timeout_s` (15 s by default). Background watchlist checks run one symbol at a time, so a slow model only delays those alerts and never the voice loop.

## `GET /health` (optional)

`{"ok": true}`. Not required by Jarvis today, but useful for monitoring.

## Swapping in your algorithm

1. Run your service on any port and implement `/predict` as described above.
2. Set `market.predictor_url` to its address.
3. Restart Jarvis. Nothing else changes: voice commands, the watchlist and alerts all use your service.

## What Jarvis does with it

| You say | Tool |
|---|---|
| "Bitcoin ka 4 hour prediction batao", "Is EUR/USD bullish?", "gold ka trend kya hai" | `market_predict` |
| "Watch Bitcoin on the 4 hour chart", "add gold to my watchlist" | `market_watch_add` |
| "Remove gold from my watchlist" | `market_watch_remove` |
| "Show my watchlist" | `market_watchlist` |
| "Give me the market report" | `market_report` |

The proactive monitor re-checks the watchlist every `market.watch_interval_min` minutes. Jarvis speaks an alert and shows it on the HUD when a signal flips between bullish and bearish, or when a signal reaches `market.alert_confidence`. The same strong signal is not repeated within 4 hours.

## Trading endpoints (optional)

Implement these only if your service places orders. Jarvis sends them only when `market.trading_enabled: true`. Every order and close needs your security code first (not just a "yes"), spoken, typed or sent on Telegram. Set it with `python -m core.security --set-pin`; without one, orders are refused. If they're missing, Jarvis says "your prediction service has no trading endpoint yet".

### `POST /order`

```json
{"symbol": "BTCUSDT", "side": "sell", "size": 0.01, "stop_loss": 92800, "take_profit": 88000}
```

Only `symbol` and `side` (`buy` / `sell`) are always sent. Your service chooses the default size. Reply with:

```json
{"ok": true, "order_id": "123", "mode": "demo", "message": "Sell 0.01 BTCUSDT filled at 91,250 on the demo account."}
```

`message` is read aloud. `ok: false` with a `message` means the order was rejected, and Jarvis says why.

### `GET /positions`

```json
{"positions": [{"symbol": "BTCUSDT", "side": "sell", "size": 0.01, "entry": 91250, "price": 90100, "pnl": 11.5}]}
```

### `POST /close`

`{"symbol": "BTCUSDT"}` returns `{"ok": true, "message": "Closed BTCUSDT at 90,100, profit 11.50."}`

### Voice and Telegram commands

| You say | What happens |
|---|---|
| "Buy bitcoin", "sell 0.5 EUR USD", "gold becho 2 lots" | `market_order`, after confirmation |
| "Take this trade" / "trade le lo" | Order in the direction of the **last prediction**, with its stop loss and target, after confirmation |
| "Show my open positions" | `market_positions` |
| "Close my bitcoin position" | `market_close`, after confirmation |
| "Should I buy bitcoin?" | A question, so it's treated as a **prediction**, never an order |

The stand-in service only paper-trades. It records positions in `data/paper_positions.json` and uses live prices for P&L.
