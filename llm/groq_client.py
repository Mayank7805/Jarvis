"""
llm/groq_client.py — Groq (OpenAI-compatible API) with the same interface the router and the
agent loop use on GeminiClient, so Groq can be the main brain with Gemini as a backup.

* The agent loop keeps its conversation as google.genai `Content` objects; they are converted to
  OpenAI chat messages here, and Groq's replies are converted back (tool calls → FunctionCall
  parts), so the loop doesn't care which provider answered.
* Model chain with per-model cooldown on 429 / 413 / 5xx (Groq's free tier: ~1,000 requests/day
  and 8,000 tokens/minute per model, so several models spread the load).
* Raises GeminiUnavailable (the router's "brain unavailable" signal) when every model fails.
"""

from __future__ import annotations

import json
import re
import logging
import os
import threading
import time
import uuid
from typing import Iterator

import requests

from core.text import SentenceSplitter
from core.turn import TurnCancelled, current_turn
from llm.gemini_client import GeminiClient, GeminiUnavailable, ToolCallRejected, build_system_prompt, parse_json_loose

log = logging.getLogger(__name__)

API = "https://api.groq.com/openai/v1"

# Characters some models emit that TTS reads badly (narrow no-break spaces, math symbols)
_SPEECH_FIX = str.maketrans({" ": " ", " ": " ", "‑": "-", " ": " ", "×": " x "})


# Groq's server-side check of a tool call (unknown tool, arguments not matching the schema)
_TOOL_ERROR = re.compile(r"tool[_ ]call validation failed|tool_use_failed|not in request\.tools|did not match schema", re.I)


# One session for every request: opening a new connection each time cost ~0.4 s per call
_session = requests.Session()
_IDLE_S = 30.0          # after this long unused, connect_early() opens the connection again


def _post(url: str, **kw) -> requests.Response:
    try:
        return _session.post(url, **kw)
    except requests.exceptions.ConnectionError as e:
        # The server closed the kept connection just as it was used: nothing was answered, so ask again.
        if "Connection aborted" not in str(e):
            raise
        return _session.post(url, **kw)


def _seconds(text: str) -> float:
    """Groq's reset times: "7.66s", "1m2.5s", "340ms"."""
    unit = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
    return sum(float(n) * unit[u] for n, u in re.findall(r"([\d.]+)(ms|h|m|s)", text or ""))


class _RetryableError(Exception):
    def __init__(self, msg: str, cooldown: float) -> None:
        super().__init__(msg)
        self.cooldown = cooldown


def _model_extras(model: str) -> dict:
    if "gpt-oss" in model:
        return {"reasoning_effort": "low", "include_reasoning": False}
    if "qwen3" in model:
        return {"reasoning_effort": "none"}
    return {}


def to_openai_messages(contents: list, system: str = "") -> list[dict]:
    """google.genai Contents → OpenAI chat messages (tool calls and tool results included)."""
    msgs: list[dict] = [{"role": "system", "content": system}] if system else []
    pending_ids: list[str] = []
    for c in contents:
        parts = getattr(c, "parts", None) or []
        if c.role == "model":
            text = "".join(p.text for p in parts if p.text and not p.thought)
            calls = []
            for p in parts:
                if p.function_call:
                    cid = p.function_call.id or f"call_{uuid.uuid4().hex[:12]}"
                    pending_ids.append(cid)
                    calls.append({"id": cid, "type": "function", "function": {
                        "name": p.function_call.name,
                        "arguments": json.dumps(dict(p.function_call.args or {}), ensure_ascii=False)}})
            msg: dict = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            if text or calls:
                msgs.append(msg)
            continue
        texts = []
        for p in parts:
            if p.function_response:
                fr = p.function_response
                cid = fr.id or (pending_ids.pop(0) if pending_ids else f"call_{uuid.uuid4().hex[:12]}")
                if fr.id and fr.id in pending_ids:
                    pending_ids.remove(fr.id)
                msgs.append({"role": "tool", "tool_call_id": cid,
                             "content": json.dumps(fr.response, ensure_ascii=False, default=str)})
            elif p.text:
                texts.append(p.text)
        if texts:
            msgs.append({"role": "user", "content": "\n".join(texts)})
    return msgs


def to_openai_tools(tools: list) -> list[dict]:
    out = []
    for t in tools or []:
        for d in getattr(t, "function_declarations", None) or []:
            out.append({"type": "function", "function": {
                "name": d.name, "description": d.description or "",
                "parameters": d.parameters_json_schema or {"type": "object", "properties": {}}}})
    return out


class GroqClient:
    prefix = "groq"                 # model ids in the brain are "<prefix>:<model>"
    api_url = API
    key_env = "GROQ_API_KEY"

    def __init__(self, models: list[str] | None = None, api_key: str | None = None, timeout_s: float = 20.0,
                 system_prompt: str | None = None) -> None:
        self.models = list(models or ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"])
        self.timeout_s = timeout_s
        self.system_prompt = system_prompt or build_system_prompt()
        self._api_key = (api_key or os.getenv(self.key_env) or "").strip()
        self._cooldown_until: dict[str, float] = {}
        self._dead: set[str] = set()
        self._room: dict[str, tuple[float, float, float, float]] = {}   # model: tokens left, limit, seconds to full, when
        self._used_at = 0.0
        self._lock = threading.Lock()
        self.last_model_used: str | None = None

    # ── plumbing ──────────────────────────────

    @property
    def available(self) -> bool:
        return bool(self._api_key)

    _contents = staticmethod(GeminiClient._contents)
    _system = GeminiClient._system

    def connect_early(self) -> None:
        """Open the connection in the background, so the next request doesn't wait for it. Uses no model quota."""
        if not self._api_key or time.monotonic() - self._used_at < _IDLE_S:
            return
        self._used_at = time.monotonic()

        def work() -> None:
            try:
                _session.get(f"{self.api_url}/models", headers={"Authorization": f"Bearer {self._api_key}"}, timeout=5)
            except requests.RequestException as e:
                log.debug("early connection failed: %s", e)
        threading.Thread(target=work, name="groq-connect", daemon=True).start()

    def _note_room(self, model: str, headers) -> None:
        """Remember how many tokens this model has left this minute, from the reply's headers."""
        try:
            left, limit = float(headers["x-ratelimit-remaining-tokens"]), float(headers["x-ratelimit-limit-tokens"])
        except (KeyError, TypeError, ValueError):
            return
        self._room[model] = (left, limit, _seconds(headers.get("x-ratelimit-reset-tokens", "")), time.monotonic())

    def _has_room(self, model: str, need: float) -> bool:
        if model not in self._room:
            return True
        left, limit, reset, at = self._room[model]
        part = min(1.0, (time.monotonic() - at) / reset) if reset > 0 else 1.0
        return left + (limit - left) * part >= need

    def _roomy_first(self, models: list[str], body: dict) -> list[str]:
        """Models that can take this request now come first: being refused costs ~0.5 s each time. None is
        dropped, since the size is an estimate."""
        text = json.dumps([body.get("messages"), body.get("tools")], ensure_ascii=False, default=str)
        need = len(text) / 4 + sum(ch > "\u02ff" for ch in text) / 2 + body.get("max_tokens", 0)
        return sorted(models, key=lambda m: not self._has_room(m, need))

    def _candidates(self, prefer: str | None = None) -> list[str]:
        now = time.time()
        live = [m for m in self.models if m not in self._dead and self._cooldown_until.get(m, 0) <= now]
        if prefer:
            p = prefer.removeprefix(f"{self.prefix}:")
            if p in live:
                live = [p] + [m for m in live if m != p]
        return live

    def _post(self, model: str, body: dict, stream: bool) -> requests.Response:
        if not self._api_key:
            raise GeminiUnavailable(f"{self.key_env} is not set")
        extras = _model_extras(model) if self.prefix == "groq" else {}
        r = _post(f"{self.api_url}/chat/completions", json={"model": model, **extras, **body, "stream": stream},
                  headers={"Authorization": f"Bearer {self._api_key}"}, timeout=self.timeout_s, stream=stream)
        self._used_at = time.monotonic()
        self._note_room(model, r.headers)
        if r.status_code in (429, 413) or r.status_code >= 500:
            retry = r.headers.get("retry-after")
            cooldown = float(retry) if retry and retry.replace(".", "", 1).isdigit() else 30.0
            if "per day" in r.text or "TPD" in r.text or "RPD" in r.text:
                cooldown = max(cooldown, 600.0)
            raise _RetryableError(f"{r.status_code} {r.text[:160]}", min(cooldown, 3600.0))
        if r.status_code == 404:
            self._dead.add(model)
            raise _RetryableError(f"404 model {model} not found", 0)
        if r.status_code == 400 and "tool_use_failed" in r.text:
            # the model produced a malformed tool call; another model may do better
            raise _RetryableError(f"400 tool_use_failed {r.text[:120]}", 0)
        if not r.ok:
            raise GeminiUnavailable(f"Groq {model}: {r.status_code} {r.text[:200]}")
        return r

    def _fail(self, model: str, err: _RetryableError) -> None:
        if err.cooldown:
            self._cooldown_until[model] = time.time() + err.cooldown
        log.warning("%s model %s failed (%s) - cooling down %.0fs", self.prefix, model, str(err)[:140], err.cooldown)

    @staticmethod
    def _sse(r: requests.Response) -> Iterator[dict]:
        # text/event-stream has no charset, so requests would decode it as Latin-1 ("â¯" for U+202F, "â¹" for ₹)
        r.encoding = "utf-8"
        turn = current_turn()
        if turn is not None:
            turn.on_cancel(r.close)          # stop the model writing an answer nobody will hear
        lines = r.iter_lines(decode_unicode=True)
        while True:
            try:
                line = next(lines, None)
            except Exception:
                if turn is not None and turn.cancelled.is_set():
                    raise TurnCancelled(turn.reason) from None
                raise
            if turn is not None:
                turn.check()
            if line is None:
                return
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                for _ in lines:              # read to the end, so the connection can be used again
                    pass
                return
            try:
                yield json.loads(data)
            except json.JSONDecodeError:
                continue

    # ── agent turn (same contract as GeminiClient.stream_turn) ──

    def stream_turn(self, contents: list, system: str, tools: list, thinking_budget: int | None = None,
                    prefer: str | None = None) -> Iterator[tuple]:
        from google.genai import types
        messages = to_openai_messages(contents, system)
        oa_tools = to_openai_tools(tools)
        errors = []
        turn = current_turn()
        body = {"messages": messages, "max_tokens": 700, "temperature": 0.3}   # replies are spoken: short
        if oa_tools:
            body["tools"] = oa_tools
        for model in self._roomy_first(self._candidates(prefer), body):
            yielded = False
            if turn is not None:
                turn.check()
            try:
                r = self._post(model, body, stream=True)
                splitter = SentenceSplitter()
                text_parts: list[str] = []
                calls: dict[int, dict] = {}
                for chunk in self._sse(r):
                    if chunk.get("error"):
                        err = str(chunk["error"])
                        if _TOOL_ERROR.search(err):   # the model's own mistake: no cooldown
                            if yielded:
                                raise ToolCallRejected(f"{self.prefix} {model}: {err[:400]}")
                            raise _RetryableError(err[:160], 0)
                        raise _RetryableError(err[:160], 20)
                    usage = (chunk.get("x_groq") or {}).get("usage") or chunk.get("usage")
                    if usage:
                        log.info("Groq %s tokens: prompt=%s completion=%s", model, usage.get("prompt_tokens"),
                                 usage.get("completion_tokens"))
                    delta = ((chunk.get("choices") or [{}])[0]).get("delta") or {}
                    piece = (delta.get("content") or "").translate(_SPEECH_FIX)
                    if piece:
                        text_parts.append(piece)
                        for s in splitter.feed(piece):
                            yielded = True
                            yield ("text", s)
                    for tc in delta.get("tool_calls") or []:
                        slot = calls.setdefault(tc.get("index", 0), {"id": None, "name": "", "args": ""})
                        slot["id"] = tc.get("id") or slot["id"]
                        fn = tc.get("function") or {}
                        slot["name"] += fn.get("name") or ""
                        slot["args"] += fn.get("arguments") or ""
                for s in splitter.flush():
                    yielded = True
                    yield ("text", s)
                parts = []
                if text_parts:
                    parts.append(types.Part.from_text(text="".join(text_parts)))
                for i in sorted(calls):
                    c = calls[i]
                    try:
                        args = json.loads(c["args"]) if c["args"].strip() else {}
                    except json.JSONDecodeError:
                        args = {}
                    fc = types.FunctionCall(name=c["name"], args=args if isinstance(args, dict) else {},
                                            id=c["id"] or f"call_{uuid.uuid4().hex[:12]}")
                    parts.append(types.Part(function_call=fc))
                    yielded = True
                    yield ("call", fc)
                if not parts:
                    errors.append(f"{model}: empty turn")
                    continue
                self.last_model_used = f"{self.prefix}:{model}"
                yield ("done", types.Content(role="model", parts=parts))
                return
            except GeneratorExit:
                raise
            except ToolCallRejected:
                raise
            except _RetryableError as e:
                if yielded:
                    if _TOOL_ERROR.search(str(e)):
                        raise ToolCallRejected(f"{self.prefix} {model}: {e}") from e
                    raise GeminiUnavailable(f"{self.prefix} {model} broke mid-turn: {e}") from e
                self._fail(model, e)
                errors.append(f"{model}: {str(e)[:100]}")
            except (requests.RequestException, GeminiUnavailable) as e:
                if yielded:
                    raise GeminiUnavailable(f"{self.prefix} {model} broke mid-turn: {e}") from e
                self._cooldown_until[model] = time.time() + 20
                errors.append(f"{model}: {str(e)[:100]}")
        raise GeminiUnavailable(f"{self.prefix}: " + ("; ".join(errors) or "all models cooling down"))

    # ── chat (same contract as GeminiClient) ──

    def stream_chat(self, prompt: str, history: list[dict] | None = None, memory_context: str = "",
                    extra_system: str = "") -> Iterator[str]:
        contents = self._contents(prompt, history)
        system = self._system(memory_context, extra_system)
        for kind, val in self.stream_turn(contents, system=system, tools=[]):
            if kind == "text":
                yield val

    def chat(self, prompt: str, history: list[dict] | None = None, memory_context: str = "",
             extra_system: str = "") -> str:
        text = " ".join(self.stream_chat(prompt, history, memory_context, extra_system)).strip()
        if not text:
            raise GeminiUnavailable(f"{self.prefix} returned an empty response")
        return text

    def generate_json(self, prompt: str, system: str | None = None, schema: dict | None = None):
        errors = []
        for model in self._candidates():
            try:
                body = {"messages": ([{"role": "system", "content": system}] if system else [])
                        + [{"role": "user", "content": prompt}],
                        "response_format": {"type": "json_object"}, "max_tokens": 1024, "temperature": 0}
                r = self._post(model, body, stream=False)
                self.last_model_used = f"{self.prefix}:{model}"
                return parse_json_loose(r.json()["choices"][0]["message"].get("content") or "")
            except _RetryableError as e:
                self._fail(model, e)
                errors.append(str(e)[:100])
        raise GeminiUnavailable(f"{self.prefix}: " + "; ".join(errors))

    def transcribe(self, wav: bytes, prompt: str = "", model: str = "whisper-large-v3-turbo",
                   language: str | None = None, timeout: float = 6.0, verbose: bool = False,
                   filename: str = "audio.wav"):
        """Speech-to-text with Groq's hosted Whisper. Returns the text, or with verbose=True the whole
        verbose_json answer (text, language, segments with avg_logprob / compression_ratio)."""
        if not self._api_key:
            raise GeminiUnavailable("GROQ_API_KEY is not set")
        data = {"model": model, "response_format": "verbose_json" if verbose else "json", "temperature": "0"}
        if prompt:
            data["prompt"] = prompt[:800]
        if language:
            data["language"] = language
        r = _post(f"{API}/audio/transcriptions", headers={"Authorization": f"Bearer {self._api_key}"},
                  files={"file": (filename, wav, "application/octet-stream")}, data=data, timeout=timeout)
        self._used_at = time.monotonic()
        if not r.ok:
            raise GeminiUnavailable(f"Groq STT {r.status_code}: {r.text[:160]}")
        return r.json() if verbose else (r.json().get("text") or "").strip()


__all__ = ["GroqClient", "to_openai_messages", "to_openai_tools"]


# ── other OpenAI-compatible providers (extra free quota) ─────────────────

# Free tiers that speak the same API. Models that disappear answer 404 and are skipped for the session.
EXTRA_PROVIDERS = {
    "cerebras": {"url": "https://api.cerebras.ai/v1", "key_env": "CEREBRAS_API_KEY", "models_env": "CEREBRAS_MODELS",
                 "models": ["gpt-oss-120b", "qwen-3-235b-a22b-instruct-2507", "llama-3.3-70b"]},
    "openrouter": {"url": "https://openrouter.ai/api/v1", "key_env": "OPENROUTER_API_KEY", "models_env": "OPENROUTER_MODELS",
                   "models": ["openai/gpt-oss-120b:free", "meta-llama/llama-3.3-70b-instruct:free",
                              "qwen/qwen3-235b-a22b:free"]},
    # any other OpenAI-compatible service (OmniRoute, a local LiteLLM, ...): EXTRA_LLM_URL / _KEY / _MODELS
    "extra": {"url_env": "EXTRA_LLM_URL", "key_env": "EXTRA_LLM_KEY", "models_env": "EXTRA_LLM_MODELS", "models": []},
}


class OpenAICompatClient(GroqClient):
    """The Groq client pointed at another OpenAI-compatible provider."""

    def __init__(self, name: str, api_url: str, key_env: str, models: list[str], **kw) -> None:
        self.prefix, self.api_url, self.key_env = name, api_url.rstrip("/"), key_env
        super().__init__(models=models, **kw)

    @property
    def available(self) -> bool:
        return bool(self._api_key and self.api_url and self.models)

    def transcribe(self, *a, **kw):
        raise GeminiUnavailable(f"{self.prefix} has no speech-to-text here")


def extra_providers(**kw) -> list[OpenAICompatClient]:
    """Clients for every extra provider whose key is in .env. <NAME>_MODELS (comma list) overrides the models."""
    out = []
    for name, spec in EXTRA_PROVIDERS.items():
        if not os.getenv(spec["key_env"], "").strip():
            continue
        url = os.getenv(spec["url_env"], "").strip() if "url_env" in spec else spec["url"]
        override = os.getenv(spec["models_env"], "").strip()
        models = [m.strip() for m in override.split(",") if m.strip()] if override else list(spec["models"])
        client = OpenAICompatClient(name, url, spec["key_env"], models, **kw)
        if client.available:
            out.append(client)
    return out
