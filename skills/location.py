"""
skills/location.py — "Where am I?" done properly, and maps shown inside the HUD.

my_location     Windows location service (Wi-Fi/GPS, typically 10–200 m) via System.Device's
                GeoCoordinateWatcher. If location is switched off it says so, so the agent can
                call enable_location (needs a "yes"). Only if the OS can't give a fix does it fall
                back to an approximate, IP-based city location, and labels it approximate.
enable_location Turns location on for this user and for desktop apps (registry, no admin). If the
                system-wide switch is off (that needs Settings), it opens the Location page and
                flips the toggle with UI Automation, then re-checks.
show_on_map     Geocodes a place (OpenStreetMap Nominatim) or takes coordinates, and shows it in the
                World Monitor: Google Maps embedded in the HUD, or the HUD's own map.

Every result is pushed to the HUD (World Monitor) — nothing opens in a browser.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from urllib.parse import quote_plus

import requests

from core.agent.registry import ToolResult

log = logging.getLogger(__name__)

_UA = {"User-Agent": "JarvisDesktopAssistant/1.0 (personal voice assistant)"}
_CONSENT = r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\location"

_PS_LOCATE = r"""
Add-Type -AssemblyName System.Device
$w = New-Object System.Device.Location.GeoCoordinateWatcher([System.Device.Location.GeoPositionAccuracy]::High)
[void]$w.TryStart($false, [TimeSpan]::FromSeconds(8))
$t = 0
while (($w.Status -ne 'Ready') -and ($w.Permission -ne 'Denied') -and ($t -lt 120)) { Start-Sleep -Milliseconds 100; $t++ }
$c = $w.Position.Location
$o = @{ status = "$($w.Status)"; permission = "$($w.Permission)" }
if (-not $c.IsUnknown) { $o.lat = $c.Latitude; $o.lon = $c.Longitude; $o.accuracy = $c.HorizontalAccuracy }
$w.Stop()
$o | ConvertTo-Json -Compress
"""


def _emit(event: str, data: dict) -> None:
    try:
        from server.event_bus import event_bus
        event_bus.broadcast(event, data)
    except Exception as e:  # HUD not running (tests, text mode)
        log.debug("HUD event %s not sent: %s", event, e)


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def consent_state() -> dict:
    """Location switches: system-wide (HKLM), this user (HKCU) and desktop apps (HKCU NonPackaged)."""
    import winreg
    out = {}
    for key, hive, sub in (("system", winreg.HKEY_LOCAL_MACHINE, _CONSENT),
                           ("user", winreg.HKEY_CURRENT_USER, _CONSENT),
                           ("desktop_apps", winreg.HKEY_CURRENT_USER, _CONSENT + r"\NonPackaged")):
        try:
            with winreg.OpenKey(hive, sub) as k:
                out[key] = winreg.QueryValueEx(k, "Value")[0]
        except OSError:
            out[key] = "Allow" if key == "desktop_apps" else "Unknown"
    return out


def _os_fix() -> dict:
    p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_LOCATE],
                       capture_output=True, text=True, timeout=20, creationflags=_no_window())
    try:
        return json.loads((p.stdout or "").strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {"status": "Error", "error": (p.stderr or "")[:200]}


def _ip_fix() -> dict | None:
    """Approximate (city-level) location from the public IP. Last resort only."""
    try:
        d = requests.get("https://ipwho.is/", headers=_UA, timeout=6).json()
        if d.get("success"):
            return {"lat": d["latitude"], "lon": d["longitude"], "accuracy": 5000.0,
                    "label": ", ".join(x for x in (d.get("city"), d.get("region"), d.get("country")) if x)}
    except Exception as e:
        log.warning("IP location failed: %s", e)
    return None


def _reverse(lat: float, lon: float) -> str:
    """Readable place name near the coordinates (OpenStreetMap)."""
    try:
        d = requests.get("https://nominatim.openstreetmap.org/reverse",
                         params={"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 17, "accept-language": "en"},
                         headers=_UA, timeout=6).json()
        a = d.get("address") or {}
        parts = [a.get(k) for k in ("road", "neighbourhood", "suburb", "city_district", "city", "town", "state")]
        seen, out = set(), []
        for p in parts:
            if p and p not in seen:
                seen.add(p)
                out.append(p)
        return ", ".join(out[:4]) or d.get("display_name", "")[:120]
    except Exception as e:
        log.debug("reverse geocode failed: %s", e)
        return ""


def _show(lat: float, lon: float, accuracy: float, label: str, approximate: bool) -> None:
    _emit("monitor_location", {"lat": lat, "lon": lon, "accuracy_m": round(accuracy), "label": label,
                               "approximate": approximate})


def my_location() -> ToolResult:
    state = consent_state()
    if "Deny" in state.values():
        return ToolResult(False, "Location services are switched off "
                                 f"(system: {state['system']}, this user: {state['user']}, desktop apps: "
                                 f"{state['desktop_apps']}). Call enable_location to turn them on, then try again.",
                          data={"status": "off", **state})
    t0 = time.monotonic()
    fix = _os_fix()
    if fix.get("lat") is not None:
        lat, lon, acc = float(fix["lat"]), float(fix["lon"]), float(fix.get("accuracy") or 0)
        label = _reverse(lat, lon)
        _show(lat, lon, acc, label, approximate=False)
        log.info("Location fix in %.1fs, accuracy %.0f m", time.monotonic() - t0, acc)
        return ToolResult(True, f"You're at {label or 'the marked spot'} (accurate to about {acc:.0f} metres, "
                                f"from Windows location). Coordinates {lat:.5f}, {lon:.5f}. "
                                "It's marked on the World Monitor map.",
                          data={"lat": lat, "lon": lon, "accuracy_m": acc, "label": label, "source": "windows"})
    if fix.get("permission") == "Denied":
        return ToolResult(False, "Windows denied location access to Jarvis. Call enable_location, then try again.",
                          data={"status": "denied"})
    ip = _ip_fix()
    if ip:
        _show(ip["lat"], ip["lon"], ip["accuracy"], ip["label"], approximate=True)
        return ToolResult(True, f"Windows couldn't get a location fix ({fix.get('status')}), so this is only "
                                f"approximate, from your internet connection: around {ip['label']}. "
                                "Shown on the World Monitor map.",
                          data={**ip, "source": "ip", "approximate": True})
    return ToolResult(False, f"I couldn't get your location: Windows reported '{fix.get('status')}' and the "
                             "approximate lookup failed too.")


def enable_location() -> ToolResult:
    """Turn location on for this user and desktop apps; flip the system-wide switch in Settings if needed."""
    import winreg
    changed = []
    for sub in (_CONSENT, _CONSENT + r"\NonPackaged"):
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "Value", 0, winreg.REG_SZ, "Allow")
                changed.append(sub.rsplit("\\", 1)[-1])
        except OSError as e:
            log.warning("Couldn't set %s: %s", sub, e)
    state = consent_state()
    if state.get("system") == "Allow":
        return ToolResult(True, "Location is on for you and for desktop apps. Call my_location now.", data=state)

    # System-wide switch is off: it lives in HKLM (admin), so use the Settings page like a person would.
    subprocess.Popen(["explorer.exe", "ms-settings:privacy-location"], creationflags=_no_window())
    time.sleep(2.5)
    flipped = False
    try:
        from skills import ui_automation as ui
        win = ui.read_window("Settings")
        if win.ok:
            for line in win.message.splitlines():
                if "location services" in line.lower() and ("Button" in line or "CheckBox" in line):
                    idx = line.split("]")[0].strip("[")
                    flipped = ui.click_element(idx, window="Settings").ok
                    break
    except Exception as e:
        log.warning("Couldn't flip the Location services toggle: %s", e)
    time.sleep(1.0)
    if consent_state().get("system") == "Allow":
        return ToolResult(True, "I switched on Location services in Settings. Call my_location now.")
    return ToolResult(False, "I opened Settings > Privacy > Location"
                             + (" and clicked the switch, but it's still off" if flipped else "")
                             + ". Please turn on 'Location services' there (Windows needs your OK for that one), "
                               "then ask me again.")


def geocode(place: str) -> dict | None:
    try:
        d = requests.get("https://nominatim.openstreetmap.org/search",
                         params={"q": place, "format": "jsonv2", "limit": 1, "accept-language": "en"},
                         headers=_UA, timeout=8).json()
        if d:
            return {"lat": float(d[0]["lat"]), "lon": float(d[0]["lon"]), "label": d[0].get("display_name", place)}
    except Exception as e:
        log.warning("Geocoding '%s' failed: %s", place, e)
    return None


def show_on_map(place: str = "", lat: float | None = None, lon: float | None = None, zoom: int = 15,
                provider: str = "google") -> ToolResult:
    """Show a place in the World Monitor. provider 'google' = Google Maps embedded in the HUD,
    'hud' = the HUD's own dark map with a marker."""
    if (lat is None or lon is None) and not place:
        # "Open Google Maps" with no place: open it where the user is.
        here = my_location()
        if not here.ok or not here.data or here.data.get("lat") is None:
            return here
        lat, lon = here.data["lat"], here.data["lon"]
        place = here.data.get("label") or "your location"
        if provider == "google":
            _emit("monitor_view", {"kind": "embed", "title": f"Google Maps · {place[:60]}",
                                   "url": f"https://maps.google.com/maps?q={lat},{lon}&z=16&output=embed"})
        return ToolResult(True, f"{here.message} Google Maps is open at your location in the World Monitor.",
                          data=here.data)
    if lat is None or lon is None:
        g = geocode(place)
        if g is None:
            if provider == "google":   # Google can still search it by name
                _emit("monitor_view", {"kind": "embed", "title": f"Google Maps · {place}",
                                       "url": f"https://maps.google.com/maps?q={quote_plus(place)}&z={zoom}&output=embed"})
                return ToolResult(True, f"Showing Google Maps for '{place}' in the World Monitor.")
            return ToolResult(False, f"I couldn't find '{place}' on the map.")
        lat, lon, label = g["lat"], g["lon"], g["label"]
    else:
        label = place or f"{lat:.5f}, {lon:.5f}"
    if provider == "google":
        _emit("monitor_view", {"kind": "embed", "title": f"Google Maps · {label[:60]}",
                               "url": f"https://maps.google.com/maps?q={lat},{lon}&z={zoom}&output=embed"})
    else:
        _show(lat, lon, 0, label, approximate=False)
    return ToolResult(True, f"Showing {label[:100]} in the World Monitor.", data={"lat": lat, "lon": lon})
