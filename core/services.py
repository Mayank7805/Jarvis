"""
core/services.py — Shared singletons (one Gemini client, one memory store, ...).

Before this, five modules each built their own Gemini client with their own
hard-coded model name. Tools and skills now import from here.
"""

from __future__ import annotations

import threading
from typing import Any


class Services:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.gemini = None        # llm.gemini_client.GeminiClient
        self.ollama = None        # llm.ollama_client.OllamaClient
        self.memory = None        # core.memory.JarvisMemory (lazy)
        self.tts = None           # core.tts.TTS
        self.telegram = None      # skills.telegram_bot.TelegramBot (None = not configured)
        self.state: dict[str, Any] = {"coding_mode": False, "ui_mode": "normal"}

    def get_gemini(self):
        with self._lock:
            if self.gemini is None:
                from core.config import get_config
                from llm.gemini_client import GeminiClient, build_system_prompt
                cfg = get_config()
                self.gemini = GeminiClient(models=cfg.llm.gemini_models, vision_models=cfg.llm.vision_models,
                                           timeout_s=cfg.llm.request_timeout_s,
                                           system_prompt=build_system_prompt(cfg.user.name))
            return self.gemini


services = Services()
