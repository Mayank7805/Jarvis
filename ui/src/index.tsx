/**
 * index.tsx — React Entry Point
 *
 * Mounts the HUD, or the World Monitor screen when opened with ?view=monitor (second display).
 */

import React from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { MonitorScreen } from "./screens/MonitorScreen";

const isMonitor = new URLSearchParams(window.location.search).get("view") === "monitor";

const rootEl = document.getElementById("root");

if (rootEl) {
  const root = createRoot(rootEl);
  root.render(
    <React.StrictMode>
      {isMonitor ? <MonitorScreen /> : <App />}
    </React.StrictMode>
  );
}
