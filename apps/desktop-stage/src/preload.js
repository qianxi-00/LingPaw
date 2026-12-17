"use strict";

const { contextBridge, ipcRenderer } = require("electron");

function subscribe(channel, callback) {
  if (typeof callback !== "function") {
    throw new TypeError("callback must be a function");
  }
  const listener = (_event, payload) => {
    callback(payload);
  };
  ipcRenderer.on(channel, listener);
  return () => {
    ipcRenderer.removeListener(channel, listener);
  };
}

const stageApi = Object.freeze({
  onState(callback) {
    return subscribe("lingpaw:state", callback);
  },
  onAlert(callback) {
    return subscribe("lingpaw:alert", callback);
  },
  onAction(callback) {
    return subscribe("lingpaw:action", callback);
  },
  grantSingleMatch(label = "jcc_standard") {
    return ipcRenderer.invoke("lingpaw:grant-single-match", label);
  },
  emergencyStop(reason = "stage_ui_stop") {
    return ipcRenderer.invoke("lingpaw:emergency-stop", reason);
  },
  resumeFromPause(note = "") {
    return ipcRenderer.invoke("lingpaw:resume-from-pause", note);
  },
});

contextBridge.exposeInMainWorld("lingpawStage", stageApi);
