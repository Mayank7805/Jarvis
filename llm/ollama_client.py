"""
llm/ollama_client.py — Local offline LLM via Ollama.

Lazy: nothing is contacted at startup, so a stopped Ollama never blocks boot.
keep_alive is short so the ~2.5 GB model is unloaded from RAM soon after use
(it is only the offline fallback).
"""

from __future__ import annotations

import logging
from typing import Iterator

from core.text import SentenceSplitter
from llm.gemini_client import build_system_prompt

log = logging.getLogger(__name__)


class OllamaClient:
    def __init__(self, model: str = "phi3.5", system_prompt: str | None = None,
                 keep_alive: str = "2m", host: str | None = None) -> None:
        self.model = model
        self.system_prompt = system_prompt or build_system_prompt()
        self.keep_alive = keep_alive
        self._host = host
        self._client = None

    def _get(self):
        if self._client is None:
            import ollama  # imported lazily; ~20 MB we don't need when online
            self._client = ollama.Client(host=self._host, timeout=60)
        return self._client

    def is_running(self) -> bool:
        try:
            self._get().list()
            return True
        except Exception:
            return False

    def _messages(self, prompt: str, history: list[dict] | None, memory_context: str, extra_system: str):
        system = self.system_prompt
        if extra_system:
            system += "\n" + extra_system
        if memory_context:
            system += "\nRelevant memory:\n" + memory_context
        msgs = [{"role": "system", "content": system}]
        msgs += [{"role": m["role"], "content": m["content"]} for m in (history or []) if m.get("content")]
        msgs.append({"role": "user", "content": prompt})
        return msgs

    def chat(self, prompt: str, history: list[dict] | None = None, memory_context: str = "",
             extra_system: str = "") -> str:
        try:
            resp = self._get().chat(model=self.model, keep_alive=self.keep_alive,
                                    messages=self._messages(prompt, history, memory_context, extra_system))
        except Exception as e:
            raise ConnectionError(f"Ollama unavailable: {e}") from e
        text = (resp["message"]["content"] or "").strip()
        if not text:
            raise RuntimeError("Ollama returned an empty response")
        return text

    def stream_chat(self, prompt: str, history: list[dict] | None = None, memory_context: str = "",
                    extra_system: str = "") -> Iterator[str]:
        try:
            stream = self._get().chat(model=self.model, keep_alive=self.keep_alive, stream=True,
                                      messages=self._messages(prompt, history, memory_context, extra_system))
            splitter = SentenceSplitter()
            for chunk in stream:
                for s in splitter.feed(chunk["message"]["content"] or ""):
                    yield s
            yield from splitter.flush()
        except Exception as e:
            raise ConnectionError(f"Ollama unavailable: {e}") from e

    def reset_history(self) -> None:
        pass
