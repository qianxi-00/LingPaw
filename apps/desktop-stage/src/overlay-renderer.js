"use strict";

const canvas = document.getElementById("overlay");
const context = canvas.getContext("2d");
const scene = new OverlayScene();
let expiryTimer;

function drawPrimitive({ kind, cssBox, label }) {
  const [left, top, right, bottom] = cssBox;
  context.strokeStyle = "#64e7ff";
  context.lineWidth = 3;
  context.lineJoin = "round";
  if (kind === "box") {
    context.strokeRect(left, top, right - left, bottom - top);
  } else if (kind === "arrow") {
    const angle = Math.atan2(bottom - top, right - left);
    context.beginPath();
    context.moveTo(left, top);
    context.lineTo(right, bottom);
    for (const offset of [-0.5, 0.5]) {
      context.moveTo(right, bottom);
      context.lineTo(right - 16 * Math.cos(angle + offset), bottom - 16 * Math.sin(angle + offset));
    }
    context.stroke();
  }
  if (label) {
    context.font = 'bold 14px "Microsoft YaHei", sans-serif';
    const baseline = Math.max(19, kind === "label" ? top + 17 : top - 8);
    context.fillStyle = "#102235";
    context.fillRect(left, baseline - 17, context.measureText(label).width + 16, 24);
    context.fillStyle = "#e4faff";
    context.fillText(label, left + 8, baseline);
  }
}

function paint() {
  clearTimeout(expiryTimer);
  const next = scene.prune();
  context.clearRect(0, 0, innerWidth, innerHeight);
  for (const item of scene.items.values()) drawPrimitive(item);
  if (Number.isFinite(next)) expiryTimer = setTimeout(paint, Math.max(1, next - performance.now()));
}

function resize() {
  canvas.width = Math.ceil(innerWidth * devicePixelRatio);
  canvas.height = Math.ceil(innerHeight * devicePixelRatio);
  context.setTransform(devicePixelRatio, 0, 0, devicePixelRatio, 0, 0);
  paint();
}

window.lingpawOverlay.onScene(items => {
  scene.clear(null);
  for (const item of items) scene.draw(item);
  paint();
});
window.addEventListener("resize", resize);
resize();
