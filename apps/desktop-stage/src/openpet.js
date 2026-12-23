"use strict";

function gazeFrame(deltaX, deltaY) {
  const sector = (Math.round(Math.atan2(deltaY, deltaX) * 8 / Math.PI) + 16) % 16;
  return { group: 9 + Math.floor(sector / 8), frame: sector % 8 };
}

function openPetAssets(manifestUrl, manifest) {
  const { gifs } = manifest;
  if (!Array.isArray(gifs) || gifs.length !== 11) throw new Error("Expected 11 OpenPet GIF groups");
  const directory = new URL(".", manifestUrl);
  if (directory.protocol !== "lingpaw-asset:") throw new Error("Invalid pet origin");
  return gifs.map(filename => {
    if (typeof filename !== "string" || !/\.gif$/i.test(filename) || /[%\\:?#]/.test(filename) ||
        filename.split("/").some(part => !part || part === "." || part === "..")) {
      throw new Error("Invalid GIF path");
    }
    return new URL(filename, directory).href;
  });
}

async function decodeGazeGroup(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error("Missing gaze group");
  const decoder = new ImageDecoder({ data: await response.arrayBuffer(), type: "image/gif" });
  try {
    await decoder.tracks.ready;
    if (decoder.tracks.selectedTrack.frameCount < 8) throw new Error("Missing gaze frames");
    const frames = [];
    for (let index = 0; index < 8; index++) {
      const { image } = await decoder.decode({ frameIndex: index });
      try {
        frames.push(await createImageBitmap(image, { resizeWidth: 192, resizeHeight: 208 }));
      } finally {
        image.close();
      }
    }
    return frames;
  } finally {
    decoder.close();
  }
}

async function loadOpenPet(manifestUrl, api) {
  if (!manifestUrl) return;
  const response = await fetch(manifestUrl);
  if (!response.ok) throw new Error("Missing OpenPet manifest");
  const assets = openPetAssets(manifestUrl, await response.json());
  const sprite = document.getElementById("pet-sprite");
  const canvas = document.getElementById("pet-gaze");
  const fallback = document.getElementById("pet-placeholder");
  const context = canvas.getContext("2d");
  let pose = 0;
  let gaze;
  function setPose(index) {
    pose = index;
    canvas.hidden = true;
    sprite.hidden = false;
    if (sprite.src !== assets[pose]) sprite.src = assets[pose];
  }
  sprite.onload = () => { fallback.hidden = true; };
  sprite.onerror = () => { sprite.hidden = true; fallback.hidden = false; };
  setPose(0);
  api.onState(state => setPose(state.is_stopped ? 4 : state.active_batch ? 1 : state.thought_pill ? 2 : 0));
  api.onVoice(state => setPose(({ listening: 5, speaking: 3, thinking: 2, error: 8 })[state] ?? 0));
  api.onProgress(progress => setPose(({ running: 1, pending: 6, completed: 7, failed: 8 })[progress.status] ?? 0));
  if (typeof ImageDecoder === "undefined") return;
  gaze = await Promise.all(assets.slice(9).map(decodeGazeGroup));
  api.onCursor(({ x: cursorX, y: cursorY }) => {
    if (pose !== 0) return;
    const rect = canvas.parentElement.getBoundingClientRect();
    const { group, frame } = gazeFrame(cursorX - rect.left - rect.width / 2, cursorY - rect.top - rect.height / 2);
    sprite.hidden = true;
    canvas.hidden = false;
    context.clearRect(0, 0, canvas.width, canvas.height);
    context.drawImage(gaze[group - 9][frame], 0, 0);
  });
}

if (typeof module !== "undefined") module.exports = { gazeFrame, openPetAssets };
