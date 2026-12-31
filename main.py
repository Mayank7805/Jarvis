"""
main.py — Jarvis backend entry point.

    python main.py            normal run (usually started by supervisor.py)
    python main.py --text     no microphone: type commands in the console

Exit codes (read by supervisor.py):
    0  clean exit           2  invalid config (don't restart)
    3  already running      other  crash (restart with backoff)
"""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")  # chromadb

from dotenv import load_dotenv

from core.config import PROJECT_ROOT, ConfigError, load_config, set_config
from core.logging_setup import setup_logging

log = logging.getLogger("jarvis")
EXIT_CONFIG, EXIT_DUPLICATE = 2, 3


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def _ensure_desktop_shortcut() -> None:
    """Create 'Jarvis AI.lnk' on the Desktop pointing to launch_jarvis.bat (first run only)."""
    try:
        desktop = next((p for p in (Path.home() / "OneDrive" / "Desktop", Path.home() / "Desktop") if p.exists()), None)
        bat = PROJECT_ROOT / "launch_jarvis.bat"
        if desktop is None or not bat.exists() or (desktop / "Jarvis AI.lnk").exists():
            return
        ps = (f'$s=(New-Object -ComObject WScript.Shell).CreateShortcut("{desktop / "Jarvis AI.lnk"}");'
              f'$s.TargetPath="{bat}";$s.WorkingDirectory="{PROJECT_ROOT}";$s.Description="Launch Jarvis";$s.Save()')
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=10)
    except Exception as e:
        log.debug("shortcut creation skipped: %s", e)


def _start_telegram(cfg, assistant) -> None:
    """Phone alerts + remote commands, when TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are set."""
    if not cfg.telegram.enabled:
        return
    from core.services import services
    from core.answers import heard
    from skills.telegram_bot import TelegramBot
    bot = TelegramBot.from_env()
    if bot is None:
        log.info("Telegram not configured (python -m skills.telegram_bot --setup)")
        return
    services.telegram = bot
    _wire_phone(cfg, assistant, bot)
    if cfg.telegram.keep_awake:
        _keep_awake()
    if cfg.telegram.allow_commands:
        bot.start(lambda text: assistant.process_text(text, speak=False, channel="phone", certainty=heard.get()))


# Tools whose result is visible on the PC's screen: after them the phone gets a screenshot
_SCREEN_TOOLS = {"open_app", "type_text", "whatsapp_send", "click_element", "set_text", "press_keys", "window_action",
                 "new_document", "click_on_screen", "browser_open", "browser_click", "browser_type", "browser_nav",
                 "open_url", "open_file", "show_in_monitor", "show_on_map", "play_music"}


def _wire_phone(cfg, assistant, bot) -> None:
    """Voice notes in, voice replies out, screenshots, and hiding the security code on the phone."""
    from core.services import services
    from skills import screenshot

    def transcribe(audio: bytes):
        groq = services.get_groq()
        if groq is None:
            return None
        from core.answers import certainty, heard
        from core.stt import _confidence
        r = groq.transcribe(audio, filename="voice.ogg", model=cfg.stt.groq_model,
                            language=cfg.stt.groq_language, timeout=30, verbose=True)
        heard.set(certainty(_confidence(r.get("segments") or [])))      # a "yes" heard badly confirms nothing
        return (r.get("text") or "").strip() or None

    def speak_to_file(text: str):
        if not cfg.telegram.voice_replies or assistant.tts is None or not text:
            return None
        from core.text import detect_language
        text = assistant.spoken_form(text)       # Swara reads the Devanagari, not the Roman shown in chat
        return assistant.tts.to_file(text, detect_language(text))

    def is_secret() -> bool:
        router = assistant.router
        return router is not None and router.expects_code(assistant.session)

    def wants_screenshot() -> bool:
        router = assistant.router
        used = set(getattr(router, "_turn_tools", None) or [])
        return cfg.telegram.screenshot_after_tasks and bool(used & _SCREEN_TOOLS)

    bot.transcribe = transcribe
    bot.speak_to_file = speak_to_file
    bot.screenshot = screenshot.phone_screenshot
    bot.is_secret = is_secret
    bot.wants_screenshot = wants_screenshot


def _start_tv_watch(cfg, monitor, bus) -> None:
    """Look for Google TVs whenever the PC joins a network; a new one is announced (spoken when idle)."""
    if not (cfg.tv.enabled and cfg.tv.auto_discover):
        return
    from skills import tv

    def announce(text: str) -> None:
        if monitor is not None:
            monitor.queue("tv", text, ttl=900, force=True)
        else:
            bus.broadcast("proactive_alert", {"type": "tv", "message": text, "severity": "info"})
    tv.start_watcher(announce)


def _keep_awake() -> None:
    """Stop Windows sleeping while Jarvis runs, so phone commands always reach it. The display can still
    turn off. (Closing a laptop lid follows its own power setting.)"""
    import ctypes
    import threading

    def hold() -> None:
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        if ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
            log.info("Keeping the PC awake for phone commands")
        threading.Event().wait()      # the request lasts as long as this thread lives

    threading.Thread(target=hold, name="keep-awake", daemon=True).start()


def _text_console(assistant) -> None:
    print("Text mode. Type a command (Ctrl+C to quit).")
    while True:
        try:
            text = input("you> ").strip()
        except EOFError:
            return
        if text:
            print("jarvis>", assistant.process_text(text, speak="--speak" in sys.argv, channel="console"))


def _preimport(*modules: str) -> None:
    """Import slow libraries early on a side thread (Python's import lock makes a later import wait for it)."""
    import importlib
    for m in modules:
        try:
            importlib.import_module(m)
        except Exception as e:  # noqa: BLE001 - the real import reports it properly later
            log.debug("pre-import %s failed: %s", m, e)


def main() -> int:
    os.chdir(PROJECT_ROOT)
    setup_logging()
    load_dotenv(PROJECT_ROOT / ".env")
    try:
        cfg = load_config()
    except ConfigError as e:
        log.error("Configuration problem — fix config/jarvis.yaml:\n%s", e)
        return EXIT_CONFIG
    set_config(cfg)

    if _port_in_use(cfg.server.host, cfg.server.port):
        log.error("Port %s is already in use — is Jarvis already running?", cfg.server.port)
        return EXIT_DUPLICATE

    from core.assistant import Assistant
    from core.proactive_monitor import ProactiveMonitor
    from server.app import attach_assistant, start_server
    from server.event_bus import event_bus
    from server.jarvis_state import JarvisState

    text_mode = "--text" in sys.argv
    assistant = Assistant(cfg, event_bus, JarvisState())
    attach_assistant(assistant)
    threading.Thread(target=start_server, kwargs={"host": cfg.server.host, "port": cfg.server.port},
                     name="server", daemon=True).start()
    log.info("API on http://%s:%s (health: /health)", cfg.server.host, cfg.server.port)

    t0 = time.perf_counter()
    if not text_mode:   # the wake-word library takes 7-25 s to import: overlap it with the brain's setup
        threading.Thread(target=_preimport, args=("openwakeword.model", "sounddevice"), name="preimport",
                         daemon=True).start()
    event_bus.broadcast("boot", {"stage": "brain"})
    assistant.init_brain()
    if not text_mode:
        event_bus.broadcast("boot", {"stage": "voice"})
        assistant.init_voice()
    event_bus.broadcast("boot", {"stage": "warmup"})
    assistant.warm_up()
    assistant.ready.set()
    log.info("Startup complete in %.1fs", time.perf_counter() - t0)
    from core import security, voice_id
    voice_id.get().start_loading()          # background, and only when a voiceprint exists
    if not security.has_pin():
        log.warning("No security code set: trades and unlocking doors are refused. "
                    "Set one with: venv\\Scripts\\python -m core.security --set-pin")
    event_bus.broadcast("boot", {"stage": "ready", "voice": assistant.voice_enabled})
    _ensure_desktop_shortcut()

    _start_telegram(cfg, assistant)

    monitor = None
    if cfg.proactive.enabled and not text_mode:
        monitor = ProactiveMonitor(cfg.proactive, assistant.tts, event_bus, cfg.user.name, cfg.user.city)
        monitor.start()
    _start_tv_watch(cfg, monitor, event_bus)

    try:
        if text_mode:
            _text_console(assistant)
        else:
            assistant.run_voice_loop()
    except KeyboardInterrupt:
        log.info("Shutting down (Ctrl+C).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
