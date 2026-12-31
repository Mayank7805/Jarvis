"""
server/app.py — FastAPI + WebSocket server (runs in a daemon thread).

    GET  /health                  component status (used by supervisor + HUD)
    GET  /status, /history, /skills
    POST /command {text, speak}   run a typed command through the same brain as voice
    GET  /world-data              dashboard data (each widget fetched independently)
    GET  /news-summary?index=1    Gemini summary of a headline (dashboard expand)
    GET  /screenshots/{name}      serve a screenshot to the HUD
    WS   /ws                      live events; client may send {"type":"command","text":...}
                                  or {"type":"confirm","turn":7,"answer":"yes"} (the Yes / No buttons)
                                  or {"type":"activate"} (start listening without the wake word)
                                  or {"type":"stop"} (stop speaking now)

Bound to 127.0.0.1 by default: /command can control the PC.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import psutil
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from server.event_bus import event_bus
from server.jarvis_state import JarvisState

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent
state = JarvisState()
_assistant = None  # core.assistant.Assistant, attached by main.py


def attach_assistant(assistant) -> None:
    global _assistant
    _assistant = assistant


class ConnectionManager:
    def __init__(self) -> None:
        self.active: list[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.active:
            self.active.remove(ws)

    async def broadcast(self, event: dict) -> None:
        msg = json.dumps(event, default=str)
        for ws in list(self.active):
            try:
                await asyncio.wait_for(ws.send_text(msg), timeout=2)
            except Exception:
                self.disconnect(ws)


manager = ConnectionManager()


async def _system_info_loop() -> None:
    from llm.router import Connectivity
    psutil.cpu_percent(interval=None)
    proc = psutil.Process()
    net = Connectivity(ttl=20)   # cached TCP check; the HUD shows "NET DOWN" when it fails
    while True:
        try:
            b = psutil.sensors_battery()
            online = await asyncio.to_thread(net.online)
            await manager.broadcast({"event": "system_info", "data": {
                "cpu": psutil.cpu_percent(interval=None), "ram": psutil.virtual_memory().percent,
                "battery": int(b.percent) if b else -1, "charging": bool(b and b.power_plugged),
                "jarvis_mb": round(proc.memory_info().rss / 1e6), "online": online}})
        except Exception as e:
            log.debug("system_info broadcast failed: %s", e)
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    event_bus.set_loop(asyncio.get_running_loop())
    event_bus.set_manager(manager)
    task = asyncio.create_task(_system_info_loop())
    yield
    task.cancel()


app = FastAPI(title="Jarvis API", version="2.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["null", "file://", "http://localhost:8765", "http://127.0.0.1:8765"],
                   allow_methods=["*"], allow_headers=["*"])


# ── health / status ───────────────────────────────────────────────────────

@app.get("/health")
def health() -> dict:
    from core.services import services
    g = services.gemini
    a = _assistant
    return {
        "ok": a is not None and a.ready.is_set(),
        "uptime_s": round(time.time() - (a.started_at if a else time.time())),
        "voice": bool(a and a.voice_enabled),
        "status": state.status,
        "gemini": {"configured": bool(g and g.available), "last_model": g.last_model_used if g else None,
                   "dead_models": sorted(g._dead) if g else []},
        "memory": services.memory is not None,
        "coding_mode": services.state.get("coding_mode", False),
        "ws_clients": len(manager.active),
        "rss_mb": round(psutil.Process().memory_info().rss / 1e6),
        "last_error": a.last_error if a else "",
        "pid": os.getpid(),
    }


@app.get("/status")
def get_status() -> dict:
    return state.get_state()


@app.get("/history")
def get_history(count: int = 10) -> list[dict]:
    return state.get_history(count)


@app.get("/skills")
def get_skills() -> dict:
    return {"skills": state.skills}


class CommandRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    speak: bool = False


@app.post("/command")
def post_command(cmd: CommandRequest) -> dict:
    """Runs in FastAPI's threadpool, so a slow command never blocks the event loop."""
    if _assistant is None or _assistant.router is None:
        raise HTTPException(503, "Jarvis is still starting")
    t0 = time.perf_counter()
    reply = _assistant.process_text(cmd.text, speak=cmd.speak, channel="api")
    return {"text": cmd.text, "reply": reply, "route": _assistant.router.last_route,
            "ms": round((time.perf_counter() - t0) * 1000)}


# ── dashboard ─────────────────────────────────────────────────────────────

@app.get("/world-data")
def world_data() -> dict:
    from skills.world_briefing import get_world_data
    return get_world_data()


@app.get("/market")
def market_state() -> dict:
    """Watchlist with the last signal seen for each item (from background checks / reports).
    Cheap: reads the watchlist file only, never calls the prediction service."""
    from core.config import get_config
    from skills import market
    _, wl, cfg = market._get()
    items = [{"symbol": i["symbol"], "name": market._say_symbol(i["symbol"]), "timeframe": i["timeframe"],
              "signal": i.get("last_signal"), "confidence": i.get("last_confidence"),
              "checked": i.get("last_checked")} for i in wl.items()]
    return {"items": items, "trading_enabled": cfg.trading_enabled,
            "watch_interval_min": cfg.watch_interval_min, "enabled": get_config().market.enabled}


@app.get("/news-summary")
def news_summary(index: int = 0, lang: str = "en") -> dict:
    from skills.world_briefing import summarize_article
    art, summary = summarize_article(index, lang)
    return {"index": index, "summary": summary, "url": (art or {}).get("url", "")}


@app.get("/screenshots/{filename}")
def get_screenshot(filename: str):
    if not re.fullmatch(r"screenshot_[\w-]+\.png", filename):
        raise HTTPException(400, "bad filename")
    path = ROOT / "data" / "screenshots" / filename
    if not path.is_file():
        raise HTTPException(404, "not found")
    return FileResponse(path, media_type="image/png")


# ── websocket ─────────────────────────────────────────────────────────────

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await manager.connect(ws)
    await ws.send_text(json.dumps({"event": "hello", "data": {"status": state.status, "health": health()}}, default=str))
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            kind = msg.get("type")
            if kind == "ping":
                await ws.send_text(json.dumps({"event": "pong", "data": {}}))
            elif kind == "command" and _assistant is not None and msg.get("text"):
                loop = asyncio.get_running_loop()
                loop.run_in_executor(None, _assistant.process_text, str(msg["text"])[:2000], bool(msg.get("speak")), "hud")
            elif kind == "confirm" and _assistant is not None and msg.get("answer") in ("yes", "no"):
                # the HUD's Yes / No buttons: they answer the question they were shown for, or nothing
                loop = asyncio.get_running_loop()
                loop.run_in_executor(None, lambda m=msg: _assistant.process_text(
                    m["answer"], speak=True, channel="hud", confirm=int(m.get("turn") or -1)))
            elif kind == "activate" and _assistant is not None and _assistant.detector is not None:
                _assistant.detector.external_trigger.set()
            elif kind == "stop" and _assistant is not None:
                # HUD STOP = kill switch: stop speech, halt the task (rolls back at its next step) and drop a
                # task paused for a yes.
                if callable(getattr(_assistant, "kill", None)):
                    loop = asyncio.get_running_loop()
                    loop.run_in_executor(None, _assistant.kill)
                else:
                    if getattr(_assistant, "router", None) is not None:
                        _assistant.router.cancel()
                    if _assistant.tts is not None:
                        _assistant.tts.stop()
    except WebSocketDisconnect:
        manager.disconnect(ws)
    except Exception:
        manager.disconnect(ws)


# Browser access to the HUD (http://127.0.0.1:8765/)
_ui = ROOT / "ui"
if (_ui / "dist").exists():
    app.mount("/ui", StaticFiles(directory=str(_ui)), name="ui")

    @app.get("/")
    def index():
        return RedirectResponse(url="/ui/src/index.html")


def start_server(host: str = "127.0.0.1", port: int = 8765) -> None:
    import uvicorn
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)
