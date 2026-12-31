"""
skills/research.py — Look things up on the web without opening a browser, and show the answer with its
sources on Jarvis's own screen (the World Monitor), not in Chrome.

Providers, tried in order until one answers:
  tavily   Tavily search API, built for assistants (needs TAVILY_API_KEY in .env; free tier ~1,000/month)
  gemini   Gemini with Google Search grounding (free tier is only ~20 requests/day)
  ddgs     the `ddgs` package (no key; DuckDuckGo / Bing / others), used only if it is installed

Search result pages can't be scraped by Jarvis's own browser: Google shows automated browsers a captcha and
headless Bing returns junk, so the browser is never used as a search engine.
"""

from __future__ import annotations

import logging
import os
import re
import time
from urllib.parse import urlparse

import requests

from core.agent.registry import ToolResult

log = logging.getLogger(__name__)

_COOLDOWN_S = 300
_off_until: dict[str, float] = {}


def _emit(event: str, data: dict) -> None:
    try:
        from server.event_bus import event_bus
        event_bus.broadcast(event, data)
    except Exception as e:
        log.debug("HUD event %s not sent: %s", event, e)


def _domain(url: str) -> str:
    return urlparse(url).netloc.removeprefix("www.") if url else ""


# ── providers: each returns (answer or "", [{"title", "url", "snippet"}]) or raises ──

def _tvly_cli() -> str | None:
    """The Tavily CLI (npm i -g @tavily/cli; signed in with `tvly login`), which renews its own sign-in."""
    import shutil
    found = shutil.which("tvly")
    if found:
        return found
    guess = os.path.expandvars(r"%APPDATA%\npm\tvly.cmd")
    return guess if os.path.exists(guess) else None


def _tavily_cli(query: str) -> dict:
    import json
    import subprocess
    cli = _tvly_cli()
    if not cli or not os.path.exists(os.path.expanduser("~/.tavily/config.json")):
        raise LookupError("Tavily not set up: no TAVILY_API_KEY and no signed-in tvly CLI")
    # the query goes through stdin ("-"), so quotes and & | ^ in it can't confuse the .cmd wrapper
    p = subprocess.run([cli, "search", "-", "--max-results", "6", "--json"],
                       input=query, capture_output=True, text=True, encoding="utf-8", timeout=30,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode != 0:
        raise RuntimeError(f"tvly: {(p.stderr or p.stdout).strip()[:150]}")
    return json.loads(p.stdout)


def _tavily(query: str) -> tuple[str, list[dict]]:
    key = os.environ.get("TAVILY_API_KEY", "").strip()
    if key:
        r = requests.post("https://api.tavily.com/search", timeout=15,
                          headers={"Authorization": f"Bearer {key}"},
                          json={"query": query, "include_answer": "basic", "max_results": 6, "search_depth": "basic"})
        if not r.ok:
            raise RuntimeError(f"Tavily {r.status_code}: {r.text[:120]}")
        d = r.json()
    else:
        d = _tavily_cli(query)
    sources = [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": (x.get("content") or "")[:400]}
               for x in d.get("results") or []]
    return (d.get("answer") or "").strip(), sources


def _gemini(query: str) -> tuple[str, list[dict]]:
    from core.services import services
    g = services.get_gemini()
    if g is None:
        raise LookupError("Gemini not configured")
    answer = g.search_and_answer(query)
    answer = re.sub(r"\s*\(Sources: [^)]*\)\s*$", "", answer)    # the sources are listed separately
    return answer, list(getattr(g, "last_sources", []) or [])


def _ddgs(query: str) -> tuple[str, list[dict]]:
    try:
        from ddgs import DDGS
    except ImportError:
        raise LookupError("ddgs package not installed") from None
    res = DDGS().text(query, region="in-en", max_results=6) or []
    return "", [{"title": x.get("title", ""), "url": x.get("href", ""), "snippet": (x.get("body") or "")[:400]}
                for x in res]


PROVIDERS = {"tavily": _tavily, "gemini": _gemini, "ddgs": _ddgs}


def search(query: str, order: tuple[str, ...] = ("tavily", "gemini", "ddgs")) -> dict:
    """{"answer", "sources", "provider"} from the first provider that returns something; raises if none did."""
    errors = []
    for name in order:
        if time.time() < _off_until.get(name, 0):
            continue
        try:
            answer, sources = PROVIDERS[name](query)
        except LookupError as e:          # not configured: skip quietly
            errors.append(f"{name}: {e}")
            continue
        except Exception as e:            # quota, network: cool down so every question doesn't pay for it
            _off_until[name] = time.time() + _COOLDOWN_S
            errors.append(f"{name}: {str(e)[:120]}")
            log.warning("Search provider %s failed: %s", name, str(e)[:160])
            continue
        sources = [s for s in sources if s.get("url") or s.get("title")]
        if answer or sources:
            return {"answer": answer, "sources": sources[:6], "provider": name}
        errors.append(f"{name}: no results")
    raise RuntimeError("; ".join(errors) or "no search provider available")


def web_research(query: str) -> ToolResult:
    """Search the web, show the answer and sources in the World Monitor, return them to the model."""
    query = (query or "").strip()
    if not query:
        return ToolResult(False, "What should I look up?")
    try:
        res = search(query)
    except Exception as e:
        return ToolResult(False, "I couldn't search the web right now (" + str(e)[:200] + "). Do not answer from "
                                 "memory as if it were checked; tell the user the search isn't available. To fix it "
                                 "for good, add a free TAVILY_API_KEY to .env.")
    _emit("monitor_answer", {"query": query, "answer": res["answer"], "provider": res["provider"],
                             "sources": [{"title": s.get("title", ""), "url": s.get("url", ""), "site": _domain(s.get("url", "")),
                                          "snippet": s.get("snippet", "")} for s in res["sources"]]})
    lines = []
    if res["answer"]:
        lines.append(f"Answer: {res['answer']}")
    for i, s in enumerate(res["sources"], 1):
        lines.append(f"[{i}] {s.get('title', '')} ({_domain(s.get('url', ''))}): {s.get('snippet', '')}")
    lines.append("(Shown with its sources in the World Monitor. Answer from these results only; say which "
                 "source a figure comes from.)")
    return ToolResult(True, "\n".join(lines), data=res)
