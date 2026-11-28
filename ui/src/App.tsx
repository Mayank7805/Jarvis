/**
 * App.tsx — HUD layout.
 *
 * normal  : orb + transcript + context on the left, World Monitor on the right
 * dark    : same, dimmer palette
 * minimal : compact orb + transcript only (coding mode)
 * hidden  : window hides to tray (voice still works)
 */

import React, { useEffect } from "react";
import { useJarvis } from "./hooks/useJarvis";
import { StatusBar } from "./components/StatusBar";
import { Orb } from "./components/Orb";
import { Waveform } from "./components/Waveform";
import { WorldMonitor } from "./components/WorldMonitor";
import { WorldDashboard } from "./screens/WorldDashboard";
import { AlertStack, BootSequence, CommandBar, ContextCard, Transcript } from "./components/HudParts";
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
    };
  }
}

export function App() {
  const j = useJarvis();
  const [pinned, setPinned] = React.useState(false);

  useEffect(() => {
    window.electronAPI?.onAlwaysOnTopChanged?.((v: boolean) => setPinned(v));
  }, []);

  useEffect(() => {
    if (j.dashboardOpen) window.electronAPI?.openDashboard?.();
    else window.electronAPI?.closeDashboard?.();
  }, [j.dashboardOpen]);

  useEffect(() => {
    window.electronAPI?.setMode?.(j.uiMode);
  }, [j.uiMode]);

  const minimal = j.uiMode === "minimal";

  // Esc while Jarvis is talking = stop speaking (the dashboard handles its own Esc)
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && j.status === "speaking" && !j.dashboardOpen) j.stopSpeaking();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [j.status, j.dashboardOpen]);

  return (
    <div className={`app-container mode-${j.uiMode}${j.codingMode ? " coding" : ""}`}>
      <BootSequence stage={j.bootStage} connected={j.isConnected} />

      <WorldDashboard isOpen={j.dashboardOpen} expandedIndex={j.expandedNewsIndex}
        expandedSummary={j.expandedSummary} onClose={j.closeDashboard} />

      <div className="titlebar">
        <div className="titlebar-drag" />
        <div className="titlebar-controls">
          <button className={`titlebar-btn pin ${pinned ? "active" : ""}`} onClick={() => window.electronAPI?.toggleAlwaysOnTop()}
            title={pinned ? "Unpin from top" : "Pin on top"}>📌</button>
          <button className="titlebar-btn minimize" onClick={() => window.electronAPI?.minimize()} title="Minimize">─</button>
          <button className="titlebar-btn close" onClick={() => window.electronAPI?.close()} title="Hide to tray">✕</button>
        </div>
      </div>

      <StatusBar isConnected={j.isConnected} skillMatched={j.skillMatched} codingMode={j.codingMode}
        voiceEnabled={j.voiceEnabled} jarvisMb={j.systemInfo.jarvis_mb} online={j.systemInfo.online} />
      <AlertStack alerts={j.alerts} toasts={j.toasts} onDismissAlert={j.dismissAlert} onDismissToast={j.dismissToast} />

      <div className="hud-split">
        <div className="left-panel">
          <div className="main-content" onDoubleClick={j.activate}
            onClick={() => j.status === "speaking" && j.stopSpeaking()}
            title="Click while speaking to stop · double-click to start listening">
            <Orb status={j.status} />
            {!minimal && <Waveform status={j.status} />}
          </div>
          <Transcript lines={j.transcript} confirmPrompt={j.confirmPrompt} agentStep={j.agentStep} />
          <AgentPanel run={j.agent} onStop={j.stopAgent} compact={minimal} />
          {!minimal && <ContextCard data={j.worldMonitor} />}
          <CommandBar onSend={(t) => j.sendCommand(t, true)} onListen={j.activate} connected={j.isConnected}
            voiceEnabled={j.voiceEnabled} />
        </div>

        {!minimal && (
          <>
            <div className="hud-divider" />
            <div className="right-panel">
              <WorldMonitor data={j.worldMonitor} systemInfo={j.systemInfo} status={j.status}
                monitor={j.monitor} onCloseMonitor={j.closeMonitor}
                marketKey={`${j.transcript.length}-${j.alerts.length}`} />
            </div>
          </>
        )}
      </div>
    </div>
  );
}
