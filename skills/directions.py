"""
skills/directions.py — Routes and nearby places, worked out by Jarvis and drawn on the World Monitor map
(never by opening Google Maps in Chrome).

  directions(destination, origin="")    shortest road route (OSRM on OpenStreetMap data, no key): distance,
                                        time without traffic, main roads, and up to two alternatives
  nearby_places(what, near="")          cafes / restaurants / ATMs / hospitals ... around a place (Overpass API)

Places are found with OpenStreetMap's Nominatim. Abbreviations ("GGSIPU") are often unknown there, so the
model is told to pass full names; long addresses are retried with fewer parts.
"""

from __future__ import annotations

import logging
import math
import re

import requests

from core.agent.registry import ToolResult

log = logging.getLogger(__name__)

_UA = {"User-Agent": "Jarvis-desktop-assistant/1.0 (personal use)"}
_OSRM = {
    "driving": "https://router.project-osrm.org/route/v1/driving",
    "walking": "https://routing.openstreetmap.de/routed-foot/route/v1/foot",
    "cycling": "https://routing.openstreetmap.de/routed-bike/route/v1/bike",
}
_OVERPASS = ("https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter",
             "https://overpass.kumi.systems/api/interpreter")

# what the user says -> OpenStreetMap tags
_KINDS = {
    "cafe": '["amenity"="cafe"]', "coffee": '["amenity"="cafe"]',
    "restaurant": '["amenity"~"^(restaurant|fast_food|food_court)$"]', "food": '["amenity"~"^(restaurant|fast_food|cafe|food_court)$"]',
    "atm": '["amenity"="atm"]', "bank": '["amenity"="bank"]', "hospital": '["amenity"~"^(hospital|clinic)$"]',
    "pharmacy": '["amenity"="pharmacy"]', "chemist": '["amenity"="pharmacy"]', "petrol": '["amenity"="fuel"]',
    "fuel": '["amenity"="fuel"]', "metro": '["station"="subway"]', "parking": '["amenity"="parking"]',
    "gym": '["leisure"="fitness_centre"]', "park": '["leisure"="park"]', "mall": '["shop"="mall"]',
    "supermarket": '["shop"="supermarket"]', "grocery": '["shop"~"^(supermarket|convenience|greengrocer)$"]',
    "library": '["amenity"="library"]', "police": '["amenity"="police"]', "hotel": '["tourism"="hotel"]',
}


def _emit(event: str, data: dict) -> None:
    try:
        from server.event_bus import event_bus
        event_bus.broadcast(event, data)
    except Exception as e:
        log.debug("HUD event %s not sent: %s", event, e)


def find_place(place: str) -> dict | None:
    """{"lat", "lon", "label"} for a place name; retries with fewer address parts ("X, Sector 16C, Dwarka" ->
    "Sector 16C, Dwarka" -> "Dwarka")."""
    parts = [p.strip() for p in re.split(r",", place) if p.strip()]
    tries = [place] + [", ".join(parts[i:]) for i in range(1, len(parts))]
    for q in tries:
        for country in ("in", None):         # prefer India, then anywhere
            try:
                params = {"q": q, "format": "jsonv2", "limit": 1, "accept-language": "en"}
                if country:
                    params["countrycodes"] = country
                d = requests.get("https://nominatim.openstreetmap.org/search", params=params, headers=_UA, timeout=10).json()
            except Exception as e:
                log.warning("Geocoding %r failed: %s", q, e)
                return None
            if d:
                label = d[0].get("name") or d[0].get("display_name", q).split(",")[0]
                return {"lat": float(d[0]["lat"]), "lon": float(d[0]["lon"]), "label": label,
                        "address": d[0].get("display_name", ""), "exact": q == place}
    return None


def _here() -> dict | None:
    from skills.location import my_location
    res = my_location()
    if res.ok and res.data and res.data.get("lat") is not None:
        return {"lat": res.data["lat"], "lon": res.data["lon"], "label": "your location", "exact": True}
    return None


def _km(m: float) -> str:
    return f"{m / 1000:.1f} km" if m >= 1000 else f"{round(m / 10) * 10:.0f} m"


def _mins(s: float) -> str:
    m = round(s / 60)
    if m < 60:
        return f"{max(m, 1)} min"
    return f"{m // 60} h {m % 60} min" if m % 60 else f"{m // 60} h"


def _roads(route: dict) -> list[str]:
    names: list[str] = []
    for leg in route.get("legs") or []:
        for n in (leg.get("summary") or "").split(","):
            n = n.strip()
            if n and n not in names:
                names.append(n)
    return names[:3]


def directions(destination: str, origin: str = "", mode: str = "driving") -> ToolResult:
    mode = mode if mode in _OSRM else "driving"
    dst = find_place(destination)
    if dst is None:
        return ToolResult(False, f"I couldn't find '{destination}' on the map. Try its full name and area "
                                 "(e.g. 'Guru Gobind Singh Indraprastha University, Dwarka').")
    src = find_place(origin) if origin.strip() and origin.strip().lower() not in ("here", "my location", "me") else _here()
    if src is None:
        return ToolResult(False, f"I couldn't find '{origin}' on the map." if origin else
                          "I don't know where you are; say where to start from, or turn on location services.")
    try:
        r = requests.get(f"{_OSRM[mode]}/{src['lon']},{src['lat']};{dst['lon']},{dst['lat']}",
                         params={"overview": "full", "geometries": "geojson", "alternatives": "true", "steps": "true"},
                         headers=_UA, timeout=15).json()
    except Exception as e:
        return ToolResult(False, f"The route service didn't answer ({str(e)[:100]}).")
    routes = sorted(r.get("routes") or [], key=lambda x: x["distance"])
    if r.get("code") != "Ok" or not routes:
        return ToolResult(False, f"No {mode} route found between those places.")

    _emit("monitor_route", {
        "mode": mode,
        "from": {"lat": src["lat"], "lon": src["lon"], "label": src["label"]},
        "to": {"lat": dst["lat"], "lon": dst["lon"], "label": dst["label"]},
        "routes": [{"coords": [[c[1], c[0]] for c in x["geometry"]["coordinates"]][::2] + [[x["geometry"]["coordinates"][-1][1], x["geometry"]["coordinates"][-1][0]]],
                    "distance": _km(x["distance"]), "duration": _mins(x["duration"]), "via": _roads(x)}
                   for x in routes[:3]],
    })
    best = routes[0]
    via = _roads(best)
    msg = (f"Shortest {mode} route from {src['label']} to {dst['label']}: {_km(best['distance'])}, about "
           f"{_mins(best['duration'])}" + (" without traffic" if mode == "driving" else "")
           + (f", via {', '.join(via)}" if via else "") + ".")
    if len(routes) > 1:
        msg += " Other: " + "; ".join(f"{_km(x['distance'])}, {_mins(x['duration'])}" for x in routes[1:3]) + "."
    if not dst.get("exact"):
        msg += f" (I matched the destination to '{dst['address'][:90]}'.)"
    msg += " The route is drawn on the World Monitor map."
    return ToolResult(True, msg, data={"from": src, "to": dst})


def _distance_m(a_lat, a_lon, b_lat, b_lon) -> float:
    k = math.pi / 180
    x = (b_lon - a_lon) * k * math.cos((a_lat + b_lat) * k / 2)
    y = (b_lat - a_lat) * k
    return 6371000 * math.hypot(x, y)


_NOMINATIM_WORD = {"coffee": "cafe", "food": "restaurant", "chemist": "pharmacy", "petrol": "fuel",
                   "metro": "metro station", "grocery": "supermarket"}


def _places_nominatim(word: str, lat: float, lon: float, radius_m: int) -> list[dict]:
    d = radius_m / 111_000
    r = requests.get("https://nominatim.openstreetmap.org/search", headers=_UA, timeout=10, params={
        "q": _NOMINATIM_WORD.get(word, word), "format": "jsonv2", "limit": 20, "bounded": 1,
        "viewbox": f"{lon - d},{lat + d},{lon + d},{lat - d}", "accept-language": "en"})
    return [{"name": x["name"], "lat": float(x["lat"]), "lon": float(x["lon"]), "kind": x.get("type", ""), "hours": ""}
            for x in r.json() if x.get("name")]


def _places_overpass(tag: str, lat: float, lon: float, radius_m: int) -> list[dict]:
    q = f'[out:json][timeout:10];nwr{tag}(around:{radius_m},{lat},{lon});out tags center 60;'
    for ep in _OVERPASS[:2]:
        try:
            r = requests.post(ep, data={"data": q}, headers=_UA, timeout=10)
            if not (r.ok and "json" in r.headers.get("content-type", "")):
                continue
        except Exception:
            continue
        out = []
        for e in r.json().get("elements", []):
            t = e.get("tags") or {}
            la = e.get("lat") or (e.get("center") or {}).get("lat")
            lo = e.get("lon") or (e.get("center") or {}).get("lon")
            if t.get("name") and la is not None:
                out.append({"name": t["name"], "lat": la, "lon": lo, "hours": t.get("opening_hours", ""),
                            "kind": t.get("cuisine") or t.get("amenity") or t.get("shop") or t.get("leisure") or ""})
        return out
    return []


def nearby_places(what: str, near: str = "", radius_m: int = 1500) -> ToolResult:
    word = next((w for w in _KINDS if w in what.lower()), None)
    if word is None:
        return ToolResult(False, f"I can look up these near a place: {', '.join(sorted(_KINDS))}. "
                                 "For anything else use web_search.")
    center = find_place(near) if near.strip() else _here()
    if center is None:
        return ToolResult(False, f"I couldn't find '{near}' on the map." if near else "I don't know where you are.")
    radius_m = max(200, min(int(radius_m or 1500), 5000))
    found: dict[str, dict] = {}
    try:
        for p in _places_nominatim(word, center["lat"], center["lon"], radius_m):
            found.setdefault(p["name"].lower(), p)
    except Exception as e:
        log.warning("Nominatim places failed: %s", e)
    if len(found) < 3:   # Overpass knows more places but its public servers are often overloaded
        for p in _places_overpass(_KINDS[word], center["lat"], center["lon"], radius_m):
            found.setdefault(p["name"].lower(), p)
    places = list(found.values())
    for p in places:
        p["distance_m"] = round(_distance_m(center["lat"], center["lon"], p["lat"], p["lon"]))
    places = sorted((p for p in places if p["distance_m"] <= radius_m * 1.5), key=lambda p: p["distance_m"])[:12]
    _emit("monitor_places", {"query": what, "center": {"lat": center["lat"], "lon": center["lon"], "label": center["label"]},
                             "places": places})
    if not places:
        return ToolResult(True, f"OpenStreetMap lists no {what} within {_km(radius_m)} of {center['label']}. "
                                "Try web_lookup for it.")
    listing = "; ".join(f"{p['name']} ({_km(p['distance_m'])}" + (f", {p['kind']}" if p['kind'] else "") + ")"
                        for p in places[:8])
    return ToolResult(True, f"{len(places)} {what} near {center['label']}, nearest first: {listing}. They're marked on "
                            "the World Monitor map. OpenStreetMap has no prices or ratings and misses some places: for "
                            "'cheapest' / 'best', also call web_lookup.", data=places)
