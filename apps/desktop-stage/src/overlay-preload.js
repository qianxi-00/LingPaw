"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("lingpawOverlay", {
  onScene(callback) {
    ipcRenderer.on("lingpaw:overlay", (_event, items) => callback(items));
  },
});
