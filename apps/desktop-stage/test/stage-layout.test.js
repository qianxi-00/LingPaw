"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");

const {
  COMPACT_WIDTH,
  COMPACT_HEIGHT,
  EXPANDED_WIDTH,
  EXPANDED_HEIGHT,
  CONFIRM_HEIGHT,
  BOTTOM_RIGHT_MARGIN,
  computeDefaultBottomRightBounds,
  computeAnchoredBounds,
  validateStagePrefs,
  loadStagePrefs,
  saveStagePrefs,
  resolveInitialStageBounds,
  createControlBarWindow,
  wirePet,
} = require("../src/main");
const {
  DEFAULT_ESCAPE_HOTKEY,
  DEFAULT_SESSION_GRANT_LABEL,
  formatTakeoverMode,
} = require("../src/renderer");

function readSrc(name) {
  return fs.readFileSync(path.join(__dirname, "../src", name), "utf8");
}

function makeTempDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "lingpaw-stage-prefs-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function makeMockScreen(displays, primaryIndex = 0) {
  const emitter = new EventEmitter();
  emitter.getAllDisplays = () => displays;
  emitter.getPrimaryDisplay = () => displays[primaryIndex];
  emitter.getDisplayMatching = rect => {
    const cx = rect.x + rect.width / 2;
    const cy = rect.y + rect.height / 2;
    const found = displays.find(
      d =>
        cx >= d.bounds.x &&
        cx < d.bounds.x + d.bounds.width &&
        cy >= d.bounds.y &&
        cy < d.bounds.y + d.bounds.height
    );
    return found || displays[primaryIndex];
  };
  emitter.getCursorScreenPoint = () => ({ x: 0, y: 0 });
  return emitter;
}

function makeMockPet(initialBounds) {
  const pet = new EventEmitter();
  let bounds = { ...initialBounds };
  let destroyed = false;
  let focused = true;
  const sent = [];
  const boundsHistory = [];
  const mainFrame = { id: "main-frame" };
  pet.webContents = new EventEmitter();
  pet.webContents.mainFrame = mainFrame;
  pet.webContents.send = (channel, payload) => sent.push([channel, payload]);
  pet.isDestroyed = () => destroyed;
  pet.destroy = () => {
    destroyed = true;
    pet.emit("closed");
  };
  pet.isFocused = () => focused;
  pet.setFocused = value => { focused = value; };
  pet.captureProtected = true;
  pet.setContentProtection = value => { pet.captureProtected = Boolean(value); };
  pet.getBounds = () => ({ ...bounds });
  pet.getContentBounds = () => ({ ...bounds });
  pet.setBounds = next => {
    bounds = { ...next };
    boundsHistory.push({ ...next });
    // Mirror real Windows Electron behavior where setBounds emits "moved"
    pet.emit("moved");
  };
  pet.simulateUserDragTo = next => {
    bounds = { ...bounds, ...next };
    pet.emit("moved");
  };
  return { pet, sent, boundsHistory, mainFrame };
}

function makeMockIpcMain() {
  const handlers = new Map();
  const listeners = new Map();
  return {
    handle(channel, fn) {
      handlers.set(channel, fn);
    },
    on(channel, fn) {
      listeners.set(channel, fn);
    },
    invoke(channel, event, ...args) {
      const fn = handlers.get(channel);
      assert.ok(fn, `missing IPC handler ${channel}`);
      return fn(event, ...args);
    },
  };
}

function makeMockClient() {
  const client = new EventEmitter();
  client.isConnected = true;
  client.audioReady = false;
  client.ownerToken = "token-test";
  client.calls = [];
  client.grantSingleMatch = label => client.calls.push(["grantSingleMatch", label]);
  client.grantTaskScope = payload => client.calls.push(["grantTaskScope", payload]);
  client.sendEmergencyStop = reason => client.calls.push(["sendEmergencyStop", reason]);
  client.resumeFromPause = note => client.calls.push(["resumeFromPause", note]);
  client.sendEmbodimentLevel = level => client.calls.push(["sendEmbodimentLevel", level]);
  client.sendTextCommand = text => client.calls.push(["sendTextCommand", text]);
  client.sendVoiceControl = enabled => client.calls.push(["sendVoiceControl", enabled]);
  client.sendConfirmDecision = (...args) => client.calls.push(["sendConfirmDecision", ...args]);
  client.sendUplinkPcm = (...args) => client.calls.push(["sendUplinkPcm", ...args]);
  client.connect = () => client.calls.push(["connect"]);
  return client;
}

test("default startup bounds anchor compact pet to primary workArea bottom-right above taskbar", t => {
  const dir = makeTempDir(t);
  const prefsPath = path.join(dir, "missing-stage-prefs.json");
  const primary = {
    bounds: { x: 0, y: 0, width: 1920, height: 1080 },
    workArea: { x: 0, y: 0, width: 1920, height: 1040 }, // 40px Windows taskbar
  };
  const screen = makeMockScreen([primary]);

  const direct = computeDefaultBottomRightBounds(primary.workArea);
  assert.deepEqual(direct, {
    x: 1920 - COMPACT_WIDTH - BOTTOM_RIGHT_MARGIN,
    y: 1040 - COMPACT_HEIGHT - BOTTOM_RIGHT_MARGIN,
    width: COMPACT_WIDTH,
    height: COMPACT_HEIGHT,
  });
  // Never centered and stays strictly above the 40px taskbar
  assert.notEqual(direct.x, Math.round((1920 - COMPACT_WIDTH) / 2));
  assert.ok(direct.y + direct.height <= primary.workArea.height);

  const initial = resolveInitialStageBounds(screen, { prefsPath });
  assert.deepEqual(initial, direct);

  let capturedOptions = null;
  class FakeBrowserWindow {
    constructor(opts) {
      capturedOptions = opts;
    }
    setContentProtection() {}
    setAlwaysOnTop() {}
  }
  createControlBarWindow(FakeBrowserWindow, undefined, screen, { prefsPath });
  assert.equal(capturedOptions.x, direct.x);
  assert.equal(capturedOptions.y, direct.y);
  assert.equal(capturedOptions.width, COMPACT_WIDTH);
  assert.equal(capturedOptions.height, COMPACT_HEIGHT);

  // Safe without screen in unit tests
  capturedOptions = null;
  createControlBarWindow(FakeBrowserWindow);
  assert.equal(capturedOptions.width, COMPACT_WIDTH);
  assert.equal(capturedOptions.height, COMPACT_HEIGHT);
  assert.equal(capturedOptions.x, undefined);
  assert.equal(capturedOptions.y, undefined);
});

test("expanding upward-left preserves bottom-right anchor across multi-monitor and clamps inside small workArea", () => {
  const primary = {
    bounds: { x: 0, y: 0, width: 1920, height: 1080 },
    workArea: { x: 0, y: 0, width: 1920, height: 1040 },
  };
  const secondary = {
    bounds: { x: 1920, y: 0, width: 1280, height: 720 },
    workArea: { x: 1920, y: 0, width: 1280, height: 680 },
  };
  const compactOnSecondary = computeDefaultBottomRightBounds(secondary.workArea);
  const anchorRight = compactOnSecondary.x + compactOnSecondary.width;
  const anchorBottom = compactOnSecondary.y + compactOnSecondary.height;
  assert.equal(anchorRight, 1920 + 1280 - BOTTOM_RIGHT_MARGIN);
  assert.equal(anchorBottom, 680 - BOTTOM_RIGHT_MARGIN);

  // Expand to 540x236 upward-left on secondary display
  const expanded = computeAnchoredBounds(compactOnSecondary, EXPANDED_WIDTH, EXPANDED_HEIGHT, secondary.workArea);
  assert.equal(expanded.width, EXPANDED_WIDTH);
  assert.equal(expanded.height, EXPANDED_HEIGHT);
  assert.equal(expanded.x + expanded.width, anchorRight);
  assert.equal(expanded.y + expanded.height, anchorBottom);
  assert.ok(expanded.x >= secondary.workArea.x);
  assert.ok(expanded.y >= secondary.workArea.y);

  // Expand further to 540x340 for alert/confirm while keeping bottom-right pinned
  const confirm = computeAnchoredBounds(expanded, EXPANDED_WIDTH, CONFIRM_HEIGHT, secondary.workArea);
  assert.equal(confirm.width, EXPANDED_WIDTH);
  assert.equal(confirm.height, CONFIRM_HEIGHT);
  assert.equal(confirm.x + confirm.width, anchorRight);
  assert.equal(confirm.y + confirm.height, anchorBottom);

  // Collapse back to 148x164 returns to exact original coordinates
  const collapsed = computeAnchoredBounds(confirm, COMPACT_WIDTH, COMPACT_HEIGHT, secondary.workArea);
  assert.deepEqual(collapsed, compactOnSecondary);

  // Near top-left corner: clamps strictly inside workArea (never negative off-screen)
  const nearTopLeft = { x: 10, y: 10, width: COMPACT_WIDTH, height: COMPACT_HEIGHT };
  const clampedPrimary = computeAnchoredBounds(nearTopLeft, EXPANDED_WIDTH, CONFIRM_HEIGHT, primary.workArea);
  assert.equal(clampedPrimary.x, primary.workArea.x);
  assert.equal(clampedPrimary.y, primary.workArea.y);
  assert.ok(clampedPrimary.x + clampedPrimary.width <= primary.workArea.x + primary.workArea.width);
  assert.ok(clampedPrimary.y + clampedPrimary.height <= primary.workArea.y + primary.workArea.height);

  // Tiny workArea smaller than CONFIRM_HEIGHT: shrinks cleanly so STOP stays inside viewport
  const tinyArea = { x: 100, y: 50, width: 480, height: 300 };
  const clampedTiny = computeAnchoredBounds(
    { x: 420, y: 180, width: COMPACT_WIDTH, height: COMPACT_HEIGHT },
    EXPANDED_WIDTH,
    CONFIRM_HEIGHT,
    tinyArea
  );
  assert.ok(clampedTiny.x >= tinyArea.x);
  assert.ok(clampedTiny.y >= tinyArea.y);
  assert.ok(clampedTiny.x + clampedTiny.width <= tinyArea.x + tinyArea.width);
  assert.ok(clampedTiny.y + clampedTiny.height <= tinyArea.y + tinyArea.height);
});

test("stage-prefs.json atomic save/load validates schema and falls back on corrupt, permission error, or unplugged monitor", t => {
  const dir = makeTempDir(t);
  const prefsPath = path.join(dir, "nested", "stage-prefs.json");
  const primary = {
    bounds: { x: 0, y: 0, width: 1920, height: 1080 },
    workArea: { x: 0, y: 0, width: 1920, height: 1040 },
  };
  const secondary = {
    bounds: { x: 1920, y: 0, width: 2560, height: 1440 },
    workArea: { x: 1920, y: 0, width: 2560, height: 1400 },
  };

  // Atomic save writes validated JSON and leaves no temp files
  const saved = saveStagePrefs(
    {
      anchorRightOffset: 120,
      anchorBottomOffset: 80,
      displayBounds: secondary.bounds,
    },
    prefsPath
  );
  assert.equal(saved, true);
  const files = fs.readdirSync(path.dirname(prefsPath));
  assert.deepEqual(files, ["stage-prefs.json"]);
  assert.deepEqual(loadStagePrefs(prefsPath), {
    anchorRightOffset: 120,
    anchorBottomOffset: 80,
    displayBounds: secondary.bounds,
  });

  // Boot with both monitors connected restores exact secondary-monitor anchor
  const dualScreen = makeMockScreen([primary, secondary], 0);
  const restored = resolveInitialStageBounds(dualScreen, { prefsPath });
  assert.deepEqual(restored, {
    x: 1920 + 2560 - 120 - COMPACT_WIDTH,
    y: 1400 - 80 - COMPACT_HEIGHT,
    width: COMPACT_WIDTH,
    height: COMPACT_HEIGHT,
  });

  // Boot with secondary monitor unplugged falls back cleanly to primary bottom-right
  const singleScreen = makeMockScreen([primary], 0);
  const unpluggedFallback = resolveInitialStageBounds(singleScreen, { prefsPath });
  assert.deepEqual(unpluggedFallback, computeDefaultBottomRightBounds(primary.workArea));

  // Corrupt JSON falls back cleanly to primary bottom-right
  fs.writeFileSync(prefsPath, "{not valid json", "utf8");
  assert.equal(loadStagePrefs(prefsPath), null);
  assert.deepEqual(
    resolveInitialStageBounds(dualScreen, { prefsPath }),
    computeDefaultBottomRightBounds(primary.workArea)
  );

  // Invalid schema variants are rejected
  for (const bad of [
    null,
    [],
    {},
    { anchorRightOffset: -1, anchorBottomOffset: 16, displayBounds: primary.bounds },
    { anchorRightOffset: "16", anchorBottomOffset: 16, displayBounds: primary.bounds },
    { anchorRightOffset: 16, anchorBottomOffset: Infinity, displayBounds: primary.bounds },
    { anchorRightOffset: 16, anchorBottomOffset: 16, displayBounds: { x: 0, y: 0, width: 0, height: 1080 } },
  ]) {
    assert.equal(validateStagePrefs(bad), null);
  }
  fs.writeFileSync(
    prefsPath,
    JSON.stringify({ anchorRightOffset: -50, anchorBottomOffset: 16, displayBounds: primary.bounds }),
    "utf8"
  );
  assert.equal(loadStagePrefs(prefsPath), null);
  assert.deepEqual(
    resolveInitialStageBounds(singleScreen, { prefsPath }),
    computeDefaultBottomRightBounds(primary.workArea)
  );

  // Permission / write collision failure (parent is a regular file) returns false without throwing
  const blockingFile = path.join(dir, "file-not-dir");
  fs.writeFileSync(blockingFile, "lock", "utf8");
  assert.equal(
    saveStagePrefs(
      { anchorRightOffset: 16, anchorBottomOffset: 16, displayBounds: primary.bounds },
      path.join(blockingFile, "stage-prefs.json")
    ),
    false
  );
});

test("wirePet pins bottom-right on setStageExpanded / alert / confirm, persists moved prefs, and forwards grantTaskScope & grantSingleMatch(label)", t => {
  const dir = makeTempDir(t);
  const prefsPath = path.join(dir, "stage-prefs.json");
  const primary = {
    bounds: { x: 0, y: 0, width: 1920, height: 1080 },
    workArea: { x: 0, y: 0, width: 1920, height: 1040 },
  };
  const secondary = {
    bounds: { x: 1920, y: 0, width: 1280, height: 720 },
    workArea: { x: 1920, y: 0, width: 1280, height: 680 },
  };
  const screen = makeMockScreen([primary, secondary], 0);
  const initialBounds = computeDefaultBottomRightBounds(secondary.workArea);
  const { pet, mainFrame } = makeMockPet(initialBounds);
  const ipcMain = makeMockIpcMain();
  const client = makeMockClient();

  wirePet({ pet, client, ipcMain, screen, globalShortcut: null, resetOverlay: () => {}, prefsPath });
  const trustedEvent = { sender: pet.webContents, senderFrame: mainFrame };
  const untrustedEvent = { sender: pet.webContents, senderFrame: { id: "iframe" } };

  // Expand upward-left via IPC; internal resize does not overwrite prefs
  const expandRes = ipcMain.invoke("lingpaw:set-stage-expanded", trustedEvent, true);
  assert.deepEqual(expandRes, { ok: true });
  assert.equal(fs.existsSync(prefsPath), false);
  const expandedBounds = pet.getBounds();
  assert.equal(expandedBounds.width, EXPANDED_WIDTH);
  assert.equal(expandedBounds.height, EXPANDED_HEIGHT);
  assert.equal(expandedBounds.x + expandedBounds.width, initialBounds.x + initialBounds.width);
  assert.equal(expandedBounds.y + expandedBounds.height, initialBounds.y + initialBounds.height);

  // Reject invalid types or untrusted senders
  assert.equal(ipcMain.invoke("lingpaw:set-stage-expanded", trustedEvent, "yes").ok, false);
  assert.equal(ipcMain.invoke("lingpaw:set-stage-expanded", untrustedEvent, false).ok, false);

  // Collapse back to compact 148x164 at exact same bottom-right anchor
  assert.deepEqual(ipcMain.invoke("lingpaw:set-stage-expanded", trustedEvent, false), { ok: true });
  assert.deepEqual(pet.getBounds(), initialBounds);

  // Safety alert expands to 540x340 pinned bottom-right, then restores compact when cleared
  client.emit("safety_alert", {
    severity: "paused_unknown",
    phase: "PausedUnknown",
    reason: "unknown_popup",
    description: "test",
    requires_manual_reset: false,
  });
  const alertBounds = pet.getBounds();
  assert.equal(alertBounds.width, EXPANDED_WIDTH);
  assert.equal(alertBounds.height, CONFIRM_HEIGHT);
  assert.equal(alertBounds.x + alertBounds.width, initialBounds.x + initialBounds.width);
  assert.equal(alertBounds.y + alertBounds.height, initialBounds.y + initialBounds.height);

  client.emit("state_update", {
    phase: "Idle",
    session_counter: 1,
    grant_active: false,
    grant_id: null,
    is_stopped: false,
    last_stop_reason: null,
    cartridge_id: null,
    embodiment_level: "L0",
    takeover_mode: "manual",
    escape_hotkey: "Ctrl+F12",
    thought_pill: null,
    active_batch: null,
    frame_id: 1,
    state_revision: 1,
  });
  assert.deepEqual(pet.getBounds(), initialBounds);

  // User drag persists anchor offsets relative to current display workArea
  pet.simulateUserDragTo({ x: 2900, y: 450 });
  const persisted = loadStagePrefs(prefsPath);
  assert.deepEqual(persisted, {
    anchorRightOffset: 1920 + 1280 - (2900 + COMPACT_WIDTH),
    anchorBottomOffset: 680 - (450 + COMPACT_HEIGHT),
    displayBounds: secondary.bounds,
  });

  // setCaptureProtection IPC toggles setContentProtection and rejects invalid types / untrusted senders
  assert.deepEqual(ipcMain.invoke("lingpaw:set-capture-protection", trustedEvent, false), { ok: true });
  assert.equal(pet.captureProtected, false);
  assert.deepEqual(ipcMain.invoke("lingpaw:set-capture-protection", trustedEvent, true), { ok: true });
  assert.equal(pet.captureProtected, true);
  assert.equal(ipcMain.invoke("lingpaw:set-capture-protection", trustedEvent, "no").ok, false);
  assert.equal(ipcMain.invoke("lingpaw:set-capture-protection", untrustedEvent, false).ok, false);

  // grantTaskScope IPC forwards object payload and rejects non-object
  const scopePayload = {
    policy: "window_allowlist",
    label: "session_authorized",
    allowed_windows: ["Calculator"],
  };
  assert.deepEqual(ipcMain.invoke("lingpaw:grant-task-scope", trustedEvent, scopePayload), { ok: true });
  assert.equal(ipcMain.invoke("lingpaw:grant-task-scope", trustedEvent, "bad").ok, false);
  assert.equal(ipcMain.invoke("lingpaw:grant-task-scope", untrustedEvent, scopePayload).ok, false);

  // grantSingleMatch IPC forwards explicit label and default omission
  assert.deepEqual(ipcMain.invoke("lingpaw:grant-single-match", trustedEvent, "session_authorized"), { ok: true });
  assert.deepEqual(ipcMain.invoke("lingpaw:grant-single-match", trustedEvent), { ok: true });
  assert.equal(ipcMain.invoke("lingpaw:grant-single-match", trustedEvent, "   ").ok, false);

  assert.deepEqual(client.calls, [
    ["grantTaskScope", scopePayload],
    ["grantSingleMatch", "session_authorized"],
    ["grantSingleMatch", undefined],
  ]);

  pet.destroy();
});

test("Ctrl+F12 default badge, generic session_authorized default, no-drag pet trigger, and preload IPC bindings", () => {
  assert.equal(DEFAULT_ESCAPE_HOTKEY, "Ctrl+F12");
  assert.equal(DEFAULT_SESSION_GRANT_LABEL, "session_authorized");
  assert.equal(formatTakeoverMode("manual").text, "MANUAL [Ctrl+F12]");
  assert.equal(formatTakeoverMode("manual", null).text, "MANUAL [Ctrl+F12]");
  assert.equal(formatTakeoverMode("manual", "Ctrl+Alt+Pause").text, "MANUAL [Ctrl+Alt+Pause]");
  assert.equal(formatTakeoverMode("manual", "").text, "MANUAL [STOP BTN]");

  // Zero hardcoded jcc_standard or Ctrl+Shift+F12 in v4 desktop stage runtime sources
  for (const file of ["main.js", "preload.js", "renderer.html", "renderer.js", "brain-client-v2.js"]) {
    const text = readSrc(file);
    assert.doesNotMatch(text, /jcc_standard/, `${file} must not hardcode jcc_standard`);
    assert.doesNotMatch(text, /Ctrl\+Shift\+F12/, `${file} must not hardcode Ctrl+Shift+F12`);
  }

  // renderer.html marks dedicated top drag handle as drag and pet click area + buttons explicitly no-drag
  const html = readSrc("renderer.html");
  assert.match(html, /<body class="mode-compact">/);
  assert.match(html, /\.drag-handle\s*\{[^}]*-webkit-app-region:\s*drag/s);
  assert.match(html, /\.pet-trigger\s*\{[^}]*-webkit-app-region:\s*no-drag/s);
  assert.match(html, /button,\s*input,\s*select\s*\{[^}]*-webkit-app-region:\s*no-drag/s);
  assert.match(html, /id="pet-toggle"[^>]*class="pet-trigger"/);
  assert.match(html, /id="drag-handle"/);
  assert.match(html, /id="compact-bubble"/);
  assert.match(html, /id="btn-stop"/);
  assert.match(html, /id="btn-restart"/);
  assert.match(html, /id="btn-capture-protect"/);
  assert.match(html, /id="preview-stop"/);

  // preload.js exposes setStageExpanded, grantTaskScope, and grantSingleMatch(label) forwarding
  const invoked = [];
  let api;
  const electron = {
    contextBridge: { exposeInMainWorld(_name, value) { api = value; } },
    ipcRenderer: {
      on() {},
      removeListener() {},
      send() {},
      invoke(...args) { invoked.push(args); },
    },
  };
  vm.runInNewContext(readSrc("preload.js"), {
    require: () => electron,
    document: { getElementById: () => null, hasFocus: () => false },
    window: { addEventListener() {} },
  });
  api.setStageExpanded(true);
  api.setStageExpanded(0);
  api.setCaptureProtection(false);
  api.setCaptureProtection(1);
  api.grantTaskScope({ policy: "window_allowlist", label: "session_authorized", allowed_windows: ["Notepad"] });
  api.grantSingleMatch("session_authorized");
  assert.deepEqual(invoked, [
    ["lingpaw:set-stage-expanded", true],
    ["lingpaw:set-stage-expanded", false],
    ["lingpaw:set-capture-protection", false],
    ["lingpaw:set-capture-protection", true],
    [
      "lingpaw:grant-task-scope",
      { policy: "window_allowlist", label: "session_authorized", allowed_windows: ["Notepad"] },
    ],
    ["lingpaw:grant-single-match", "session_authorized"],
  ]);
});
