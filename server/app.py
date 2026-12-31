"""
server/app.py — FastAPI + WebSocket server (runs in a daemon thread).

    GET  /health                  component status (used by supervisor + HUD)
    GET  /status, /history, /skills
    POST /command {text, speak}   run a typed command through the same brain as voice
    GET  /world-data              dashboard data (each widget fetched independently)
    GET  /news-summary?index=1    Gemini summary of a headline (dashboard expand)
    GET  /screenshots/{name}      serve a screenshot to the HUD
    WS   /ws                      a full snapshot ("hello"), then numbered live events; client may send {"type":"command","text":...}
                                  or {"type":"confirm","turn":7,"answer":"yes"} (the Yes / No buttons)
                                  or {"type":"ui","action":"close_dashboard"|"close_monitor"|"ui_mode","mode":...}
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


class Connection:
    """One HUD window: its own queue, so events reach it in order and a slow window holds up nobody else."""

    MAX_WAITING = 2000

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.since = 0                      # the snapshot it got already contains everything up to here
        self.queue: asyncio.Queue[str] = asyncio.Queue(self.MAX_WAITING)

    async def write(self) -> None:
        try:
            while True:
                await asyncio.wait_for(self.ws.send_text(await self.queue.get()), timeout=5)
        except Exception:  # noqa: BLE001 - gone or stuck: it reconnects and gets a new snapshot
            manager.disconnect(self)
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass


class ConnectionManager:
    """Used on the server's event loop only."""

    def __init__(self) -> None:
        self.active: list[Connection] = []

    async def connect(self, ws: WebSocket) -> Connection:
        await ws.accept()
        conn = Connection(ws)
        info = health()
        snap = event_bus.snapshot()         # nothing awaits between the snapshot and joining: no event is missed
        conn.since = snap["seq"]
        conn.queue.put_nowait(json.dumps({"event": "hello", "data": {**snap, "health": info}}, default=str))
        self.active.append(conn)
        return conn

    def disconnect(self, conn: Connection) -> None:
        if conn in self.active:
            self.active.remove(conn)

    def publish(self, name: str, seq: int, msg: str) -> None:
        for conn in list(self.active):
            if seq <= conn.since or (name == "audio_level" and conn.queue.qsize() > 20):
                continue
            try:
                conn.queue.put_nowait(msg)
            except asyncio.QueueFull:       # hopelessly behind: cut it off, it resyncs when it reconnects
                self.disconnect(conn)
                asyncio.ensure_future(conn.ws.close())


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
            event_bus.broadcast("system_info", {
                "cpu": psutil.cpu_percent(interval=None), "ram": psutil.virtual_memory().percent,
                "battery": int(b.percent) if b else -1, "charging": bool(b and b.power_plugged),
                "jarvis_mb": round(proc.memory_info().rss / 1e6), "online": online})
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
    event_bus.set_loop(None)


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
    conn = await manager.connect(ws)
    writer = asyncio.create_task(conn.write())
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            kind = msg.get("type")
            if kind == "ping":
                conn.queue.put_nowait(json.dumps({"event": "pong", "data": {}}))
            elif kind == "command" and _assistant is not None and msg.get("text"):
                loop = asyncio.get_running_loop()
                loop.run_in_executor(None, _assistant.process_text, str(msg["text"])[:2000], bool(msg.get("speak")), "hud")
            elif kind == "confirm" and _assistant is not None and msg.get("answer") in ("yes", "no"):
                # the HUD's Yes / No buttons: they answer the question they were shown for, or nothing
                loop = asyncio.get_running_loop()
                loop.run_in_executor(None, lambda m=msg: _assistant.process_text(
                    m["answer"], speak=True, channel="hud", confirm=int(m.get("turn") or -1)))
            elif kind == "ui":
                _ui_action(msg)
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
        pass
    except Exception as e:  # noqa: BLE001
        log.debug("HUD connection ended: %s", e)
    finally:
        manager.disconnect(conn)
        writer.cancel()


def _ui_action(msg: dict) -> None:
    """A click on something that is only on screen. Not a command: it must not cancel what Jarvis is doing.
    The HUD changes when the event comes back, so every window agrees."""
    from core.services import services
    action = msg.get("action")
    if action == "close_dashboard":
        services.state["dashboard_open"] = False
        event_bus.broadcast("close_dashboard")
    elif action == "close_monitor":
        event_bus.broadcast("monitor_close")
    elif action == "ui_mode" and msg.get("mode") in ("normal", "dark", "minimal", "hidden"):
        services.state["ui_mode"] = msg["mode"]
        event_bus.broadcast("ui_mode", {"mode": msg["mode"]})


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
