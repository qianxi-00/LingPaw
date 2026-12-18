"use strict";

const path = require("node:path");
const { BrainClient, DEFAULT_BRAIN_URL } = require("./brain-client");

const BAR_WIDTH = 640;
const BAR_HEIGHT = 108;
const ALERT_HEIGHT = 200;

const WINDOW_WEB_PREFERENCES = Object.freeze({
  preload: path.join(__dirname, "preload.js"),
  contextIsolation: true,
  nodeIntegration: false,
  sandbox: true,
});

function buildWindowOptions(overrides = {}) {
  return {
    width: BAR_WIDTH,
    height: BAR_HEIGHT,
    frame: false,
    alwaysOnTop: true,
    resizable: false,
    maximizable: false,
    minimizable: false,
    fullscreenable: false,
    backgroundColor: "#121722",
    opacity: 0.94,
    title: "LingPaw Stage",
    ...overrides,
    webPreferences: {
      ...WINDOW_WEB_PREFERENCES,
      ...(overrides.webPreferences || {}),
    },
  };
}

function createControlBarWindow(BrowserWindowCtor, options = {}) {
  const win = new BrowserWindowCtor(buildWindowOptions(options));
  // CRITICAL (§4.6): prevent screen capture from ever seeing the control bar.
  win.setContentProtection(true);
  return win;
}

function startDesktopStage() {
  const { app, BrowserWindow, globalShortcut, ipcMain } = require("electron");

  let mainWindow = null;
  let brainClient = null;
  let activeAlert = null;
  let latestState = {
    connected: false,
    phase: "Disconnected",
    session_counter: 0,
    grant_active: false,
    grant_id: null,
    is_stopped: false,
    last_stop_reason: null,
    frame_id: 0,
    state_revision: 0,
    thought_pill: null,
    active_batch: null,
    takeover_mode: null,
    escape_hotkey: null,
    error: null,
  };

  function pushToRenderer(channel, payload) {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send(channel, payload);
    }
  }

  function syncWindowHeight() {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    const targetHeight = activeAlert ? ALERT_HEIGHT : BAR_HEIGHT;
    mainWindow.setContentSize(BAR_WIDTH, targetHeight);
  }

  function sendEmergencyStop(reason) {
    if (!brainClient) {
      return { ok: false, error: "Brain client not initialized" };
    }
    try {
      brainClient.emergencyStop(reason || "stage_ui_stop");
      return { ok: true };
    } catch (err) {
      return { ok: false, error: err.message };
    }
  }

  function wireBrainClient() {
    const ownerToken = process.env.LINGPAW_OWNER_TOKEN || "";
    const url = process.env.LINGPAW_BRAIN_URL || DEFAULT_BRAIN_URL;

    if (!ownerToken) {
      latestState = {
        ...latestState,
        connected: false,
        phase: "NoToken",
        error: "Missing LINGPAW_OWNER_TOKEN",
      };
      pushToRenderer("lingpaw:state", latestState);
      return;
    }

    brainClient = new BrainClient({
      url,
      ownerToken,
      autoReconnect: true,
    });

    brainClient.on("connected", (info) => {
      latestState = {
        ...latestState,
        connected: true,
        session_counter: info.sessionCounter,
        error: null,
      };
      pushToRenderer("lingpaw:state", latestState);
    });

    brainClient.on("state_update", (payload) => {
      latestState = {
        ...latestState,
        ...payload,
        thought_pill:
          payload.thought_pill !== undefined ? payload.thought_pill : null,
        active_batch:
          payload.active_batch !== undefined ? payload.active_batch : null,
        takeover_mode:
          payload.takeover_mode !== undefined
            ? payload.takeover_mode
            : latestState.takeover_mode,
        escape_hotkey:
          payload.escape_hotkey !== undefined
            ? payload.escape_hotkey
            : latestState.escape_hotkey,
        connected: true,
        error: null,
      };
      if (
        activeAlert &&
        activeAlert.severity === "paused_unknown" &&
        payload.phase !== "PausedUnknown" &&
        payload.phase !== "paused_unknown"
      ) {
        activeAlert = null;
        pushToRenderer("lingpaw:alert", null);
        syncWindowHeight();
      }
      pushToRenderer("lingpaw:state", latestState);
    });

    brainClient.on("safety_alert", (payload) => {
      activeAlert = payload;
      pushToRenderer("lingpaw:alert", payload);
      syncWindowHeight();
    });

    brainClient.on("action_event", (payload) => {
      pushToRenderer("lingpaw:action", payload);
    });

    brainClient.on("disconnected", () => {
      latestState = {
        ...latestState,
        connected: false,
        phase: "Disconnected",
        thought_pill: null,
        active_batch: null,
      };
      pushToRenderer("lingpaw:state", latestState);
    });

    brainClient.on("error", (err) => {
      latestState = {
        ...latestState,
        error: err.message,
      };
      pushToRenderer("lingpaw:state", latestState);
    });

    brainClient.connect();
  }

  ipcMain.handle("lingpaw:grant-single-match", (_event, label) => {
    if (!brainClient || !brainClient.isConnected) {
      return { ok: false, error: "Not connected to Brain" };
    }
    try {
      brainClient.grantSingleMatch(label || "jcc_standard");
      return { ok: true };
    } catch (err) {
      return { ok: false, error: err.message };
    }
  });

  ipcMain.handle("lingpaw:emergency-stop", (_event, reason) =>
    sendEmergencyStop(reason)
  );

  ipcMain.handle("lingpaw:resume-from-pause", (_event, note) => {
    if (!brainClient || !brainClient.isConnected) {
      return { ok: false, error: "Not connected to Brain" };
    }
    if (activeAlert && activeAlert.requires_manual_reset) {
      return { ok: false, error: "HardStopped requires manual reset" };
    }
    try {
      brainClient.resumeFromPause(note || "");
      activeAlert = null;
      pushToRenderer("lingpaw:alert", null);
      syncWindowHeight();
      return { ok: true };
    } catch (err) {
      return { ok: false, error: err.message };
    }
  });

  app.whenReady().then(() => {
    mainWindow = createControlBarWindow(BrowserWindow);
    mainWindow.setAlwaysOnTop(true, "screen-saver");
    mainWindow.webContents.on("before-input-event", (_event, input) => {
      if (input.type === "keyDown" && input.key === "Escape") {
        sendEmergencyStop("stage_escape_key");
      }
    });
    mainWindow.webContents.once("did-finish-load", () => {
      pushToRenderer("lingpaw:state", latestState);
      if (activeAlert) {
        pushToRenderer("lingpaw:alert", activeAlert);
      }
    });
    mainWindow.loadFile(path.join(__dirname, "renderer.html"));

    if (process.env.LINGPAW_STAGE_GLOBAL_ESC === "1") {
      globalShortcut.register("Escape", () => {
        sendEmergencyStop("stage_global_escape");
      });
    }

    wireBrainClient();
  });

  app.on("will-quit", () => {
    globalShortcut.unregisterAll();
    if (brainClient) {
      brainClient.close(1000, "stage_quit");
    }
  });

  app.on("window-all-closed", () => {
    app.quit();
  });
}

if (require.main === module) {
  startDesktopStage();
}

module.exports = {
  BAR_WIDTH,
  BAR_HEIGHT,
  ALERT_HEIGHT,
  WINDOW_WEB_PREFERENCES,
  buildWindowOptions,
  createControlBarWindow,
  startDesktopStage,
};
