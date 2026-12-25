"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { BrainClientV2, DEFAULT_BRAIN_URL, monotonicMs } = require("./brain-client-v2");
const { findOpenPetManifest, serveAsset } = require("./asset-protocol");
const { OverlayScene, virtualDesktopBounds } = require("./overlay-l2");
const { watchClientRect, mapOverlayBox } = require("./client-rect");

const COMPACT_WIDTH = 148;
const COMPACT_HEIGHT = 164;
const EXPANDED_WIDTH = 540;
const EXPANDED_HEIGHT = 236;
const CONFIRM_HEIGHT = 340;
const BOTTOM_RIGHT_MARGIN = 16;

// Backward-compatible dimension aliases
const BAR_WIDTH = EXPANDED_WIDTH;
const BAR_HEIGHT = EXPANDED_HEIGHT;
const ALERT_HEIGHT = CONFIRM_HEIGHT;

const DEFAULT_STAGE_PREFS_PATH = path.join(os.homedir(), ".lingpaw", "stage-prefs.json");

const WINDOW_WEB_PREFERENCES = Object.freeze({
  preload: path.join(__dirname, "preload.js"),
  contextIsolation: true,
  nodeIntegration: false,
  sandbox: true,
});

function isValidRect(rect) {
  return (
    rect !== null &&
    typeof rect === "object" &&
    !Array.isArray(rect) &&
    Number.isFinite(rect.x) &&
    Number.isFinite(rect.y) &&
    Number.isFinite(rect.width) &&
    Number.isFinite(rect.height) &&
    rect.width > 0 &&
    rect.height > 0
  );
}

function rectsEqual(a, b) {
  return (
    isValidRect(a) &&
    isValidRect(b) &&
    Math.round(a.x) === Math.round(b.x) &&
    Math.round(a.y) === Math.round(b.y) &&
    Math.round(a.width) === Math.round(b.width) &&
    Math.round(a.height) === Math.round(b.height)
  );
}

function clampToWorkArea(x, y, width, height, workArea) {
  const maxX = Math.max(workArea.x, workArea.x + workArea.width - width);
  const maxY = Math.max(workArea.y, workArea.y + workArea.height - height);
  return {
    x: Math.round(Math.max(workArea.x, Math.min(x, maxX))),
    y: Math.round(Math.max(workArea.y, Math.min(y, maxY))),
  };
}

function computeDefaultBottomRightBounds(
  workArea,
  width = COMPACT_WIDTH,
  height = COMPACT_HEIGHT,
  margin = BOTTOM_RIGHT_MARGIN
) {
  if (!isValidRect(workArea)) {
    return { width, height };
  }
  const effectiveWidth = Math.min(width, Math.max(1, Math.floor(workArea.width)));
  const effectiveHeight = Math.min(height, Math.max(1, Math.floor(workArea.height)));
  const rawX = workArea.x + workArea.width - effectiveWidth - margin;
  const rawY = workArea.y + workArea.height - effectiveHeight - margin;
  const clamped = clampToWorkArea(rawX, rawY, effectiveWidth, effectiveHeight, workArea);
  return { x: clamped.x, y: clamped.y, width: effectiveWidth, height: effectiveHeight };
}

function computeAnchoredBounds(currentBounds, targetWidth, targetHeight, workArea) {
  if (!isValidRect(workArea)) {
    const x = Number.isFinite(currentBounds?.x) ? currentBounds.x + (currentBounds.width || 0) - targetWidth : undefined;
    const y = Number.isFinite(currentBounds?.y) ? currentBounds.y + (currentBounds.height || 0) - targetHeight : undefined;
    return Number.isFinite(x) && Number.isFinite(y)
      ? { x: Math.round(x), y: Math.round(y), width: targetWidth, height: targetHeight }
      : { width: targetWidth, height: targetHeight };
  }
  if (!isValidRect(currentBounds)) {
    return computeDefaultBottomRightBounds(workArea, targetWidth, targetHeight);
  }
  const width = Math.min(targetWidth, Math.max(1, Math.floor(workArea.width)));
  const height = Math.min(targetHeight, Math.max(1, Math.floor(workArea.height)));
  const anchorRight = currentBounds.x + currentBounds.width;
  const anchorBottom = currentBounds.y + currentBounds.height;
  const desiredX = anchorRight - width;
  const desiredY = anchorBottom - height;
  const clamped = clampToWorkArea(desiredX, desiredY, width, height, workArea);
  return { x: clamped.x, y: clamped.y, width, height };
}

function resolveDisplayForBounds(screen, bounds) {
  if (!screen) return null;
  let display = null;
  if (isValidRect(bounds) && typeof screen.getDisplayMatching === "function") {
    try {
      display = screen.getDisplayMatching(bounds);
    } catch {
      display = null;
    }
  }
  if (!isValidRect(display?.workArea) && typeof screen.getPrimaryDisplay === "function") {
    try {
      display = screen.getPrimaryDisplay();
    } catch {
      display = null;
    }
  }
  return display && isValidRect(display.workArea) ? display : null;
}

function validateStagePrefs(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const { anchorRightOffset, anchorBottomOffset, displayBounds } = raw;
  if (
    !Number.isFinite(anchorRightOffset) ||
    !Number.isFinite(anchorBottomOffset) ||
    anchorRightOffset < 0 ||
    anchorBottomOffset < 0 ||
    !isValidRect(displayBounds)
  ) {
    return null;
  }
  return {
    anchorRightOffset: Math.round(anchorRightOffset),
    anchorBottomOffset: Math.round(anchorBottomOffset),
    displayBounds: {
      x: Math.round(displayBounds.x),
      y: Math.round(displayBounds.y),
      width: Math.round(displayBounds.width),
      height: Math.round(displayBounds.height),
    },
  };
}

function buildStagePrefsFromBounds(bounds, display) {
  if (!isValidRect(bounds) || !display || !isValidRect(display.workArea)) return null;
  const area = display.workArea;
  const displayBounds = isValidRect(display.bounds) ? display.bounds : area;
  const anchorRightOffset = Math.max(0, Math.round(area.x + area.width - (bounds.x + bounds.width)));
  const anchorBottomOffset = Math.max(0, Math.round(area.y + area.height - (bounds.y + bounds.height)));
  return validateStagePrefs({
    anchorRightOffset,
    anchorBottomOffset,
    displayBounds,
  });
}

function loadStagePrefs(prefsPath = DEFAULT_STAGE_PREFS_PATH) {
  try {
    const raw = fs.readFileSync(prefsPath, "utf8");
    return validateStagePrefs(JSON.parse(raw));
  } catch {
    return null;
  }
}

function saveStagePrefs(prefs, prefsPath = DEFAULT_STAGE_PREFS_PATH) {
  const validated = validateStagePrefs(prefs);
  if (!validated) return false;
  const dir = path.dirname(prefsPath);
  const tmpPath = `${prefsPath}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
  try {
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(tmpPath, JSON.stringify(validated, null, 2) + "\n", "utf8");
    fs.renameSync(tmpPath, prefsPath);
    return true;
  } catch {
    try {
      fs.unlinkSync(tmpPath);
    } catch {
      // ignore temp cleanup failure
    }
    return false;
  }
}

function resolveInitialStageBounds(
  screen,
  {
    width = COMPACT_WIDTH,
    height = COMPACT_HEIGHT,
    margin = BOTTOM_RIGHT_MARGIN,
    prefsPath = DEFAULT_STAGE_PREFS_PATH,
  } = {}
) {
  if (!screen) return { width, height };
  const prefs = loadStagePrefs(prefsPath);
  let displays = [];
  if (typeof screen.getAllDisplays === "function") {
    try {
      const candidate = screen.getAllDisplays();
      if (Array.isArray(candidate)) displays = candidate;
    } catch {
      displays = [];
    }
  }
  if (prefs) {
    const matched = displays.find(display => {
      const candidateBounds = isValidRect(display?.bounds) ? display.bounds : display?.workArea;
      return isValidRect(display?.workArea) && rectsEqual(candidateBounds, prefs.displayBounds);
    });
    if (matched) {
      const area = matched.workArea;
      const effectiveWidth = Math.min(width, Math.max(1, Math.floor(area.width)));
      const effectiveHeight = Math.min(height, Math.max(1, Math.floor(area.height)));
      const anchorRight = area.x + area.width - prefs.anchorRightOffset;
      const anchorBottom = area.y + area.height - prefs.anchorBottomOffset;
      const clamped = clampToWorkArea(
        anchorRight - effectiveWidth,
        anchorBottom - effectiveHeight,
        effectiveWidth,
        effectiveHeight,
        area
      );
      return { x: clamped.x, y: clamped.y, width: effectiveWidth, height: effectiveHeight };
    }
  }
  const primary = resolveDisplayForBounds(screen, null);
  return primary
    ? computeDefaultBottomRightBounds(primary.workArea, width, height, margin)
    : { width, height };
}

function buildWindowOptions(bounds = {}) {
  return {
    width: COMPACT_WIDTH,
    height: COMPACT_HEIGHT,
    ...(bounds || {}),
    show: false,
    transparent: true,
    frame: false,
    thickFrame: false,
    alwaysOnTop: true,
    resizable: false,
    maximizable: false,
    minimizable: false,
    fullscreenable: false,
    title: "pet-stage",
    webPreferences: { ...WINDOW_WEB_PREFERENCES },
  };
}

function createControlBarWindow(BrowserWindowCtor, bounds, screen, options = {}) {
  let resolvedBounds = bounds;
  const hasExplicitPosition =
    bounds && Number.isFinite(bounds.x) && Number.isFinite(bounds.y);
  let activeScreen = screen;
  if (!hasExplicitPosition && !activeScreen && process.versions?.electron) {
    try {
      const electron = require("electron");
      if (electron?.app?.isReady?.() && electron.screen) {
        activeScreen = electron.screen;
      }
    } catch {
      activeScreen = null;
    }
  }
  if (!hasExplicitPosition && activeScreen) {
    const initial = resolveInitialStageBounds(activeScreen, options);
    resolvedBounds = { ...initial, ...(bounds || {}) };
  }
  const pet = new BrowserWindowCtor(buildWindowOptions(resolvedBounds));
  pet.setContentProtection(true);
  pet.setAlwaysOnTop?.(true, "screen-saver", 1);
  return pet;
}

function createOverlayWindow(BrowserWindowCtor, bounds) {
  const overlay = new BrowserWindowCtor({
    ...buildWindowOptions(bounds),
    title: "overlay-l2",
    focusable: false,
    skipTaskbar: true,
    movable: false,
    hasShadow: false,
    enableLargerThanScreen: true,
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

function wirePet({ pet, client, ipcMain, screen, globalShortcut, resetOverlay, prefsPath = DEFAULT_STAGE_PREFS_PATH, initialCaptureProtected = true }) {
  const previews = new Map();
  let expiryTimer;
  let activeAlert = null;
  let voiceEnabled = false;
  let expanded = false;
  let resizingInternally = false;
  let state = {
    connected: false,
    phase: "Disconnected",
    embodiment_level: "L0",
    audioReady: false,
    captureProtected: Boolean(initialCaptureProtected),
  };
  const publish = patch => {
    state = { ...state, ...patch };
    send(pet, "state", state);
  };
  function syncSize() {
    if (pet.isDestroyed()) return;
    const { width, height } =
      previews.size > 0 || activeAlert
        ? { width: EXPANDED_WIDTH, height: CONFIRM_HEIGHT }
        : expanded
          ? { width: EXPANDED_WIDTH, height: EXPANDED_HEIGHT }
          : { width: COMPACT_WIDTH, height: COMPACT_HEIGHT };
    const bounds = pet.getBounds();
    const display = resolveDisplayForBounds(screen, bounds);
    const nextBounds = computeAnchoredBounds(bounds, width, height, display?.workArea);
    if (
      isValidRect(bounds) &&
      bounds.x === nextBounds.x &&
      bounds.y === nextBounds.y &&
      bounds.width === nextBounds.width &&
      bounds.height === nextBounds.height
    ) {
      return;
    }
    resizingInternally = true;
    try {
      pet.setBounds(nextBounds);
    } finally {
      resizingInternally = false;
    }
  }
  function persistPosition() {
    if (resizingInternally || pet.isDestroyed()) return;
    const bounds = pet.getBounds();
    const display = resolveDisplayForBounds(screen, bounds);
    if (!display) return;
    const prefs = buildStagePrefsFromBounds(bounds, display);
    if (prefs) saveStagePrefs(prefs, prefsPath);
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
    resetOverlay?.();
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
  handle("set-stage-expanded", nextExpanded => {
    if (typeof nextExpanded !== "boolean") throw new TypeError("expanded must be a boolean");
    expanded = nextExpanded;
    syncSize();
  });
  handle("set-capture-protection", nextProtected => {
    if (typeof nextProtected !== "boolean") throw new TypeError("protected must be a boolean");
    pet.setContentProtection?.(nextProtected);
    publish({ captureProtected: nextProtected });
  });
  handle("emergency-stop", reason => {
    const safeReason = typeof reason === "string" && reason.trim() ? reason.trim() : "stage_stop_button";
    stop(safeReason);
  });
  handle("grant-single-match", label => {
    if (label === undefined || label === null) {
      client.grantSingleMatch();
    } else if (typeof label === "string" && label.trim()) {
      client.grantSingleMatch(label.trim());
    } else {
      throw new TypeError("match label must be a non-empty string");
    }
  });
  handle("grant-task-scope", payload => {
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
      throw new TypeError("task scope payload must be an object");
    }
    client.grantTaskScope(payload);
  });
  handle("resume-from-pause", note => {
    if (activeAlert?.requires_manual_reset || activeAlert?.severity === "hard_stopped") {
      throw new Error("HardStopped requires manual reset");
    }
    const safeNote = typeof note === "string" ? note : "operator_confirmed";
    client.resumeFromPause(safeNote);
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
    globalShortcut?.register("Escape", () => stop("stage_global_escape"));
  }
  pet.on?.("moved", persistPosition);
  const displayEvents = ["display-removed", "display-metrics-changed"];
  const onDisplayChange = () => syncSize();
  if (typeof screen?.on === "function") {
    for (const event of displayEvents) screen.on(event, onDisplayChange);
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
  pet.once("closed", () => {
    clearTimeout(expiryTimer);
    pet.removeListener?.("moved", persistPosition);
    if (typeof screen?.removeListener === "function") {
      for (const event of displayEvents) screen.removeListener(event, onDisplayChange);
    }
  });
  return { syncSize, persistPosition };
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
    const initialBounds = resolveInitialStageBounds(screen);
    const pet = createControlBarWindow(BrowserWindow, initialBounds, screen);
    const initialCaptureProtected = process.env.LINGPAW_STAGE_ALLOW_CAPTURE !== "1";
    if (!initialCaptureProtected) pet.setContentProtection(false);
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
    wirePet({ pet, client, ipcMain, screen, globalShortcut, resetOverlay, initialCaptureProtected });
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

function shouldAutoStartStage(mod = module, proc = process) {
  if (proc.env && proc.env.LINGPAW_STAGE_NO_AUTOSTART === "1") return false;
  if (require.main === mod) return true;
  return Boolean(proc.versions && proc.versions.electron) && proc.type === "browser" && !mod.parent;
}

if (shouldAutoStartStage()) startDesktopStage();

module.exports = {
  COMPACT_WIDTH,
  COMPACT_HEIGHT,
  EXPANDED_WIDTH,
  EXPANDED_HEIGHT,
  CONFIRM_HEIGHT,
  BOTTOM_RIGHT_MARGIN,
  BAR_WIDTH,
  BAR_HEIGHT,
  ALERT_HEIGHT,
  DEFAULT_STAGE_PREFS_PATH,
  WINDOW_WEB_PREFERENCES,
  clampToWorkArea,
  computeDefaultBottomRightBounds,
  computeAnchoredBounds,
  resolveDisplayForBounds,
  validateStagePrefs,
  buildStagePrefsFromBounds,
  loadStagePrefs,
  saveStagePrefs,
  resolveInitialStageBounds,
  buildWindowOptions,
  createControlBarWindow,
  createOverlayWindow,
  wireOverlay,
  wirePet,
  shouldAutoStartStage,
  startDesktopStage,
};
