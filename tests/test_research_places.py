"""Research without Chrome, and routes / nearby places on the World Monitor (network calls faked)."""

import pytest

from skills import directions as nav
from skills import research


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    research._off_until.clear()
    sent = []
    monkeypatch.setattr(research, "_emit", lambda e, d: sent.append((e, d)))
    monkeypatch.setattr(nav, "_emit", lambda e, d: sent.append((e, d)))
    return sent


def test_research_uses_first_working_provider_and_shows_sources(monkeypatch, _clean):
    def tavily(q):
        raise RuntimeError("Tavily 432: quota")
    monkeypatch.setitem(research.PROVIDERS, "tavily", tavily)
    monkeypatch.setitem(research.PROVIDERS, "gemini", lambda q: ("Cafe X, about Rs 300 for two.",
                                                                  [{"title": "Zomato", "url": "https://www.zomato.com/x"}]))
    r = research.web_research("cheapest cafe near IPU Dwarka")
    assert r.ok and "Cafe X" in r.message and "zomato.com" in r.message
    event, data = _clean[-1]
    assert event == "monitor_answer" and data["sources"][0]["site"] == "zomato.com"
    assert research._off_until.get("tavily")          # the failing provider cools down


def test_research_failure_never_invites_a_guess(monkeypatch):
    for name in research.PROVIDERS:
        monkeypatch.setitem(research.PROVIDERS, name, lambda q: (_ for _ in ()).throw(LookupError("not configured")))
    r = research.web_research("petrol price")
    assert not r.ok and "Do not answer from memory" in r.message


def test_web_search_researches_instead_of_opening_chrome(monkeypatch):
    import webbrowser
    from skills import app_launcher
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr("skills.research.web_research", lambda q: research.ToolResult(True, f"researched {q}"))
    assert app_launcher.web_search("shortest path to IPU").message == "researched shortest path to IPU"
    assert opened == []
    app_launcher.web_search("cafes", open_in_browser=True)     # only when the user asks for the browser
    assert opened and "google.com/search" in opened[0]


def test_browser_never_loads_a_search_engine(monkeypatch):
    from skills import browser
    monkeypatch.setattr("skills.research.web_research", lambda q: research.ToolResult(True, f"researched {q}"))
    monkeypatch.setattr(browser._b, "call", lambda fn: (_ for _ in ()).throw(AssertionError("browser used")))
    assert browser.browser_open("https://www.google.com/search?q=cafe+near+GGSIPU").message == "researched cafe near GGSIPU"
    assert browser.browser_open("affordable cafe near dwarka").message == "researched affordable cafe near dwarka"


class _Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def _osrm(dist_m, dur_s, roads):
    return {"distance": dist_m, "duration": dur_s, "legs": [{"summary": roads}],
            "geometry": {"coordinates": [[77.09, 28.58], [77.05, 28.59], [77.02, 28.59]]}}


def test_directions_reports_shortest_route_and_draws_it(monkeypatch, _clean):
    monkeypatch.setattr(nav, "find_place", lambda p: {"lat": 28.59, "lon": 77.02, "label": p.split(",")[0],
                                                      "address": p, "exact": True})
    monkeypatch.setattr(nav.requests, "get", lambda *a, **k: _Resp({"code": "Ok", "routes": [
        _osrm(10200, 720, "Dwarka Flyover, Road 205"), _osrm(9600, 660, "Palam Najafgarh Road, Road 205")]}))
    r = nav.directions("Guru Gobind Singh Indraprastha University, Dwarka", origin="Palam Colony, Delhi")
    assert r.ok and "9.6 km" in r.message and "11 min without traffic" in r.message and "Palam Najafgarh Road" in r.message
    event, data = _clean[-1]
    assert event == "monitor_route" and data["routes"][0]["distance"] == "9.6 km" and len(data["routes"]) == 2
    assert data["routes"][0]["coords"][0] == [28.58, 77.09]       # lat, lon for the map


def test_directions_asks_for_a_better_name_when_place_unknown(monkeypatch):
    monkeypatch.setattr(nav, "find_place", lambda p: None)
    r = nav.directions("GGSIPU")
    assert not r.ok and "full name" in r.message


def test_nearby_places_sorted_by_distance(monkeypatch, _clean):
    monkeypatch.setattr(nav, "find_place", lambda p: {"lat": 28.5948, "lon": 77.0181, "label": "IPU", "exact": True})
    monkeypatch.setattr(nav, "_places_nominatim", lambda *a: [
        {"name": "Far Cafe", "lat": 28.6000, "lon": 77.0181, "kind": "cafe", "hours": ""},
        {"name": "Canteen", "lat": 28.5949, "lon": 77.0181, "kind": "cafe", "hours": ""},
        {"name": "Amul Parlour", "lat": 28.5952, "lon": 77.0181, "kind": "cafe", "hours": ""}])
    monkeypatch.setattr(nav, "_places_overpass", lambda *a: (_ for _ in ()).throw(AssertionError("not needed")))
    r = nav.nearby_places("cheap cafe", near="IPU Dwarka")
    assert r.ok and r.message.index("Canteen") < r.message.index("Amul Parlour") < r.message.index("Far Cafe")
    assert "web_lookup" in r.message                                 # no prices in OSM: research them
    assert _clean[-1][0] == "monitor_places"
