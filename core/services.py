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
        self.gemini = None        # llm.gemini_client.GeminiClient (vision, Google search, backup brain)
        self.groq = None          # llm.groq_client.GroqClient (main brain + speech-to-text); False = not configured
        self.brain = None         # llm.brain.Brain: Groq then Gemini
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

    def get_groq(self):
        """Groq client, or None when GROQ_API_KEY is missing or no Groq models are configured."""
        with self._lock:
            if self.groq is None:
                from core.config import get_config
                from llm.gemini_client import build_system_prompt
                from llm.groq_client import GroqClient
                cfg = get_config()
                client = GroqClient(models=cfg.llm.groq_models, timeout_s=max(cfg.llm.request_timeout_s, 15),
                                    system_prompt=build_system_prompt(cfg.user.name))
                self.groq = client if (client.available and cfg.llm.groq_models) else False
            return self.groq or None

    def get_brain(self):
        """Conversation + agent brain: Groq first, then any extra free providers in .env (Cerebras,
        OpenRouter, ...), then Gemini."""
        if self.brain is None:
            from llm.brain import Brain
            from core.config import get_config
            from llm.gemini_client import build_system_prompt
            from llm.groq_client import extra_providers
            cfg = get_config()
            extras = extra_providers(timeout_s=max(cfg.llm.request_timeout_s, 15),
                                     system_prompt=build_system_prompt(cfg.user.name))
            self.brain = Brain([self.get_groq(), *extras, self.get_gemini()])
        return self.brain


services = Services()
