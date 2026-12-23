"use strict";

const assert = require("node:assert/strict");
const path = require("node:path");
const { app, BrowserWindow } = require("electron");
const { createControlBarWindow, createOverlayWindow } = require("../src/main");
const { payloads } = require("./fixtures-v2");

const timeout = setTimeout(() => app.exit(1), 15000);

async function run() {
  await app.whenReady();
  const pet = createControlBarWindow(BrowserWindow);
  const overlay = createOverlayWindow(BrowserWindow, { width: 800, height: 600 });
  const failures = [];
  for (const window of [pet, overlay]) {
    window.webContents.on("preload-error", (_event, _filename, error) => failures.push(error.message));
    window.webContents.on("console-message", (_event, level, message) => {
      if (level >= 3) failures.push(message);
    });
  }
  await Promise.all([
    pet.loadFile(path.join(__dirname, "../src/renderer.html")),
    overlay.loadFile(path.join(__dirname, "../src/overlay-renderer.html")),
  ]);
  assert.deepEqual(failures, []);
  assert.equal(pet.isVisible(), false);
  assert.equal(overlay.isVisible(), false);
  assert.equal(overlay.isFocusable(), false);
  assert.equal(await overlay.webContents.executeJavaScript('typeof window.lingpawOverlay.onScene'), "function");
  overlay.webContents.send("lingpaw:overlay", [{ ...payloads.overlay_draw, cssBox: [20, 30, 300, 200], ttl_ms: 5000 }]);
  assert.equal(await overlay.webContents.executeJavaScript('scene.items.size'), 1);
  pet.webContents.send("lingpaw:state", { ...payloads.state_update, connected: true });
  pet.webContents.send("lingpaw:confirm", { ...payloads.confirm_request, remaining_ms: 10000 });
  const state = await pet.webContents.executeJavaScript([
    '({open: document.getElementById("preview").open,',
    'text: document.getElementById("summary").textContent,',
    'level: document.getElementById("level").value,',
    'stop: document.getElementById("btn-stop").getBoundingClientRect().right <= innerWidth,',
    'require: typeof window.require, api: typeof window.lingpawStage.onConfirm})',
  ].join(" "));
  assert.deepEqual(state, { open: true, text: payloads.confirm_request.action_summary, level: "L2",
    stop: true, require: "undefined", api: "function" });
  pet.webContents.send("lingpaw:confirm", null);
  assert.equal(await pet.webContents.executeJavaScript('document.getElementById("preview").open'), false);
  await pet.webContents.executeJavaScript([
    '(async () => {',
    'const context = new AudioContext({sampleRate:24000});',
    'await context.audioWorklet.addModule("./audio-bridge.js");',
    'const playback = new AudioWorkletNode(context,"lingpaw-playback");',
    'playback.port.postMessage({flush:true});',
    'await context.close();',
    '})()',
  ].join(" "));
  assert.deepEqual(failures, []);
  console.log("PASS hidden Electron: sandbox preloads, control/card IPC, overlay scene, 24 kHz AudioWorklet");
}

run().then(() => {
  clearTimeout(timeout);
  app.exit(0);
}, error => {
  console.error(error);
  app.exit(1);
});
