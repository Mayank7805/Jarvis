/**
 * hooks/useJarvis.ts — Live connection to the Jarvis backend.
 *
 * One WebSocket at a time, exponential-backoff reconnect (1s → 10s), 15s
 * heartbeat. Keeps a live transcript, alert banners, toasts, boot progress and
 * UI mode, and exposes actions to send typed commands or start listening.
 */

import { useCallback, useEffect, useRef, useState } from "react";

export type JarvisStatus =
  | "idle" | "listening" | "transcribing" | "thinking" | "speaking" | "wake_detected" | "offline";

export type UiMode = "normal" | "dark" | "minimal" | "hidden";

export interface SystemInfo { cpu: number; ram: number; battery: number; charging?: boolean; jarvis_mb?: number; online?: boolean }
export interface WorldMonitorData { type: string; payload: Record<string, any> }
export interface ProactiveAlert { id: number; type: string; message: string; severity: "info" | "warning" | "critical" }
export interface Toast { id: number; message: string; kind: "error" | "info" }
export interface TranscriptLine { id: number; role: "user" | "jarvis"; text: string; partial?: boolean }
export interface MonitorView { kind: "embed" | "image"; url: string; title: string }
export interface MonitorLocation { lat: number; lon: number; accuracy_m: number; label: string; approximate: boolean }
export interface MonitorSource { title: string; url: string; site: string; snippet: string }
/** A web answer Jarvis researched itself (skills/research.py), shown with its sources. */
export interface MonitorAnswer { query: string; answer: string; provider: string; sources: MonitorSource[] }
export interface GeoPoint { lat: number; lon: number; label: string }
export interface RouteOption { coords: [number, number][]; distance: string; duration: string; via: string[] }
/** A route Jarvis worked out (skills/directions.py), drawn on the World Monitor map. */
export interface MonitorRoute { mode: string; from: GeoPoint; to: GeoPoint; routes: RouteOption[] }
export interface Place { name: string; lat: number; lon: number; distance_m: number; kind: string; hours: string }
export interface MonitorPlaces { query: string; center: GeoPoint; places: Place[] }
/** What the World Monitor is showing. At most one of these is set; all null = the world map and feed. */
export interface MonitorState {
  view: MonitorView | null; location: MonitorLocation | null;
  answer: MonitorAnswer | null; route: MonitorRoute | null; places: MonitorPlaces | null;
}
export const EMPTY_MONITOR: MonitorState = { view: null, location: null, answer: null, route: null, places: null };
export interface AgentStep {
  index: number; tool: string; args: Record<string, any>; status: "running" | "ok" | "failed" | "confirm"; message: string;
  tier?: number;                 // risk tier 0 read-only · 1 reversible · 2 sensitive · 3 destructive
  simulated?: boolean;           // dry run: not executed
}
export interface AgentRun {
  active: boolean;
  goal: string;
  plan: string;
  thoughts: string[];
  steps: AgentStep[];
  outcome: string;               // "", done | cancelled | limit | needs_confirmation
  subgoals: string[];            // the model's live plan (update_plan)
  current: number;               // index of the sub-goal in progress
  confidence: number | null;     // 0-1, the model's own estimate
  assumptions: string;
  dryRun: boolean;
  limit: string;                 // which budget stopped it (steps, time, model_calls, files, retries)
  rolledBack: string[];          // what the kill switch / "undo that" took back
}

export interface JarvisState {
  status: JarvisStatus;
  isConnected: boolean;
  bootStage: string;              // "", "brain", "voice", "warmup", "ready"
  voiceEnabled: boolean;
  transcript: TranscriptLine[];
  lastQuery: string;
  lastResponse: string;
  systemInfo: SystemInfo;
  skillMatched: string;
  worldMonitor: WorldMonitorData;
  dashboardOpen: boolean;
  /** voice "open / hide the world monitor": the HUD shows or hides its panel */
  monitorPanel: { open: boolean; at: number } | null;
  expandedNewsIndex: number | null;
  expandedSummary: string;
  alerts: ProactiveAlert[];
  toasts: Toast[];
  uiMode: UiMode;
  codingMode: boolean;
  confirmPrompt: string;
  /** the last-chance pause after a yes ("Sending it in 3 s"), while it runs */
  countdown: { what: string; seconds: number; at: number } | null;
  agentStep: string;
  agent: AgentRun;
  monitor: MonitorState;
}

const NO_AGENT: AgentRun = {
  active: false, goal: "", plan: "", thoughts: [], steps: [], outcome: "",
  subgoals: [], current: 0, confidence: null, assumptions: "", dryRun: false, limit: "", rolledBack: [],
};

function upsertStep(steps: AgentStep[], d: Record<string, any>, patch: Partial<AgentStep>): AgentStep[] {
  const i = steps.findIndex((s) => s.index === d.index);
  if (i === -1) {
    return [...steps, { index: d.index ?? steps.length, tool: d.tool || "", args: d.args || {}, status: "running", message: "", ...patch }];
  }
  const next = steps.slice();
  next[i] = { ...next[i], ...patch };
  return next;
}

const INITIAL: JarvisState = {
  status: "offline", isConnected: false, bootStage: "", voiceEnabled: true,
  transcript: [], lastQuery: "", lastResponse: "",
  systemInfo: { cpu: 0, ram: 0, battery: -1 }, skillMatched: "",
  worldMonitor: { type: "idle", payload: {} }, dashboardOpen: false, monitorPanel: null, expandedNewsIndex: null, expandedSummary: "",
  alerts: [], toasts: [], uiMode: "normal", codingMode: false, confirmPrompt: "", countdown: null, agentStep: "", agent: NO_AGENT,
  monitor: EMPTY_MONITOR,
};

export const API = "http://127.0.0.1:8765";

/** Live mic level (0-1) from the backend's "audio_level" events. Written outside React state so the
 * orb can read it every frame without re-rendering the app 20 times a second. */
export const audioLevel = { mic: 0, at: 0 };
const WS_URL = "ws://127.0.0.1:8765/ws";
let nextId = 1;

export interface JarvisApi extends JarvisState {
  sendCommand: (text: string, speak?: boolean) => void;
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
    const id = nextId++;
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
        setState((s) => ({ ...s, isConnected: true, status: s.status === "offline" ? "idle" : s.status }));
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

    const pushTranscript = (s: JarvisState, role: TranscriptLine["role"], text: string, partial = false) => {
      const lines = [...s.transcript];
      const last = lines[lines.length - 1];
      if (role === "jarvis" && last && last.role === "jarvis" && last.partial) {
        lines[lines.length - 1] = { ...last, text: partial ? `${last.text} ${text}`.trim() : text, partial };
      } else {
        lines.push({ id: nextId++, role, text, partial });
      }
      return lines.slice(-12);
    };

    const handle = (msg: { event: string; data?: Record<string, any> }) => {
      const d = msg.data || {};
      if (msg.event === "audio_level") {
        audioLevel.mic = Number(d.v) || 0;
        audioLevel.at = performance.now();
        return;
      }
      if (msg.event === "error") toast(d.message || "Something went wrong.");
      if (msg.event === "takeover") toast("You took over: Jarvis stopped.", "info");
      if (msg.event === "proactive_alert") {
        const id = nextId++;
        const sev = (d.severity || "info") as ProactiveAlert["severity"];
        if (sev !== "critical") {
          setTimeout(() => setState((s) => ({ ...s, alerts: s.alerts.filter((a) => a.id !== id) })), sev === "warning" ? 12000 : 8000);
        }
        setState((s) => ({ ...s, alerts: [...s.alerts.slice(-2), { id, type: d.type || "info", message: d.message || "", severity: sev }] }));
        return;
      }
      setState((s) => {
        switch (msg.event) {
          case "hello":
            return { ...s, status: (d.status as JarvisStatus) || "idle", voiceEnabled: d.health?.voice ?? true,
                     bootStage: d.health?.ok ? "ready" : s.bootStage || "brain", codingMode: !!d.health?.coding_mode };
          case "boot":
            return { ...s, bootStage: d.stage || s.bootStage, voiceEnabled: d.voice ?? s.voiceEnabled };
          case "idle":
          case "listening":
          case "transcribing":
          case "thinking":
          case "speaking":
          case "wake_detected":
            return { ...s, status: msg.event as JarvisStatus, agentStep: msg.event === "idle" ? "" : s.agentStep,
                     confirmPrompt: msg.event === "listening" ? s.confirmPrompt : s.confirmPrompt };
          case "transcribed":
            return { ...s, lastQuery: d.text || "", transcript: pushTranscript(s, "user", d.text || ""), skillMatched: "" };
          case "partial_response":
            return { ...s, transcript: pushTranscript(s, "jarvis", d.text || "", true) };
          case "responding":
            return { ...s, lastResponse: d.text || "", transcript: pushTranscript(s, "jarvis", d.text || "", false),
                     confirmPrompt: s.confirmPrompt && d.text !== s.confirmPrompt ? "" : s.confirmPrompt };
          case "confirm_request":
            return { ...s, confirmPrompt: d.prompt || "" };
          case "countdown":
            return { ...s, confirmPrompt: "", countdown: { what: d.what || "Going ahead", seconds: Number(d.seconds) || 3, at: Date.now() } };
          case "countdown_end":
            return { ...s, countdown: null };
          case "monitor_view":
            return { ...s, monitor: { ...EMPTY_MONITOR, view: { kind: d.kind === "image" ? "image" : "embed", url: d.url || "", title: d.title || "" } } };
          case "monitor_location":
            return { ...s, monitor: { ...EMPTY_MONITOR, location: { lat: d.lat, lon: d.lon, accuracy_m: d.accuracy_m ?? 0, label: d.label || "", approximate: !!d.approximate } } };
          case "monitor_answer":
            return { ...s, monitor: { ...EMPTY_MONITOR, answer: { query: d.query || "", answer: d.answer || "", provider: d.provider || "",
                                                                  sources: Array.isArray(d.sources) ? d.sources : [] } } };
          case "monitor_route":
            return Array.isArray(d.routes) && d.routes.length && d.from && d.to
              ? { ...s, monitor: { ...EMPTY_MONITOR, route: d as MonitorRoute } } : s;
          case "monitor_places":
            return d.center ? { ...s, monitor: { ...EMPTY_MONITOR, places: { query: d.query || "", center: d.center,
                                                                              places: Array.isArray(d.places) ? d.places : [] } } } : s;
          case "monitor_close":
            return { ...s, monitor: EMPTY_MONITOR };
          case "agent_start":
            return { ...s, agent: { ...NO_AGENT, active: true, goal: d.goal || "", dryRun: !!d.dry_run } };
          case "agent_plan_update":
            return { ...s, agent: { ...s.agent, subgoals: d.steps || [], current: d.current ?? 0,
                                    confidence: typeof d.confidence === "number" ? d.confidence : s.agent.confidence,
                                    assumptions: d.assumptions || s.agent.assumptions } };
          case "agent_rollback":
            return { ...s, agent: { ...s.agent, rolledBack: [...s.agent.rolledBack, ...(d.undone || [])] } };
          case "agent_plan":
            return { ...s, agent: { ...s.agent, plan: d.text || "" } };
          case "agent_thought":
            return { ...s, agent: { ...s.agent, thoughts: [...s.agent.thoughts.slice(-4), d.text || ""] } };
          case "agent_step": {
            if (d.total !== undefined) {  // one-shot executor (agent loop disabled)
              return { ...s, agentStep: `${(d.index ?? 0) + 1}/${d.total} · ${String(d.tool || "").replace(/_/g, " ")}` };
            }
            const status = d.status === "confirm" ? "confirm" : "running";
            return { ...s, agent: { ...s.agent, active: true, steps: upsertStep(s.agent.steps, d,
              { status, tool: d.tool, args: d.args || {}, tier: d.tier, simulated: !!d.simulated }) } };
          }
          case "agent_step_done":
            return { ...s, agent: { ...s.agent, steps: upsertStep(s.agent.steps, d, { status: d.ok ? "ok" : "failed", message: d.message || "" }) } };
          case "agent_done":
            return { ...s, agent: { ...s.agent, active: false, outcome: d.status || "done", limit: d.limit || "",
                                    rolledBack: d.rolled_back?.length ? d.rolled_back : s.agent.rolledBack } };
          case "agent_result":
            return d.status === "needs_confirmation"
              ? { ...s, agent: { ...s.agent, active: false, outcome: "needs_confirmation" } } : s;
          case "skill_matched":
            return { ...s, skillMatched: d.skill || "" };
          case "system_info":
            return { ...s, systemInfo: { cpu: d.cpu ?? 0, ram: d.ram ?? 0, battery: d.battery ?? -1, charging: d.charging, jarvis_mb: d.jarvis_mb, online: d.online } };
          case "content_update":
            return { ...s, worldMonitor: { type: d.type || "idle", payload: d.payload || {} } };
          case "open_dashboard":
            return { ...s, dashboardOpen: true, expandedNewsIndex: null, expandedSummary: "" };
          case "close_dashboard":
            return { ...s, dashboardOpen: false, expandedNewsIndex: null, expandedSummary: "" };
          case "expand_news":
            return { ...s, dashboardOpen: true, expandedNewsIndex: d.index ?? null, expandedSummary: d.summary || "" };
          case "monitor_panel":
            return { ...s, monitorPanel: { open: !!d.open, at: Date.now() } };
          case "ui_mode":
            return { ...s, uiMode: (d.mode as UiMode) || "normal", codingMode: d.coding_mode ?? s.codingMode };
          default:
            return s;
        }
      });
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
    activate: () => { send({ type: "activate" }); },
    stopSpeaking: () => { send({ type: "stop" }); },
    stopAgent: () => { send({ type: "stop" }); },
    closeMonitor: () => setState((s) => ({ ...s, monitor: EMPTY_MONITOR })),
    dismissAlert: (id) => setState((s) => ({ ...s, alerts: s.alerts.filter((a) => a.id !== id) })),
    dismissToast: (id) => setState((s) => ({ ...s, toasts: s.toasts.filter((t) => t.id !== id) })),
    closeDashboard: () => { setState((s) => ({ ...s, dashboardOpen: false })); send({ type: "command", text: "close dashboard", speak: false }); },
    setUiMode: (m) => setState((s) => ({ ...s, uiMode: m })),
  };
}
