"""
llm/gemini_client.py — Google Gemini client with a model fallback chain.

* Models come from config (llm.gemini_models / llm.vision_models).
* Every request has a hard timeout (llm.request_timeout_s).
* 404 "model not found" => model is marked dead for this process and skipped.
* 429 / 5xx / timeout     => model is put on a short cooldown and the next one is tried.
* If every model fails, GeminiUnavailable is raised so the router can fall back to Ollama.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Iterator

from core.text import SentenceSplitter

log = logging.getLogger(__name__)


def build_system_prompt(user_name: str = "Mayank", extra: str = "", address: str | None = None) -> str:
    """The persona prompt (core/persona.py) shared by the Groq, Gemini and Ollama clients."""
    from core.persona import current_address, persona_prompt
    return persona_prompt(user_name, address if address is not None else current_address(), extra)


class GeminiUnavailable(RuntimeError):
    """All configured Gemini models failed (offline, quota, or bad key)."""


class ToolCallRejected(GeminiUnavailable):
    """The provider refused the model's tool call (unknown tool, arguments not matching the schema) after
    part of the turn was already spoken. A model mistake, not an outage: the agent loop tells the model
    what was wrong and lets it try again. Callers that don't know this type treat it as GeminiUnavailable."""


class GeminiClient:
    def __init__(
        self,
        models: list[str] | None = None,
        vision_models: list[str] | None = None,
        timeout_s: float = 12.0,
        system_prompt: str | None = None,
        api_key: str | None = None,
        model: str | None = None,  # back-compat single-model arg
    ) -> None:
        self.models = list(models or ([model] if model else ["gemini-2.5-flash", "gemini-flash-lite-latest"]))
        self.vision_models = list(vision_models or self.models)
        self.timeout_s = timeout_s
        self.system_prompt = system_prompt or build_system_prompt()
        self._api_key = api_key or os.getenv("GEMINI_API_KEY")
        self._client = None
        self._lock = threading.Lock()
        self._dead: set[str] = set()
        self._cooldown_until: dict[str, float] = {}
        self._latency: dict[str, float] = {}   # EWMA seconds to first output, per model
        self.last_model_used: str | None = None

    # ── plumbing ──────────────────────────────

    @property
    def available(self) -> bool:
        return bool(self._api_key)

    @property
    def model_name(self) -> str:
        return self.last_model_used or self.models[0]

    def _get_client(self):
        if not self._api_key:
            raise GeminiUnavailable("GEMINI_API_KEY is not set in .env")
        with self._lock:
            if self._client is None:
                from google import genai
                from google.genai import types
                self._client = genai.Client(
                    api_key=self._api_key,
                    # attempts=1: fail fast on 429/5xx and let our model chain move on,
                    # instead of the SDK sleeping through its own backoff retries.
                    http_options=types.HttpOptions(timeout=int(self.timeout_s * 1000),
                                                   retry_options=types.HttpRetryOptions(attempts=1)),
                )
            return self._client

    def _candidates(self, chain: list[str]) -> list[str]:
        now = time.time()
        live = [m for m in chain if m not in self._dead and self._cooldown_until.get(m, 0) <= now]
        # If everything is cooling down, still try the non-dead ones rather than give up.
        live = live or [m for m in chain if m not in self._dead]
        # Fastest first, measured; config order breaks ties / applies before we have data.
        return sorted(live, key=lambda m: self._latency.get(m, 1.0 + 0.2 * chain.index(m)))

    def _record_latency(self, model: str, seconds: float) -> None:
        prev = self._latency.get(model)
        self._latency[model] = seconds if prev is None else 0.6 * prev + 0.4 * seconds

    def _note_failure(self, model: str, err: Exception) -> None:
        msg = str(err)
        if "404" in msg or "NOT_FOUND" in msg or "no longer available" in msg:
            self._dead.add(model)
            log.warning("Gemini model %s unavailable (404) - removed from chain", model)
        else:
            cooldown = 60 if ("429" in msg or "RESOURCE_EXHAUSTED" in msg) else 20
            self._cooldown_until[model] = time.time() + cooldown
            log.warning("Gemini model %s failed (%s) - cooling down %ss", model, msg[:160], cooldown)

    @staticmethod
    def _gen_config(model: str, system: str | None, **extra):
        from google.genai import types
        kwargs = dict(extra)
        if system:
            kwargs["system_instruction"] = system
        # 2.5-flash "thinks" by default which adds latency; voice wants speed.
        if "2.5-flash" in model and "thinking_config" not in kwargs:
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        return types.GenerateContentConfig(**kwargs)

    @staticmethod
    def _contents(prompt: str, history: list[dict] | None):
        from google.genai import types
        contents = []
        for msg in history or []:
            role = "model" if msg.get("role") == "assistant" else "user"
            if msg.get("content"):
                contents.append(types.Content(role=role, parts=[types.Part.from_text(text=msg["content"])]))
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=prompt)]))
        return contents

    def generate(self, contents, system: str | None = None, chain: list[str] | None = None, **config_extra):
        """Run generate_content across the fallback chain. Returns the raw response."""
        client = self._get_client()
        errors = []
        for model in self._candidates(chain or self.models):
            try:
                t0 = time.monotonic()
                resp = client.models.generate_content(
                    model=model, contents=contents, config=self._gen_config(model, system, **config_extra)
                )
                self._record_latency(model, time.monotonic() - t0)
                self.last_model_used = model
                return resp
            except Exception as e:  # noqa: BLE001 - SDK raises many types
                self._note_failure(model, e)
                errors.append(f"{model}: {str(e)[:120]}")
        raise GeminiUnavailable("; ".join(errors) or "no Gemini models available")

    # ── public API ────────────────────────────

    def _system(self, memory_context: str, extra_system: str) -> str:
        parts = [self.system_prompt]
        if extra_system:
            parts.append(extra_system)
        if memory_context:
            parts.append("Relevant memory (use only if helpful):\n" + memory_context)
        return "\n\n".join(parts)

    def chat(self, prompt: str, history: list[dict] | None = None, memory_context: str = "",
             extra_system: str = "") -> str:
        resp = self.generate(self._contents(prompt, history), system=self._system(memory_context, extra_system))
        text = (resp.text or "").strip()
        if not text:
            raise GeminiUnavailable("Gemini returned an empty response")
        return text

    def stream_chat(self, prompt: str, history: list[dict] | None = None, memory_context: str = "",
                    extra_system: str = "") -> Iterator[str]:
        """Yield complete sentences as they stream in. Falls through the chain if a
        model fails before producing output."""
        client = self._get_client()
        system = self._system(memory_context, extra_system)
        contents = self._contents(prompt, history)
        errors = []
        for model in self._candidates(self.models):
            yielded = False
            t0 = time.monotonic()
            try:
                stream = client.models.generate_content_stream(
                    model=model, contents=contents, config=self._gen_config(model, system)
                )
                splitter = SentenceSplitter()
                for chunk in stream:
                    piece = getattr(chunk, "text", None) or ""
                    for sentence in splitter.feed(piece):
                        if not yielded:
                            self._record_latency(model, time.monotonic() - t0)
                        yielded = True
                        yield sentence
                for sentence in splitter.flush():
                    yielded = True
                    yield sentence
                self.last_model_used = model
                if yielded:
                    return
                errors.append(f"{model}: empty stream")
            except Exception as e:  # noqa: BLE001
                if yielded:
                    log.warning("Gemini stream broke mid-reply on %s: %s", model, e)
                    return
                self._note_failure(model, e)
                errors.append(f"{model}: {str(e)[:120]}")
        raise GeminiUnavailable("; ".join(errors) or "no Gemini models available")

    def stream_turn(self, contents: list, system: str, tools: list, thinking_budget: int | None = None,
                    prefer: str | None = None) -> Iterator[tuple]:
        """One agent turn with native function calling, streamed.

        Yields ("text", sentence) as speakable sentences arrive, ("call", FunctionCall) for each
        tool call, and finally ("done", Content) — the model's full turn to append to `contents`
        (it carries any thought signatures the API needs back). Falls through the model chain
        only if a model fails before producing anything.

        `prefer` pins a multi-turn task to the model that started it: models disagree about
        tool-call history (some require thought signatures others never produce), so switching
        mid-task gets a 400. The model used is left in `last_model_used`."""
        from google.genai import types
        client = self._get_client()
        extra: dict = {"tools": tools,
                       "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True)}
        errors = []
        order = self._candidates(self.models)
        if prefer and prefer in order:   # not dead and not cooling down
            order = [prefer] + [m for m in order if m != prefer]
        if prefer and order and order[0] != prefer:
            contents = flatten_tool_history(contents)
        order = list(order)
        flattened = False
        for attempt, model in enumerate(order):
            if attempt and prefer and model != prefer:
                # Switching model mid-task (quota, outage): other models reject tool-call history
                # they didn't produce, so hand them the history as plain text.
                contents = flatten_tool_history(contents)
            if thinking_budget is not None and "2.5" in model:
                extra["thinking_config"] = types.ThinkingConfig(thinking_budget=thinking_budget)
            else:
                extra.pop("thinking_config", None)
            yielded = False
            parts: list = []
            t0 = time.monotonic()
            try:
                stream = client.models.generate_content_stream(
                    model=model, contents=contents, config=self._gen_config(model, system, **extra))
                splitter = SentenceSplitter()
                for chunk in stream:
                    cand = (chunk.candidates or [None])[0]
                    content = getattr(cand, "content", None)
                    for part in (getattr(content, "parts", None) or []):
                        if not (part.text or part.function_call or part.thought_signature):
                            continue
                        parts.append(part)
                        if not yielded:
                            self._record_latency(model, time.monotonic() - t0)
                        if part.function_call:
                            for s in splitter.flush():
                                yielded = True
                                yield ("text", s)
                            yielded = True
                            yield ("call", part.function_call)
                        elif part.text and not part.thought:
                            for s in splitter.feed(part.text):
                                yielded = True
                                yield ("text", s)
                for s in splitter.flush():
                    yielded = True
                    yield ("text", s)
                self.last_model_used = model
                if not parts:
                    errors.append(f"{model}: empty turn")
                    continue
                yield ("done", types.Content(role="model", parts=parts))
                return
            except GeneratorExit:
                raise
            except Exception as e:  # noqa: BLE001
                if yielded:
                    raise GeminiUnavailable(f"{model} broke mid-turn: {str(e)[:120]}") from e
                if "thought_signature" in str(e):
                    # history from another model (e.g. Groq): not this model's fault, so no cooldown;
                    # retry the same model once with the history as plain text
                    log.info("Gemini model %s can't continue another model's tool history", model)
                    if not flattened:
                        flattened = True
                        contents = flatten_tool_history(contents)
                        order.insert(attempt + 1, model)
                else:
                    self._note_failure(model, e)
                errors.append(f"{model}: {str(e)[:120]}")
        raise GeminiUnavailable("; ".join(errors) or "no Gemini models available")

    def generate_json(self, prompt: str, system: str | None = None, schema: dict | None = None):
        """Ask for a JSON response and parse it. Raises ValueError if unparsable."""
        extra = {"response_mime_type": "application/json"}
        if schema:
            extra["response_json_schema"] = schema
        resp = self.generate(prompt, system=system, **extra)
        return parse_json_loose(resp.text or "")

    def vision(self, image_bytes: bytes, prompt: str, mime_type: str = "image/png", system: str | None = None) -> str:
        from google.genai import types
        contents = [types.Content(role="user", parts=[
            types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            types.Part.from_text(text=prompt),
        ])]
        resp = self.generate(contents, system=system, chain=self.vision_models)
        return (resp.text or "").strip()

    def search_and_answer(self, query: str) -> str:
        """Grounded Google Search answer (for live facts).

        Only accepts answers that actually used Google Search (grounding metadata present). Models
        sometimes skip the search and answer from training memory, which gives confidently stale
        numbers (e.g. a 2024 exchange rate "as of today"); those answers are rejected and the next
        model is tried. Raises GeminiUnavailable if no model produced a searched answer."""
        system = (f"Today is {time.strftime('%A %d %B %Y')}. Answer the question using Google Search results only. "
                  "State the specific figure or fact first, the date it applies to, and the source. If sources "
                  "disagree, give both values with their sources. One or two short plain sentences, no greeting.")
        errors = []
        for model in self._candidates(self.models):
            try:
                resp = self.generate(query, system=system, chain=[model], tools=[{"google_search": {}}])
            except GeminiUnavailable as e:
                errors.append(str(e)[:120])
                continue
            cand = (resp.candidates or [None])[0]
            gm = getattr(cand, "grounding_metadata", None)
            if not (gm and (gm.web_search_queries or gm.grounding_chunks)):
                log.warning("Gemini model %s answered '%s' without searching - rejected", model, query[:60])
                errors.append(f"{model}: answered without searching")
                continue
            text = (resp.text or "").strip()
            sources = []
            self.last_sources = []          # [{"title", "url"}] for the HUD (skills/research.py)
            for ch in gm.grounding_chunks or []:
                web = getattr(ch, "web", None)
                title = getattr(web, "title", None)
                if title and title not in sources:
                    sources.append(title)
                    self.last_sources.append({"title": title, "url": getattr(web, "uri", "") or "", "snippet": ""})
            if sources:
                text += f" (Sources: {', '.join(sources[:3])})"
            return text
        raise GeminiUnavailable("no searched answer: " + "; ".join(errors))

    def probe(self) -> dict[str, float | str]:
        """Ping every model in the chain in parallel (startup warm-up). Seeds the latency
        ranking and drops dead models before the first real request."""
        from concurrent.futures import ThreadPoolExecutor
        client = self._get_client()

        def one(model: str):
            t0 = time.monotonic()
            try:
                client.models.generate_content(model=model, contents="Reply with: ok",
                                               config=self._gen_config(model, None))
                self._record_latency(model, time.monotonic() - t0)
                return model, round(time.monotonic() - t0, 2)
            except Exception as e:
                self._note_failure(model, e)
                return model, str(e)[:60]
        models = list(dict.fromkeys(self.models + self.vision_models))
        with ThreadPoolExecutor(max_workers=len(models)) as pool:
            return dict(pool.map(one, models))

    def reset_history(self) -> None:  # history is owned by the session now
        pass


def flatten_tool_history(contents: list) -> list:
    """Rewrite function-call / function-response parts as plain text so a different model can
    continue a task (models reject tool history whose thought signatures they didn't produce)."""
    from google.genai import types
    out = []
    for c in contents:
        parts = []
        for p in (getattr(c, "parts", None) or []):
            if p.function_call:
                args = json.dumps(dict(p.function_call.args or {}), ensure_ascii=False, default=str)
                parts.append(types.Part.from_text(text=f"[I called tool {p.function_call.name} with {args}]"))
            elif p.function_response:
                res = json.dumps(p.function_response.response, ensure_ascii=False, default=str)
                parts.append(types.Part.from_text(text=f"[Result of {p.function_response.name}: {res}]"))
            elif p.text and not p.thought:
                parts.append(types.Part.from_text(text=p.text))
        if parts:
            out.append(types.Content(role=c.role, parts=parts))
    return out


def parse_json_loose(text: str):
    """Parse JSON, tolerating ```json fences or leading prose."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("\n") + 1:] if "\n" in text else text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for open_c, close_c in (("{", "}"), ("[", "]")):
            s, e = text.find(open_c), text.rfind(close_c)
            if s != -1 and e > s:
                try:
                    return json.loads(text[s:e + 1])
                except json.JSONDecodeError:
                    continue
    raise ValueError(f"Could not parse JSON from model output: {text[:200]}")
