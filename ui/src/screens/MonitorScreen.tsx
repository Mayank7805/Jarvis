/**
 * screens/MonitorScreen.tsx — The World Monitor as its own screen, for the second display
 * (electron/main.js opens it with ?view=monitor when another monitor is connected).
 *
 * It has its own connection to the backend, so it shows everything Jarvis puts in the World Monitor
 * (maps, routes, nearby places, research answers with sources, pages, videos) and the full news
 * dashboard, while the HUD on the main display keeps only the core and the conversation.
 */

import React from "react";
import { useJarvis } from "../hooks/useJarvis";
import { WorldMonitor } from "../components/WorldMonitor";
import { WorldDashboard } from "./WorldDashboard";

export function MonitorScreen() {
  const j = useJarvis();
  return (
    <div className={`monitor-screen${j.isConnected ? "" : " is-offline"}`}>
      <WorldMonitor data={j.worldMonitor} monitor={j.monitor} onCloseMonitor={j.closeMonitor}
        marketKey={`${j.transcript.length}-${j.alerts.length}`} />
      {!j.isConnected && <div className="monitor-screen__offline">Waiting for Jarvis…</div>}
      <WorldDashboard isOpen={j.dashboardOpen} expandedIndex={j.expandedNewsIndex}
        expandedSummary={j.expandedSummary} onClose={j.closeDashboard} />
    </div>
  );
}
