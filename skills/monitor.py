"""
skills/monitor.py — Show things to the user inside the HUD's World Monitor instead of a browser.

Embeddable: Google Maps, YouTube videos (watch / shorts / youtu.be links, or a search that is
resolved to its first video), OpenStreetMap, and images. Most other websites refuse to be
embedded; for those the tool says so, and the agent asks before opening Chrome.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import parse_qs, quote_plus, urlparse

from core.agent.registry import ToolResult

log = logging.getLogger(__name__)


def _emit(event: str, data: dict) -> None:
    try:
        from server.event_bus import event_bus
        event_bus.broadcast(event, data)
    except Exception as e:
        log.debug("HUD event %s not sent: %s", event, e)


def _youtube_id(url: str) -> str | None:
    u = urlparse(url)
    host = u.netloc.lower()
    if host.endswith("youtu.be"):
        return u.path.strip("/").split("/")[0] or None
    if "youtube.com" in host:
        if u.path == "/watch":
            return (parse_qs(u.query).get("v") or [None])[0]
        m = re.match(r"^/(shorts|embed|live)/([\w-]{6,})", u.path)
        if m:
            return m.group(2)
    return None


def _first_youtube_video(query: str) -> str | None:
    """Video id of the top YouTube result (yt-dlp search; no API key)."""
    try:
        import yt_dlp
        with yt_dlp.YoutubeDL({"quiet": True, "skip_download": True, "extract_flat": True,
                               "noplaylist": True}) as ydl:
            info = ydl.extract_info(f"ytsearch1:{query}", download=False)
        entries = info.get("entries") or []
        return entries[0].get("id") if entries else None
    except Exception as e:
        log.warning("YouTube search failed: %s", e)
        return None


def embed_url(url: str) -> tuple[str, str] | None:
    """(embed URL, title) for things the HUD can show, else None."""
    url = url.strip()
    vid = _youtube_id(url)
    if vid:
        return f"https://www.youtube.com/embed/{vid}?autoplay=1&rel=0", "YouTube"
    u = urlparse(url)
    host = u.netloc.lower()
    if ("google." in host and u.path.startswith("/maps")) or host.startswith("maps.google."):
        q = parse_qs(u.query).get("q", [""])[0]
        m = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+)", u.path)
        if m:
            q = f"{m.group(1)},{m.group(2)}"
        if not q:
            place = re.search(r"/maps/(?:place|search)/([^/@]+)", u.path)
            q = place.group(1).replace("+", " ") if place else ""
        return f"https://maps.google.com/maps?q={quote_plus(q) if q else ''}&z=14&output=embed", "Google Maps"
    if "openstreetmap.org" in host:
        return url, "OpenStreetMap"
    if re.search(r"\.(png|jpe?g|gif|webp|svg)(\?|$)", u.path, re.I):
        return url, "Image"
    return None


def show_in_monitor(url: str = "", youtube_search: str = "", title: str = "") -> ToolResult:
    """Show a YouTube video, Google Maps link or image inside the World Monitor."""
    if youtube_search and not url:
        vid = _first_youtube_video(youtube_search)
        if not vid:
            return ToolResult(False, f"I couldn't find a YouTube video for '{youtube_search}'.")
        url = f"https://www.youtube.com/watch?v={vid}"
    if not url:
        return ToolResult(False, "Give me a link or a YouTube search.")
    if not re.match(r"^[a-z]+://", url, re.I):
        url = "https://" + url
    emb = embed_url(url)
    if emb is None:
        return ToolResult(False, f"{urlparse(url).netloc or url} can't be shown inside the World Monitor (the site "
                                 "blocks embedding). Ask the user whether to open it in Chrome instead.")
    src, kind = emb
    _emit("monitor_view", {"kind": "image" if kind == "Image" else "embed", "url": src,
                           "title": title or kind})
    return ToolResult(True, f"Showing {title or kind} in the World Monitor.")


def close_monitor_view() -> ToolResult:
    _emit("monitor_close", {})
    return ToolResult(True, "Closed it; the World Monitor is back to the world map.")


def show_image(path_or_url: str, title: str) -> None:
    """Internal: show a picture (e.g. what Jarvis's hidden browser is looking at) in the monitor."""
    _emit("monitor_view", {"kind": "image", "url": path_or_url, "title": title})
