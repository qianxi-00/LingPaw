"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { createControlBarWindow, createOverlayWindow } = require("../src/main");

const source = name => fs.readFileSync(path.join(__dirname, "../src", name), "utf8");

class FakeWindow {
  constructor(options) { this.options = options; }
  setContentProtection(value) { this.protected = value; }
  setAlwaysOnTop(...args) { this.top = args; }
  setIgnoreMouseEvents(value) { this.ignoresMouse = value; }
}

test("both hidden windows require capture protection, sandbox and isolation before showing", () => {
  const main = source("main.js");
  assert.equal(main.match(/\.setContentProtection\(true\)/g).length, 2);
  assert.match(main, /sandbox:\s*true/);
  assert.match(main, /protocol\.registerSchemesAsPrivileged/);
  assert.match(main, /protocol\.handle\("lingpaw-asset"/);
  assert.match(main, /event\.senderFrame === pet\.webContents\.mainFrame/);
  assert.doesNotMatch(main, /webSecurity:\s*false|bypassCSP|allowRunningInsecureContent/);
  const unsafe = { webPreferences: { sandbox: false, nodeIntegration: true }, frame: true, transparent: false };
  const pet = createControlBarWindow(FakeWindow, unsafe);
  const overlay = createOverlayWindow(FakeWindow, unsafe);
  for (const window of [pet, overlay]) {
    assert.equal(window.protected, true);
    assert.deepEqual(window.top, [true, "screen-saver", 1]);
    assert.equal(window.options.show, false);
    assert.equal(window.options.transparent, true);
    assert.equal(window.options.frame, false);
    assert.equal(window.options.webPreferences.sandbox, true);
    assert.equal(window.options.webPreferences.contextIsolation, true);
    assert.equal(window.options.webPreferences.nodeIntegration, false);
  }
  assert.equal(pet.options.title, "pet-stage");
  assert.equal(overlay.options.title, "overlay-l2");
  assert.equal(overlay.ignoresMouse, true);
  assert.equal(overlay.options.focusable, false);
  assert.equal(overlay.options.skipTaskbar, true);
  assert.notEqual(overlay.options.webPreferences.preload, pet.options.webPreferences.preload);
  assert.doesNotMatch(source("overlay-preload.js"), /\.invoke\(|\.send\(|lingpaw:confirm/);
  for (const page of ["renderer.html", "overlay-renderer.html"]) {
    assert.match(source(page), /default-src 'none'; script-src 'self'/);
  }
});

test("isolated preload exposes no decision method and only trusted card clicks or physical chords can commit", () => {
  const handlers = new Map();
  const decisions = [];
  const dialog = { open: true, dataset: { confirmId: crypto.randomUUID() } };
  let api;
  let focused = true;
  const electron = {
    contextBridge: { exposeInMainWorld(name, value) { assert.equal(name, "lingpawStage"); api = value; } },
    ipcRenderer: { invoke(...args) { decisions.push(args); } },
  };
  vm.runInNewContext(source("preload.js"), {
    require: name => { assert.equal(name, "electron"); return electron; },
    document: { getElementById: () => dialog, hasFocus: () => focused },
    window: { addEventListener(name, callback) { handlers.set(name, callback); } },
  });
  assert.ok(Object.isFrozen(api));
  assert.deepEqual(Object.keys(api).filter(name => /decide|decision|confirm/i.test(name)), ["onConfirm"]);
  assert.deepEqual([...handlers.keys()], ["click", "keydown"]);
  const click = { button: 0, detail: 1, isTrusted: true, target: { id: "allow" }, preventDefault() {} };
  const chord = { code: "Enter", ctrlKey: true, isTrusted: true, preventDefault() {} };
  const clickHandler = handlers.get("click");
  const keyHandler = handlers.get("keydown");
  clickHandler({ ...click, isTrusted: false });
  clickHandler({ ...click, detail: 0 });
  clickHandler({ ...click, target: { id: "mic" } });
  keyHandler({ ...chord, isTrusted: false });
  keyHandler({ ...chord, repeat: true });
  keyHandler({ ...chord, isComposing: true });
  keyHandler({ ...chord, ctrlKey: false });
  focused = false;
  clickHandler(click);
  focused = true;
  dialog.open = false;
  keyHandler(chord);
  assert.equal(decisions.length, 0);
  dialog.open = true;
  clickHandler(click);
  clickHandler({ ...click, target: { id: "deny" } });
  keyHandler(chord);
  keyHandler({ ...chord, code: "Backspace" });
  const id = dialog.dataset.confirmId;
  assert.deepEqual(decisions, [
    ["lingpaw:confirm", id, true, "ui_click"], ["lingpaw:confirm", id, false, "ui_click"],
    ["lingpaw:confirm", id, true, "physical_key"], ["lingpaw:confirm", id, false, "physical_key"],
  ]);
});
