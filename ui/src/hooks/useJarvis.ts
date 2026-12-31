/**
 * hooks/useJarvis.ts — Live connection to the Jarvis backend.
 *
 * One WebSocket at a time, exponential-backoff reconnect (1s → 10s), 15s
 * heartbeat. What is shown comes from hooks/events.ts, from the backend's events only: the actions here
 * just send a message, and the screen changes when the backend answers. This file adds what belongs to this
 * window alone: the connection, and banners and toasts that time out.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { INITIAL, newId, reduce } from "./events";
import type { JarvisEvent, JarvisState, ProactiveAlert, Toast, UiMode } from "./events";

export * from "./events";

export const API = "http://127.0.0.1:8765";

/** Live mic level (0-1) from the backend's "audio_level" events. Written outside React state so the
 * orb can read it every frame without re-rendering the app 20 times a second. */
export const audioLevel = { mic: 0, at: 0 };
const WS_URL = "ws://127.0.0.1:8765/ws";

export interface JarvisApi extends JarvisState {
  sendCommand: (text: string, speak?: boolean) => void;
  /** the Yes / No buttons: answers the question on screen, never a later one */
  answer: (a: "yes" | "no") => void;
  activate: () => void;
  stopSpeaking: () => void;
  stopAgent: () => void;
  closeMonitor: () => void;
  dismissAlert: (id: number) => void;
  dismissToast: (id: number) => void;
  closeDashboard: () => void;
  setUiMode: (m: UiMode) => void;
}

export function useJarvis(): JarvisApi {
  const [state, setState] = useState<JarvisState>(INITIAL);
  const wsRef = useRef<WebSocket | null>(null);

  const toast = useCallback((message: string, kind: Toast["kind"] = "error") => {
    const id = newId();
    setState((s) => ({ ...s, toasts: [...s.toasts.slice(-3), { id, message, kind }] }));
    setTimeout(() => setState((s) => ({ ...s, toasts: s.toasts.filter((t) => t.id !== id) })), 6000);
  }, []);

  useEffect(() => {
    let alive = true;
    let retry = 1000;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let heartbeat: ReturnType<typeof setInterval> | null = null;
    let everConnected = false;

    const connect = () => {
      if (!alive) return;
      const ws = new WebSocket(WS_URL);
      wsRef.current = ws;
      ws.onopen = () => {
        retry = 1000;
        if (everConnected) toast("Reconnected to Jarvis core.", "info");
        everConnected = true;
        heartbeat = setInterval(() => ws.readyState === 1 && ws.send(JSON.stringify({ type: "ping" })), 15000);
      };
      ws.onmessage = (ev) => {
        try {
          handle(JSON.parse(ev.data));
        } catch {
          /* ignore malformed */
        }
      };
      ws.onclose = () => {
        if (heartbeat) clearInterval(heartbeat);
        setState((s) => ({ ...s, isConnected: false, status: "offline" }));
        if (!alive) return;
        reconnectTimer = setTimeout(connect, retry);
        retry = Math.min(retry * 2, 10000);
      };
      ws.onerror = () => ws.close();
    };

    const handle = (msg: JarvisEvent) => {
      const d = msg.data || {};
      if (msg.event === "audio_level") {
        audioLevel.mic = Number(d.v) || 0;
        audioLevel.at = performance.now();
        return;
      }
      if (msg.event === "error") toast(d.message || "Something went wrong.");
      if (msg.event === "takeover") toast("You took over: Jarvis stopped.", "info");
      if (msg.event === "late_step") toast(d.message || "", "info");
      if (msg.event === "proactive_alert") {
        const id = newId();
        const sev = (d.severity || "info") as ProactiveAlert["severity"];
        if (sev !== "critical") {
          setTimeout(() => setState((s) => ({ ...s, alerts: s.alerts.filter((a) => a.id !== id) })), sev === "warning" ? 12000 : 8000);
        }
        setState((s) => ({ ...s, alerts: [...s.alerts.slice(-2), { id, type: d.type || "info", message: d.message || "", severity: sev }] }));
      }
      setState((s) => reduce(s, msg));
    };

    connect();
    return () => {
      alive = false;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (heartbeat) clearInterval(heartbeat);
      wsRef.current?.close();
    };
  }, [toast]);

  const send = useCallback((payload: object) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
      return true;
    }
    toast("Jarvis core is offline — reconnecting…");
    return false;
  }, [toast]);

  return {
    ...state,
    sendCommand: (text, speak = true) => { if (text.trim()) send({ type: "command", text: text.trim(), speak }); },
    answer: (a) => { if (state.confirm) send({ type: "confirm", turn: state.confirm.turn, answer: a }); },
    activate: () => { send({ type: "activate" }); },
    stopSpeaking: () => { send({ type: "stop" }); },
    stopAgent: () => { send({ type: "stop" }); },
    closeMonitor: () => { send({ type: "ui", action: "close_monitor" }); },
    dismissAlert: (id) => setState((s) => ({ ...s, alerts: s.alerts.filter((a) => a.id !== id) })),
    dismissToast: (id) => setState((s) => ({ ...s, toasts: s.toasts.filter((t) => t.id !== id) })),
    closeDashboard: () => { send({ type: "ui", action: "close_dashboard" }); },
    setUiMode: (m) => { send({ type: "ui", action: "ui_mode", mode: m }); },
  };
}
