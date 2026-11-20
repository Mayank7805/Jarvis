/**
 * components/HudParts.tsx — Boot sequence, live transcript, alerts/toasts,
 * command bar and the context card (music / screenshot / timer / draft / files).
 */

import React, { useEffect, useRef, useState } from "react";
import { AnimatePresence, motion } from "framer-motion";
import { API } from "../hooks/useJarvis";
import type { ProactiveAlert, Toast, TranscriptLine, WorldMonitorData } from "../hooks/useJarvis";

// ── Boot sequence ────────────────────────────────

const BOOT_LINES: [string, string][] = [
  ["link", "Establishing link to core"],
  ["brain", "Intelligence core"],
  ["voice", "Voice systems"],
  ["warmup", "Warming neural pathways"],
  ["ready", "All systems nominal"],
];

export function BootSequence({ stage, connected }: { stage: string; connected: boolean }) {
  const [done, setDone] = useState(false);
  const order = ["", "brain", "voice", "warmup", "ready"];
  const reached = connected ? Math.max(1, order.indexOf(stage) + 1) : 0;

  useEffect(() => {
    if (stage === "ready") {
      const t = setTimeout(() => setDone(true), 900);
      return () => clearTimeout(t);
    }
  }, [stage]);

  return (
    <AnimatePresence>
      {!done && (
        <motion.div className="boot" exit={{ opacity: 0 }} transition={{ duration: 0.5 }}>
          <div className="boot__title">J.A.R.V.I.S</div>
          <div className="boot__sub">Just A Rather Very Intelligent System</div>
          <ul className="boot__lines">
            {BOOT_LINES.map(([key, label], i) => {
              const state = i < reached ? "ok" : i === reached ? "busy" : "wait";
              return (
                <li key={key} className={`boot__line boot__line--${state}`}>
                  <span>{label}</span>
                  <span className="boot__state">{state === "ok" ? "ONLINE" : state === "busy" ? "…" : ""}</span>
                </li>
              );
            })}
          </ul>
          {!connected && <div className="boot__hint">Waiting for the backend on 127.0.0.1:8765…</div>}
          <button className="boot__skip" onClick={() => setDone(true)}>skip</button>
        </motion.div>
      )}
    </AnimatePresence>
  );
}

// ── Live transcript ──────────────────────────────

export function Transcript({ lines, confirmPrompt, agentStep }: { lines: TranscriptLine[]; confirmPrompt: string; agentStep: string }) {
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => end.current?.scrollIntoView({ behavior: "smooth" }), [lines]);
  return (
    <div className="transcript">
      <div className="transcript__label">TRANSCRIPT {agentStep && <span className="transcript__step">· {agentStep}</span>}</div>
      <div className="transcript__body">
        {lines.length === 0 && <div className="transcript__empty">Say “Hey Jarvis”, double-clap, or type below.</div>}
        {lines.map((l) => (
          <div key={l.id} className={`transcript__line transcript__line--${l.role}${l.partial ? " is-partial" : ""}`}>
            <span className="transcript__who">{l.role === "user" ? "YOU" : "JARVIS"}</span>
            <span className="transcript__text">{l.text}</span>
          </div>
        ))}
        {confirmPrompt && <div className="transcript__confirm">Awaiting confirmation — say “yes” or “no”.</div>}
        <div ref={end} />
      </div>
    </div>
  );
}

// ── Alerts + toasts ──────────────────────────────

const ICONS: Record<string, string> = {
  battery_low: "🔋", battery_critical: "🪫", battery_full: "🔌", ram_high: "🧠", cpu_high: "🔥",
  break: "☕", routine: "🔁", briefing: "🌅", timer: "⏰", late_night: "🌙",
};

export function AlertStack({ alerts, toasts, onDismissAlert, onDismissToast }: {
  alerts: ProactiveAlert[]; toasts: Toast[]; onDismissAlert: (id: number) => void; onDismissToast: (id: number) => void;
}) {
  return (
    <>
      <div className="alerts">
        <AnimatePresence>
          {alerts.map((a) => (
            <motion.div key={a.id} className={`alert alert--${a.severity}`} layout
              initial={{ opacity: 0, y: -12 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, x: 40 }}>
              <span className="alert__icon">{ICONS[a.type] || "🔔"}</span>
              <span className="alert__msg">{a.message}</span>
              <button className="alert__x" onClick={() => onDismissAlert(a.id)}>✕</button>
            </motion.div>
          ))}
        </AnimatePresence>
      </div>
      <div className="toasts">
        <AnimatePresence>
          {toasts.map((t) => (
            <motion.div key={t.id} className={`toast toast--${t.kind}`} layout
              initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }}
              onClick={() => onDismissToast(t.id)}>
              {t.kind === "error" ? "⚠ " : "✓ "}{t.message}
            </motion.div>
          ))}
        </AnimatePresence>
      </div>
    </>
  );
}

// ── Command bar ──────────────────────────────────

export function CommandBar({ onSend, onListen, connected, voiceEnabled }: {
  onSend: (t: string) => void; onListen: () => void; connected: boolean; voiceEnabled: boolean;
}) {
  const [text, setText] = useState("");
  return (
    <form className="cmdbar" onSubmit={(e) => { e.preventDefault(); onSend(text); setText(""); }}>
      <button type="button" className="cmdbar__mic" onClick={onListen} disabled={!connected || !voiceEnabled}
        title={voiceEnabled ? "Start listening (same as 'Hey Jarvis')" : "Microphone unavailable"}>🎙</button>
      <input className="cmdbar__input" value={text} onChange={(e) => setText(e.target.value)}
        placeholder={connected ? "Type a command…  e.g. open notepad and type hello" : "Core offline — reconnecting…"}
        disabled={!connected} />
      <button className="cmdbar__send" type="submit" disabled={!connected || !text.trim()}>SEND</button>
    </form>
  );
}

// ── Context card ─────────────────────────────────

function Countdown({ endsAt, label }: { endsAt: number; label: string }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(t);
  }, []);
  const left = Math.max(0, Math.round(endsAt * 1000 - now) / 1000);
  const m = Math.floor(left / 60), s = Math.floor(left % 60);
  return <div className="ctx__big">{`${m}:${String(s).padStart(2, "0")}`}<span className="ctx__sub">{label || "timer"}</span></div>;
}

export function ContextCard({ data }: { data: WorldMonitorData }) {
  const p = data.payload || {};
  let body: React.ReactNode = null;
  switch (data.type) {
    case "music":
      body = (
        <div className="ctx__row">
          {p.thumbnail && <img className="ctx__thumb" src={p.thumbnail} alt="" />}
          <div><div className="ctx__title">{p.title}</div><div className="ctx__sub">{p.artist} · {String(p.status || "").toUpperCase()}</div></div>
        </div>
      );
      break;
    case "screenshot":
      body = p.filepath ? <img className="ctx__shot" src={`${API}/screenshots/${p.filepath}`} alt="screenshot" /> : null;
      break;
    case "timer":
      body = p.fired ? <div className="ctx__big">DONE<span className="ctx__sub">{p.label}</span></div>
        : p.ends_at ? <Countdown endsAt={p.ends_at} label={p.label} /> : null;
      break;
    case "draft":
      body = (<div><div className="ctx__sub">DRAFT{p.to ? ` → ${p.to}` : ""}{p.subject ? ` · ${p.subject}` : ""}</div>
        <pre className="ctx__draft">{p.body}</pre></div>);
      break;
    case "files":
      body = (<ol className="ctx__files">{(p.results || []).map((r: any) => <li key={r.path} title={r.path}>{r.name}</li>)}</ol>);
      break;
    case "weather":
      body = <div className="ctx__big">{p.temp}°<span className="ctx__sub">{p.city} · {p.condition}</span></div>;
      break;
    default:
      return null;
  }
  if (!body) return null;
  return (
    <motion.div className="ctx" key={data.type} initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }}>
      <div className="ctx__label">◆ {data.type.toUpperCase()}</div>
      {body}
    </motion.div>
  );
}
