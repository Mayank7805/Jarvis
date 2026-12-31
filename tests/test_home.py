"""Home appliances through Home Assistant (skills/home.py) against a fake Home Assistant."""

import pytest

from core.agent.registry import Safety
from skills import home

STATES = [
    {"entity_id": "light.bedroom_ceiling", "state": "off", "attributes": {"friendly_name": "Ceiling Light"}},
    {"entity_id": "light.bedroom_lamp", "state": "on", "attributes": {"friendly_name": "Bedside Lamp", "brightness": 128}},
    {"entity_id": "light.hall", "state": "off", "attributes": {"friendly_name": "Hall Light"}},
    {"entity_id": "fan.bedroom_fan", "state": "on", "attributes": {"friendly_name": "Bedroom Fan", "percentage": 60}},
    {"entity_id": "switch.geyser", "state": "off", "attributes": {"friendly_name": "Geyser"}},
    {"entity_id": "climate.living_ac", "state": "off", "attributes": {"friendly_name": "Living Room AC"}},
    {"entity_id": "lock.front_door", "state": "locked", "attributes": {"friendly_name": "Front Door"}},
    {"entity_id": "sensor.bedroom_temp", "state": "27", "attributes": {"friendly_name": "Bedroom",
                                                                       "device_class": "temperature"}},
]
AREAS = {"light.bedroom_ceiling": "Bedroom", "light.bedroom_lamp": "Bedroom", "fan.bedroom_fan": "Bedroom",
         "light.hall": "Hall", "switch.geyser": "Bathroom", "climate.living_ac": "Living Room", "lock.front_door": "Hall"}


@pytest.fixture
def hass(monkeypatch):
    monkeypatch.setenv("HASS_URL", "http://ha.local:8123")
    monkeypatch.setenv("HASS_TOKEN", "t")
    home._cache.clear()
    calls = []

    def api(method, path, body=None, timeout=8):
        if path == "states":
            return STATES
        if path == "template":
            return "\n".join(f"{k}|{v}" for k, v in AREAS.items())
        calls.append((path, body))
        return []
    monkeypatch.setattr(home, "_api", api)
    monkeypatch.setattr(home.time, "sleep", lambda s: None)
    return calls


@pytest.mark.parametrize("said, action, device, value", [
    ("turn off the bedroom light", "off", "bedroom light", None),
    ("pankha band karo", "off", "pankha", None),
    ("bedroom fan on kar do", "on", "bedroom fan", None),
    ("set the ac to 24 degrees", "temperature", "ac", 24),
    ("dim the hall light to 30%", "brightness", "hall light", 30),
    ("lock the front door", "lock", "front door", None),
    ("hall ki light jala do", "on", "hall ki light", None),
])
def test_voice_commands_without_the_language_model(hass, said, action, device, value):
    step = home.parse_command(said)
    assert step["tool"] == "home_control" and step["args"]["action"] == action
    assert step["args"]["device"] == device and step["args"].get("value") == value


def test_pc_commands_stay_pc_commands(hass):
    from core.agent.planner import parse_local
    for said in ("turn off bluetooth", "set screen brightness to 40", "turn off the pc", "lock"):
        assert home.parse_command(said) is None
    assert parse_local("shut down the computer")[0]["tool"] == "power"


def test_turn_off_the_fan_never_shuts_down_the_pc(monkeypatch):
    from core.agent.planner import parse_local
    monkeypatch.delenv("HASS_URL", raising=False)
    steps = parse_local("turn off the fan")
    assert not steps or steps[0]["tool"] != "power"


def test_rooms_plurals_and_ambiguity(hass):
    found, err = home.resolve("bedroom light")         # two lights in one room: both
    assert not err and {e["id"] for e in found} == {"light.bedroom_ceiling", "light.bedroom_lamp"}
    found, _ = home.resolve("all lights")
    assert len(found) == 3
    found, err = home.resolve("light")                  # lights in different rooms: ask
    assert not found and "Which one" in err
    found, _ = home.resolve("pankha")
    assert [e["id"] for e in found] == ["fan.bedroom_fan"]
    _, err = home.resolve("kitchen chimney")
    assert "couldn't find" in err


def test_control_calls_the_right_service(hass):
    assert home.home_control("pankha", "off").ok
    assert hass[-1] == ("services/homeassistant/turn_off", {"entity_id": ["fan.bedroom_fan"]})
    home.home_control("living room ac", "temperature", 24)
    assert hass[-1] == ("services/climate/set_temperature", {"entity_id": ["climate.living_ac"], "temperature": 24.0})
    home.home_control("bedside lamp", "brightness", 40)
    assert hass[-1] == ("services/light/turn_on", {"entity_id": ["light.bedroom_lamp"], "brightness_pct": 40})


def test_risky_actions_ask_first(hass):
    assert home.risky({"device": "geyser", "action": "on"}) == Safety.CONFIRM
    assert home.risky({"device": "geyser", "action": "off"}) == Safety.SAFE
    assert home.risky({"device": "front door", "action": "unlock"}) == Safety.CONFIRM
    assert home.risky({"device": "front door", "action": "lock"}) == Safety.SAFE
    assert home.risky({"device": "ac", "action": "on"}) == Safety.CONFIRM
    assert home.risky({"device": "bedroom light", "action": "on"}) == Safety.SAFE
    assert "Unlock Front Door?" == home.confirm_text({"device": "front door", "action": "unlock"})


def test_status_summary(hass):
    msg = home.home_status().message
    assert "Bedside Lamp" in msg and "Bedroom Fan" in msg and "27" in msg


def test_not_set_up_says_how(monkeypatch):
    monkeypatch.delenv("HASS_URL", raising=False)
    home._cache.clear()
    r = home.home_control("bedroom light", "on")
    assert not r.ok and "HASS_URL" in r.message
    assert home.parse_command("turn off the bedroom light") is None


def test_appliance_commands_skip_the_cloud(hass):
    from llm.router import _is_simple_command
    steps = [{"tool": "home_control", "args": {"device": "lights", "action": "off"}},
             {"tool": "home_control", "args": {"device": "fan", "action": "on"}}]
    assert _is_simple_command(steps, "lights off and fan on")
