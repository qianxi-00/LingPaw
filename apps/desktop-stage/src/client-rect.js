"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { createInterface } = require("node:readline");
const { mapClientNormBoxToVirtualDesktop } = require("./overlay-l2");

function resolvePwshPath() {
  const candidate = process.env.ProgramFiles
    ? path.join(process.env.ProgramFiles, "PowerShell", "7", "pwsh.exe")
    : "";
  return candidate && fs.existsSync(candidate) ? candidate : "pwsh";
}

function watchClientRect(onChange, onFailure) {
  const handle = Number(process.env.LINGPAW_TARGET_HWND || 0);
  if (!Number.isSafeInteger(handle) || handle < 0) throw new RangeError("Invalid target HWND");
  const child = spawn(resolvePwshPath(), [
    "-NoProfile", "-NonInteractive", "-File", path.join(__dirname, "client-rect.ps1"),
    "-ParentId", String(process.pid), "-TargetHandle", String(handle),
  ], { windowsHide: true, stdio: ["ignore", "pipe", "ignore"] });
  const lines = createInterface({ input: child.stdout });
  lines.on("line", line => {
    const fields = line.split(",").map(Number);
    if (fields.length !== 5 || !fields.every(Number.isSafeInteger)) return onChange(null);
    const [hwnd, left, top, width, height] = fields;
    onChange({ hwnd, x: left, y: top, width, height });
  });
  child.once("error", onFailure);
  child.once("exit", () => {
    if (!child.killed) onFailure();
  });
  return () => {
    lines.close();
    child.kill();
  };
}

function mapOverlayBox(screen, bounds, clientRect, box) {
  const physical = mapClientNormBoxToVirtualDesktop(box, clientRect, 1);
  const point = index => {
    const dip = screen.screenToDipPoint({ x: Math.round(physical[index]), y: Math.round(physical[index + 1]) });
    return [dip.x - bounds.x, dip.y - bounds.y];
  };
  return [...point(0), ...point(2)];
}

module.exports = { watchClientRect, mapOverlayBox };
