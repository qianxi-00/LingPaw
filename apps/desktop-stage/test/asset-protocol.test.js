"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const os = require("node:os");
const path = require("node:path");
const fs = require("node:fs");
const { resolveSafeAssetPath, findOpenPetManifest, serveAsset } = require("../src/asset-protocol");
const { gazeFrame, openPetAssets } = require("../src/openpet");

function fixture(context) {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "lingpaw-assets-"));
  const roots = ["local", "bundled"].map(directory => path.join(base, directory));
  const pack = path.join(roots[0], "灵爪 pet");
  fs.mkdirSync(pack, { recursive: true });
  fs.mkdirSync(roots[1]);
  fs.mkdirSync(path.join(base, "local-escape"));
  fs.writeFileSync(path.join(base, "local-escape", "secret.gif"), "not public");
  fs.writeFileSync(path.join(pack, "openpet.json"), "{}");
  fs.writeFileSync(path.join(pack, "idle.gif"), "GIF89a");
  fs.writeFileSync(path.join(roots[1], "icon.png"), "icon");
  fs.writeFileSync(path.join(roots[0], "data.json"), "{}");
  fs.writeFileSync(path.join(roots[0], "code.js"), "throw 1");
  context.after(() => fs.rmSync(base, { recursive: true, force: true }));
  return { base, roots, pack };
}

test("asset protocol resolves only canonical local/bundled files and safe manifest discovery", async context => {
  const { roots, pack } = fixture(context);
  const manifest = findOpenPetManifest(roots);
  assert.equal(manifest, "lingpaw-asset://local/" + encodeURIComponent("灵爪 pet") + "/openpet.json");
  const url = new URL("idle.gif", manifest).href;
  assert.equal(resolveSafeAssetPath(url, roots), fs.realpathSync(path.join(pack, "idle.gif")));
  assert.equal(resolveSafeAssetPath("lingpaw-asset://bundled/icon.png", roots), fs.realpathSync(path.join(roots[1], "icon.png")));
  const response = await serveAsset({ method: "GET", url }, roots);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "image/gif");
  assert.equal(response.headers.get("x-content-type-options"), "nosniff");
  assert.equal(await response.text(), "GIF89a");
  assert.equal((await serveAsset({ method: "POST", url }, roots)).status, 405);
  assert.equal((await serveAsset({ method: "GET", url: "lingpaw-asset://local/code.js" }, roots)).status, 404);
});

test("asset protocol rejects raw, encoded, mixed slash, device and absolute paths before lookup", context => {
  const { roots } = fixture(context);
  for (const tail of ["../local-escape/secret.gif", "%2e%2e/local-escape/secret.gif", "%2e./secret.gif",
    "..\\secret.gif", "..%5csecret.gif", "%252e%252e/secret.gif", "%2E%2E%2Fsecret.gif", "a/./a.gif",
    "/server/share/pet.gif", "C:/secret.gif", "c%3A/secret.gif", "%5C%5Cserver/share/pet.gif",
    "idle.gif%00.png", "a.gif:stream.png", "NUL.gif", "con.gif", "data.json", "code.js", "a.gif?x=1",
    "a.gif#name", "invalid%XX.gif", "pet.svg", "pet.html", "pet.zip", "", "folder/"]) {
    assert.throws(() => resolveSafeAssetPath("lingpaw-asset://local/" + tail, roots), undefined, tail);
  }
  for (const url of ["file:///C:/pet.gif", "https://local/pet.gif", "lingpaw-asset://other/name.gif",
    "lingpaw-asset://local@bundled/icon.png", "lingpaw-asset://bundled:80/icon.png"]) {
    assert.throws(() => resolveSafeAssetPath(url, roots));
  }
});

test("asset sandbox follows real paths, denying symlink/junction escape even into sibling prefix", context => {
  const { roots, base, pack } = fixture(context);
  const linkType = process.platform === "win32" ? "junction" : "dir";
  fs.symlinkSync(path.join(base, "local-escape"), path.join(roots[0], "outside"), linkType);
  fs.symlinkSync(pack, path.join(roots[0], "inside"), linkType);
  assert.throws(() => resolveSafeAssetPath("lingpaw-asset://local/outside/secret.gif", roots), /outside/);
  assert.equal(resolveSafeAssetPath("lingpaw-asset://local/inside/idle.gif", roots), fs.realpathSync(path.join(pack, "idle.gif")));
  if (process.platform === "win32") {
    assert.equal(resolveSafeAssetPath("lingpaw-asset://LOCAL/INSIDE/IDLE.GIF", roots).toLowerCase(),
      fs.realpathSync(path.join(pack, "idle.gif")).toLowerCase());
  }
});

test("OpenPet validates 11 GIF groups, restricts origins and selects 16 gaze sectors clockwise", () => {
  const manifest = "lingpaw-asset://local/pack/openpet.json";
  const gifs = Array.from({ length: 11 }, (_, index) => "cat/" + index + ".gif");
  assert.deepEqual(openPetAssets(manifest, { gifs }), gifs.map(name => "lingpaw-asset://local/pack/" + name));
  assert.throws(() => openPetAssets(manifest, { gifs: gifs.slice(0, 10) }));
  for (const bad of ["file:///pet.gif", "https://example.com/pet.gif", "../pet.gif", "/pet.gif", "%2e%2e/x.gif", "pet.png"]) {
    assert.throws(() => openPetAssets(manifest, { gifs: gifs.with(0, bad) }));
  }
  for (let index = 0; index < 16; index++) {
    const angle = index * Math.PI / 8;
    assert.deepEqual(gazeFrame(Math.cos(angle), Math.sin(angle)), { group: 9 + Math.floor(index / 8), frame: index % 8 });
  }
});
