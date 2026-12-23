"use strict";

const path = require("node:path");
const { BrainClientV2, DEFAULT_BRAIN_URL, monotonicMs } = require("./brain-client-v2");
const { findOpenPetManifest, serveAsset } = require("./asset-protocol");
const { OverlayScene, virtualDesktopBounds } = require("./overlay-l2");
const { watchClientRect, mapOverlayBox } = require("./client-rect");

const BAR_WIDTH = 640;
const BAR_HEIGHT = 108;
const ALERT_HEIGHT = 200;
const CONFIRM_HEIGHT = 340;
const WINDOW_WEB_PREFERENCES = Object.freeze({
  preload: path.join(__dirname, "preload.js"),
  contextIsolation: true,
  nodeIntegration: false,
  sandbox: true,
});

function buildWindowOptions(bounds = {}) {
  return {
    width: BAR_WIDTH, height: BAR_HEIGHT, ...bounds,
    show: false, transparent: true, frame: false, thickFrame: false, alwaysOnTop: true,
    resizable: false, maximizable: false, minimizable: false, fullscreenable: false,
    title: "pet-stage", webPreferences: { ...WINDOW_WEB_PREFERENCES },
  };
}

function createControlBarWindow(BrowserWindowCtor, bounds) {
  const pet = new BrowserWindowCtor(buildWindowOptions(bounds));
  pet.setContentProtection(true);
  pet.setAlwaysOnTop?.(true, "screen-saver", 1);
  return pet;
}

function createOverlayWindow(BrowserWindowCtor, bounds) {
  const overlay = new BrowserWindowCtor({
    ...buildWindowOptions(bounds), title: "overlay-l2", focusable: false, skipTaskbar: true,
    movable: false, hasShadow: false, enableLargerThanScreen: true,
    webPreferences: { ...WINDOW_WEB_PREFERENCES, preload: path.join(__dirname, "overlay-preload.js") },
  });
  overlay.setContentProtection(true);
  overlay.setAlwaysOnTop(true, "screen-saver", 1);
  overlay.setIgnoreMouseEvents(true);
  return overlay;
}

function send(window, channel, payload) {
  if (!window.isDestroyed()) window.webContents.send("lingpaw:" + channel, payload);
}

function wireOverlay(overlay, screen, client) {
  const scene = new OverlayScene();
  const displayEvents = ["display-added", "display-removed", "display-metrics-changed"];
  let rect = null;
  let stopWatching;
  function refresh() {
    if (overlay.isDestroyed()) return;
    scene.prune();
    const bounds = overlay.getBounds();
    const items = [];
    if (rect) {
      for (const primitive of scene.items.values()) {
        items.push({ ...primitive, ttl_ms: primitive.expires - performance.now(),
          cssBox: mapOverlayBox(screen, bounds, rect, primitive.roi_norm_box) });
      }
    }
    send(overlay, "overlay", items);
  }
  function observe() {
    if (stopWatching) return;
    stopWatching = watchClientRect(current => {
      if (rect && rect.hwnd !== current?.hwnd) scene.clear(null);
      rect = current;
      refresh();
    }, () => {
      rect = null;
      scene.clear(null);
      refresh();
      client.emit("client_error", new Error("ClientRect unavailable (PowerShell 7)"));
    });
  }
  function reset() {
    stopWatching?.();
    stopWatching = null;
    rect = null;
    scene.clear(null);
    send(overlay, "overlay", []);
  }
  const onDisplayChange = () => {
    if (overlay.isDestroyed()) return;
    overlay.setBounds(virtualDesktopBounds(screen.getAllDisplays()));
    refresh();
  };
  const onStateUpdate = state => {
    if (overlay.isDestroyed()) return;
    if (state.is_stopped || !["L2", "L3"].includes(state.embodiment_level)) reset();
    else observe();
  };
  const onOverlayDraw = payload => {
    if (overlay.isDestroyed()) return;
    observe();
    scene.draw(payload);
    refresh();
  };
  const onOverlayClear = ({ overlay_id }) => {
    if (overlay.isDestroyed()) return;
    scene.clear(overlay_id);
    refresh();
  };
  for (const event of displayEvents) screen.on(event, onDisplayChange);
  client.on("state_update", onStateUpdate);
  client.on("overlay_draw", onOverlayDraw);
  client.on("overlay_clear", onOverlayClear);
  client.on("safety_alert", reset);
  client.on("disconnected", reset);
  overlay.once("closed", () => {
    reset();
    for (const event of displayEvents) screen.removeListener(event, onDisplayChange);
    client.removeListener("state_update", onStateUpdate);
    client.removeListener("overlay_draw", onOverlayDraw);
    client.removeListener("overlay_clear", onOverlayClear);
    client.removeListener("safety_alert", reset);
    client.removeListener("disconnected", reset);
  });
  return reset;
}

function wirePet({ pet, client, ipcMain, screen, globalShortcut, resetOverlay }) {
  const previews = new Map();
  let expiryTimer;
  let activeAlert = null;
  let voiceEnabled = false;
  let state = { connected: false, phase: "Disconnected", embodiment_level: "L0", audioReady: false };
  const publish = patch => {
    state = { ...state, ...patch };
    send(pet, "state", state);
  };
  function syncSize() {
    if (pet.isDestroyed()) return;
    const height = previews.size ? CONFIRM_HEIGHT : activeAlert ? ALERT_HEIGHT : BAR_HEIGHT;
    if (pet.getContentSize()[1] === height) return;
    const bounds = pet.getBounds();
    const area = screen.getDisplayMatching(bounds).workArea;
    pet.setBounds({ ...bounds, height, y: Math.max(area.y, Math.min(bounds.y, area.y + area.height - height)) });
  }
  function preview() {
    clearTimeout(expiryTimer);
    const now = monotonicMs();
    for (const [id, request] of previews) {
      if (request.expires_at_mono_ms <= now) previews.delete(id);
    }
    syncSize();
    const next = previews.values().next().value;
    if (!next) return send(pet, "confirm", null);
    const remaining = next.expires_at_mono_ms - now;
    send(pet, "confirm", { ...next, remaining_ms: remaining });
    expiryTimer = setTimeout(preview, Math.min(remaining, 2147483647));
  }
  function stop(reason) {
    if (client.isConnected) client.sendEmergencyStop(reason);
    resetOverlay();
    voiceEnabled = false;
    send(pet, "voice", "off");
  }
  const trusted = event => event.sender === pet.webContents && event.senderFrame === pet.webContents.mainFrame;
  function handle(channel, handler) {
    ipcMain.handle("lingpaw:" + channel, (event, ...args) => {
      if (!trusted(event)) return { ok: false, error: "Wrong stage window" };
      try {
        handler(...args);
        return { ok: true };
      } catch (error) {
        return { ok: false, error: error.message };
      }
    });
  }
  handle("emergency-stop", () => stop("stage_stop_button"));
  handle("grant-single-match", () => client.grantSingleMatch());
  handle("resume-from-pause", () => {
    if (activeAlert?.requires_manual_reset || activeAlert?.severity === "hard_stopped") {
      throw new Error("HardStopped requires manual reset");
    }
    client.resumeFromPause("operator_confirmed");
  });
  handle("level", level => client.sendEmbodimentLevel(level));
  handle("text", text => client.sendTextCommand(text));
  handle("voice", enabled => {
    if (enabled && !client.audioReady) throw new Error("Audio unavailable");
    client.sendVoiceControl(enabled);
    voiceEnabled = enabled;
  });
  handle("confirm", (id, approved, source) => {
    if (id !== previews.keys().next().value || !pet.isFocused()) throw new Error("Inactive preview");
    client.sendConfirmDecision(id, approved, source);
    previews.delete(id);
    preview();
  });
  ipcMain.on("lingpaw:uplink", (event, pcm) => {
    if (trusted(event) && voiceEnabled && pcm instanceof Uint8Array && pcm.byteLength === 640) {
      client.sendUplinkPcm(pcm, 16000);
    }
  });
  client.on("connected", ({ sessionCounter }) => {
    publish({ connected: true, phase: "Connected", session_counter: sessionCounter, error: null });
  });
  client.on("state_update", payload => {
    if (activeAlert && !payload.is_stopped && !/^(paused_?unknown|hard_?stopped)$/i.test(payload.phase)) {
      activeAlert = null;
      send(pet, "alert", null);
      syncSize();
    }
    publish({ ...payload, error: null });
  });
  client.on("safety_alert", alert => {
    activeAlert = alert;
    send(pet, "alert", alert);
    syncSize();
  });
  client.on("confirm_request", request => {
    previews.set(request.confirm_id, request);
    if (previews.size === 1) preview();
  });
  client.on("confirm_cancelled", () => {
    if (!previews.size) return;
    previews.clear();
    preview();
  });
  client.on("action_event", action => send(pet, "action", action));
  client.on("task_progress", progress => send(pet, "progress", progress));
  client.on("voice_state", payload => {
    if (["off", "error"].includes(payload.state)) voiceEnabled = false;
    send(pet, "voice", payload.state);
  });
  client.on("audio_ready", () => publish({ audioReady: true }));
  client.on("audio_disconnected", () => {
    voiceEnabled = false;
    publish({ audioReady: false });
  });
  client.on("downlink_audio", (pcm, sampleRateHz) => {
    if (voiceEnabled) send(pet, "downlink", { pcm, sampleRateHz });
  });
  client.on("flush_playback", () => send(pet, "flush"));
  client.on("disconnected", () => publish({
    connected: false, phase: "Disconnected", grant_active: false, thought_pill: null, active_batch: null,
  }));
  for (const event of ["client_error", "brain_error", "audio_error"]) {
    client.on(event, error => publish({ error: error.message }));
  }
  pet.webContents.on("before-input-event", (event, input) => {
    if (input.type === "keyDown" && input.key === "Escape" && !input.isAutoRepeat) {
      event.preventDefault();
      stop("stage_escape_key");
    }
  });
  if (process.env.LINGPAW_STAGE_GLOBAL_ESC === "1") {
    globalShortcut.register("Escape", () => stop("stage_global_escape"));
  }
  pet.webContents.once("did-finish-load", () => {
    const manifest = findOpenPetManifest();
    if (manifest) {
      send(pet, "manifest", manifest);
      const gazeTimer = setInterval(() => {
        if (pet.isDestroyed()) return;
        const cursor = screen.getCursorScreenPoint();
        const bounds = pet.getContentBounds();
        send(pet, "cursor", { x: cursor.x - bounds.x, y: cursor.y - bounds.y });
      }, 80);
      pet.once("closed", () => clearInterval(gazeTimer));
    }
    if (!client.ownerToken?.trim()) publish({ phase: "NoToken", error: "Missing LINGPAW_OWNER_TOKEN" });
    else client.connect();
  });
  pet.once("closed", () => clearTimeout(expiryTimer));
}

function startDesktopStage() {
  const { app, BrowserWindow, globalShortcut, ipcMain, screen, protocol, session } = require("electron");
  protocol.registerSchemesAsPrivileged([{
    scheme: "lingpaw-asset", privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
  }]);
  app.whenReady().then(() => {
    protocol.handle("lingpaw-asset", request => serveAsset(request));
    const client = new BrainClientV2({ url: process.env.LINGPAW_BRAIN_URL || DEFAULT_BRAIN_URL, autoReconnect: true });
    const overlay = createOverlayWindow(BrowserWindow, virtualDesktopBounds(screen.getAllDisplays()));
    const pet = createControlBarWindow(BrowserWindow);
    session.defaultSession.setPermissionRequestHandler((contents, permission, callback, details) => {
      callback(contents === pet.webContents && permission === "media" && details.isMainFrame &&
        details.mediaTypes?.length === 1 && details.mediaTypes[0] === "audio");
    });
    for (const window of [pet, overlay]) {
      window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
      window.webContents.on("will-navigate", event => event.preventDefault());
      window.once("ready-to-show", () => window.showInactive());
    }
    const resetOverlay = wireOverlay(overlay, screen, client);
    wirePet({ pet, client, ipcMain, screen, globalShortcut, resetOverlay });
    overlay.loadFile(path.join(__dirname, "overlay-renderer.html"));
    pet.loadFile(path.join(__dirname, "renderer.html"));
    pet.on("closed", () => app.quit());
    app.on("will-quit", () => {
      globalShortcut.unregisterAll();
      resetOverlay();
      client.close();
    });
  });
  app.on("window-all-closed", () => app.quit());
}

if (require.main === module) startDesktopStage();

module.exports = {
  BAR_WIDTH, BAR_HEIGHT, ALERT_HEIGHT, WINDOW_WEB_PREFERENCES,
  buildWindowOptions, createControlBarWindow, createOverlayWindow, wireOverlay, startDesktopStage,
};
