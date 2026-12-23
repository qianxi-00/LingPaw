"use strict";

const { contextBridge, ipcRenderer } = require("electron");

function subscribe(channel) {
  return callback => {
    if (typeof callback !== "function") throw new TypeError("callback must be a function");
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("lingpaw:" + channel, listener);
    return () => ipcRenderer.removeListener("lingpaw:" + channel, listener);
  };
}

contextBridge.exposeInMainWorld("lingpawStage", Object.freeze({
  onState: subscribe("state"), onAlert: subscribe("alert"), onAction: subscribe("action"),
  onProgress: subscribe("progress"), onConfirm: subscribe("confirm"), onVoice: subscribe("voice"),
  onDownlink: subscribe("downlink"), onFlush: subscribe("flush"),
  onManifest: subscribe("manifest"), onCursor: subscribe("cursor"),
  grantSingleMatch: () => ipcRenderer.invoke("lingpaw:grant-single-match"),
  emergencyStop: () => ipcRenderer.invoke("lingpaw:emergency-stop"),
  resumeFromPause: () => ipcRenderer.invoke("lingpaw:resume-from-pause"),
  setLevel: level => ipcRenderer.invoke("lingpaw:level", level),
  sendText: text => ipcRenderer.invoke("lingpaw:text", text),
  setVoice: enabled => ipcRenderer.invoke("lingpaw:voice", enabled),
  uplink: bytes => ipcRenderer.send("lingpaw:uplink", bytes),
}));

function decide(event, approved, source) {
  const dialog = document.getElementById("preview");
  if (!event.isTrusted || !dialog?.open || !dialog.dataset.confirmId || !document.hasFocus()) return;
  event.preventDefault();
  ipcRenderer.invoke("lingpaw:confirm", dialog.dataset.confirmId, approved, source);
}

window.addEventListener("click", event => {
  if (event.button !== 0 || event.detail === 0) return;
  if (event.target.id === "allow" || event.target.id === "deny") {
    decide(event, event.target.id === "allow", "ui_click");
  }
}, true);

window.addEventListener("keydown", event => {
  if (!event.ctrlKey || event.altKey || event.shiftKey || event.metaKey || event.isComposing || event.repeat) return;
  if (event.code === "Enter" || event.code === "Backspace") {
    decide(event, event.code === "Enter", "physical_key");
  }
}, true);
