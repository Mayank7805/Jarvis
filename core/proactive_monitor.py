"""
core/proactive_monitor.py — Background alerts and suggestions.

  * battery / RAM / CPU alerts with per-type cooldowns
  * break reminder after N minutes of continuous activity
  * once-a-day morning briefing
  * routine suggestions learned from ChromaDB ("You usually check git status around now")
  * coding mode: only critical alerts are spoken; others show as a HUD banner
  * never interrupts: waits while Jarvis speaks, a conversation is active, or the
    user spoke in the last 20 s. Stale alerts are dropped, not replayed later.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime

import psutil

from core.audio_state import audio_state
from core.config import ProactiveCfg

log = logging.getLogger(__name__)


@dataclass
class Alert:
    kind: str
    message: str
    severity: str = "info"     # info | warning | critical
    created: float = 0.0
    ttl: float = 600


class ProactiveMonitor:
    COOLDOWNS = {"battery_low": 900, "battery_critical": 300, "battery_full": 6 * 3600, "ram_high": 900,
                 "cpu_high": 900, "break": 0, "routine": 3 * 3600, "late_night": 4 * 3600}

    def __init__(self, cfg: ProactiveCfg, tts, event_bus, user_name: str = "Mayank", city: str = "Delhi",
                 speak_lock: threading.Lock | None = None) -> None:
        self.cfg = cfg
        self.tts = tts
        self.bus = event_bus
        self.name = user_name
        self.city = city
        self.turn_lock = speak_lock      # assistant turn lock: never speak over a turn
        self._last: dict[str, float] = {}
        self._queue: list[Alert] = []
        self._qlock = threading.Lock()
        self._stop = threading.Event()
        self._cpu_streak = 0
        self._active_since = time.time()
        self._last_input_check = time.time()
        self._market_last = 0.0
        self._market_busy = False
        self._report_busy = False

    # ── lifecycle ─────────────────────────────

    def start(self) -> None:
        threading.Thread(target=self._run, name="proactive", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        self._stop.wait(20)  # let startup finish
        while not self._stop.is_set():
            try:
                self.run_checks()
                self.flush()
            except Exception:
                log.exception("Proactive cycle failed")
            # flush more often than we check, so queued alerts go out soon after the user goes quiet
            for _ in range(max(1, self.cfg.check_interval_s // 10)):
                if self._stop.wait(10):
                    return
                self.flush()

    # ── checks ────────────────────────────────

    def run_checks(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        self.check_briefing(now)
        self.check_battery()
        self.check_ram()
        self.check_cpu()
        self.check_break()
        self.check_routine(now)
        self.check_market()
        self.check_daily_report(now)
        if 1 <= now.hour < 4:
            self.queue("late_night", f"It's {now:%I:%M %p}, {self.name}. Don't forget to sleep.")

    def check_market(self) -> None:
        """Re-check the market watchlist every market.watch_interval_min, off the monitor thread
        so a slow prediction service never delays battery/RAM alerts."""
        from core.config import get_config
        mcfg = get_config().market
        if not mcfg.enabled or self._market_busy:
            return
        if time.time() - self._market_last < mcfg.watch_interval_min * 60:
            return
        self._market_last = time.time()
        self._market_busy = True

        def run() -> None:
            try:
                from skills import market
                client, wl, _ = market._get()
                if not wl.items():
                    return
                msgs = market.check_watchlist(client, wl, mcfg.alert_confidence)
                if msgs:  # one combined alert: the queue keeps only the latest alert per kind
                    self.queue("market", " ".join(msgs), "warning", ttl=1800, force=True)
            except Exception:
                log.exception("Market watch failed")
            finally:
                self._market_busy = False
        threading.Thread(target=run, name="market-watch", daemon=True).start()

    def check_briefing(self, now: datetime) -> None:
        from core import briefing
        if briefing.should_brief(self.cfg.briefing_after_hour, now):
            briefing.mark_briefed(now.date())
            text = briefing.generate_briefing(self.name, self.city)
            self.queue("briefing", text, "info", ttl=3 * 3600, force=True)

    def check_battery(self) -> None:
        b = psutil.sensors_battery()
        if not b:
            return
        pct, plugged = b.percent, b.power_plugged
        if not plugged and pct <= self.cfg.battery_critical:
            self.queue("battery_critical", f"Battery critical at {pct:.0f} percent. Plug in now.", "critical")
        elif not plugged and pct <= self.cfg.battery_low:
            self.queue("battery_low", f"{self.name}, battery is at {pct:.0f} percent.", "warning")
        elif plugged and pct >= 100:
            self.queue("battery_full", "Battery is full, you can unplug.", "info")

    def check_ram(self) -> None:
        vm = psutil.virtual_memory()
        if vm.percent >= self.cfg.ram_high:
            top = self._top_memory_process()
            extra = f" {top} is using the most." if top else ""
            self.queue("ram_high", f"Memory is at {vm.percent:.0f} percent.{extra}", "warning")

    @staticmethod
    def _top_memory_process() -> str:
        try:
            procs = sorted(psutil.process_iter(["name", "memory_info"]),
                           key=lambda p: p.info["memory_info"].rss if p.info.get("memory_info") else 0, reverse=True)
            return procs[0].info["name"].removesuffix(".exe") if procs else ""
        except Exception:
            return ""

    def check_cpu(self) -> None:
        cpu = psutil.cpu_percent(interval=1)
        self._cpu_streak = self._cpu_streak + 1 if cpu >= self.cfg.cpu_high else 0
        if self._cpu_streak >= 3:
            self._cpu_streak = 0
            self.queue("cpu_high", f"CPU has been above {self.cfg.cpu_high} percent for a few minutes.", "warning")

    def check_break(self) -> None:
        idle = _seconds_since_input()
        if idle is not None and idle > 300:   # 5 min away from keyboard counts as a break
            self._active_since = time.time()
            return
        if time.time() - self._active_since >= self.cfg.break_reminder_minutes * 60:
            self._active_since = time.time()
            mins = self.cfg.break_reminder_minutes
            self.queue("break", f"You've been at it for {mins // 60} hour{'s' if mins >= 120 else ''}"
                       f"{' and ' + str(mins % 60) + ' minutes' if mins % 60 else ''}. Time to stretch and rest your eyes.")

    def check_routine(self, now: datetime) -> None:
        from core.services import services
        if not self.cfg.routine_suggestions or services.memory is None:
            return
        cmd = services.memory.routine_suggestion(now)
        if cmd:
            self.queue("routine", f"You usually say '{cmd}' around this time. Want me to do it?", "info", ttl=900)

    # ── queue & delivery ──────────────────────

    def queue(self, kind: str, message: str, severity: str = "info", ttl: float = 600, force: bool = False) -> bool:
        now = time.time()
        if not force and now - self._last.get(kind, 0) < self.COOLDOWNS.get(kind, 600):
            return False
        self._last[kind] = now
        log.info("Alert [%s/%s]: %s", kind, severity, message)
        self.bus.broadcast("proactive_alert", {"type": kind, "message": message, "severity": severity})
        from core.services import services
        self._to_phone(kind, message)
        if services.state.get("coding_mode") and severity != "critical" and kind != "briefing":
            return True  # banner only
        with self._qlock:
            self._queue = [a for a in self._queue if a.kind != kind]
            self._queue.append(Alert(kind, message, severity, now, ttl))
        return True

    @staticmethod
    def _to_phone(kind: str, message: str) -> None:
        from core.config import get_config
        from core.services import services
        bot = services.telegram
        if bot is not None and kind in get_config().telegram.forward_alerts:
            threading.Thread(target=bot.send, args=(message,), name="telegram-send", daemon=True).start()

    def check_daily_report(self, now: datetime) -> None:
        from core.config import get_config
        from core.services import services
        hour = get_config().telegram.daily_report_hour
        if services.telegram is None or hour is None or self._report_busy:
            return
        from skills import telegram_bot
        if not telegram_bot.daily_report_due(hour, now):
            return
        telegram_bot.mark_daily_report(now.date())
        self._report_busy = True

        def run() -> None:
            try:
                services.telegram.send(telegram_bot.build_daily_report())
            except Exception:
                log.exception("Daily report failed")
            finally:
                self._report_busy = False
        threading.Thread(target=run, name="daily-report", daemon=True).start()

    def flush(self) -> None:
        with self._qlock:
            now = time.time()
            self._queue = [a for a in self._queue if now - a.created < a.ttl]
            if not self._queue:
                return
            critical_first = sorted(self._queue, key=lambda a: a.severity != "critical")
            alert = critical_first[0]
        if alert.severity != "critical" and audio_state.busy():
            return
        if self.tts is None:
            return
        if self.turn_lock is not None and not self.turn_lock.acquire(timeout=0.1):
            return
        try:
            with self._qlock:
                if alert in self._queue:
                    self._queue.remove(alert)
            self.bus.broadcast("speaking", {"proactive": True})
            self.tts.speak(alert.message)
            self.bus.broadcast("idle", {})
        finally:
            if self.turn_lock is not None:
                self.turn_lock.release()


def _seconds_since_input() -> float | None:
    """Seconds since last keyboard/mouse input (Windows GetLastInputInfo)."""
    try:
        import ctypes

        class LII(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
        lii = LII()
        lii.cbSize = ctypes.sizeof(LII)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        return (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) / 1000.0
    except Exception:
        return None
