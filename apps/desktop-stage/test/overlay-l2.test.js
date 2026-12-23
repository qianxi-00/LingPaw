"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { mapClientNormBoxToVirtualDesktop, virtualDesktopBounds, OverlayScene } = require("../src/overlay-l2");
const { mapOverlayBox } = require("../src/client-rect");

const full = [0, 0, 1000, 1000];
const viewport = { x: 300, y: 150, width: 1500, height: 900 };

test("150% ClientRect physical pixels map to CSS and preserve fractional normalized coordinates", () => {
  assert.deepEqual(mapClientNormBoxToVirtualDesktop(full, viewport, 1.5), [200, 100, 1200, 700]);
  assert.deepEqual(mapClientNormBoxToVirtualDesktop([125.5, 250, 750, 875], viewport, 1.5), [325.5, 250, 950, 625]);
  assert.deepEqual(mapClientNormBoxToVirtualDesktop(full, viewport, 1), [300, 150, 1800, 1050]);
});

test("heterogeneous 150%/100% monitors map relative to their own physical and DIP origins", () => {
  const second = { ...viewport, x: 2700, width: 800, physicalOrigin: { x: 2400, y: 0 }, dipOrigin: { x: 1600, y: 0 } };
  assert.deepEqual(mapClientNormBoxToVirtualDesktop(full, second, 1), [1900, 150, 2700, 1050]);
  const left = { ...viewport, x: -1800, y: -150, physicalOrigin: { x: -1920, y: -300 }, dipOrigin: { x: -1280, y: -200 } };
  assert.deepEqual(mapClientNormBoxToVirtualDesktop(full, left, 1.5), [-1200, -100, -200, 500]);
  const bounds = virtualDesktopBounds([
    { bounds: { x: -1280, y: -200, width: 1280, height: 720 } },
    { bounds: { x: 0, y: 0, width: 1600, height: 900 } },
    { bounds: { x: 1600, y: 0, width: 1920, height: 1080 } },
  ]);
  assert.deepEqual(bounds, { x: -1280, y: -200, width: 4800, height: 1280 });
  const screen = {
    screenToDipPoint(point) {
      return point.x < 2400 ? { x: point.x / 1.5, y: point.y / 1.5 } : { x: point.x - 800, y: point.y };
    },
  };
  assert.deepEqual(mapOverlayBox(screen, bounds, { ...viewport, x: 2250, width: 450 }, full), [2780, 300, 3180, 1250]);
});

test("normalization fails closed for invalid bounds, scale or window dimensions", () => {
  for (const box of [[0, 0, 1001, 2], [1, 0, 0, 1], [0, 1, 2, 1], [0, -1, 1, 1], null]) {
    assert.throws(() => mapClientNormBoxToVirtualDesktop(box, viewport, 1), RangeError);
  }
  for (const scale of [0, -1, NaN, Infinity, "1.5"]) {
    assert.throws(() => mapClientNormBoxToVirtualDesktop(full, viewport, scale), RangeError);
  }
  assert.throws(() => mapClientNormBoxToVirtualDesktop(full, { ...viewport, height: 0 }, 1), RangeError);
});

test("ttl_ms expiry, replacement, explicit overlay_clear and clear-all are deterministic", () => {
  const scene = new OverlayScene();
  scene.draw({ overlay_id: "box", ttl_ms: 50 }, 10);
  scene.draw({ overlay_id: "label", ttl_ms: 100 }, 20);
  assert.equal(scene.prune(59), 60);
  assert.equal(scene.prune(60), 120);
  assert.equal(scene.items.has("box"), false);
  scene.draw({ overlay_id: "label", ttl_ms: 90 }, 100);
  assert.equal(scene.prune(120), 190);
  scene.draw({ overlay_id: "arrow" }, 140);
  scene.clear("label");
  assert.equal(scene.prune(191), 2140);
  scene.draw({ overlay_id: "arrow", ttl_ms: 0 }, 200);
  assert.equal(scene.items.size, 0);
  scene.draw({ overlay_id: "box" }, 300);
  scene.clear(null);
  assert.equal(scene.prune(300), Infinity);
});

test("transparent canvas renders all primitives, clears and prunes without waiting for another message", () => {
  let sceneCallback;
  let nextPaint;
  let time = 10;
  const calls = [];
  const context = new Proxy({}, { get: (_target, name) => (...args) => {
    calls.push([name, ...args]);
    if (name === "measureText") return { width: 12 };
  } });
  const canvas = { getContext: () => context };
  const sandbox = vm.createContext({
    window: { lingpawOverlay: { onScene(callback) { sceneCallback = callback; } }, addEventListener() {} },
    document: { getElementById: () => canvas }, performance: { now: () => time },
    setTimeout: callback => { nextPaint = callback; }, clearTimeout() {},
    innerWidth: 1280, innerHeight: 720, devicePixelRatio: 1.5,
  });
  for (const file of ["overlay-l2.js", "overlay-renderer.js"]) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, "../src", file), "utf8"), sandbox);
  }
  assert.equal(canvas.width, 1920);
  sceneCallback(["box", "arrow", "label"].map(kind => ({
    kind, overlay_id: kind, cssBox: [10, 20, 100, 200], label: kind, ttl_ms: 50,
  })));
  assert.ok(calls.some(([name]) => name === "strokeRect"));
  assert.ok(calls.some(([name]) => name === "lineTo"));
  assert.equal(calls.filter(([name]) => name === "fillText").length, 3);
  time = 60;
  nextPaint();
  assert.equal(calls.at(-1)[0], "clearRect");
  sceneCallback([]);
  assert.equal(calls.at(-1)[0], "clearRect");
});
