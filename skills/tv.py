"""
skills/tv.py — The TV on whatever WiFi this PC is on (any Google TV / Android TV: Kodak, Sony, TCL, Mi...).

Speaks the Android TV Remote protocol v2, the one Google's TV remote app on a phone uses (library
androidtvremote2): TLS to the TV on port 6466 with a certificate the TV accepted once during pairing.
No internet, no Home Assistant, no extra hardware.

Finding the TV by itself
  A watcher (start_watcher, started by main.py) notices when the PC joins a network and looks for TVs on it.
  A TV paired before is used straight away; a new one is announced: "I found a TV ... say 'pair the TV'".
  Pairing is by voice too: "pair the TV", then read out the 6-character code the TV shows ("4 A 7 B 2 C").
  Every paired TV is remembered (data/tv/tvs.json, by the TV's own id), so the home TV, a second TV or a
  friend's TV each work on their own WiFi, and a TV that gets a new address from the router is found again.

  tv_control(action, value=None, app=None)
      on / off / toggle            power (from standby; a Wake-on-LAN packet is sent if the TV doesn't answer)
      volume (value 0-100)         set the level; volume_up / volume_down (value = how much, default 10)
      mute / unmute
      channel (value = number) / channel_up / channel_down
      input (value = HDMI number, or nothing for the input menu)
      app (value = youtube, netflix, prime video, hotstar, ... or an Android package id)
      watch (value = a film / show / song, app = netflix, prime video, hotstar...): "open Netflix and play
                                   Stranger Things". Asked of the TV's own Google Assistant (it knows every app's
                                   catalogue); without voice on the TV: a Netflix title link, or YouTube
      youtube (value = what to play, or a YouTube link): finds the video and plays it in the TV's YouTube app
      ask (value = anything)       said to the TV's Google Assistant ("turn on subtitles", "open settings")
      type (value = text)          into the search box on the TV screen
      play / pause / play_pause / stop / next / previous / rewind / forward
      home / back / up / down / left / right / ok
  tv_status()                      power, the app on screen, volume
  tv_pair(code="")                 start pairing (the TV shows a code), then finish it with the code

Also from a terminal:  venv\\Scripts\\python -m skills.tv --pair   (or --find to list TVs on the WiFi)

"TV on" works from standby while the TV keeps its network on. If it doesn't, turn on the TV setting called
something like "Network standby", "Wake on LAN" or "Turn on via WiFi". The certificate, the TVs' addresses,
ids and MACs are kept in data/tv/ (never committed).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from core.agent.registry import ToolResult
from core.config import PROJECT_ROOT, get_config

log = logging.getLogger(__name__)

DIR = PROJECT_ROOT / "data" / "tv"
CERT, KEY, STORE = DIR / "cert.pem", DIR / "key.pem", DIR / "tvs.json"
API_PORT = 6466
CLIENT_NAME = "Jarvis"
PAIR_TTL_S = 180             # a started pairing waits this long for the code

# Spoken name -> Android TV package. More can be added under tv.apps in config/jarvis.yaml.
APPS: dict[str, str] = {
    "youtube": "com.google.android.youtube.tv",
    "youtube music": "com.google.android.youtube.tvmusic",
    "netflix": "com.netflix.ninja",
    "prime video": "com.amazon.amazonvideo.livingroom",
    "hotstar": "in.startv.hotstar",
    "spotify": "com.spotify.tv.android",
    "zee5": "com.graymatrix.did",
    "sonyliv": "com.sonyliv",
    "apple tv": "com.apple.atve.androidtv.appletv",
    "plex": "com.plexapp.android",
    "kodi": "org.xbmc.kodi",
    "play store": "com.android.vending",
    "settings": "com.android.tv.settings",
}
ALIASES = {"yt": "youtube", "yt music": "youtube music", "prime": "prime video", "amazon prime": "prime video",
           "amazon prime video": "prime video", "amazon": "prime video", "jiohotstar": "hotstar",
           "jio hotstar": "hotstar", "disney hotstar": "hotstar", "disney plus hotstar": "hotstar",
           "sony liv": "sonyliv", "zee 5": "zee5", "playstore": "play store", "google play": "play store"}
# Apps people only watch on a TV: with a TV on this WiFi, "open Netflix" means the TV unless they name the PC
STREAMING = {"netflix", "prime video", "hotstar", "zee5", "sonyliv", "apple tv"}
PLAY_STORE = APPS["play store"]
_LABELS = {"youtube": "YouTube", "youtube music": "YouTube Music", "zee5": "ZEE5", "sonyliv": "SonyLIV",
           "apple tv": "Apple TV", "prime video": "Prime Video", "play store": "Play Store"}
LAUNCHERS = {"com.google.android.apps.tv.launcherx", "com.google.android.tvlauncher", "com.android.tv.launcher"}
_NETFLIX_TITLE = re.compile(r"netflix\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?title/(\d+)", re.I)

_KEYS = {"toggle": "POWER", "play": "MEDIA_PLAY", "pause": "MEDIA_PAUSE", "play_pause": "MEDIA_PLAY_PAUSE",
         "stop": "MEDIA_STOP", "next": "MEDIA_NEXT", "previous": "MEDIA_PREVIOUS", "rewind": "MEDIA_REWIND",
         "forward": "MEDIA_FAST_FORWARD", "home": "HOME", "back": "BACK", "up": "DPAD_UP", "down": "DPAD_DOWN",
         "left": "DPAD_LEFT", "right": "DPAD_RIGHT", "ok": "DPAD_CENTER", "channel_up": "CHANNEL_UP",
         "channel_down": "CHANNEL_DOWN"}
_KEY_DONE = {"play": "Playing", "pause": "Paused", "play_pause": "Pressed play/pause", "stop": "Stopped",
             "next": "Skipped to the next one", "previous": "Went back to the previous one", "rewind": "Rewinding",
             "forward": "Fast-forwarding", "home": "Went to the home screen", "back": "Went back",
             "channel_up": "Next channel", "channel_down": "Previous channel"}
ACTIONS = ("on", "off", "toggle", "volume", "volume_up", "volume_down", "mute", "unmute", "channel", "channel_up",
           "channel_down", "input", "app", "watch", "youtube", "ask", "type", "play", "pause", "play_pause", "stop",
           "next", "previous", "rewind", "forward", "home", "back", "up", "down", "left", "right", "ok")
_ACTION_ALIASES = {"power_on": "on", "turn_on": "on", "power_off": "off", "turn_off": "off", "power": "toggle",
                   "open_app": "app", "launch": "app", "open": "app", "set_volume": "volume", "louder": "volume_up",
                   "quieter": "volume_down", "select": "ok", "enter": "ok", "resume": "play", "text": "type",
                   "search": "type", "play_video": "youtube", "video": "youtube", "play_title": "watch",
                   "stream": "watch", "assistant": "ask", "google": "ask", "voice": "ask"}

_sleep = time.sleep          # tests make waiting instant
_watch_sleep = time.sleep    # the network watcher's pause between looks


class TVError(Exception):
    """Something to tell the user as it is."""


class _Unreachable(Exception):
    pass


# ── which TVs Jarvis knows ───────────────────────────────────────────────

def _cfg():
    return get_config().tv


def _store() -> dict:
    try:
        data = json.loads(STORE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.setdefault("tvs", {})
    data.setdefault("current", None)
    return data


def _save_store(data: dict) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(data, indent=1), encoding="utf-8")


def remember_tv(tv_id: str, make_current: bool = False, **fields) -> None:
    data = _store()
    data["tvs"].setdefault(tv_id, {}).update({k: v for k, v in fields.items() if v is not None})
    if make_current:
        data["current"] = tv_id
    _save_store(data)


def current_tv() -> tuple[str, dict] | None:
    data = _store()
    tv_id = data.get("current")
    if tv_id in data["tvs"]:
        return tv_id, data["tvs"][tv_id]
    return next(iter(data["tvs"].items()), None)


def host() -> str | None:
    if _cfg().host:
        return _cfg().host
    cur = current_tv()
    return cur[1].get("host") if cur else None


def paired() -> bool:
    return CERT.exists() and KEY.exists() and bool(_store()["tvs"])


def configured() -> bool:
    return _cfg().enabled and CERT.exists() and bool(host())


# What the last look at the network found: {"net": "192.168.1", "at": time, "tvs": [{ip, name, id, paired}]}
_found: dict = {"net": None, "at": 0.0, "tvs": []}


def _network() -> str | None:
    ip = _local_ip()
    return ip.rsplit(".", 1)[0] if ip else None


def present() -> bool:
    """A paired TV is on the WiFi this PC is on right now (connected, or seen by the last look around)."""
    if not configured():
        return False
    if _link.connected:
        return True
    cur = current_tv()
    return (cur is not None and _found["net"] == _network() and time.time() - _found["at"] < 1800
            and any(t["id"] == cur[0] for t in _found["tvs"]))


def _not_paired_msg() -> str:
    new = [t for t in _found["tvs"] if not t["paired"]]
    if new and _found["net"] == _network():
        return f"I can see {new[0]['name']} on this WiFi, but we aren't paired yet. Say 'pair the TV' while it's on."
    return "No TV is paired with me yet. Turn the TV on and say 'pair the TV'."


# ── the network ──────────────────────────────────────────────────────────

def _norm_mac(mac: str) -> str:
    return re.sub(r"[^0-9a-f]", "", (mac or "").lower())


def magic_packet(mac: str) -> bytes:
    m = _norm_mac(mac)
    if len(m) != 12:
        raise ValueError(f"not a MAC address: {mac!r}")
    return b"\xff" * 6 + bytes.fromhex(m) * 16


def wake_on_lan(mac: str, ip: str | None = None) -> bool:
    """Send the Wake-on-LAN packet to the whole network (and the TV's subnet when its address is known)."""
    try:
        pkt = magic_packet(mac)
    except ValueError:
        return False
    targets = ["255.255.255.255"] + ([ip.rsplit(".", 1)[0] + ".255"] if ip and ip.count(".") == 3 else [])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for t in targets:
            for _ in range(3):
                try:
                    s.sendto(pkt, (t, 9))
                except OSError as e:
                    log.debug("WoL to %s failed: %s", t, e)
    return True


def _local_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))          # UDP "connect" sends nothing; it only picks the WiFi interface
            return s.getsockname()[0]
    except OSError:
        return None


def _answers(ip: str, port: int, timeout: float) -> bool:
    with socket.socket() as s:
        s.settimeout(timeout)
        return s.connect_ex((ip, port)) == 0


def _known_hosts() -> list[str]:
    """Addresses where a TV was seen before: saved TVs, the last search, the configured host."""
    ips = [t.get("host") for t in _store()["tvs"].values()] + [t["ip"] for t in _found["tvs"]] + [_cfg().host]
    return list(dict.fromkeys(ip for ip in ips if ip))


def scan(port: int = API_PORT, timeout: float = 0.4) -> list[str]:
    """Addresses on this PC's /24 network that answer on the Android TV remote port.
    A TV whose WiFi is in power saving sometimes takes over 0.4 s to answer (24 Dec: the TV was missed by
    every other scan and "pair the TV" said there was no TV). So addresses a TV was seen at get a longer
    wait, and a quick pass that finds nothing is repeated with a longer wait."""
    me = _local_ip()
    if not me:
        return []
    base = me.rsplit(".", 1)[0]
    known = [ip for ip in _known_hosts() if ip.rsplit(".", 1)[0] == base and ip != me]

    def probe(ip: str, wait: float) -> str | None:
        return ip if ip != me and _answers(ip, port, wait) else None

    everyone = [f"{base}.{i}" for i in range(1, 255)]
    with ThreadPoolExecutor(64) as pool:
        found = {ip for ip in pool.map(lambda ip: probe(ip, 1.5), known) if ip}
        for wait in (timeout, 1.5):
            found |= {ip for ip in pool.map(lambda ip, w=wait: probe(ip, w), everyone) if ip}
            if found:
                break
    return sorted(found, key=lambda ip: int(ip.rsplit(".", 1)[1]))


async def _name_and_id(ip: str) -> tuple[str, str]:
    """The TV's name and the id in its certificate (a MAC on some TVs, a device UUID on others, e.g. Kodak)."""
    from androidtvremote2 import AndroidTVRemote
    r = AndroidTVRemote(CLIENT_NAME, str(CERT), str(KEY), ip)
    await r.async_generate_cert_if_missing()
    return await asyncio.wait_for(r.async_get_name_and_mac(), 5)


def arp_mac(ip: str) -> str | None:
    """The network card's MAC for an address this PC has talked to (Windows ARP table): for Wake-on-LAN."""
    import subprocess
    try:
        out = subprocess.run(["arp", "-a", ip], capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(rf"\b{re.escape(ip)}\s+((?:[0-9a-f]{{2}}[-:]){{5}}[0-9a-f]{{2}})\b", out, re.I)
    return m.group(1).replace("-", ":").lower() if m else None


def discover() -> list[dict]:
    """Look for Google / Android TVs on this WiFi. Paired ones get their current address saved and the first
    becomes the TV Jarvis controls here."""
    DIR.mkdir(parents=True, exist_ok=True)
    known = _store()["tvs"]
    tvs = []
    for ip in scan():
        for attempt in range(2):        # a TV just woken from power saving can drop the first handshake
            try:
                name, tv_id = asyncio.run(_name_and_id(ip))
                break
            except Exception as e:  # noqa: BLE001 - something else on that port
                log.debug("TV probe %s failed (try %d): %s", ip, attempt + 1, e)
        else:
            continue
        tvs.append({"ip": ip, "name": name, "id": tv_id, "paired": tv_id in known})
    here = [t for t in tvs if t["paired"]]
    cur = current_tv()
    keep = cur is not None and cur[0] in {t["id"] for t in here}      # the current TV is on this WiFi too
    for t in here:
        remember_tv(t["id"], make_current=not keep and t is here[0], host=t["ip"], name=t["name"])
    _found.update(net=_network(), at=time.time(), tvs=tvs)
    log.info("TVs on this WiFi: %s", ", ".join(f"{t['name']} ({t['ip']}{', paired' if t['paired'] else ''})"
                                               for t in tvs) or "none")
    return tvs


def start_watcher(announce=None, every_s: float = 60, rescan_s: float = 900) -> threading.Thread:
    """Background: when the PC joins a network (and every rescan_s while no paired TV is around), look for TVs.
    announce(text) is called once per new, unpaired TV."""
    told: set[str] = set()

    def run() -> None:
        last_net, last_scan = None, 0.0
        while True:
            try:
                net = _network()
                if net and (net != last_net or (not present() and time.time() - last_scan > rescan_s)):
                    last_net, last_scan = net, time.time()
                    for t in discover():
                        if t["paired"]:
                            threading.Thread(target=_prewarm, name="tv-connect", daemon=True).start()
                        elif t["id"] not in told and announce is not None:
                            told.add(t["id"])
                            announce(f"I found a TV on this WiFi, {t['name']}. Say 'pair the TV' and I'll "
                                     "connect to it.")
            except Exception as e:  # noqa: BLE001 - never kill the watcher
                log.debug("TV watcher: %s", e)
            _watch_sleep(every_s)

    th = threading.Thread(target=run, name="tv-watch", daemon=True)
    th.start()
    return th


def _prewarm() -> None:
    try:
        _link.connect()
    except Exception as e:  # noqa: BLE001 - it's off: fine
        log.debug("TV not connected yet: %s", e)


# ── voice commands for the TV's Google Assistant ─────────────────────────

def speech_pcm(text: str) -> bytes:
    """`text` spoken by the offline Windows voice as 16-bit 8 kHz mono PCM, the format the TV's microphone
    stream takes, with a little silence around it so the Assistant hears the start and the end."""
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    try:
        fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
        fmt.Type = 6                                    # SAFT8kHz16BitMono
        stream = win32com.client.Dispatch("SAPI.SpMemoryStream")
        stream.Format = fmt
        voice = win32com.client.Dispatch("SAPI.SpVoice")
        voice.AudioOutputStream = stream
        voice.Rate = -1                                 # a touch slower: clearer for speech recognition
        voice.Speak(text)
        pcm = bytes(stream.GetData())
    finally:
        pythoncom.CoUninitialize()
    return b"\x00" * 6400 + pcm + b"\x00" * 19200       # 0.4 s before, 1.2 s after


# Spoken pairing code: "4 A 7 B 2 C", "four ay seven bee two see", "4a7b2c"
_CODE_WORDS = {"zero": "0", "oh": "0", "one": "1", "two": "2", "to": "2", "too": "2", "three": "3", "four": "4",
               "for": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "ek": "1", "do": "2",
               "teen": "3", "char": "4", "chaar": "4", "paanch": "5", "chhe": "6", "saat": "7", "aath": "8", "nau": "9",
               "ay": "A", "ae": "A", "eh": "A", "bee": "B", "be": "B", "bi": "B", "see": "C", "sea": "C", "si": "C",
               "cee": "C", "dee": "D", "di": "D", "ee": "E", "ef": "F", "eff": "F"}
_CODE_FILLER = {"the", "code", "is", "its", "it's", "it", "hai", "yes", "yeah", "ok", "okay", "so", "um", "uh",
                "jarvis", "pairing", "tv", "on", "screen", "says", "shows", "showing", "number", "capital", "letter",
                "and", "then", "pin"}


def spoken_code(text: str) -> str | None:
    out = ""
    for w in re.findall(r"[a-z0-9']+", (text or "").lower()):
        if w in _CODE_FILLER:
            continue
        if w in _CODE_WORDS:
            out += _CODE_WORDS[w]
        elif re.fullmatch(r"[0-9a-f]{1,6}", w):
            out += w.upper()
        else:
            return None
    return out if re.fullmatch(r"[0-9A-F]{6}", out) else None


# ── the connection (one persistent link on its own asyncio loop) ─────────

class _Link:
    """Keeps one connection to the current TV open on a private event loop thread; the library reconnects by
    itself after the TV drops an idle link. Methods are called from any thread."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._remote = None
        self._ip: str | None = None
        self._available = threading.Event()
        self._lock = threading.Lock()
        self.pairing: dict | None = None

    def _start_loop(self) -> None:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            threading.Thread(target=self._loop.run_forever, name="tv", daemon=True).start()

    def _run(self, coro, timeout: float):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def _do(self, fn, *args):
        async def call():
            return fn(*args)
        return self._run(call(), 5)

    def _set_available(self, ok: bool) -> None:
        (self._available.set if ok else self._available.clear)()

    @property
    def connected(self) -> bool:
        return self._remote is not None and self._available.is_set() and self._ip == host()

    def _open(self, ip: str) -> None:
        from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth

        async def go():
            r = AndroidTVRemote(CLIENT_NAME, str(CERT), str(KEY), ip, loop=self._loop, enable_voice=True)
            await asyncio.wait_for(r.async_connect(), 6)
            return r
        try:
            r = self._run(go(), 8)
        except InvalidAuth as e:
            raise TVError("The TV no longer accepts my pairing (it was reset or the pairing was removed). "
                          "Say 'pair the TV' to pair again.") from e
        except (CannotConnect, ConnectionClosed, TimeoutError, OSError) as e:
            raise _Unreachable(str(e)) from e
        if self._remote is not None:
            old, self._remote = self._remote, None
            try:
                self._do(old.disconnect)
            except Exception:  # noqa: BLE001
                pass
        r.add_is_available_updated_callback(self._set_available)
        self._do(r.keep_reconnecting)
        self._remote, self._ip = r, ip
        self._available.set()
        log.info("Connected to the TV at %s (voice %s)", ip, "on" if r.is_voice_enabled else "off")
        cur = current_tv()
        if cur and cur[1].get("mac_ip") != ip:      # remember its MAC for waking it from full power-off
            mac = arp_mac(ip)
            if mac:
                remember_tv(cur[0], mac=mac, mac_ip=ip)

    def connect(self, wake: bool = False) -> None:
        """Make sure the current TV is connected. wake=True: if it doesn't answer, send Wake-on-LAN and wait."""
        with self._lock:
            if not _cfg().enabled:
                raise TVError("TV control is turned off (tv.enabled in config/jarvis.yaml).")
            ip = host()
            if self._remote is not None and ip and self._ip == ip and self._available.wait(2):
                return                                   # connected (or back after an idle drop)
            if not CERT.exists() or not ip:
                raise TVError(_not_paired_msg())
            self._start_loop()
            try:
                return self._open(ip)
            except _Unreachable:
                pass
            cur = current_tv()
            mac = cur[1].get("mac") if cur else None
            if wake and mac and wake_on_lan(mac, ip):
                log.info("TV not answering at %s: sent Wake-on-LAN", ip)
                for _ in range(8):
                    _sleep(2.5)
                    try:
                        return self._open(ip)
                    except _Unreachable:
                        continue
            if not _cfg().host:                          # a new address, or another network: look around
                discover()
                new = host()
                if new and new != ip:
                    log.info("TV now at %s (was %s)", new, ip)
                    try:
                        return self._open(new)
                    except _Unreachable:
                        pass
            raise TVError("The TV isn't answering on the WiFi. It may be fully switched off (not on standby), "
                          "its network standby setting is off, or it's on another WiFi.")

    def _sender(self, name: str):
        rem = self._remote
        if rem is None:
            raise TVError("I lost the connection to the TV.")
        return getattr(rem, name)

    def key(self, code: str) -> None:
        self._do(self._sender("send_key_command"), code)

    def launch(self, link: str) -> None:
        self._do(self._sender("send_launch_app_command"), link)

    def text(self, text: str) -> None:
        self._do(self._sender("send_text"), text)

    @property
    def voice_ok(self) -> bool:
        return bool(self._remote is not None and self._remote.is_voice_enabled)

    def ask(self, text: str) -> None:
        """Say `text` to the TV's Google Assistant, as if spoken into its remote's microphone."""
        rem = self._remote
        if rem is None:
            raise TVError("I lost the connection to the TV.")
        pcm = speech_pcm(text)

        async def go():
            stream = await rem.start_voice()
            try:
                for i in range(0, len(pcm), 8192):
                    stream.send_chunk(pcm[i:i + 8192])
                    await asyncio.sleep(0.5)           # real time: 8 KB is 0.51 s of 8 kHz 16-bit audio
            finally:
                stream.end()
        self._run(go(), len(pcm) / 16000 + 8)

    def start_pairing(self, ip: str, name: str, tv_id: str) -> None:
        from androidtvremote2 import AndroidTVRemote
        self._start_loop()
        DIR.mkdir(parents=True, exist_ok=True)

        async def go():
            r = AndroidTVRemote(CLIENT_NAME, str(CERT), str(KEY), ip, loop=self._loop)
            await r.async_generate_cert_if_missing()
            await asyncio.wait_for(r.async_start_pairing(), 8)
            return r
        try:
            r = self._run(go(), 10)
        except Exception as e:  # noqa: BLE001
            raise TVError(f"I couldn't start pairing with {name}: {str(e)[:100]}") from e
        self.pairing = {"remote": r, "ip": ip, "name": name, "id": tv_id, "at": time.time()}

    def finish_pairing(self, code: str) -> bool:
        p = self.pairing

        async def go():
            await asyncio.wait_for(p["remote"].async_finish_pairing(code), 8)
        try:
            self._run(go(), 10)
        except Exception as e:  # noqa: BLE001 - wrong code, or cancelled on the TV
            log.info("Pairing with %s failed: %s", p["name"], e)
            return False
        self.pairing = None
        return True

    @property
    def is_on(self) -> bool | None:
        return self._remote.is_on if self._remote is not None else None

    @property
    def app(self) -> str | None:
        return self._remote.current_app if self._remote is not None else None

    @property
    def volume(self) -> dict | None:
        return self._remote.volume_info if self._remote is not None else None


_link = _Link()


def pairing_pending() -> bool:
    p = getattr(_link, "pairing", None)
    return bool(p) and time.time() - p["at"] < PAIR_TTL_S


# ── helpers ──────────────────────────────────────────────────────────────

def _wait_for(pred, seconds: float, step: float = 0.25) -> bool:
    for _ in range(max(1, int(seconds / step))):
        if pred():
            return True
        _sleep(step)
    return bool(pred())


def _apps() -> dict[str, str]:
    return {**APPS, **{k.lower().strip(): v for k, v in (_cfg().apps or {}).items()}}


def _label(name: str) -> str:
    return _LABELS.get(name, name.title())


def _app_key(name: str) -> str:
    n = re.sub(r"\s+", " ", re.sub(r"\b(the|app|application)\b|[+!.]", " ", (name or "").lower())).strip()
    return ALIASES.get(n, n)


def resolve_app(name: str) -> tuple[str, str] | None:
    """Spoken name -> (label, package or link)."""
    n = _app_key(name)
    if not n:
        return None
    apps = _apps()
    if n in apps:
        return _label(n), apps[n]
    if re.fullmatch(r"[a-z]\w*(\.\w+)+", n) or re.match(r"[a-z][\w+.-]*://", n):
        return n, n
    return None


def app_label(package: str | None) -> str:
    if not package:
        return ""
    if package in LAUNCHERS:
        return "the home screen"
    for name, pkg in _apps().items():
        if pkg == package:
            return _label(name)
    return package.rsplit(".", 1)[-1]


def _volume_pct() -> int | None:
    v = _link.volume
    if not v or not v.get("max"):
        return None
    return round(v["level"] * 100 / v["max"])


def _wake_up() -> None:
    if _link.is_on is False:
        _link.key("WAKEUP")
        _wait_for(lambda: _link.is_on is True, 6)


def _find_video(query: str) -> dict | None:
    """First YouTube result for a search: {'id', 'title'} (yt-dlp, metadata only)."""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "noplaylist": True, "socket_timeout": 10}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch1:{query}", download=False)
    entries = [e for e in (info or {}).get("entries") or [] if e.get("id")]
    return {"id": entries[0]["id"], "title": entries[0].get("title") or query} if entries else None


def _plain_title(text: str) -> str:
    """"Watch War 2 | Netflix Official Site" -> "war 2"."""
    t = re.sub(r"\s*[|–—-]\s*netflix\b.*$", "", text or "", flags=re.I)
    t = re.sub(r"^\s*watch\s+", "", t, flags=re.I)
    return re.sub(r"[^\w]+", " ", t.lower()).strip()


def _netflix_title(title: str) -> tuple[str, str] | None:
    """(link, its name on Netflix) for a film or show, found with a web search. Only a page with that very name:
    the first hit for "War 2" is a World War II documentary."""
    from skills import research
    try:
        hits = research.search(f"{title} site:netflix.com/title", order=("tavily", "ddgs", "gemini"))
    except Exception as e:  # noqa: BLE001 - no search provider / offline
        log.info("Netflix title search failed: %s", e)
        return None
    want, no_the = _plain_title(title), lambda t: re.sub(r"^the ", "", t)
    found = [(m.group(1), _plain_title(s.get("title") or "")) for s in hits.get("sources") or []
             if (m := _NETFLIX_TITLE.search(s.get("url") or ""))]
    for same in (lambda t: t == want, lambda t: no_the(t) == no_the(want)):
        for number, name in found:
            if want and same(name):
                # Without source=30 Netflix opens but ignores the title (home-assistant.io, Android TV Remote)
                return f"https://www.netflix.com/title/{number}?source=30", name.title()
    log.info("No Netflix page called %r among %s", title, [n for _, n in found][:6])
    return None


def _play_netflix(title: str) -> ToolResult | None:
    """Open the title's own page in Netflix and press play. None: no such page, or the TV didn't open it."""
    hit = _netflix_title(title)
    if hit is None:
        return None
    link, name = hit
    was_open = _link.app == APPS["netflix"]
    res = _open(link, "Netflix", APPS["netflix"])
    if not (res.ok and res.data):
        return None
    _sleep(4 if was_open else 9)                 # a cold start takes a while; then Play is the selected button
    _link.key("DPAD_CENTER")
    _sleep(3)
    _link.key("MEDIA_PLAY")                      # in case it had started by itself and that press paused it
    return ToolResult(True, f"I opened {name} in Netflix and pressed play. I can't see from here whether it started.",
                      data={"url": link})


# ── actions ──────────────────────────────────────────────────────────────

def _power(action: str) -> ToolResult:
    before = _link.is_on
    if action == "on":
        if before is True:
            return ToolResult(True, "The TV is already on.")
        _link.key("WAKEUP")
        ok = _wait_for(lambda: _link.is_on is True, 6)
        if ok or _link.is_on is None:
            return ToolResult(True, "The TV is on." if ok else "I've sent the TV the power-on signal.")
        return ToolResult(False, "I sent the power-on signal, but the TV still says it's off.")
    if action == "off":
        if before is False:
            return ToolResult(True, "The TV is already off.")
        _link.key("POWER" if before else "SLEEP")
        ok = _wait_for(lambda: _link.is_on is False, 6)
        if ok or _link.is_on is None:
            return ToolResult(True, "The TV is off." if ok else "I've sent the TV the power-off signal.")
        return ToolResult(False, "I sent the power-off signal, but the TV still says it's on.")
    _link.key("POWER")
    _wait_for(lambda: _link.is_on is not before, 6)
    now = _link.is_on
    return ToolResult(True, "The TV is on." if now else "The TV is off." if now is False else "Pressed power.")


def _set_volume(target: float, undoable: bool = True) -> ToolResult:
    v = _link.volume
    if not v or not v.get("max"):
        return ToolResult(False, "The TV isn't reporting its volume (a soundbar may be handling the sound), so I "
                                 "can only step it: say TV volume up or down.")
    before = _volume_pct()
    target = max(0, min(100, int(round(float(target)))))
    want = round(target * v["max"] / 100)
    diff = want - v["level"]
    for _ in range(min(abs(diff), 100)):
        _link.key("VOLUME_UP" if diff > 0 else "VOLUME_DOWN")
        _sleep(0.06)
    _wait_for(lambda: (_link.volume or {}).get("level") == want, 2)
    now = _volume_pct()
    if undoable and before is not None and now != before:
        from core.agent.autonomy import record_undo
        record_undo(f"TV volume back to {before} percent", lambda: _set_volume(before, undoable=False))
    return ToolResult(True, f"TV volume is at {now} percent.", data={"volume": now})


def _step_volume(up: bool, amount) -> ToolResult:
    amount = abs(int(float(amount))) if amount not in (None, "") else 10
    now = _volume_pct()
    if now is not None:
        return _set_volume(now + (amount if up else -amount))
    for _ in range(max(1, min(amount // 2, 25))):      # level unknown: about 2 percent a press
        _link.key("VOLUME_UP" if up else "VOLUME_DOWN")
        _sleep(0.06)
    return ToolResult(True, f"Turned the TV {'up' if up else 'down'}.")


def _mute(want: bool) -> ToolResult:
    v = _link.volume
    if v and v.get("muted") is want:
        return ToolResult(True, f"The TV is already {'muted' if want else 'unmuted'}.")
    _link.key("VOLUME_MUTE")
    ok = _wait_for(lambda: (_link.volume or {}).get("muted") is want, 2)
    if v is None or ok:
        return ToolResult(True, "TV muted." if want else "TV unmuted.")
    return ToolResult(False, "I pressed mute but the TV didn't change.")


def _channel(value) -> ToolResult:
    digits = re.sub(r"\D", "", str(value if value is not None else ""))
    if not digits:
        return ToolResult(False, "Which channel number?")
    for d in digits:
        _link.key(f"KEYCODE_{d}")
        _sleep(0.15)
    return ToolResult(True, f"Sent channel {digits} to the TV.")


def _input(value) -> ToolResult:
    m = re.search(r"\d", str(value if value is not None else ""))
    if m and 1 <= int(m.group()) <= 4:
        _link.key(f"TV_INPUT_HDMI_{m.group()}")
        return ToolResult(True, f"Asked the TV to switch to HDMI {m.group()}. If it didn't, say 'TV input' "
                                "for the input menu.")
    _link.key("TV_INPUT")
    return ToolResult(True, "Opened the TV's input menu.")


# What opens an app where its package name doesn't (the user's TV answers "market://launch" with an error)
_APP_LINKS = {APPS["netflix"]: "netflix://"}

# Apps this TV won't open from a link but its Assistant did open: (TV address, package). Asked first next time.
_VIA_ASSISTANT: set[tuple[str | None, str]] = set()


def _open_by_voice(label: str, package: str) -> ToolResult:
    """Ask the TV's own Google Assistant to open the app, and check that it did."""
    try:
        changed, now = _ask(f"open {label}", package)
    except Exception as e:  # noqa: BLE001 - the voice session was refused or timed out
        log.warning("TV Assistant could not be asked to open %s: %s", label, e or type(e).__name__)
        changed, now = False, _link.app
    if changed:
        _VIA_ASSISTANT.add((host(), package))
        return ToolResult(True, f"{label} is open on the TV.", data={"app": package, "via": "assistant"})
    if now == PLAY_STORE:
        return ToolResult(False, f"{label} isn't installed on the TV, so the Play Store opened instead.")
    return ToolResult(False, f"The TV refused my request to open {label}, and asking its Google Assistant didn't work either"
                      + (f": it's still showing {app_label(now)}" if now else "")
                      + f". {label} may not be installed on it.")


def _open(target: str, label: str, expect: str) -> ToolResult:
    _wake_up()
    known_app = target == expect and target in _apps().values()
    if known_app and _link.app == expect:
        return ToolResult(True, f"{label} is open on the TV.", data={"app": expect})
    if known_app and _link.voice_ok and (host(), target) in _VIA_ASSISTANT:
        return _open_by_voice(label, target)
    _link.launch(_APP_LINKS.get(target, target))
    if _wait_for(lambda: _link.app == expect, 6):
        return ToolResult(True, f"{label} is open on the TV.", data={"app": expect})
    now = _link.app
    if now == PLAY_STORE and expect != PLAY_STORE:
        return ToolResult(False, f"{label} isn't installed on the TV, so the Play Store opened instead.")
    if now is None:
        return ToolResult(True, f"I've asked the TV to open {label}.")
    if known_app and _link.voice_ok:
        log.info("The TV didn't open %s from a link: asking its Assistant", label)
        return _open_by_voice(label, target)
    return ToolResult(False, f"I asked the TV to open {label}, but it's still showing {app_label(now)}.")


def _app(value) -> ToolResult:
    found = resolve_app(str(value or ""))
    if found is None:
        return ToolResult(False, f"I don't know the TV app '{value}'. Add it under tv.apps in config/jarvis.yaml "
                                 "with its Android package name.")
    label, target = found
    return _open(target, label, target)


def _youtube(value) -> ToolResult:
    q = str(value or "").strip()
    if not q:
        return _app("youtube")
    if re.match(r"https?://(www\.|m\.)?(youtube\.com|youtu\.be)/", q):
        link, title = q, "the video"
    else:
        try:
            hit = _find_video(q)
        except Exception as e:  # noqa: BLE001 - network / yt-dlp
            log.warning("YouTube search failed: %s", e)
            return ToolResult(False, "I couldn't search YouTube just now.")
        if hit is None:
            return ToolResult(False, f"I couldn't find '{q}' on YouTube.")
        link, title = f"https://www.youtube.com/watch?v={hit['id']}", hit["title"]
    res = _open(link, "YouTube", APPS["youtube"])
    if res.ok:
        said = f"Playing {title} on the TV." if res.data else f"I've sent {title} to the TV's YouTube app."
        return ToolResult(True, said, data={"title": title, "url": link})
    return res


def _ask(query: str, expect: str | None = None) -> tuple[bool, str | None]:
    """Say `query` to the TV's Assistant. Returns (screen changed, app now showing)."""
    before = _link.app
    _link.ask(query)
    changed = _wait_for(lambda: (_link.app == expect) if expect else (_link.app != before), 12)
    return changed, _link.app


def _watch(title, app=None) -> ToolResult:
    """'open Netflix and play Stranger Things': Netflix by the title's own page, the rest through the TV's own Assistant."""
    title = re.sub(r"\s+", " ", str(title or "")).strip(" .")
    key = _app_key(app or "")
    if not title:
        return _app(app) if key else ToolResult(False, "What should I play on the TV?")
    if key == "youtube":
        return _youtube(title)
    found = resolve_app(key) if key else None
    if key and found is None:
        return _app(key)
    label, pkg = found if found else ("", None)
    _wake_up()
    if key == "netflix":                         # its own page is quicker and surer than the TV's Assistant
        res = _play_netflix(title)
        if res is not None:
            return res
    if _link.voice_ok:
        changed, now = _ask(f"play {title} on {label}" if label else f"play {title}", pkg)
        if changed and now == PLAY_STORE and pkg != PLAY_STORE:
            return ToolResult(False, f"{label or 'That app'} isn't installed on the TV; the Play Store opened.")
        if changed:
            where = label or app_label(now) or "the TV"
            return ToolResult(True, f"I asked the TV's Google Assistant to play {title}, and {where} is now open.",
                              data={"app": now, "via": "assistant"})
        log.info("TV Assistant didn't open anything for %r", title)
    if not key and not _link.voice_ok:
        return _youtube(title)
    if found:
        res = _open(pkg, label, pkg)
        if not res.ok:
            return res
        why = "the TV doesn't take voice commands from me" if not _link.voice_ok else "the Assistant didn't find it"
        return ToolResult(False, f"{label} is open, but I couldn't pick {title} inside it: {why}. "
                                 f"Say 'type {title} on the TV' once its search box is open.")
    return ToolResult(False, f"I asked the TV's Google Assistant to play {title}, but nothing opened.")


def _ask_action(query) -> ToolResult:
    q = str(query or "").strip()
    if not q:
        return ToolResult(False, "What should I ask the TV?")
    if not _link.voice_ok:
        return ToolResult(False, "This TV doesn't accept voice commands from me, so I can't ask its Assistant.")
    _wake_up()
    changed, now = _ask(q)
    return ToolResult(True, f"I asked the TV's Google Assistant: {q}." + (
        f" It's showing {app_label(now)} now." if changed and now else ""), data={"app": now})


def tv_control(action: str, value: float | str | None = None, app: str | None = None) -> ToolResult:
    action = re.sub(r"[\s-]+", "_", str(action or "").lower().strip())
    action = _ACTION_ALIASES.get(action, action)
    if action not in ACTIONS:
        return ToolResult(False, f"Unknown TV action '{action}'. Use one of: {', '.join(ACTIONS)}.")
    try:
        _link.connect(wake=action in ("on", "toggle", "app", "youtube", "watch", "ask"))
        if action in ("on", "off", "toggle"):
            return _power(action)
        if action == "volume":
            if value in (None, ""):
                p = _volume_pct()
                return ToolResult(True, f"TV volume is at {p} percent." if p is not None
                                  else "The TV isn't reporting its volume.")
            return _set_volume(value)
        if action in ("volume_up", "volume_down"):
            return _step_volume(action == "volume_up", value)
        if action in ("mute", "unmute"):
            return _mute(action == "mute")
        if action == "channel":
            return _channel(value)
        if action == "input":
            return _input(value)
        if action == "app":
            return _app(value or app)
        if action == "watch":
            return _watch(value, app)
        if action == "youtube":
            return _youtube(value)
        if action == "ask":
            return _ask_action(value)
        if action == "type":
            if not str(value or "").strip():
                return ToolResult(False, "What should I type on the TV?")
            _link.text(str(value))
            return ToolResult(True, "Typed it on the TV.")
        _link.key(_KEYS[action])
        return ToolResult(True, _KEY_DONE.get(action, "Done") + " on the TV.")
    except TVError as e:
        return ToolResult(False, str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("TV %s failed", action)
        return ToolResult(False, f"TV error: {str(e)[:150]}")


def tv_status() -> ToolResult:
    try:
        _link.connect(wake=False)
    except TVError as e:
        if configured() and "isn't answering" in str(e):
            return ToolResult(True, "The TV isn't answering on the WiFi, so it's probably fully switched off.",
                              data={"on": None})
        return ToolResult(False, str(e))
    on, app, vol = _link.is_on, _link.app, _link.volume
    if on is False:
        return ToolResult(True, "The TV is on standby (off).", data={"on": False})
    parts = ["The TV is on"]
    if app:
        parts.append(f"showing {app_label(app)}")
    p = _volume_pct()
    if p is not None:
        parts.append(f"volume {p} percent" + (", muted" if vol and vol.get("muted") else ""))
    return ToolResult(True, ", ".join(parts) + ".", data={"on": on, "app": app, "volume": p})


def tv_pair(code: str = "") -> ToolResult:
    """Pair with a TV on this WiFi: without a code, start (the TV shows one); with the code, finish."""
    if not _cfg().enabled:
        return ToolResult(False, "TV control is turned off (tv.enabled in config/jarvis.yaml).")
    try:
        if code and pairing_pending():
            c = spoken_code(code) or (code.strip().upper() if re.fullmatch(r"[0-9a-fA-F]{6}", code.strip()) else None)
            if not c:
                return ToolResult(False, "I didn't catch the code. Say each character, like 4 A 7 B 2 C.")
            p = _link.pairing
            if not _link.finish_pairing(c):
                _link.start_pairing(p["ip"], p["name"], p["id"])
                return ToolResult(False, "That code didn't match. The TV is showing a new code now: read it to me.")
            remember_tv(p["id"], make_current=True, host=p["ip"], name=p["name"], paired_at=time.strftime("%Y-%m-%d"))
            _found["tvs"] = [{**t, "paired": t["paired"] or t["id"] == p["id"]} for t in _found["tvs"]]
            try:
                _link.connect()
            except TVError as e:
                log.info("Paired but not connected yet: %s", e)
            return ToolResult(True, f"Paired with {p['name']}. I can control it now: try 'TV pe YouTube kholo'.")
        # A recent search is reused only if it found a TV: an empty one is searched again, since the TV may
        # have just been switched on or missed (24 Dec: a search at startup found none, "pair the TV" right
        # after reused it and said there was no TV while it was on the WiFi).
        recent = _found["tvs"] and _found["net"] == _network() and time.time() - _found["at"] < 300
        tvs = _found["tvs"] if recent else discover()
        if not tvs:
            return ToolResult(False, "I can't find a Google TV on this WiFi. Is it switched on, and on the same "
                                     "WiFi as this PC?")
        target = next((t for t in tvs if not t["paired"]), None)
        if target is None:
            t = tvs[0]
            remember_tv(t["id"], make_current=True, host=t["ip"])
            return ToolResult(True, f"I'm already paired with {t['name']}. It's ready.")
        _link.start_pairing(target["ip"], target["name"], target["id"])
        return ToolResult(True, f"{target['name']} is showing a six-character code. Read it out to me.",
                          data={"awaiting_code": True})
    except TVError as e:
        return ToolResult(False, str(e))


# ── voice commands without the language model ────────────────────────────

_TV = r"(?:tv|t\.v\.?|television|telly)"
_TV_RE = re.compile(rf"\b{_TV}(?!\w)")
_NEG = re.compile(r"\b(don'?t|do not|not|never|mat|nahi|nahin|na karo)\b")
_PC_WORDS = re.compile(r"\b(pc|laptop|computer|browser|chrome|edge|firefox|desktop|my screen|this screen|monitor)\b")
_ON_TV = rf"(?:on|in|pe|par|per|mein|me)\s+(?:the\s+|my\s+|our\s+)?(?:living\s*room\s+|hall\s+|drawing\s*room\s+)?{_TV}"
_PLAY_VERB = r"(?:play|put on|chala(?:o| do)|laga(?:o| do)|baja(?:o| do))"
_PLAY_ON_TV = re.compile(rf"^{_PLAY_VERB}\s+(?P<q>.+?)\s+{_ON_TV}(?:\s+(?:on|pe|par)\s+youtube)?$")
_TV_PE_PLAY = re.compile(rf"^(?:the\s+)?{_TV}\s+(?:pe|par|per|on)\s+(?P<q>.+?)\s+{_PLAY_VERB}(?:\s+(?:karo|kar do))?$")
_OPEN = re.compile(r"\b(open|launch|start|kholo|khol do|chalao|chala do|lagao|laga do|chalu karo|switch to|go to|put on)\b")
_UP = re.compile(r"\b(up|increase|raise|badhao|badha do|badhaao|louder|zyada|tez|high)\b")
_DOWN = re.compile(r"\b(down|decrease|lower|reduce|kam|kum|ghatao|ghata do|dheere|dheema|quieter|softer|low)\b")
_POWER_ON = re.compile(rf"\b(turn|switch|power) on\b|\bon( karo| kar do| kardo| kro)?$|\b(chalu|chaalu|start|jala|jalao|"
                       rf"wake( up)?)\b|^(the )?{_TV} (kholo|khol do)$")
_POWER_OFF = re.compile(r"\b(off|band|bandh|shut ?down|shut|sleep|standby|bujha|bujhao)\b")
_PAIR = re.compile(rf"\b(pair|connect|link)\b(\s+(with|to|up))?(\s+(the|my|this|our))?\s+{_TV}\b|"
                   rf"\b{_TV}\b.*\b(pair|connect)\b|^(find|search for|look for|scan for) (the |a |my )?{_TV}")
_ASK = re.compile(rf"^(?:ask|tell) (?:the |my )?{_TV}(?: to| for)? (?P<q>.+)$")
_WATCH_VERB = r"(?:play|watch|stream|start|put on|show|chala(?:o| do)|laga(?:o| do)|dikha(?:o| do))"
_TAIL_TV = rf"(?:\s+{_ON_TV})?"


def _app_names_rx() -> str:
    names = sorted(set(_apps()) | set(ALIASES), key=len, reverse=True)
    return "(?P<app>" + "|".join(re.escape(n) for n in names) + ")"


def _say_app(text: str) -> str | None:
    m = re.search(rf"\b{_app_names_rx()}\b", text)
    return ALIASES.get(m.group("app"), m.group("app")) if m else None


def _watch_step(c: str) -> dict | None:
    """'open netflix and play stranger things', 'play panchayat on prime video', 'netflix pe squid game lagao'."""
    apps = _app_names_rx()
    for rx in (rf"^(?:open|launch|start|kholo)\s+{apps}{_TAIL_TV}\s+(?:and|then|and then|aur|phir|fir)\s+"
               rf"{_WATCH_VERB}\s+(?P<q>.+?){_TAIL_TV}$",
               rf"^{_WATCH_VERB}\s+(?P<q>.+?)\s+(?:on|in)\s+{apps}{_TAIL_TV}$",
               rf"^(?:(?:the )?{_TV}\s+(?:pe|par|per)\s+)?{apps}\s+(?:pe|par|per|mein|me)\s+(?P<q>.+?)\s+"
               rf"{_WATCH_VERB}(?:\s+(?:karo|kar do))?$"):
        m = re.match(rx, c)
        if m:
            app = ALIASES.get(m.group("app"), m.group("app"))
            q = re.sub(r"^(the movie|the film|the show|the series|movie|film|show|series)\s+", "", m.group("q"))
            if app == "youtube":
                return {"tool": "tv_control", "args": {"action": "youtube", "value": q}}
            return {"tool": "tv_control", "args": {"action": "watch", "value": q, "app": app}}
    return None


def parse_command(c: str) -> dict | None:
    """'turn off the tv', 'tv pe youtube kholo', 'open netflix and play stranger things', 'tv volume 20',
    'pair the tv' -> a tv_control / tv_status / tv_pair step. Sentences that don't name the TV qualify only
    for streaming apps (Netflix, Prime Video...) while a paired TV is on this WiFi, and pairing codes."""
    c = re.sub(r"\s+", " ", (c or "").lower()).strip(" .!?")
    if not _cfg().enabled or not c:
        return None
    if pairing_pending():
        code = spoken_code(c)
        if code:
            return {"tool": "tv_pair", "args": {"code": code}}
    if _PAIR.search(c) and not _NEG.search(c):
        return {"tool": "tv_pair", "args": {}}
    names_tv = bool(_TV_RE.search(c))
    if _NEG.search(c):
        return None
    if not names_tv:
        if not (_cfg().streaming_on_tv and present()) or _PC_WORDS.search(c):
            return None
        step = _watch_step(c)
        if step and step["args"].get("app") in STREAMING:
            return step
        app = _say_app(c)
        if app in STREAMING and _OPEN.search(c) and len(c.split()) <= 6:
            return {"tool": "tv_control", "args": {"action": "app", "value": app}}
        return None
    if not configured():
        from skills import home
        if home.configured() and not pairing_pending():
            return None            # no direct TV yet: a TV in Home Assistant may still answer
    step = lambda action, value=None: {"tool": "tv_control", "args": {"action": action, **(  # noqa: E731
        {"value": value} if value is not None else {})}}
    num = re.search(r"\b(\d{1,4})\b", c)
    n = int(num.group(1)) if num else None

    if re.search(rf"^(is|are|kya)\b|\b(status|what'?s (on|playing)|kya chal raha)\b", c):
        return {"tool": "tv_status", "args": {}}
    m = _ASK.match(c)
    if m:
        return step("ask", m.group("q"))
    watch = _watch_step(c)
    if watch:
        return watch
    m = _PLAY_ON_TV.match(c) or _TV_PE_PLAY.match(c)
    if m:
        q = re.sub(r"\s*\b(on|pe|par)\s+youtube$|^youtube\s+(pe|par|on)\s+|^(the|some)\s+", "", m.group("q")).strip()
        bare = re.sub(r"\s+app$", "", q)
        if ALIASES.get(bare, bare) in _apps():          # "tv pe netflix lagao": the app, not a search
            return step("app", ALIASES.get(bare, bare))
        return step("youtube", q) if q else None
    app = _say_app(c)
    if app and _OPEN.search(c):
        return step("app", app)
    if re.search(r"\bunmute\b", c):
        return step("unmute")
    if re.search(r"\b(mute|chup)\b", c):
        return step("mute")
    if re.search(r"\b(volume|awaaz|awaz|aawaz|aavaz|sound)\b|\b(louder|quieter|softer)\b", c):
        if n is not None and (re.search(r"\bto\s+\d", c) or not (_UP.search(c) or _DOWN.search(c))):
            return step("volume", n)
        if _UP.search(c):
            return step("volume_up", n)
        if _DOWN.search(c):
            return step("volume_down", n)
        return None
    if re.search(r"\bchannel\b", c):
        if re.search(r"\b(up|next|agla)\b", c):
            return step("channel_up")
        if re.search(r"\b(down|previous|prev|pichla|last)\b", c):
            return step("channel_down")
        return step("channel", n) if n is not None else None
    hdmi = re.search(r"\bhdmi\s*(\d)\b", c)
    if hdmi:
        return step("input", int(hdmi.group(1)))
    if re.search(r"\b(input|source)\b", c):
        return step("input")
    for action, rx in (("pause", r"\b(pause|ruko|roko|rok do)\b"), ("play", r"\b(resume|unpause)\b"),
                       ("stop", r"\bstop\b"), ("forward", r"\b(fast ?forward|forward|aage karo)\b"),
                       ("rewind", r"\b(rewind)\b"), ("home", r"\b(home screen|go home)\b")):
        if re.search(rx, c):
            return step(action)
    if _POWER_OFF.search(c):
        return step("off")
    if _POWER_ON.search(c):
        return step("on")
    if re.search(r"\btoggle\b", c):
        return step("toggle")
    return None


# ── setup from a terminal: python -m skills.tv --pair ────────────────────

def _cli() -> None:
    import argparse
    import sys
    p = argparse.ArgumentParser(description="Jarvis: the Google TV on this WiFi")
    p.add_argument("--pair", action="store_true", help="find a TV on this WiFi and pair with it")
    p.add_argument("--find", action="store_true", help="list Google / Android TVs on this WiFi")
    a = p.parse_args()
    logging.basicConfig(level=logging.WARNING)
    if a.find or a.pair:
        print("Looking for TVs on this WiFi ...")
        tvs = discover()
        for i, t in enumerate(tvs, 1):
            print(f"  {i}. {t['ip']}  {t['name']}{'  (paired)' if t['paired'] else ''}")
        if not tvs:
            sys.exit("No Google TV found. Is the TV on and on the same WiFi as this PC?")
        if a.find:
            return
        res = tv_pair()
        print(res.message)
        while pairing_pending():
            res = tv_pair(input("Code: "))
            print(res.message)
            if res.ok:
                break
        return
    if not configured():
        sys.exit("Not paired yet: venv\\Scripts\\python -m skills.tv --pair  (or say 'pair the TV' to Jarvis)")
    print(tv_status().message)


if __name__ == "__main__":
    _cli()
