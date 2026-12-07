/**
 * electron/main.js — Electron main process for the Jarvis HUD.
 *
 * Frameless HUD window, tray icon, Ctrl+Shift+J toggle, single instance,
 * voice-controlled modes (normal / dark / minimal / hidden) and automatic
 * reload if the renderer crashes. Backend reconnects are handled in the renderer.
 *
 * Second display: when another monitor is connected, the World Monitor (maps, routes, research
 * answers, pages, the news dashboard) gets its own borderless window filling that display, and the
 * HUD stays clean (core + conversation). Plugging the display in or out, or moving the HUD to the
 * other screen, rearranges this automatically. Tray: "World Monitor on second display".
 */

const { app, BrowserWindow, globalShortcut, Tray, Menu, nativeImage, ipcMain, screen, shell } = require("electron");
const path = require("path");

let mainWindow = null;
let monitorWindow = null;      // World Monitor on the second display (null = single display or turned off)
let monitorEnabled = true;
let tray = null;
let normalBounds = null;
let mode = "normal";

// --screenshot=<file.png> [--shot-delay=ms] [--shot-cmd="text"]: render off-screen, save a PNG, exit.
// Used for automated UI checks without showing a window over the user's work.
const arg = (name) => (process.argv.find((a) => a.startsWith(`--${name}=`)) || "").split("=").slice(1).join("=");
const SHOT = arg("screenshot");
// --headless: render off-screen and stay running (soak tests without covering the user's screen)
const HEADLESS = process.argv.includes("--headless");
// --view=monitor: load the World Monitor screen in the main window (screenshots of the second display)
const VIEW = arg("view");

if (SHOT) {
  // screenshots run beside a live HUD: own profile, no single-instance lock
  app.setPath("userData", path.join(require("os").tmpdir(), `jarvis-hud-shot-${process.pid}`));
} else if (!app.requestSingleInstanceLock()) {
  app.quit();
}

function showWindow() {
  if (!mainWindow) return;
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function toggleWindow() {
  if (!mainWindow) return;
  if (mainWindow.isVisible() && mainWindow.isFocused()) mainWindow.hide();
  else showWindow();
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: Number((arg("size") || "").split("x")[0]) || 1400,    // --size=WxH for screenshots
    height: Number((arg("size") || "").split("x")[1]) || 800,
    minWidth: 380,
    minHeight: 420,
    frame: false,
    backgroundColor: "#000000",
    show: false,
    title: "J.A.R.V.I.S HUD",
    ...(SHOT || HEADLESS ? { skipTaskbar: true, focusable: false } : {}),
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      ...(SHOT || HEADLESS ? { offscreen: true, backgroundThrottling: false } : {}),
    },
  });

  mainWindow.loadFile(path.join(__dirname, "..", "src", "index.html"), VIEW ? { query: { view: VIEW } } : undefined);
  // (re)tell the HUD whether the World Monitor lives on another display, also after a renderer reload
  mainWindow.webContents.on("did-finish-load", () => mainWindow.webContents.send("external-monitor", !!monitorWindow));

  // Surface renderer warnings/errors in the HUD's console window (and logs)
  mainWindow.webContents.on("console-message", (_e, level, message, line, source) => {
    if (level >= 2) console.log(`[renderer] ${message} (${source}:${line})`);
  });

  if (HEADLESS) return;
  if (SHOT) {
    mainWindow.webContents.once("did-finish-load", () => {
      const cmd = arg("shot-cmd");
      if (cmd) {
        // optional: send a command through the page's own websocket path via the backend API
        require("http").request({ host: "127.0.0.1", port: 8765, path: "/command", method: "POST",
          headers: { "Content-Type": "application/json" } }).end(JSON.stringify({ text: cmd }));
      }
      setTimeout(async () => {
        const img = await mainWindow.webContents.capturePage();
        require("fs").writeFileSync(SHOT, img.toPNG());
        app.isQuitting = true;
        app.quit();
      }, Number(arg("shot-delay") || 6000));
    });
    return;
  }

  mainWindow.once("ready-to-show", () => {
    showWindow();
    if (process.argv.includes("--dev")) mainWindow.webContents.openDevTools({ mode: "detach" });
  });
  setTimeout(() => mainWindow && !mainWindow.isVisible() && showWindow(), 1500);

  // Links (news articles) open in the real browser, never inside the HUD
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//.test(url)) shell.openExternal(url);
    return { action: "deny" };
  });

  // If the renderer crashes or hangs, reload it instead of leaving a dead window
  mainWindow.webContents.on("render-process-gone", (_e, details) => {
    console.error("[HUD] renderer gone:", details.reason);
    setTimeout(() => mainWindow && mainWindow.reload(), 1000);
  });
  mainWindow.on("unresponsive", () => setTimeout(() => mainWindow && mainWindow.reload(), 3000));

  mainWindow.on("close", (e) => {
    if (!app.isQuitting) {
      e.preventDefault();
      mainWindow.hide();
    }
  });
}

// ── World Monitor on the second display ───────────────────────────

function externalDisplay() {
  const displays = screen.getAllDisplays();
  if (displays.length < 2) return null;
  const hud = mainWindow ? screen.getDisplayMatching(mainWindow.getBounds()) : screen.getPrimaryDisplay();
  // prefer a display that isn't the HUD's; among those, the largest
  return displays.filter((d) => d.id !== hud.id)
    .sort((a, b) => b.workArea.width * b.workArea.height - a.workArea.width * a.workArea.height)[0] || null;
}

function notifyExternal() {
  if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send("external-monitor", !!monitorWindow);
  if (tray) tray.setContextMenu(trayMenu());
}

function syncMonitorWindow() {
  if (SHOT || HEADLESS) return;
  const display = monitorEnabled ? externalDisplay() : null;
  if (!display) {
    if (monitorWindow) { const w = monitorWindow; monitorWindow = null; w.destroy(); }
    notifyExternal();
    return;
  }
  if (monitorWindow) {
    monitorWindow.setBounds(display.workArea);
    return;
  }
  monitorWindow = new BrowserWindow({
    ...display.workArea,
    frame: false,
    backgroundColor: "#000000",
    title: "Jarvis · World Monitor",
    show: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
    },
  });
  monitorWindow.loadFile(path.join(__dirname, "..", "src", "index.html"), { query: { view: "monitor" } });
  monitorWindow.once("ready-to-show", () => monitorWindow && monitorWindow.showInactive());   // don't steal focus
  monitorWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//.test(url)) shell.openExternal(url);
    return { action: "deny" };
  });
  monitorWindow.webContents.on("render-process-gone", () => setTimeout(() => monitorWindow && monitorWindow.reload(), 1000));
  monitorWindow.on("closed", () => {
    if (monitorWindow) {          // closed by the user (Alt+F4): keep it off until turned back on from the tray
      monitorWindow = null;
      monitorEnabled = false;
      notifyExternal();
    }
  });
  notifyExternal();
}

let syncTimer = null;
function scheduleMonitorSync() {
  clearTimeout(syncTimer);
  syncTimer = setTimeout(syncMonitorWindow, 400);
}

function setMode(next) {
  if (!mainWindow || next === mode) return;
  const prev = mode;
  mode = next;
  if (next === "hidden") {
    mainWindow.hide();
    return;
  }
  if (next === "minimal") {
    if (prev !== "minimal") normalBounds = mainWindow.getBounds();
    const area = screen.getPrimaryDisplay().workArea;
    mainWindow.setFullScreen(false);
    mainWindow.setBounds({ width: 420, height: 560, x: area.x + area.width - 440, y: area.y + 20 });
    mainWindow.setAlwaysOnTop(true, "floating");
    mainWindow.showInactive(); // don't steal focus from the editor
    return;
  }
  // normal / dark
  mainWindow.setAlwaysOnTop(false);
  if (prev === "minimal" && normalBounds) mainWindow.setBounds(normalBounds);
  if (!mainWindow.isVisible()) showWindow();
}

function createTray() {
  const icon = nativeImage.createFromDataURL(
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAA" +
      "VElEQVQ4T2NkYPj/n4EBFTAyMjIwoDJQJDAwMPxHk2dgYGBgRBdjYGBgYERXw8DAwMCI" +
      "rglDnAHOZ8RQw4hhACM2NQwMDIyMDMQLMDAwoHsBAIi1FBFpXaS6AAAAAElFTkSuQmCC"
  );
  tray = new Tray(icon);
  tray.setToolTip("Jarvis HUD (Ctrl+Shift+J)");
  tray.setContextMenu(trayMenu());
  tray.on("click", toggleWindow);
}

function trayMenu() {
  const twoDisplays = screen.getAllDisplays().length > 1;
  return Menu.buildFromTemplate([
    { label: "Show HUD", click: () => { setMode("normal"); showWindow(); } },
    { label: "Minimal HUD", click: () => setMode("minimal") },
    { label: "Hide HUD", click: () => setMode("hidden") },
    { type: "separator" },
    { label: "World Monitor on second display", type: "checkbox", checked: monitorEnabled, enabled: twoDisplays,
      click: (item) => { monitorEnabled = item.checked; syncMonitorWindow(); } },
    { type: "separator" },
    { label: "Reload HUD", click: () => { mainWindow && mainWindow.reload(); monitorWindow && monitorWindow.reload(); } },
    { type: "separator" },
    { label: "Quit HUD", click: () => { app.isQuitting = true; app.quit(); } },
  ]);
}

function setupIPC() {
  ipcMain.on("window-minimize", () => mainWindow && mainWindow.minimize());
  ipcMain.on("window-close", () => mainWindow && mainWindow.hide());
  ipcMain.on("window-toggle-ontop", () => {
    const onTop = !mainWindow.isAlwaysOnTop();
    mainWindow.setAlwaysOnTop(onTop);
    mainWindow.webContents.send("always-on-top-changed", onTop);
  });
  ipcMain.on("open-dashboard", () => {
    if (monitorWindow) return;      // the dashboard shows on the second display instead
    if (mode === "minimal") setMode("normal");
    showWindow();
    mainWindow.setFullScreen(true);
  });
  ipcMain.on("close-dashboard", () => mainWindow && mainWindow.isFullScreen() && mainWindow.setFullScreen(false));
  ipcMain.on("set-mode", (_e, next) => setMode(String(next || "normal")));
}

app.on("second-instance", showWindow);

app.whenReady().then(() => {
  // YouTube refuses to play embeds without a referring page (error 153); the HUD is a local file,
  // so give embed requests a referrer.
  require("electron").session.defaultSession.webRequest.onBeforeSendHeaders(
    { urls: ["https://www.youtube.com/embed/*", "https://www.youtube-nocookie.com/embed/*"] },
    (details, callback) => {
      details.requestHeaders["Referer"] = "https://www.youtube.com/";
      callback({ requestHeaders: details.requestHeaders });
    });
  createWindow();
  setupIPC();
  if (SHOT || HEADLESS) return;
  createTray();
  syncMonitorWindow();
  for (const ev of ["display-added", "display-removed", "display-metrics-changed"]) screen.on(ev, scheduleMonitorSync);
  mainWindow.on("moved", scheduleMonitorSync);     // HUD dragged to the other screen: swap
  // Ctrl+Shift+J is the documented toggle; if another app already owns it, fall back to Ctrl+Alt+J.
  const keys = ["Control+Shift+J", "Control+Alt+J"];
  const used = keys.find((k) => globalShortcut.register(k, toggleWindow));
  console.log(used ? `[HUD] toggle hotkey: ${used}` : "[HUD] no global hotkey available");
  if (used && used !== keys[0]) tray && tray.setToolTip(`Jarvis HUD (${used.replace("Control", "Ctrl")})`);
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});

app.on("will-quit", () => globalShortcut.unregisterAll());
