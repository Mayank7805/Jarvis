/**
 * hooks/events.ts — What the HUD shows, worked out from the backend's events and nothing else.
 *
 * reduce(state, event) is the only thing that changes it. A "hello" (sent on every connect) starts over from the
 * backend's snapshot, then live events follow in order of their number; an event that is already in the snapshot is
 * skipped. The status is only ever the backend's "state" event (core/state.py).
 */

export type JarvisStatus =
  | "idle" | "listening" | "thinking" | "running_tool" | "speaking" | "offline";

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
  /** the tool behind status "running_tool" */
  tool: string;
  isConnected: boolean;
  /** number of the last event applied; anything up to it is old */
  seq: number;
  bootStage: string;              // "", "brain", "voice", "warmup", "ready"
  voiceEnabled: boolean;
  transcript: TranscriptLine[];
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
  /** the question Jarvis is waiting on, and the turn that asked it */
  confirm: { prompt: string; turn: number } | null;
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

export const INITIAL: JarvisState = {
  status: "offline", tool: "", isConnected: false, seq: 0, bootStage: "", voiceEnabled: true,
  transcript: [],
  systemInfo: { cpu: 0, ram: 0, battery: -1 }, skillMatched: "",
  worldMonitor: { type: "idle", payload: {} }, dashboardOpen: false, monitorPanel: null, expandedNewsIndex: null, expandedSummary: "",
  alerts: [], toasts: [], uiMode: "normal", codingMode: false, confirm: null, countdown: null, agentStep: "", agent: NO_AGENT,
  monitor: EMPTY_MONITOR,
};

let nextId = 1;
export const newId = () => nextId++;

export interface JarvisEvent { event: string; data?: Record<string, any>; seq?: number }

function pushTranscript(s: JarvisState, role: TranscriptLine["role"], text: string, partial = false): TranscriptLine[] {
  const lines = [...s.transcript];
  const last = lines[lines.length - 1];
  if (role === "jarvis" && last && last.role === "jarvis" && last.partial) {
    lines[lines.length - 1] = { ...last, text: partial ? `${last.text} ${text}`.trim() : text, partial };
  } else {
    lines.push({ id: nextId++, role, text, partial });
  }
  return lines.slice(-12);
}

/** A reply that was cut short stays as far as it got, and nothing is added to it any more. */
function endPartial(lines: TranscriptLine[]): TranscriptLine[] {
  const last = lines[lines.length - 1];
  return last?.partial ? [...lines.slice(0, -1), { ...last, partial: false }] : lines;
}

/** Start over from the backend's snapshot. Only banners and toasts, which time out by themselves, are kept. */
function fromSnapshot(s: JarvisState, d: Record<string, any>): JarvisState {
  let next: JarvisState = {
    ...INITIAL, isConnected: true, alerts: s.alerts, toasts: s.toasts, systemInfo: s.systemInfo,
    voiceEnabled: d.health?.voice ?? true, bootStage: d.health?.ok ? "ready" : "brain", codingMode: !!d.health?.coding_mode,
    transcript: (d.transcript || []).map((l: any) => ({ id: nextId++, role: l.role === "user" ? "user" : "jarvis", text: l.text || "", partial: false })),
  };
  for (const e of (d.replay || []) as JarvisEvent[]) next = apply(next, e.event, e.data || {});
  next = apply(next, "state", d);
  return { ...next, seq: Number(d.seq) || 0 };
}

export function reduce(s: JarvisState, msg: JarvisEvent): JarvisState {
  const d = msg.data || {};
  if (msg.event === "hello") return fromSnapshot(s, d);
  if (msg.seq === undefined) return s;             // "pong" and other unnumbered messages change nothing
  if (msg.seq <= s.seq) return s;                  // already seen
  return { ...apply(s, msg.event, d), seq: msg.seq };
}

function apply(s: JarvisState, event: string, d: Record<string, any>): JarvisState {
  switch (event) {
    case "state":
      return { ...s, status: (d.state as JarvisStatus) || "idle", tool: d.tool || "", agentStep: d.state === "idle" ? "" : s.agentStep };
    case "turn_start":
      // a new request: what was on screen for the one before it is over (an answer carries its task on)
      return { ...s, countdown: null, skillMatched: "", transcript: endPartial(s.transcript),
               agent: d.answers || !s.agent.active ? s.agent : { ...s.agent, active: false, outcome: "cancelled" } };
    case "boot":
      return { ...s, bootStage: d.stage || s.bootStage, voiceEnabled: d.voice ?? s.voiceEnabled };
    case "transcribed":
      return { ...s, transcript: pushTranscript(s, "user", d.text || ""), skillMatched: "" };
    case "partial_response":
      return { ...s, transcript: pushTranscript(s, "jarvis", d.text || "", true) };
    case "responding":
      return { ...s, transcript: pushTranscript(s, "jarvis", d.text || "", false) };
    case "late_step":
      return { ...s, transcript: pushTranscript({ ...s, transcript: endPartial(s.transcript) }, "jarvis", d.message || "") };
    case "confirm_request":
      return { ...s, confirm: d.prompt ? { prompt: d.prompt, turn: Number(d.turn) || 0 } : null };
    case "confirm_closed":
      return { ...s, confirm: null, agent: !d.answered && s.agent.outcome === "needs_confirmation"
        ? { ...s.agent, active: false, outcome: "cancelled" } : s.agent };
    case "countdown":
      return { ...s, confirm: null, countdown: { what: d.what || "Going ahead", seconds: Number(d.seconds) || 3, at: Date.now() } };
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
}
