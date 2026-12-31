"""From the 28 Nov conversation: 'show my location' must actually locate (turning location on if
needed), things are shown in the World Monitor not Chrome, and no inverted / unrequested orders."""


import pytest

from core.agent.planner import parse_local
from core.agent.registry import Safety
from llm.router import _is_simple_command
from skills import location, monitor


@pytest.fixture
def hud(monkeypatch):
    events = []
    monkeypatch.setattr(location, "_emit", lambda e, d: events.append((e, d)))
    monkeypatch.setattr(monitor, "_emit", lambda e, d: events.append((e, d)))
    return events


def _allow(monkeypatch, system="Allow", user="Allow", apps="Allow"):
    monkeypatch.setattr(location, "consent_state", lambda: {"system": system, "user": user, "desktop_apps": apps})


def test_my_location_uses_windows_fix_and_marks_the_map(monkeypatch, hud):
    _allow(monkeypatch)
    monkeypatch.setattr(location, "_os_fix", lambda: {"status": "Ready", "permission": "Granted",
                                                      "lat": 28.6315, "lon": 77.2167, "accuracy": 120.0})
    monkeypatch.setattr(location, "_reverse", lambda lat, lon: "Connaught Place, New Delhi")
    r = location.my_location()
    assert r.ok and "Connaught Place" in r.message and "120 metres" in r.message
    assert hud == [("monitor_location", {"lat": 28.6315, "lon": 77.2167, "accuracy_m": 120,
                                         "label": "Connaught Place, New Delhi", "approximate": False})]


def test_location_off_asks_agent_to_enable_it(monkeypatch, hud):
    _allow(monkeypatch, system="Deny")
    r = location.my_location()
    assert not r.ok and "enable_location" in r.message and hud == []


def test_no_os_fix_falls_back_to_labelled_approximate(monkeypatch, hud):
    _allow(monkeypatch)
    monkeypatch.setattr(location, "_os_fix", lambda: {"status": "NoData", "permission": "Granted"})
    monkeypatch.setattr(location, "_ip_fix", lambda: {"lat": 28.6, "lon": 77.2, "accuracy": 5000.0, "label": "Delhi, India"})
    r = location.my_location()
    assert r.ok and "approximate" in r.message and hud[0][1]["approximate"] is True


def test_enable_location_needs_a_yes():
    from core.agent.tools import build_registry
    tool = build_registry().get("enable_location")
    assert tool.safety_for({}) == Safety.CONFIRM


def test_powershell_output_is_parsed(monkeypatch):
    class P:
        stdout = 'noise\n{"status":"Ready","permission":"Granted","lat":1.5,"lon":2.5,"accuracy":30}\n'
        stderr = ""
    monkeypatch.setattr(location.subprocess, "run", lambda *a, **k: P())
    assert location._os_fix()["lat"] == 1.5


@pytest.mark.parametrize("url,expected", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/embed/dQw4w9WgXcQ?autoplay=1&rel=0"),
    ("https://youtu.be/dQw4w9WgXcQ", "https://www.youtube.com/embed/dQw4w9WgXcQ?autoplay=1&rel=0"),
    ("https://www.youtube.com/shorts/abcdefghijk", "https://www.youtube.com/embed/abcdefghijk?autoplay=1&rel=0"),
    ("https://www.google.com/maps/@28.61,77.20,14z", "https://maps.google.com/maps?q=28.61%2C77.20&z=14&output=embed"),
])
def test_embed_urls(url, expected):
    assert monitor.embed_url(url)[0] == expected


def test_non_embeddable_site_says_so_and_shows_nothing(hud):
    r = monitor.show_in_monitor(url="https://www.amazon.in")
    assert not r.ok and "Chrome" in r.message and hud == []


def test_show_on_map_embeds_google_maps_in_the_hud(monkeypatch, hud):
    monkeypatch.setattr(location, "geocode", lambda p: {"lat": 19.076, "lon": 72.8777, "label": "Mumbai"})
    r = location.show_on_map("Mumbai")
    assert r.ok and hud[0][0] == "monitor_view" and "output=embed" in hud[0][1]["url"]


@pytest.mark.parametrize("text", ["where am i", "show me my location", "meri location batao"])
def test_location_questions_go_straight_to_my_location(text):
    steps = parse_local(text)
    assert steps == [{"tool": "my_location", "args": {}}] and _is_simple_command(steps, text)


@pytest.mark.parametrize("text", ["open google maps", "open maps", "open youtube"])
def test_maps_and_youtube_are_not_opened_in_chrome_by_regex(text):
    steps = parse_local(text)
    assert not steps or not _is_simple_command(steps, text)


def test_naming_chrome_still_opens_chrome_directly():
    steps = parse_local("open chrome")
    assert _is_simple_command(steps, "open chrome")


@pytest.mark.parametrize("side,sl,tp,ok", [("buy", 59000, 61000, True), ("buy", 59947, 59721, False),
                                           ("sell", 60300, 58900, True), ("sell", 58900, 60300, False),
                                           ("buy", None, 61000, True)])
def test_order_levels(side, sl, tp, ok):
    from skills.market import check_order_levels
    assert (check_order_levels(side, sl, tp) is None) is ok


def test_inverted_order_fails_without_asking_for_a_yes():
    from core.agent.tools import build_registry
    reg = build_registry()
    args = {"symbol": "BTC", "side": "buy", "stop_loss": 59947, "take_profit": 59721}
    assert reg.get("market_order").safety_for(args) == Safety.SAFE
    r = reg.call("market_order", args)
    assert not r.ok and "for a sell" in r.message


def test_agent_rules_cover_initiative_monitor_and_trading():
    from core.agent.loop import rules_for
    AGENT_RULES = rules_for(None, True)
    assert "instead of telling the user how" in AGENT_RULES
    assert "World Monitor by default" in AGENT_RULES
    assert "Never offer, suggest or place an order" in AGENT_RULES


def test_google_maps_without_a_place_opens_at_my_location(monkeypatch, hud):
    _allow(monkeypatch)
    monkeypatch.setattr(location, "_os_fix", lambda: {"status": "Ready", "lat": 28.57, "lon": 77.08, "accuracy": 100.0})
    monkeypatch.setattr(location, "_reverse", lambda lat, lon: "Najafgarh, Delhi")
    r = location.show_on_map()
    assert r.ok and [e for e, _ in hud] == ["monitor_location", "monitor_view"]
    assert "q=28.57,77.08" in hud[1][1]["url"]
