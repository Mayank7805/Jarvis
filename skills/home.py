"""
skills/home.py — Control the house through Home Assistant (lights, fans, plugs, AC, geyser, curtains, locks, TV,
scenes...), by voice, without the language model when the command is plain.

  home_control(device, action, value=None)   "bedroom light" on / off / toggle / brightness 40 / temperature 24 /
                                              speed 60 / open / close / lock / unlock / activate / color red
  home_status(device="")                     one device's state, or a summary of the house
  home_devices(area="")                      what Jarvis can control, by room

Setup (.env):  HASS_URL=http://homeassistant.local:8123   HASS_TOKEN=<long-lived access token>
(Home Assistant -> your profile -> Security -> Long-lived access tokens). Check with:  python -m skills.home

Devices are matched by their Home Assistant name and room (area): "bedroom light", "hall fan", "geyser",
"all lights", "living room". Risky actions (unlocking, opening the garage / gate, turning on the geyser, AC,
heater, oven, iron, pump, or more than 4 devices at once) ask for a spoken yes first (see risky()).
"""

from __future__ import annotations

import logging
import os
import re
import time

import requests

from core.agent.registry import Safety, ToolResult

log = logging.getLogger(__name__)

# word the user says -> Home Assistant domains it can mean
DOMAIN_WORDS: dict[str, tuple[str, ...]] = {
    "light": ("light",), "lights": ("light",), "lamp": ("light",), "lamps": ("light",), "bulb": ("light",),
    "bulbs": ("light",), "tubelight": ("light",), "led": ("light",), "batti": ("light",), "bati": ("light",),
    "fan": ("fan",), "fans": ("fan",), "pankha": ("fan",),
    "ac": ("climate",), "aircon": ("climate",), "thermostat": ("climate",),
    "geyser": ("water_heater",), "heater": ("climate", "water_heater"),
    "tv": ("media_player",), "television": ("media_player",), "speaker": ("media_player",),
    "curtain": ("cover",), "curtains": ("cover",), "blind": ("cover",), "blinds": ("cover",),
    "shutter": ("cover",), "garage": ("cover",), "gate": ("cover", "lock"),
    "lock": ("lock",), "door": ("lock", "cover"),
    "plug": ("switch",), "plugs": ("switch",), "socket": ("switch",), "outlet": ("switch",),
    "scene": ("scene",), "vacuum": ("vacuum",), "purifier": ("fan",), "cooler": ("fan", "switch"),
}
CONTROLLABLE = {"light", "switch", "fan", "climate", "water_heater", "media_player", "cover", "lock", "scene",
                "script", "vacuum", "input_boolean", "humidifier", "siren", "automation"}
_STOP = {"the", "my", "a", "an", "all", "every", "in", "of", "on", "off", "to", "at", "please", "ka", "ki", "ke",
         "wala", "wali", "sab", "saari", "sare", "saare", "room", "and", "is", "are", "it", "too", "also", "everything"}
_ALL = re.compile(r"\b(all|every|everything|sab|saari|sare|saare)\b")
# Things that can hurt someone or open the house: turning them ON / opening / unlocking needs a yes
_RISKY_NAME = re.compile(r"\b(geyser|heater|heating|ac|air ?con\w*|oven|stove|hob|gas|iron|pump|motor|inverter|"
                         r"gate|garage|door|main)\b", re.I)
_MAX_WITHOUT_ASKING = 4

_cache: dict[str, tuple[float, object]] = {}


class HomeNotConfigured(LookupError):
    pass


def configured() -> bool:
    return bool(os.environ.get("HASS_URL", "").strip() and os.environ.get("HASS_TOKEN", "").strip())


def _api(method: str, path: str, body: dict | None = None, timeout: float = 8):
    url, token = os.environ.get("HASS_URL", "").strip().rstrip("/"), os.environ.get("HASS_TOKEN", "").strip()
    if not (url and token):
        raise HomeNotConfigured("Home Assistant isn't set up: add HASS_URL and HASS_TOKEN to .env.")
    r = requests.request(method, f"{url}/api/{path}", json=body, timeout=timeout,
                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    if r.status_code == 401:
        raise PermissionError("Home Assistant refused the token (401): make a new long-lived token.")
    r.raise_for_status()
    return r.json() if "json" in r.headers.get("content-type", "") else r.text


def _cached(key: str, ttl: float, fetch):
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    value = fetch()
    _cache[key] = (time.monotonic(), value)
    return value


def _areas() -> dict[str, str]:
    """entity_id -> room name (Home Assistant areas), via one template call; {} if templates are unavailable."""
    def fetch():
        tpl = "{% for s in states %}{{ s.entity_id }}|{{ area_name(s.entity_id) or '' }}\n{% endfor %}"
        try:
            text = _api("POST", "template", {"template": tpl})
        except (HomeNotConfigured, PermissionError):
            raise
        except Exception as e:
            log.info("Home Assistant areas unavailable: %s", e)
            return {}
        return {a: b.strip() for a, _, b in (ln.partition("|") for ln in str(text).splitlines()) if a and b.strip()}
    return _cached("areas", 600, fetch)


def entities(fresh: bool = False) -> list[dict]:
    """Controllable entities: {"id", "domain", "name", "area", "state", "attrs"}."""
    if fresh:
        _cache.pop("states", None)
    states = _cached("states", 5, lambda: _api("GET", "states"))
    areas = _areas()
    out = []
    for s in states:
        eid = s["entity_id"]
        domain = eid.split(".", 1)[0]
        if domain not in CONTROLLABLE:
            continue
        attrs = s.get("attributes") or {}
        if attrs.get("hidden") or s.get("state") == "unavailable" and domain in ("scene", "script"):
            continue
        out.append({"id": eid, "domain": domain, "name": attrs.get("friendly_name") or eid.split(".", 1)[1].replace("_", " "),
                    "area": areas.get(eid, ""), "state": s.get("state", ""), "attrs": attrs})
    return out


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower().replace("a.c.", "ac").replace("a/c", "ac").replace("air conditioner", "ac"))


def _has(word: str, hay: set[str]) -> bool:
    return word in hay or word.rstrip("s") in hay or word + "s" in hay


def resolve(device: str) -> tuple[list[dict], str]:
    """Entities a phrase means, and an error message when it means none or is ambiguous."""
    words = [w for w in _words(device) if w not in _STOP]
    want_all = bool(_ALL.search(device.lower())) or any(w.endswith("s") and w in DOMAIN_WORDS for w in words)
    ents = entities()
    if not words:
        return [], "Which device?"
    scored = []
    for e in ents:
        hay = set(_words(f"{e['name']} {e['area']} {e['id'].split('.', 1)[1]}"))
        ok = True
        for w in words:
            if _has(w, hay):
                continue
            if w in DOMAIN_WORDS and e["domain"] in DOMAIN_WORDS[w]:
                continue
            ok = False
            break
        if ok:
            exact = e["name"].lower() == " ".join(words)
            scored.append((exact, e))
    if not scored:
        near = [e["name"] for e in ents if set(words) & set(_words(f"{e['name']} {e['area']}"))][:6]
        return [], (f"I couldn't find '{device}' in Home Assistant." +
                    (f" Did you mean: {', '.join(near)}?" if near else " Ask me to list the devices."))
    exact = [e for x, e in scored if x]
    if exact and not want_all:
        return exact[:1], ""
    found = [e for _, e in scored]
    # scenes / scripts / automations only when asked for by name, never swept up by "all"
    if want_all:
        found = [e for e in found if e["domain"] not in ("scene", "script", "automation")] or found
    if len(found) > 1 and not want_all:
        same_room_kind = len({(e["area"], e["domain"]) for e in found}) == 1 and found[0]["area"]
        if not (same_room_kind and len(found) <= _MAX_WITHOUT_ASKING):
            return [], f"Which one: {', '.join(e['name'] for e in found[:6])}?"
    return found, ""


_ACTIONS = ("on", "off", "toggle", "brightness", "color", "temperature", "mode", "speed", "volume", "open", "close",
            "stop", "position", "lock", "unlock", "activate")


def _service(e: dict, action: str, value) -> tuple[str, str, dict] | str:
    d = e["domain"]
    if action == "activate":
        action = "on"
    if d == "lock":
        if action in ("lock", "close", "on"):
            return "lock", "lock", {}
        if action in ("unlock", "open"):
            return "lock", "unlock", {}
        return f"{e['name']} is a lock: say lock or unlock."
    if d == "cover":
        m = {"open": "open_cover", "on": "open_cover", "close": "close_cover", "off": "close_cover", "stop": "stop_cover",
             "toggle": "toggle"}
        if action == "position" and value is not None:
            return "cover", "set_cover_position", {"position": int(value)}
        return ("cover", m[action], {}) if action in m else f"{e['name']} opens and closes."
    if d in ("scene", "script"):
        return (d, "turn_on", {}) if action in ("on", "toggle") else f"{e['name']} can only be started."
    if d == "vacuum":
        m = {"on": "start", "off": "return_to_base", "stop": "stop", "toggle": "start"}
        return ("vacuum", m[action], {}) if action in m else "The vacuum can start, stop or go home."
    if action == "brightness" and d == "light":
        if value is None:
            return "Brightness needs a number, 0 to 100."
        return ("light", "turn_off", {}) if int(value) <= 0 else ("light", "turn_on", {"brightness_pct": min(100, int(value))})
    if action == "color" and d == "light":
        return "light", "turn_on", {"color_name": str(value or "white").lower()}
    if action == "temperature" and d in ("climate", "water_heater"):
        if value is None:
            return "What temperature?"
        return d, "set_temperature", {"temperature": float(value)}
    if action == "mode" and d == "climate":
        return "climate", "set_hvac_mode", {"hvac_mode": str(value or "cool").lower()}
    if action == "speed" and d == "fan":
        return ("fan", "set_percentage", {"percentage": max(0, min(100, int(value or 50)))})
    if action == "volume" and d == "media_player":
        return "media_player", "volume_set", {"volume_level": max(0, min(100, int(value or 30))) / 100}
    if action in ("on", "off", "toggle"):
        return "homeassistant", {"on": "turn_on", "off": "turn_off", "toggle": "toggle"}[action], {}
    if action in ("open", "close"):
        return "homeassistant", "turn_on" if action == "open" else "turn_off", {}
    return f"{e['name']} can't do '{action}'."


def _describe(e: dict) -> str:
    s, a, d = e["state"], e["attrs"], e["domain"]
    if d == "light" and s == "on" and a.get("brightness") is not None:
        return f"{e['name']} is on at {round(a['brightness'] / 2.55)}%"
    if d == "climate":
        cur = a.get("current_temperature")
        tgt = a.get("temperature")
        return (f"{e['name']} is {s}" + (f", set to {tgt:g}°" if isinstance(tgt, (int, float)) else "")
                + (f", room {cur:g}°" if isinstance(cur, (int, float)) else ""))
    if d == "fan" and s == "on" and a.get("percentage") is not None:
        return f"{e['name']} is on at {a['percentage']}%"
    if d == "cover" and a.get("current_position") is not None:
        return f"{e['name']} is {s} ({a['current_position']}%)"
    words = {"on": "on", "off": "off", "locked": "locked", "unlocked": "unlocked", "open": "open", "closed": "closed",
             "playing": "playing", "idle": "idle", "unavailable": "offline (not reachable)"}
    return f"{e['name']} is {words.get(s, s)}"


def risky(args: dict) -> Safety:
    """Per-call safety for home_control: switching dangerous things on, opening the house or many devices -> ask."""
    try:
        found, _ = resolve(str(args.get("device", "")))
    except Exception:
        return Safety.SAFE          # Home Assistant unreachable: the call itself will fail and say so
    action = str(args.get("action", "on"))
    if len(found) > _MAX_WITHOUT_ASKING:
        return Safety.CONFIRM
    for e in found:
        if action in ("unlock",) or (e["domain"] == "lock" and action in ("open", "off", "toggle")):
            return Safety.CONFIRM
        if e["domain"] == "cover" and action in ("open", "on", "toggle", "position") and \
                _RISKY_NAME.search(f"{e['name']} {e['id']}"):
            return Safety.CONFIRM
        if action in ("on", "toggle", "temperature", "mode", "activate") and (
                e["domain"] in ("water_heater",) or _RISKY_NAME.search(f"{e['name']} {e['id']}")):
            return Safety.CONFIRM
    return Safety.SAFE


def confirm_text(args: dict) -> str:
    try:
        found, _ = resolve(str(args.get("device", "")))
    except Exception:
        found = []
    names = ", ".join(e["name"] for e in found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else "")
    action = str(args.get("action", "on"))
    verb = {"on": "Turn on", "off": "Turn off", "toggle": "Switch", "unlock": "Unlock", "lock": "Lock", "open": "Open",
            "close": "Close", "temperature": f"Set to {args.get('value')}°", "activate": "Start"}.get(action, f"Set {action} on")
    return f"{verb} {names or args.get('device')}?"


def home_control(device: str, action: str = "on", value: float | str | None = None) -> ToolResult:
    action = (action or "on").lower().strip()
    if action not in _ACTIONS:
        return ToolResult(False, f"Unknown action '{action}'. Use one of: {', '.join(_ACTIONS)}.")
    try:
        found, err = resolve(device)
        if err:
            return ToolResult(False, err)
        calls: dict[tuple[str, str, tuple], list[dict]] = {}
        problems = []
        for e in found:
            svc = _service(e, action, value)
            if isinstance(svc, str):
                problems.append(svc)
                continue
            calls.setdefault((svc[0], svc[1], tuple(sorted(svc[2].items()))), []).append(e)
        if not calls:
            return ToolResult(False, " ".join(dict.fromkeys(problems)))
        for (dom, srv, data), ents in calls.items():
            _api("POST", f"services/{dom}/{srv}", {"entity_id": [e["id"] for e in ents], **dict(data)}, timeout=10)
    except HomeNotConfigured as e:
        return ToolResult(False, str(e))
    except requests.ConnectionError:
        return ToolResult(False, "I can't reach Home Assistant. Is it running and on the same WiFi?")
    except Exception as e:
        return ToolResult(False, f"Home Assistant error: {str(e)[:150]}")

    ids = {e["id"] for ents in calls.values() for e in ents}
    time.sleep(0.6)      # let devices report their new state
    try:
        after = [e for e in entities(fresh=True) if e["id"] in ids]
    except Exception:
        after = []
    if not after:
        return ToolResult(True, "Done.")
    if len(after) > 3:
        on = sum(e["state"] in ("on", "open", "unlocked", "playing") for e in after)
        msg = f"Done: {len(after)} devices, {on} now on." if action in ("on", "off", "toggle") else f"Done for {len(after)} devices."
    else:
        msg = "; ".join(_describe(e) for e in after) + "."
    offline = [e["name"] for e in after if e["state"] == "unavailable"]
    if offline:
        msg += f" Not reachable: {', '.join(offline)}."
    return ToolResult(True, msg + (" " + " ".join(dict.fromkeys(problems)) if problems else ""),
                      data=[{"id": e["id"], "state": e["state"]} for e in after])


def home_status(device: str = "") -> ToolResult:
    try:
        if device.strip():
            found, err = resolve(device)
            if err and not found:
                return ToolResult(False, err)
            return ToolResult(True, "; ".join(_describe(e) for e in found[:8]) + ".")
        ents = entities(fresh=True)
        states = _cached("states", 5, lambda: _api("GET", "states"))
    except HomeNotConfigured as e:
        return ToolResult(False, str(e))
    except requests.ConnectionError:
        return ToolResult(False, "I can't reach Home Assistant. Is it running and on the same WiFi?")
    except Exception as e:
        return ToolResult(False, f"Home Assistant error: {str(e)[:150]}")
    parts = []
    on = [e["name"] for e in ents if e["domain"] in ("light", "switch", "fan", "media_player", "water_heater", "humidifier")
          and e["state"] in ("on", "playing")]
    parts.append(f"On: {', '.join(on[:10])}" + (f" and {len(on) - 10} more" if len(on) > 10 else "") if on else "Everything is off")
    parts += [_describe(e) for e in ents if e["domain"] == "climate" and e["state"] != "off"]
    parts += [_describe(e) for e in ents if e["domain"] == "lock" and e["state"] != "locked"]
    parts += [_describe(e) for e in ents if e["domain"] == "cover" and e["state"] == "open"]
    temps = [s for s in states if s["entity_id"].startswith("sensor.")
             and (s.get("attributes") or {}).get("device_class") == "temperature" and s.get("state") not in ("unknown", "unavailable")]
    if temps:
        parts.append("Temperature " + ", ".join(f"{(t['attributes'].get('friendly_name') or t['entity_id'])} {t['state']}°" for t in temps[:3]))
    offline = [e["name"] for e in ents if e["state"] == "unavailable" and e["domain"] not in ("scene", "script")]
    if offline:
        parts.append(f"Offline: {', '.join(offline[:5])}")
    return ToolResult(True, ". ".join(parts) + ".")


def home_devices(area: str = "") -> ToolResult:
    try:
        ents = entities()
    except HomeNotConfigured as e:
        return ToolResult(False, str(e))
    except Exception as e:
        return ToolResult(False, f"I can't reach Home Assistant ({str(e)[:100]}).")
    if area.strip():
        want = set(_words(area)) - _STOP
        ents = [e for e in ents if want & set(_words(e["area"] or e["name"]))]
    rooms: dict[str, list[str]] = {}
    for e in ents:
        if e["domain"] == "automation":
            continue
        rooms.setdefault(e["area"] or "No room", []).append(f"{e['name']} ({e['domain'].replace('_', ' ')}, {e['state']})")
    if not rooms:
        return ToolResult(True, "No controllable devices found" + (f" in {area}." if area else "."))
    text = " | ".join(f"{room}: {', '.join(items[:12])}" for room, items in sorted(rooms.items()))
    return ToolResult(True, text[:1800])


# ── voice commands understood without the language model (core/agent/planner.py) ──

_ON = r"(turn on|switch on|power on|start|on kar(o|do|na)?|chalu kar(o|do)?|chala do|chalao|jala(o| do)?|jalao)"
_OFF = r"(turn off|switch off|power off|shut off|off kar(o|do|na)?|band kar(o|do)?|bujha(o| do)?|band)"
_APPLIANCE = re.compile(r"\b(" + "|".join(sorted(DOMAIN_WORDS, key=len, reverse=True)) + r"|a\.?c\.?)\b")


def _known_words() -> set[str]:
    hit = _cache.get("states")
    if not hit:
        return set()
    try:
        return {w for e in entities() for w in _words(f"{e['name']} {e['area']}") if len(w) > 2} - _STOP
    except Exception:
        return set()


def parse_command(c: str) -> dict | None:
    """'turn off the bedroom light', 'pankha band karo', 'set the ac to 24', 'dim the hall lights to 30%',
    'open the curtains', 'lock the front door' -> a home_control step. Only when Home Assistant is set up and
    the sentence names an appliance or a known device / room."""
    if not configured():
        return None
    c = c.lower().strip()
    words = set(_words(c))
    if not (_APPLIANCE.search(c) or words & _known_words()):
        return None
    if re.search(r"\b(pc|computer|laptop|screen|monitor|volume|music|song|bluetooth|wifi|timer|alarm|location)\b", c):
        return None       # "turn off bluetooth", "screen brightness": the PC, not the house
    if re.search(r"\?$|^(is|are|kya)\b|\b(status|on hai|off hai|chal raha)\b", c):
        return {"tool": "home_status", "args": {"device": _strip(c)}}
    value = None
    m = re.search(r"(\d{1,3})\s*(%|percent|degrees?|°|deg)?", c)
    if m:
        value = int(m.group(1))
    if re.search(r"\bunlock\b|\block (khol|open)", c):
        action = "unlock"
    elif re.search(r"\block\b", c) and not re.search(_ON + "|" + _OFF, c):
        action = "lock"
    elif re.search(r"\b(open|khol(o|do)?)\b", c):
        action = "open"
    elif re.search(r"\b(close|shut|band kar(o|do)?)\b", c) and re.search(r"\b(curtains?|blinds?|shutter|garage|gate|door)\b", c):
        action = "close"
    elif value is not None and re.search(r"\b(ac|a\.?c\.?|thermostat|heater|geyser|temperature|degrees?)\b", c):
        action = "temperature"
    elif value is not None and re.search(r"\b(fan|fans|pankha|speed)\b", c):
        action = "speed"
    elif value is not None and re.search(r"\b(dim|brightness|bright|set|light|lights|lamp|bulb)\b", c):
        action = "brightness"
    elif re.search(r"\b" + _OFF + r"\b", c):
        action = "off"
    elif re.search(r"\b" + _ON + r"\b", c) or re.search(r"\bon$", c):
        action = "on"
    elif re.search(r"\boff$", c):
        action = "off"
    elif re.search(r"\btoggle\b", c):
        action = "toggle"
    else:
        return None
    device = _strip(c)
    if not device:
        return None
    args = {"device": device, "action": action}
    if value is not None and action in ("temperature", "speed", "brightness"):
        args["value"] = value
    return {"tool": "home_control", "args": args}


def _strip(c: str) -> str:
    c = re.sub(_ON + "|" + _OFF, " ", c)
    c = re.sub(r"\b(set|dim|make|put|change|toggle|unlock|lock|open|close|khol(o|do)?|to|at|by|percent|degrees?|deg|"
               r"brightness|bright|speed|temperature|please|jarvis|is|are|kya|hai|status|of|on|off|"
               r"karo|kardo|kar|do|de|na|ko|zara|thoda|the|my)\b|\d+\s*%?|[?°%]", " ", c)
    return re.sub(r"\s+", " ", c).strip()


if __name__ == "__main__":       # python -m skills.home : check the connection and list devices
    import sys
    from dotenv import load_dotenv
    load_dotenv()
    if not configured():
        sys.exit("Add HASS_URL and HASS_TOKEN to .env first (see the top of skills/home.py).")
    try:
        print("Home Assistant", _api("GET", "").get("message", "reachable"))
    except Exception as e:
        sys.exit(f"Can't reach Home Assistant at {os.environ['HASS_URL']}: {e}")
    print(home_devices().message.replace(" | ", "\n"))
