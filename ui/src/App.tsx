/**
 * App.tsx — Minimal HUD.
 *
 * Black canvas, the plasma core in the middle, one status word and the latest exchange under it.
 * Everything else appears only when it has something to say:
 *   agent card      while a task runs (live plan, risk tiers, STOP)
 *   yes / no        when Jarvis is waiting for a confirmation
 *   context card    music, timer, draft, files, screenshot, weather
 *   World Monitor   maps, routes, research answers, videos and pages: on the second display when one is
 *                   connected (its own window), otherwise slides in from the right (Ctrl+M toggles it)
 *   command line    press / or Ctrl+K to type; Esc stops speech or a task
 * The task card and context card share one column on the left (never on top of each other or the core).
 * Window controls show on hover. Vitals and connection sit as small text at the edges.
 */

import React, { useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "framer-motion";
import { useJarvis } from "./hooks/useJarvis";
import type { JarvisStatus, TranscriptLine } from "./hooks/useJarvis";
import { PlasmaOrb } from "./components/PlasmaOrb";
import { WorldMonitor } from "./components/WorldMonitor";
import { WorldDashboard } from "./screens/WorldDashboard";
import { AlertStack, BootSequence, ContextCard } from "./components/HudParts";
import { AgentPanel } from "./components/AgentPanel";

declare global {
  interface Window {
    electronAPI?: {
      minimize: () => void;
      close: () => void;
      toggleAlwaysOnTop: () => void;
      onAlwaysOnTopChanged: (cb: (value: boolean) => void) => void;
      openDashboard: () => void;
      closeDashboard: () => void;
      setMode: (mode: string) => void;
      onExternalMonitor?: (cb: (value: boolean) => void) => void;
    };
  }
}

// World Monitor content types the context card shows (HudParts ContextCard)
const CONTEXT_TYPES = new Set(["music", "screenshot", "timer", "draft", "files", "weather"]);

const STATUS_WORD: Record<JarvisStatus, string> = {
  idle: "", listening: "listening", thinking: "thinking", running_tool: "working", speaking: "", offline: "offline",
};

function useViewport() {
  const [vp, setVp] = useState({ w: window.innerWidth, h: window.innerHeight });
  useEffect(() => {
    const on = () => setVp({ w: window.innerWidth, h: window.innerHeight });
    window.addEventListener("resize", on);
    return () => window.removeEventListener("resize", on);
  }, []);
  return vp;
}

/** The last thing you said and Jarvis's answer to it. */
function lastExchange(lines: TranscriptLine[]): { you?: TranscriptLine; jarvis?: TranscriptLine } {
  let jarvis: TranscriptLine | undefined, you: TranscriptLine | undefined;
  for (let i = lines.length - 1; i >= 0; i--) {
    const l = lines[i];
    if (l.role === "jarvis" && !jarvis && !you) jarvis = l;
    else if (l.role === "user" && !you) { you = l; break; }
  }
  return { you, jarvis };
}

export function App() {
  const j = useJarvis();
  const vp = useViewport();
  const [pinned, setPinned] = useState(false);
  const [typing, setTyping] = useState(false);
  const [text, setText] = useState("");
  // the World Monitor is on screen by default, as it always was; ◐ / Ctrl+M / voice hide or show it
  const [drawer, setDrawer] = useState(() => localStorage.getItem("jarvis.monitorHidden") !== "1");
  const [external, setExternal] = useState(false);     // World Monitor has its own window on a 2nd display
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    window.electronAPI?.onAlwaysOnTopChanged?.((v: boolean) => setPinned(v));
    window.electronAPI?.onExternalMonitor?.((v: boolean) => { setExternal(v); if (v) setDrawer(false); });
  }, []);
  useEffect(() => {
    if (external) return;                         // the dashboard shows on the second display
    if (j.dashboardOpen) window.electronAPI?.openDashboard?.();
    else window.electronAPI?.closeDashboard?.();
  }, [j.dashboardOpen, external]);
  useEffect(() => { window.electronAPI?.setMode?.(j.uiMode); }, [j.uiMode]);

  // The World Monitor drawer opens itself when there's something to look at (single display only)
  const m = j.monitor;
  const monitorHasContent = !!(m.view || m.location || m.answer || m.route || m.places);
  useEffect(() => { if (monitorHasContent && !external) setDrawer(true); }, [m, external]);
  useEffect(() => { if (j.monitorPanel) setDrawer(j.monitorPanel.open); }, [j.monitorPanel]);
  useEffect(() => { localStorage.setItem("jarvis.monitorHidden", drawer ? "0" : "1"); }, [drawer]);

  const minimal = j.uiMode === "minimal";

  // The task card shows while a task runs or waits for a yes, and fades 8 s after it ends
  const [taskOpen, setTaskOpen] = useState(false);
  useEffect(() => {
    if (j.agent.active || j.agent.outcome === "needs_confirmation") { setTaskOpen(true); return; }
    if (!j.agent.outcome) return;
    const t = setTimeout(() => setTaskOpen(false), 8000);
    return () => clearTimeout(t);
  }, [j.agent.active, j.agent.outcome]);

  // Keyboard: / or Ctrl+K type · Esc stop speech/task or close things · Ctrl+M monitor · Ctrl+L listen
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (j.dashboardOpen && !external) return;    // the dashboard handles its own keys
      const inField = document.activeElement === input.current;
      if ((e.key === "/" && !inField) || (e.key.toLowerCase() === "k" && e.ctrlKey)) {
        e.preventDefault(); setTyping(true); setTimeout(() => input.current?.focus(), 0);
      } else if (e.key === "Escape") {
        if (inField) { setTyping(false); input.current?.blur(); }
        else if (["speaking", "thinking", "running_tool"].includes(j.status) || j.agent.active || j.countdown || j.confirm) j.stopSpeaking();
        else if (drawer) setDrawer(false);
      } else if (e.key.toLowerCase() === "m" && e.ctrlKey) {
        e.preventDefault(); if (!external) setDrawer((v) => !v);
      } else if (e.key.toLowerCase() === "l" && e.ctrlKey) {
        e.preventDefault(); j.activate();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [j.status, j.dashboardOpen, j.agent.active, j.countdown, j.confirm, drawer, external]);

  const send = (t: string) => {
    if (!t.trim()) return;
    j.sendCommand(t, true);
    setText("");
  };

  const { you, jarvis } = useMemo(() => lastExchange(j.transcript), [j.transcript]);
  const showDrawer = drawer && !minimal && !external;
  const showTask = taskOpen && !minimal && (j.agent.steps.length > 0 || j.agent.subgoals.length > 0 || !!j.agent.plan);
  const showContext = !minimal && CONTEXT_TYPES.has(j.worldMonitor.type);
  const side = showTask || showContext;
  // room left for the core once the side column and the drawer have taken theirs
  const stageW = vp.w * (showDrawer ? 0.54 : 1) - (side ? Math.min(340, vp.w * 0.28) + 40 : 0);
  const coreSize = Math.round(Math.max(200, Math.min(vp.h * (minimal ? 0.5 : 0.56), stageW * 0.8, 520)));
  const word = j.isConnected ? STATUS_WORD[j.status] : "connecting";
  const si = j.systemInfo;

  return (
    <div className={`hud mode-${j.uiMode}${showDrawer ? " has-drawer" : ""}${side ? " has-side" : ""}${j.codingMode ? " coding" : ""}`}>
      <BootSequence stage={j.bootStage} connected={j.isConnected} />
      {!external && <WorldDashboard isOpen={j.dashboardOpen} expandedIndex={j.expandedNewsIndex}
        expandedSummary={j.expandedSummary} onClose={j.closeDashboard} />}

      {/* top edge: drag area, wordmark, controls on hover */}
      <header className="hud__top">
        <div className="hud__drag" />
        <div className="hud__mark">
          <span className={`hud__dot${j.isConnected ? " is-on" : ""}`} title={j.isConnected ? "Core online" : "Core offline"} />
          J.A.R.V.I.S
          {j.codingMode && <span className="hud__tag">focus</span>}
          {!j.voiceEnabled && j.isConnected && <span className="hud__tag hud__tag--warn">mic off</span>}
          {si.online === false && <span className="hud__tag hud__tag--warn">offline</span>}
        </div>
        <div className="hud__controls">
          <button className={pinned ? "is-on" : ""} onClick={() => window.electronAPI?.toggleAlwaysOnTop()}
            title={pinned ? "Unpin from top" : "Keep on top"}>◆</button>
          {!minimal && !external && <button onClick={() => setDrawer((v) => !v)} title="World Monitor (Ctrl+M)">◐</button>}
          <button onClick={() => window.electronAPI?.minimize()} title="Minimize">–</button>
          <button onClick={() => window.electronAPI?.close()} title="Hide to tray">×</button>
        </div>
      </header>

      <AlertStack alerts={j.alerts} toasts={j.toasts} onDismissAlert={j.dismissAlert} onDismissToast={j.dismissToast} />

      {/* centre stage */}
      <main className="hud__stage">
        <PlasmaOrb status={j.isConnected ? j.status : "offline"} size={coreSize}
          onClick={() => (j.status === "speaking" ? j.stopSpeaking() : undefined)}
          onDoubleClick={j.activate}
          title="Double-click to talk · click while speaking to stop" />

        <div className="hud__status">{word}{j.status === "running_tool" && j.tool ? ` · ${j.tool.replace(/_/g, " ")}` : ""}</div>

        <div className="hud__exchange">
          <AnimatePresence mode="popLayout">
            {you && (
              <motion.div key={`u${you.id}`} className="hud__you" initial={{ opacity: 0, y: 6 }}
                animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }} transition={{ duration: 0.35 }}>
                {you.text}
              </motion.div>
            )}
          </AnimatePresence>
          <AnimatePresence mode="popLayout">
            {jarvis && (
              <motion.div key={`j${jarvis.id}`} className={`hud__reply${jarvis.partial ? " is-partial" : ""}`}
                initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }}
                transition={{ duration: 0.4 }}>
                {jarvis.text}
              </motion.div>
            )}
          </AnimatePresence>
          {!you && !jarvis && j.isConnected && (
            <div className="hud__hint">Say “Hey Jarvis”, or press <kbd>/</kbd> to type</div>
          )}
        </div>

        <AnimatePresence>
          {j.countdown && (
            <motion.div key={j.countdown.at} className="hud__countdown" initial={{ opacity: 0, y: 6 }}
              animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }}>
              <span>{j.countdown.what} in {j.countdown.seconds} s</span>
              <i style={{ animationDuration: `${j.countdown.seconds}s` }} />
              <button onClick={() => j.stopSpeaking()}>Cancel</button>
            </motion.div>
          )}
        </AnimatePresence>
        <AnimatePresence>
          {j.confirm && (
            <motion.div className="hud__confirm" initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0 }}>
              <button onClick={() => j.answer("yes")}>Yes</button>
              <button onClick={() => j.answer("no")}>No</button>
            </motion.div>
          )}
        </AnimatePresence>
      </main>

      {/* left column: the task card (while Jarvis works through a plan) above the context card.
          One column with a fixed height, so the two can never overlap each other or the core. */}
      {side && (
        <aside className="hud__side">
          <AnimatePresence>
            {showTask && (
              <motion.div className="hud__task" initial={{ opacity: 0, x: -12 }} animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: -12 }}>
                <AgentPanel run={j.agent} onStop={j.stopAgent} compact={false} />
              </motion.div>
            )}
          </AnimatePresence>
          {showContext && <div className="hud__context"><ContextCard data={j.worldMonitor} /></div>}
        </aside>
      )}

      {/* bottom edge: vitals left, command line centre */}
      {!minimal && si.battery !== undefined && (
        <footer className="hud__vitals">
          <span>cpu {Math.round(si.cpu)}%</span>
          <span>ram {Math.round(si.ram)}%</span>
          {si.battery >= 0 && <span>bat {Math.round(si.battery)}%{si.charging ? " +" : ""}</span>}
        </footer>
      )}

      <form className={`hud__cmd${typing || text ? " is-open" : ""}`}
        onSubmit={(e) => { e.preventDefault(); send(text); }}>
        <input ref={input} value={text} onChange={(e) => setText(e.target.value)}
          onFocus={() => setTyping(true)} onBlur={() => !text && setTyping(false)}
          placeholder={j.isConnected ? "Ask Jarvis anything…" : "Core offline — reconnecting…"}
          disabled={!j.isConnected} spellCheck={false} />
      </form>

      {/* World Monitor drawer */}
      <AnimatePresence>
        {showDrawer && (
          <motion.section className="hud__drawer" initial={{ x: "100%", opacity: 0 }} animate={{ x: 0, opacity: 1 }}
            exit={{ x: "100%", opacity: 0 }} transition={{ type: "tween", duration: 0.35, ease: "easeOut" }}>
            <button className="hud__drawer-x" onClick={() => setDrawer(false)} title="Close (Esc)">×</button>
            <WorldMonitor data={j.worldMonitor}
              monitor={j.monitor} onCloseMonitor={() => { j.closeMonitor(); setDrawer(false); }}
              marketKey={`${j.transcript.length}-${j.alerts.length}`} />
          </motion.section>
        )}
      </AnimatePresence>
    </div>
  );
}
