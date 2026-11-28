"""A network blip must not blank the dashboard: last good markets/news are kept."""

import requests

import skills.world_briefing as wb


class Resp:
    def __init__(self, price):
        self.price = price

    def raise_for_status(self):
        pass

    def json(self):
        return {"chart": {"result": [{"meta": {"regularMarketPrice": self.price, "chartPreviousClose": 100},
                                      "indicators": {"quote": [{"close": [100, self.price]}]}}]}}


def test_market_keeps_last_value_when_fetch_fails(monkeypatch):
    wb._cache.clear(); wb._cache_timestamps.clear()
    monkeypatch.setattr(wb.requests, "get", lambda *a, **k: Resp(25600.0))
    assert wb._fetch_single_market("nifty", "^NSEI")["value"] == 25600.0

    def down(*a, **k):
        raise requests.ConnectTimeout("timed out")
    monkeypatch.setattr(wb.requests, "get", down)
    again = wb._fetch_single_market("nifty", "^NSEI")
    assert again["value"] == 25600.0 and again["stale"] is True
