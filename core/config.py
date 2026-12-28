"""
core/config.py — Typed, validated configuration.

Loads config/jarvis.yaml, fills defaults, and validates types/ranges with
pydantic (already a FastAPI dependency, so no new package). Invalid config
fails fast at startup with a readable message instead of a crash later.

Usage:
    from core.config import get_config
    cfg = get_config()
    cfg.llm.gemini_models
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "jarvis.yaml"


class _Section(BaseModel):
    model_config = {"extra": "ignore"}


class UserCfg(_Section):
    name: str = "Mayank"
    city: str = "Delhi"
    address: str = "sir"          # how Jarvis addresses you ("sir", "boss", your name)


class ActivationCfg(_Section):
    wake_words: list[str] = ["hey jarvis"]
    clap_detection: bool = True
    clap_spike_threshold: float = Field(0.3, gt=0, le=1)
    clap_max_interval: float = Field(0.8, gt=0, le=3)


class WakeWordCfg(_Section):
    model_name: str = "hey_jarvis"
    threshold: float = Field(0.5, gt=0, lt=1)
    chunk_size: int = Field(1280, gt=0)


class AudioCfg(_Section):
    sample_rate: Literal[16000] = 16000
    channels: int = Field(1, ge=1, le=2)
    block_size: int = Field(1024, gt=0)
    # "auto" = calibrate from ambient noise at startup (recommended)
    silence_threshold: float | Literal["auto"] = "auto"
    silence_multiplier: float = Field(3.5, gt=1, le=20)
    silence_duration: float = Field(0.7, gt=0.1, le=5)
    # Pause allowed while you have said only a word or two ("Jarvis... open MetaTrader")
    opening_pause: float = Field(1.2, gt=0.1, le=5)
    max_record_seconds: float = Field(40, gt=1, le=120)
    # Seconds to wait for the user to START speaking before giving up
    no_speech_timeout: float = Field(6, gt=1, le=60)
    # Mic is ignored this long after TTS ends (speaker echo decay)
    echo_guard_ms: int = Field(500, ge=0, le=5000)


class ConversationCfg(_Section):
    """Two-way voice conversation after the wake word (see core/barge_in.py)."""
    # Talk over Jarvis to interrupt it. Works best with the laptop volume moderate, or headphones.
    barge_in: bool = True
    # Your voice must be this many times louder than Jarvis's own echo in the mic to interrupt.
    # Raise (e.g. 2.5) if Jarvis interrupts itself; lower (e.g. 1.4) if it doesn't hear you.
    barge_in_ratio: float = Field(1.8, ge=1.1, le=10)
    barge_in_hold_s: float = Field(0.3, ge=0.1, le=2)   # how long you must talk over it
    # Silence that ends the conversation (back to waiting for "Hey Jarvis")...
    end_after_silence_s: float = Field(20, ge=3, le=600)
    # ...and after Jarvis asked you something or is waiting for a yes/no.
    end_after_question_s: float = Field(40, ge=3, le=600)


class STTCfg(_Section):
    model: str = "tiny.en"
    device: str = "cpu"
    compute_type: str = "int8"
    beam_size: int = Field(1, ge=1, le=10)
    no_speech_threshold: float = Field(0.6, ge=0, le=1)
    # None = auto-detect (multilingual models only). "en" forced for *.en models.
    language: str | None = None
    initial_prompt: str | None = None
    cpu_threads: int = Field(8, ge=1, le=32)   # 8 threads ~0.5 s vs ~0.8 s with 4 on an i7-1360P
    # "cloud" = Gemini transcription with local Whisper fallback; "local" = Whisper only
    engine: Literal["groq", "cloud", "local"] = "groq"
    cloud_models: list[str] = ["gemini-flash-lite-latest", "gemini-2.5-flash"]
    cloud_timeout_s: float = Field(10, ge=10, le=30)   # Gemini rejects deadlines under 10 s
    # Names and terms the cloud transcriber should expect (spelling hints)
    vocabulary: str | None = None
    # Groq Whisper. large-v3 with language "en" writes Hindi speech as Roman Hinglish and never
    # drifts into another language; auto-detect turned Hinglish into Norwegian/Estonian gibberish.
    groq_model: str = "whisper-large-v3"
    groq_language: str | None = "en"


class TTSCfg(_Section):
    voice: str = "en-US-AvaMultilingualNeural"   # English replies
    hindi_voice: str = "hi-IN-SwaraNeural"        # Hindi and Hinglish replies ("" = Ava reads them in Roman)
    offline_voice: str = "Heera"          # Windows voice used when edge-tts is unreachable
    rate: str = "+5%"
    volume: str = "+0%"


class LLMCfg(_Section):
    local_model: str = "phi3.5"
    # Tried in order; on 404/429/5xx/timeout the next model is used.
    # Main brain when GROQ_API_KEY is set (free tier ~1,000 requests/day per model); [] = Gemini only.
    groq_models: list[str] = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    gemini_models: list[str] = ["gemini-2.5-flash", "gemini-flash-lite-latest"]
    vision_models: list[str] = ["gemini-2.5-flash", "gemini-flash-lite-latest"]
    request_timeout_s: float = Field(12, gt=1, le=120)
    max_history: int = Field(10, ge=1, le=50)
    # Back-compat: old single-model key is folded into gemini_models.
    api_model: str | None = None

    @field_validator("gemini_models", "vision_models")
    @classmethod
    def _non_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("must list at least one model")
        return v


class AgentCfg(_Section):
    # Think → act → observe loop with Gemini function calling. Off = old one-shot planner.
    enabled: bool = True
    max_steps: int = Field(25, ge=1, le=60)          # tool calls per request
    max_seconds: float = Field(180, gt=5, le=900)    # wall-clock budget per request
    # Gemini 2.5 thinking tokens per turn: 0 = fastest; ~512 = smarter multi-step planning.
    thinking_budget: int | None = Field(0, ge=0, le=8192)
    # Autonomy guardrails (core/agent/autonomy.py). Hitting any limit stops the task and reports it.
    max_model_calls: int = Field(20, ge=1, le=200)   # model requests per task (the cost limit on free tiers)
    max_files: int = Field(20, ge=1, le=1000)        # distinct files one task may create, change or move
    max_retries: int = Field(3, ge=0, le=10)         # failed attempts in a row before giving up
    dry_run: bool = False                            # true = every task is simulated (read-only tools still run)
    allow_skill_creation: bool = True                # may write new skills (sandbox-tested, kept only on request)
    # Keyword skills that match with less confidence than this hand the request to the agent instead
    confidence_threshold: float = Field(0.6, ge=0, le=1)


class ProjectCfg(_Section):
    path: str
    start_command: str | None = None


class SkillsCfg(_Section):
    enabled: bool = True
    notes_file: str = "data/notes.txt"
    screenshots_dir: str = "data/screenshots"
    file_search_folders: list[str] = []
    file_search_extensions: list[str] = [".txt", ".md", ".py", ".ipynb", ".pdf", ".docx"]
    projects: dict[str, ProjectCfg] = {}
    # Every sub-folder here is also a project ("open <folder> in VS Code")
    projects_root: str | None = None
    contacts_file: str = "data/contacts.json"
    # Jarvis's own browser (reading pages, chart analysis). False = hidden; what it sees is shown
    # in the World Monitor. True = a visible Chrome/Edge window.
    browser_visible: bool = False


class ProactiveCfg(_Section):
    enabled: bool = True
    check_interval_s: int = Field(60, ge=10)
    battery_low: int = Field(20, ge=1, le=100)
    battery_critical: int = Field(10, ge=1, le=100)
    ram_high: int = Field(90, ge=50, le=100)
    cpu_high: int = Field(85, ge=50, le=100)
    break_reminder_minutes: int = Field(90, ge=10)
    briefing_after_hour: int = Field(5, ge=0, le=23)
    routine_suggestions: bool = True


class MarketCfg(_Section):
    enabled: bool = True
    # Your prediction service (see docs/PREDICTOR_API.md). The stand-in is predictor_stub/server.py.
    predictor_url: str = "http://127.0.0.1:8800"
    timeout_s: float = Field(15, gt=1, le=120)
    default_timeframe: str = "1h"
    # Background watchlist check (spoken + HUD alert on a signal flip or a strong signal)
    watch_interval_min: int = Field(15, ge=1, le=1440)
    alert_confidence: float = Field(0.7, ge=0, le=1)
    watchlist_file: str = "data/watchlist.json"
    # Orders go to the service's /order endpoint and ALWAYS need a spoken/typed "yes".
    # Off by default: turn on only once your service's order endpoint is tested (start on a demo account).
    trading_enabled: bool = False


class TelegramCfg(_Section):
    # Active only when TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set in .env
    enabled: bool = True
    allow_commands: bool = True          # obey commands from your chat (confirmations still apply)
    allow_remote_unlock: bool = False    # doors / locks / gates from the phone (with the code) - off for safety
    voice_replies: bool = True           # answer a voice note with a voice note too
    screenshot_after_tasks: bool = True  # after a task on the PC's screen, send a screenshot of the result
    keep_awake: bool = True              # stop the PC sleeping while Jarvis runs, so phone commands arrive
    # Proactive alert kinds also pushed to the phone
    forward_alerts: list[str] = ["market", "battery_critical"]
    daily_report_hour: int | None = Field(21, ge=0, le=23)   # null = no daily report


class TVCfg(_Section):
    # The Google TV on whatever WiFi the PC is on (skills/tv.py). Pair by saying "pair the TV".
    enabled: bool = True
    auto_discover: bool = True           # look for TVs whenever the PC joins a network; announce new ones
    streaming_on_tv: bool = True         # "open Netflix" goes to the TV when one is on this WiFi (unless you say PC)
    host: str | None = None              # force one TV's IP; normally found by itself (data/tv/tvs.json)
    apps: dict[str, str] = {}            # extra TV apps: spoken name -> Android package id


class ControlCfg(_Section):
    """You stay in charge while Jarvis drives the PC (core/input_watch.py)."""
    takeover: bool = True                 # move the mouse or press a key while Jarvis works: it stops
    takeover_move_px: int = Field(30, ge=5, le=400)    # how far you must move the mouse
    escape_twice: bool = True             # Esc Esc in any app stops Jarvis (speech, task, countdown)
    pause_before_send_s: float = Field(3, ge=0, le=15)  # after "yes" to send/delete/order/shutdown; 0 = off
    cursor_speed: Literal["smooth", "fast", "instant"] = "smooth"   # how Jarvis moves the pointer


class ServerCfg(_Section):
    host: str = "127.0.0.1"
    port: int = Field(8765, ge=1024, le=65535)


class JarvisConfig(_Section):
    assistant: dict = {"name": "Jarvis"}
    user: UserCfg = UserCfg()
    activation: ActivationCfg = ActivationCfg()
    wake_word: WakeWordCfg = WakeWordCfg()
    audio: AudioCfg = AudioCfg()
    conversation: ConversationCfg = ConversationCfg()
    stt: STTCfg = STTCfg()
    tts: TTSCfg = TTSCfg()
    beep: dict = {"frequency": 880, "duration": 0.1, "volume": 0.5}
    llm: LLMCfg = LLMCfg()
    agent: AgentCfg = AgentCfg()
    control: ControlCfg = ControlCfg()
    skills: SkillsCfg = SkillsCfg()
    proactive: ProactiveCfg = ProactiveCfg()
    market: MarketCfg = MarketCfg()
    telegram: TelegramCfg = TelegramCfg()
    tv: TVCfg = TVCfg()
    server: ServerCfg = ServerCfg()

    @property
    def assistant_name(self) -> str:
        return str(self.assistant.get("name", "Jarvis"))


class ConfigError(Exception):
    """Raised when the config file is missing or invalid."""


def load_config(path: str | Path = DEFAULT_CONFIG_PATH) -> JarvisConfig:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"YAML parse error in {path}: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    try:
        cfg = JarvisConfig.model_validate(raw)
    except ValidationError as e:
        lines = [f"  - {'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()]
        raise ConfigError("Invalid config values:\n" + "\n".join(lines)) from e

    # Fold legacy llm.api_model into the front of the chain
    if cfg.llm.api_model and cfg.llm.api_model not in cfg.llm.gemini_models:
        cfg.llm.gemini_models.insert(0, cfg.llm.api_model)
    return cfg


_cached: JarvisConfig | None = None
_lock = threading.Lock()


def get_config() -> JarvisConfig:
    """Process-wide config singleton (loaded lazily; defaults if file broken in tests)."""
    global _cached
    with _lock:
        if _cached is None:
            _cached = load_config()
        return _cached


def set_config(cfg: JarvisConfig) -> None:
    """Override the singleton (used by main at startup and by tests)."""
    global _cached
    with _lock:
        _cached = cfg
