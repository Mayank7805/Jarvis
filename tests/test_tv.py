"""The Google TV on this WiFi (skills/tv.py) against a fake TV: voice parsing, actions, honest reports,
discovery, pairing by voice, playing a title on Netflix, wiring."""

import pytest

from skills import tv

YT = tv.APPS["youtube"]
NETFLIX = tv.APPS["netflix"]
LAUNCHER = "com.google.android.apps.tv.launcherx"


class FakeLink:
    """Stands in for the network link: keys change the fake TV's state like a real one would."""

    def __init__(self, is_on=True, volume=None, app=LAUNCHER, installed=(YT, NETFLIX)):
        self.is_on, self.volume, self.app = is_on, volume, app
        self.installed = set(installed)
        self.keys, self.launched, self.texts, self.wakes, self.asked = [], [], [], [], []
        self.error = None
        self.voice_ok = True
        self.assistant_opens = None          # what the TV's Assistant opens for a request (None: nothing)
        self.connected = True
        self.pairing = None
        self.good_code = "4A7B2C"
        self.pair_starts = []

    def ask(self, text):
        self.asked.append(text)
        if self.assistant_opens:
            self.app = self.assistant_opens

    def start_pairing(self, ip, name, tv_id):
        self.pair_starts.append(ip)
        self.pairing = {"ip": ip, "name": name, "id": tv_id, "at": __import__("time").time()}

    def finish_pairing(self, code):
        if code != self.good_code:
            return False
        self.pairing = None
        return True

    def connect(self, wake=False):
        self.wakes.append(wake)
        if self.error:
            raise tv.TVError(self.error)

    def key(self, code):
        self.keys.append(code)
        if code == "WAKEUP":
            self.is_on = True
        elif code == "SLEEP":
            self.is_on = False
        elif code == "POWER":
            self.is_on = not self.is_on
        elif code in ("VOLUME_UP", "VOLUME_DOWN") and self.volume:
            step = 1 if code == "VOLUME_UP" else -1
            self.volume = {**self.volume, "level": max(0, min(self.volume["max"], self.volume["level"] + step))}
        elif code == "VOLUME_MUTE" and self.volume:
            self.volume = {**self.volume, "muted": not self.volume["muted"]}

    def launch(self, link):
        self.launched.append(link)
        pkg = YT if "youtube.com" in link else NETFLIX if link == "netflix://" else link
        self.app = pkg if pkg in self.installed else tv.PLAY_STORE

    def text(self, t):
        self.texts.append(t)


@pytest.fixture
def fake(monkeypatch):
    link = FakeLink(volume={"level": 10, "max": 100, "muted": False})
    monkeypatch.setattr(tv, "_link", link)
    monkeypatch.setattr(tv, "_sleep", lambda s: None)
    monkeypatch.setattr(tv, "configured", lambda: True)
    return link


# ── voice commands without the language model ──

@pytest.mark.parametrize("said, action, value", [
    ("turn off the tv", "off", None),
    ("switch on the tv", "on", None),
    ("turn the tv on", "on", None),
    ("tv band karo", "off", None),
    ("tv chalu karo", "on", None),
    ("tv on kar do", "on", None),
    ("put the tv to sleep", "off", None),
    ("set the tv volume to 20", "volume", 20),
    ("tv volume 35", "volume", 35),
    ("tv ki awaaz kam karo", "volume_down", None),
    ("increase the tv volume by 15", "volume_up", 15),
    ("mute the tv", "mute", None),
    ("unmute the tv", "unmute", None),
    ("tv pe youtube kholo", "app", "youtube"),
    ("open netflix on the tv", "app", "netflix"),
    ("tv par hotstar lagao", "app", "hotstar"),
    ("open amazon prime on tv", "app", "prime video"),
    ("play arijit singh songs on the tv", "youtube", "arijit singh songs"),
    ("play lofi beats on youtube on the tv", "youtube", "lofi beats"),
    ("tv pe kishore kumar ke gaane chalao", "youtube", "kishore kumar ke gaane"),
    ("switch the tv to hdmi 2", "input", 2),
    ("change the tv input", "input", None),
    ("tv channel 105", "channel", 105),
    ("next channel on the tv", "channel_up", None),
    ("pause the tv", "pause", None),
    ("resume the tv", "play", None),
    ("go home on the tv", "home", None),
])
def test_voice_commands(fake, said, action, value):
    step = tv.parse_command(said)
    assert step == {"tool": "tv_control", "args": {"action": action, **({"value": value} if value is not None else {})}}


@pytest.mark.parametrize("said", ["is the tv on", "what's playing on the tv"])
def test_status_questions(fake, said):
    assert tv.parse_command(said) == {"tool": "tv_status", "args": {}}


@pytest.mark.parametrize("said", ["don't turn off the tv", "tv mat band karo", "turn off the lights",
                                  "open youtube", "set volume to 20", "what is a tv tuner made of really"])
def test_not_a_tv_command(fake, said):
    assert tv.parse_command(said) is None


def test_planner_sends_tv_commands_to_the_tv_not_the_pc(fake):
    from core.agent.planner import parse_local
    assert parse_local("turn off the tv") == [{"tool": "tv_control", "args": {"action": "off"}}]
    # the clause after a TV step is about the TV ("volume 20", not the PC's volume)
    assert parse_local("tv pe youtube kholo aur volume 20 karo") == [
        {"tool": "tv_control", "args": {"action": "app", "value": "youtube"}},
        {"tool": "tv_control", "args": {"action": "volume", "value": 20}}]
    assert parse_local("set volume to 20")[0]["tool"] == "set_volume"        # the PC, as before


def test_tv_commands_run_instantly_without_the_model(fake):
    from llm.router import _is_simple_command
    steps = [{"tool": "tv_control", "args": {"action": "youtube", "value": "arijit singh songs"}}]
    assert _is_simple_command(steps, "play arijit singh songs on youtube on the living room tv")


# ── actions against the fake TV ──

def test_power_on_from_standby_wakes_and_confirms(fake):
    fake.is_on = False
    res = tv.tv_control("on")
    assert res.ok and res.message == "The TV is on." and fake.keys == ["WAKEUP"] and fake.wakes == [True]


def test_power_is_idempotent(fake):
    assert tv.tv_control("on").message == "The TV is already on." and fake.keys == []
    assert tv.tv_control("off").message == "The TV is off." and fake.keys == ["POWER"]
    assert tv.tv_control("off").message == "The TV is already off." and fake.keys == ["POWER"]


def test_power_that_does_not_take_is_reported_honestly(fake):
    fake.is_on = False
    fake.key = lambda code: fake.keys.append(code)          # the TV ignores the key
    res = tv.tv_control("on")
    assert not res.ok and "still says it's off" in res.message


def test_volume_is_set_exactly_and_can_be_undone(fake):
    from core.agent import autonomy
    journal = []
    autonomy.capture(journal)
    try:
        res = tv.tv_control("volume", 30)
    finally:
        autonomy.capture(None)
    assert res.ok and res.message == "TV volume is at 30 percent."
    assert fake.keys == ["VOLUME_UP"] * 20
    assert [e.what for e in journal] == ["TV volume back to 10 percent"]
    autonomy.rollback(journal)
    assert fake.volume["level"] == 10


def test_volume_scale_other_than_100(fake):
    fake.volume = {"level": 5, "max": 15, "muted": False}       # 33 percent
    assert tv.tv_control("volume_up").message == "TV volume is at 40 percent."   # 43% -> nearest step is 6/15


def test_volume_unknown_steps_instead_of_claiming_a_level(fake):
    fake.volume = None
    assert not tv.tv_control("volume", 30).ok
    res = tv.tv_control("volume_down")
    assert res.ok and res.message == "Turned the TV down." and set(fake.keys) == {"VOLUME_DOWN"}


def test_mute_is_idempotent(fake):
    assert tv.tv_control("mute").message == "TV muted."
    assert tv.tv_control("mute").message == "The TV is already muted." and fake.keys == ["VOLUME_MUTE"]


def test_open_app_wakes_the_tv_and_checks_the_screen(fake):
    fake.is_on = False
    res = tv.tv_control("app", "YouTube")
    assert res.ok and res.message == "YouTube is open on the TV."
    assert fake.keys == ["WAKEUP"] and fake.launched == [YT]


def _refusing(fake):
    """The user's TV on 31 Dec: it answers every app link with an error and stays where it is."""
    fake.launch = fake.launched.append
    fake.app = YT
    tv._VIA_ASSISTANT.clear()


def test_a_refused_app_link_goes_to_the_tvs_assistant(fake):
    _refusing(fake)
    fake.assistant_opens = NETFLIX
    res = tv.tv_control("app", "netflix")
    assert res.ok and res.message == "Netflix is open on the TV." and fake.asked == ["open Netflix"]
    fake.app = LAUNCHER                                # next time: straight to the Assistant, no waiting for the link
    assert tv.tv_control("app", "netflix").ok and fake.launched == ["netflix://"] and len(fake.asked) == 2


@pytest.mark.parametrize("why", ["nothing opens", "wrong app", "voice error"])
def test_when_the_assistant_fails_too_it_says_so(fake, why):
    _refusing(fake)
    if why == "wrong app":
        fake.assistant_opens = tv.APPS["prime video"]
    if why == "voice error":
        def broken(text):
            raise TimeoutError
        fake.ask = broken
    res = tv.tv_control("app", "netflix")
    assert not res.ok and "refused" in res.message and "Assistant" in res.message and "may not be installed" in res.message
    assert not tv._VIA_ASSISTANT


def test_without_voice_a_refused_link_is_just_reported(fake):
    _refusing(fake)
    fake.voice_ok = False
    res = tv.tv_control("app", "netflix")
    assert not res.ok and "still showing YouTube" in res.message and fake.asked == []


def test_an_app_already_open_is_left_alone(fake):
    fake.app = NETFLIX
    assert tv.tv_control("app", "netflix").ok and fake.launched == fake.asked == []


def _router(turns, results):
    from core.agent.registry import ToolResult
    from core.session import Session
    from tests.test_agent_loop import make
    r, g, _ = make(turns)
    calls = []
    from core.agent.registry import Tool
    r.registry.register(Tool("tv_control", "TV", {"type": "object", "properties": {}}, lambda **a: calls.append(a) or ToolResult(*results)))
    r.gemini_planner = r.executor.planner = None
    return r, Session(), calls


FAILED = (False, "The TV refused my request to open Netflix. Netflix may not be installed on it.")


@pytest.mark.parametrize("question", ["Why can't you open the Netflix on the TV?", "why didn't it work", "why not",
                                      "how come you couldn't open netflix", "netflix kyun nahi khula"])
def test_why_not_is_answered_not_tried_again(fake, question):
    from llm.router import collect
    r, s, calls = _router([], FAILED)
    r.localize = lambda text, lang: text
    collect(r.handle("open netflix on the tv", s))
    n = len(calls)
    reply = collect(r.handle(question, s))
    assert "When I tried" in reply and "may not be installed" in reply and len(calls) == n and r.last_route == "explain"


def test_why_not_about_something_else_goes_to_the_model(fake):
    from llm.router import collect
    r, s, calls = _router([[("text", "It needs an internet connection.")]], FAILED)
    assert "internet" in collect(r.handle("why can't you open prime video on the tv", s)) and calls == []
    r, s, calls = _router([[("text", "Because of its angle to the sun.")]], FAILED)
    collect(r.handle("open netflix on the tv", s))
    assert "sun" in collect(r.handle("why isn't the moon visible today", s))


@pytest.mark.parametrize("said", ["open netflix on the tv", "open netflix on the tv again"])
def test_commands_still_run(fake, said):
    from llm.router import collect
    r, s, calls = _router([], (True, "Netflix is open on the TV."))
    collect(r.handle(said, s))
    assert calls == [{"action": "app", "value": "netflix"}]


def test_a_suggestion_is_not_a_why_question():
    from llm.router import _WHY_NOT
    assert not _WHY_NOT.search("why don't you open netflix on the tv") and not _WHY_NOT.search("why is the sky blue")


def test_a_replan_that_is_the_same_call_is_not_run_again():
    from core.agent.executor import _same_call
    a = {"tool": "tv_control", "args": {"action": "app", "value": "netflix"}}
    assert _same_call({"tool": "tv_control", "args": {"action": "app", "app": "Netflix"}}, a)
    assert not _same_call({"tool": "tv_control", "args": {"action": "app", "value": "youtube"}}, a)


def test_app_not_installed_says_so(fake):
    res = tv.tv_control("app", "hotstar")
    assert not res.ok and "isn't installed" in res.message


def test_unknown_app_and_config_apps(fake):
    from core.config import get_config
    assert not tv.tv_control("app", "my weird app").ok
    get_config().tv.apps = {"jiocinema": "com.example.cinema"}
    fake.installed.add("com.example.cinema")
    assert tv.tv_control("app", "JioCinema").ok and fake.launched[-1] == "com.example.cinema"


def test_youtube_finds_and_plays_the_video(fake, monkeypatch):
    monkeypatch.setattr(tv, "_find_video", lambda q: {"id": "abc123", "title": "Lofi Beats"})
    res = tv.tv_control("youtube", "lofi beats")
    assert res.ok and res.message == "Playing Lofi Beats on the TV."
    assert fake.launched == ["https://www.youtube.com/watch?v=abc123"]


def test_youtube_nothing_found(fake, monkeypatch):
    monkeypatch.setattr(tv, "_find_video", lambda q: None)
    assert not tv.tv_control("youtube", "zzzz").ok and fake.launched == []


def test_channel_input_keys_and_text(fake):
    tv.tv_control("channel", 105)
    assert fake.keys == ["KEYCODE_1", "KEYCODE_0", "KEYCODE_5"]
    fake.keys.clear()
    assert "HDMI 2" in tv.tv_control("input", "hdmi 2").message and fake.keys == ["TV_INPUT_HDMI_2"]
    assert tv.tv_control("pause").message == "Paused on the TV." and fake.keys[-1] == "MEDIA_PAUSE"
    tv.tv_control("type", "interstellar")
    assert fake.texts == ["interstellar"]


def test_every_key_exists_in_the_protocol():
    from androidtvremote2.remotemessage_pb2 import RemoteKeyCode
    names = set(tv._KEYS.values()) | {"WAKEUP", "SLEEP", "VOLUME_UP", "VOLUME_DOWN", "VOLUME_MUTE", "TV_INPUT",
                                      "TV_INPUT_HDMI_1", "TV_INPUT_HDMI_4", "0", "9"}
    for n in names:
        RemoteKeyCode.Value("KEYCODE_" + n.removeprefix("KEYCODE_"))


def test_unknown_action_and_errors_are_spoken_plainly(fake):
    assert not tv.tv_control("explode").ok
    fake.error = "The TV isn't paired with me yet."
    res = tv.tv_control("off")
    assert not res.ok and res.message == "The TV isn't paired with me yet."


def test_status(fake):
    fake.app = YT
    assert tv.tv_status().message == "The TV is on, showing YouTube, volume 10 percent."
    fake.is_on = False
    assert tv.tv_status().message == "The TV is on standby (off)."


def test_not_paired_link_says_how_to_pair(monkeypatch, tmp_path):
    monkeypatch.setattr(tv, "CERT", tmp_path / "none.pem")
    monkeypatch.setattr(tv, "STORE", tmp_path / "tvs.json")
    with pytest.raises(tv.TVError, match="say 'pair the TV'"):
        tv._Link().connect()


def test_magic_packet():
    pkt = tv.magic_packet("AA:BB:CC:DD:EE:FF")
    assert len(pkt) == 102 and pkt[:6] == b"\xff" * 6 and pkt[6:12] == bytes.fromhex("aabbccddeeff")
    with pytest.raises(ValueError):
        tv.magic_packet("nope")


# ── wiring ──

def test_registered_tools_and_schemas():
    from core.agent.tools import build_registry
    r = build_registry()
    assert r.validate("tv_control", {"action": "volume", "value": 20}) is None
    assert r.validate("tv_control", {"action": "youtube", "value": "lofi"}) is None
    assert r.validate("tv_control", {"action": "explode"}) is not None
    assert r.validate("tv_status", {}) is None


def test_tv_tools_are_offered_for_tv_requests():
    from core.agent.toolsets import select_groups
    assert "tv" in select_groups("put some cartoons on the tv for the kids")
    assert "tv" in select_groups("is netflix working")
    assert "tv" not in select_groups("open notepad")


def test_tv_status_is_read_only_and_control_acts():
    from core.agent import autonomy
    from core.agent.tools import build_registry
    r = build_registry()
    assert autonomy.tier_of(r, "tv_status", {}) == 0
    assert autonomy.tier_of(r, "tv_control", {"action": "off"}) == 1


def test_mac_for_wake_on_lan_comes_from_the_arp_table(monkeypatch):
    import subprocess

    class Out:
        stdout = ("\nInterface: 192.168.1.5 --- 0x10\n  Internet Address      Physical Address      Type\n"
                  "  192.168.1.21          02-00-00-12-34-56     dynamic\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Out())
    assert tv.arp_mac("192.168.1.21") == "02:00:00:12:34:56"
    assert tv.arp_mac("192.168.1.99") is None


# ── "open Netflix and play ..." ──

@pytest.mark.parametrize("said, value, app", [
    ("open netflix on the tv and play stranger things", "stranger things", "netflix"),
    ("play panchayat on prime video on the tv", "panchayat", "prime video"),
    ("tv pe netflix pe squid game lagao", "squid game", "netflix"),
    ("open netflix and play tom and jerry on the tv", "tom and jerry", "netflix"),
    ("watch the movie inception on netflix on the tv", "inception", "netflix"),
])
def test_watch_commands(fake, said, value, app):
    assert tv.parse_command(said) == {"tool": "tv_control", "args": {"action": "watch", "value": value, "app": app}}


def test_streaming_apps_go_to_the_tv_when_one_is_here(fake, monkeypatch):
    from core.agent.planner import parse_local
    monkeypatch.setattr(tv, "present", lambda: True)
    assert parse_local("open netflix and play stranger things") == [
        {"tool": "tv_control", "args": {"action": "watch", "value": "stranger things", "app": "netflix"}}]
    assert parse_local("open netflix") == [{"tool": "tv_control", "args": {"action": "app", "value": "netflix"}}]
    assert parse_local("netflix pe money heist lagao")[0]["args"]["action"] == "watch"
    # ...but not when the user names the PC, and YouTube stays on the PC unless the TV is named
    assert tv.parse_command("open netflix in chrome") is None
    assert tv.parse_command("open youtube") is None
    monkeypatch.setattr(tv, "present", lambda: False)
    assert tv.parse_command("open netflix and play stranger things") is None


def test_watch_on_another_app_asks_the_tvs_assistant_and_checks_the_screen(fake):
    fake.assistant_opens = tv.APPS["prime video"]
    res = tv.tv_control("watch", "Panchayat", app="prime video")
    assert fake.asked == ["play Panchayat on Prime Video"]
    assert res.ok and res.message == "I asked the TV's Google Assistant to play Panchayat, and Prime Video is now open."


WAR2 = ("https://www.netflix.com/title/81937035?source=30", "War 2")


def test_a_netflix_title_opens_its_own_page_and_presses_play(fake, monkeypatch):
    monkeypatch.setattr(tv, "_netflix_title", lambda t: WAR2)
    fake.launch = lambda link: (fake.launched.append(link), setattr(fake, "app", NETFLIX))
    res = tv.tv_control("watch", "war 2", app="netflix")
    assert fake.launched == [WAR2[0]] and fake.keys == ["DPAD_CENTER", "MEDIA_PLAY"] and fake.asked == []
    assert res.ok and res.message.startswith("I opened War 2 in Netflix and pressed play.") and "can't see" in res.message


def test_no_such_page_on_netflix_goes_to_the_assistant(fake, monkeypatch):
    monkeypatch.setattr(tv, "_netflix_title", lambda t: None)
    res = tv.tv_control("watch", "some rare film", app="netflix")
    assert fake.asked == ["play some rare film on Netflix"] and not fake.keys
    assert not res.ok and "couldn't pick some rare film" in res.message


def test_plain_netflix_opens_by_its_own_link(fake):
    tv._VIA_ASSISTANT.clear()
    fake.app = YT
    fake.launch = lambda link: (fake.launched.append(link), setattr(fake, "app", NETFLIX if link == "netflix://" else fake.app))
    assert tv.tv_control("app", "netflix").ok and fake.launched == ["netflix://"] and fake.asked == []


def test_watch_that_cannot_pick_the_title_says_so(fake, monkeypatch):
    fake.voice_ok = False
    fake.installed.add(tv.APPS["prime video"])
    res = tv.tv_control("watch", "panchayat", app="prime video")
    assert not res.ok and "Prime Video is open, but I couldn't pick panchayat" in res.message


def test_watch_on_youtube_plays_the_video(fake, monkeypatch):
    monkeypatch.setattr(tv, "_find_video", lambda q: {"id": "x1", "title": "Lofi"})
    assert tv.tv_control("watch", "lofi", app="youtube").message == "Playing Lofi on the TV."


@pytest.mark.parametrize("asked,number", [("War 2", "81937035"), ("war 2", "81937035"), ("king", "70098942"),
                                          ("World War II: From the Frontlines", "81303911"), ("Frontlines", None)])
def test_the_netflix_page_must_have_that_name(monkeypatch, asked, number):
    from skills import research                      # real search results of 31 Dec
    hits = [("Watch World War II: From the Frontlines | Netflix Official Site", "81303911"), ("Watch War 2 | Netflix", "81937035"),
            ("Watch The King | Netflix", "80166191"), ("Watch King | Netflix", "70098942")]
    monkeypatch.setattr(research, "search", lambda q, order=None: {"sources": [
        {"title": "Some blog", "url": "https://example.com"},
        *({"title": t, "url": f"https://www.netflix.com/in/title/{n}"} for t, n in hits)]})
    got = tv._netflix_title(asked)
    assert got is None if number is None else got[0] == f"https://www.netflix.com/title/{number}?source=30"


def test_no_search_means_no_netflix_page(monkeypatch):
    from skills import research

    def down(*a, **k):
        raise RuntimeError("offline")
    monkeypatch.setattr(research, "search", down)
    assert tv._netflix_title("War 2") is None


def test_ask_the_tv(fake):
    assert tv.parse_command("ask the tv to turn on subtitles") == {
        "tool": "tv_control", "args": {"action": "ask", "value": "turn on subtitles"}}
    assert tv.tv_control("ask", "turn on subtitles").ok and fake.asked == ["turn on subtitles"]
    fake.voice_ok = False
    assert not tv.tv_control("ask", "turn on subtitles").ok


def test_speech_for_the_assistant_is_8khz_16bit_pcm():
    pcm = tv.speech_pcm("play stranger things on netflix")
    assert len(pcm) % 2 == 0 and 1.5 < len(pcm) / 16000 < 8          # seconds of 8 kHz 16-bit mono


# ── finding and pairing TVs ──

@pytest.mark.parametrize("said, code", [
    ("4 A 7 B 2 C", "4A7B2C"), ("four ay seven bee two see", "4A7B2C"), ("the code is 4a7b2c", "4A7B2C"),
    ("4A, 7B, 2C", "4A7B2C"), ("ek do teen char d e", "1234DE")])
def test_spoken_pairing_codes(said, code):
    assert tv.spoken_code(said) == code


@pytest.mark.parametrize("said", ["open notepad", "4 A 7", "play some music", "4 A 7 B 2 C 9"])
def test_not_pairing_codes(said):
    assert tv.spoken_code(said) is None


@pytest.fixture
def lan(fake, monkeypatch, tmp_path):
    """A WiFi with one paired TV (home) and one new TV, and an empty store."""
    monkeypatch.setattr(tv, "STORE", tmp_path / "tvs.json")
    monkeypatch.setattr(tv, "DIR", tmp_path)
    monkeypatch.setattr(tv, "_network", lambda: "192.168.1")
    monkeypatch.setattr(tv, "scan", lambda: ["192.168.1.21", "192.168.1.30"])
    names = {"192.168.1.21": ("ACME 4K SmartTV", "uuid-home"), "192.168.1.30": ("Bedroom TV", "uuid-bed")}

    async def name_and_id(ip):
        return names[ip]
    monkeypatch.setattr(tv, "_name_and_id", name_and_id)
    monkeypatch.setattr(tv, "_found", {"net": None, "at": 0.0, "tvs": []})
    return names


def test_pairing_by_voice(lan, fake):
    from core.agent.planner import parse_local
    assert parse_local("pair the tv") == [{"tool": "tv_pair", "args": {}}]
    res = tv.tv_pair()
    assert res.ok and res.message == "ACME 4K SmartTV is showing a six-character code. Read it out to me."
    # while it waits, a spoken code is a pairing code (no "TV" in the sentence needed)
    assert parse_local("four ay seven bee two see") == [{"tool": "tv_pair", "args": {"code": "4A7B2C"}}]
    wrong = tv.tv_pair("1 2 3 4 5 6")
    assert not wrong.ok and "new code" in wrong.message and len(fake.pair_starts) == 2
    ok = tv.tv_pair("4A7B2C")
    assert ok.ok and ok.message.startswith("Paired with ACME 4K SmartTV")
    assert tv.current_tv() == ("uuid-home", tv._store()["tvs"]["uuid-home"])
    assert tv.host() == "192.168.1.21"


def test_discovery_remembers_paired_tvs_and_follows_new_addresses(lan):
    tv.remember_tv("uuid-bed", host="192.168.1.99", name="Bedroom TV")
    tvs = tv.discover()
    assert [(t["name"], t["paired"]) for t in tvs] == [("ACME 4K SmartTV", False), ("Bedroom TV", True)]
    assert tv.host() == "192.168.1.30"                  # the router moved it: found again by its id
    assert tv.tv_pair().message.startswith("ACME 4K SmartTV is showing")   # the unpaired one


def test_watcher_announces_a_new_tv_once(lan, monkeypatch):
    import threading
    said, done = [], threading.Event()
    monkeypatch.setattr(tv, "_watch_sleep", lambda s: done.set() or threading.Event().wait())
    tv.start_watcher(said.append)
    assert done.wait(5)
    assert said == ["I found a TV on this WiFi, ACME 4K SmartTV. Say 'pair the TV' and I'll connect to it.",
                    "I found a TV on this WiFi, Bedroom TV. Say 'pair the TV' and I'll connect to it."]


def test_not_paired_message_names_the_tv_on_this_wifi(lan):
    tv.discover()
    assert tv._not_paired_msg() == ("I can see ACME 4K SmartTV on this WiFi, but we aren't paired yet. "
                                    "Say 'pair the TV' while it's on.")


def test_pair_tool_is_registered():
    from core.agent.tools import build_registry
    r = build_registry()
    assert r.validate("tv_pair", {"code": "4A7B2C"}) is None
    assert r.validate("tv_control", {"action": "watch", "value": "dark", "app": "netflix"}) is None


def test_slow_tv_is_found_by_the_longer_second_pass(monkeypatch, tmp_path):
    # 24 Dec: the TV sometimes took over 0.4 s to answer and the scan reported no TV
    monkeypatch.setattr(tv, "STORE", tmp_path / "tvs.json")
    monkeypatch.setattr(tv, "_found", {"net": None, "at": 0.0, "tvs": []})
    monkeypatch.setattr(tv, "_local_ip", lambda: "192.168.1.5")
    waits = []
    monkeypatch.setattr(tv, "_answers", lambda ip, port, t: waits.append(t) or (ip == "192.168.1.21" and t >= 1.0))
    assert tv.scan() == ["192.168.1.21"]
    assert 1.5 in waits


def test_known_tv_address_gets_a_patient_probe(monkeypatch, tmp_path):
    monkeypatch.setattr(tv, "STORE", tmp_path / "tvs.json")
    monkeypatch.setattr(tv, "_found", {"net": None, "at": 0.0, "tvs": []})
    monkeypatch.setattr(tv, "_local_ip", lambda: "192.168.1.5")
    tv.remember_tv("uuid-home", host="192.168.1.21")
    calls = []
    monkeypatch.setattr(tv, "_answers", lambda ip, port, t: calls.append((ip, t)) or (ip == "192.168.1.21" and t >= 1.0))
    assert tv.scan() == ["192.168.1.21"]
    assert ("192.168.1.21", 1.5) in calls and ("192.168.1.100", 1.5) not in calls   # no slow full pass needed


def test_pair_searches_again_after_an_empty_search(lan, monkeypatch):
    monkeypatch.setattr(tv, "_found", {"net": "192.168.1", "at": __import__("time").time(), "tvs": []})
    assert tv.tv_pair().message.startswith("ACME 4K SmartTV is showing")
