"""
skills/music.py — Music from YouTube via yt-dlp, streamed with VLC.

Why VLC (python-vlc): the old code downloaded .m4a and played it through
pygame.mixer.music, which (a) SDL_mixer can't decode reliably and (b) is the
same channel TTS uses, so any spoken reply killed the song. libvlc streams the
audio URL directly (no download), runs independently of TTS, and lets us duck
the volume while Jarvis speaks. If VLC isn't installed we open YouTube instead.
"""

from __future__ import annotations

import logging
import threading

from core.agent.registry import ToolResult

log = logging.getLogger(__name__)


class MusicPlayer:
    def __init__(self) -> None:
        self._vlc = None
        self._instance = None
        self._player = None
        self._volume = 70
        self.now_playing: dict | None = None
        self._lock = threading.Lock()
        try:
            from core.tts import duck_hooks
            duck_hooks.append(self.duck)
        except Exception:
            pass

    def _ensure(self) -> bool:
        if self._player is not None:
            return True
        try:
            import vlc
            self._vlc = vlc
            self._instance = vlc.Instance("--no-video", "--quiet")
            self._player = self._instance.media_player_new()
            self._player.audio_set_volume(self._volume)
            return True
        except Exception as e:
            log.warning("VLC unavailable: %s", e)
            return False

    @staticmethod
    def search(query: str) -> dict | None:
        import yt_dlp
        opts = {"format": "bestaudio/best", "quiet": True, "no_warnings": True, "noplaylist": True,
                "default_search": "ytsearch1", "socket_timeout": 10}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch1:{query}", download=False)
        entries = (info or {}).get("entries") or []
        if not entries:
            return None
        e = entries[0]
        return {"title": e.get("title", query), "artist": e.get("uploader") or e.get("channel") or "",
                "url": e.get("url"), "page": e.get("webpage_url"), "thumbnail": e.get("thumbnail")}

    def play(self, query: str) -> ToolResult:
        query = (query or "").strip()
        if not query:
            return ToolResult(False, "What should I play?")
        try:
            track = self.search(query)
        except Exception as e:
            log.warning("yt-dlp search failed: %s", e)
            return ToolResult(False, "I couldn't reach YouTube right now.")
        if not track:
            return ToolResult(False, f"I couldn't find {query}.")
        with self._lock:
            if not self._ensure() or not track.get("url"):
                import webbrowser
                webbrowser.open(track.get("page") or f"https://www.youtube.com/results?search_query={query}")
                return ToolResult(True, f"Opening {track['title']} on YouTube.")
            self._player.stop()
            self._player.set_media(self._instance.media_new(track["url"]))
            self._player.play()
            self.now_playing = track
        self._broadcast("playing")
        artist = f" by {track['artist']}" if track["artist"] else ""
        return ToolResult(True, f"Playing {track['title']}{artist}.", data=track)

    def control(self, action: str) -> ToolResult:
        action = action.lower()
        if self._player is None:
            return ToolResult(False, "Nothing is playing.")
        if action in ("pause",):
            self._player.set_pause(1); self._broadcast("paused"); return ToolResult(True, "Paused.")
        if action in ("resume", "play"):
            self._player.set_pause(0); self._broadcast("playing"); return ToolResult(True, "Resumed.")
        if action == "stop":
            self._player.stop(); self._broadcast("stopped"); self.now_playing = None
            return ToolResult(True, "Music stopped.")
        if action in ("louder", "quieter"):
            self._volume = max(10, min(100, self._volume + (15 if action == "louder" else -15)))
            self._player.audio_set_volume(self._volume)
            return ToolResult(True, f"Music volume {self._volume} percent.")
        return ToolResult(False, f"I can't {action} the music.")

    def duck(self, on: bool) -> None:
        if self._player is not None and self._player.is_playing():
            self._player.audio_set_volume(int(self._volume * 0.25) if on else self._volume)

    def _broadcast(self, status: str) -> None:
        try:
            from server.event_bus import event_bus
            t = self.now_playing or {}
            event_bus.broadcast("content_update", {"type": "music", "payload": {
                "title": t.get("title", ""), "artist": t.get("artist", ""), "status": status,
                "thumbnail": t.get("thumbnail", "")}})
        except Exception:
            pass


player = MusicPlayer()
