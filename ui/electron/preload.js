/**
 * electron/preload.js — Safe bridge between the HUD page and the Electron main process.
 */

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("electronAPI", {
  minimize: () => ipcRenderer.send("window-minimize"),
  close: () => ipcRenderer.send("window-close"),
  toggleAlwaysOnTop: () => ipcRenderer.send("window-toggle-ontop"),
  onAlwaysOnTopChanged: (callback) => ipcRenderer.on("always-on-top-changed", (_event, value) => callback(value)),
  openDashboard: () => ipcRenderer.send("open-dashboard"),
  closeDashboard: () => ipcRenderer.send("close-dashboard"),
  setMode: (mode) => ipcRenderer.send("set-mode", mode),
  // true while the World Monitor has its own window on a second display
  onExternalMonitor: (callback) => ipcRenderer.on("external-monitor", (_event, value) => callback(!!value)),
});
