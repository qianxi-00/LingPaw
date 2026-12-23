"use strict";

const fs = require("node:fs");
const path = require("node:path");

const ASSET_ROOTS = ["local", "bundled"].map(name => path.resolve(__dirname, "../../../pets", name));
const mimeTypes = new Map([
  [".gif", "image/gif"], [".png", "image/png"], [".webp", "image/webp"], [".json", "application/json"],
]);

function allowedExtension(filename) {
  const extension = path.extname(filename).toLowerCase();
  return mimeTypes.has(extension) && (extension !== ".json" || /^(openpet|pet)\.json$/i.test(path.basename(filename)));
}

function resolveSafeAssetPath(requestUrl, allowedRoots = ASSET_ROOTS) {
  const match = typeof requestUrl === "string" && /^lingpaw-asset:\/\/(local|bundled)\/([^?#]+)$/i.exec(requestUrl);
  if (!match) throw new Error("Invalid asset URL");
  const root = allowedRoots.find(directory => path.basename(directory).toLowerCase() === match[1].toLowerCase());
  const parts = match[2].split("/").map(decodeURIComponent);
  if (!root || parts.some(part => !part || /[\\/:%?*"<>|\x00-\x1f]/.test(part) || /[. ]$/.test(part) ||
      /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)/i.test(part)) || !allowedExtension(parts.at(-1))) {
    throw new Error("Forbidden asset path");
  }
  if (fs.lstatSync(root).isSymbolicLink()) throw new Error("Linked asset root");
  const realRoot = fs.realpathSync(root);
  const resolved = fs.realpathSync(path.join(realRoot, ...parts));
  const relative = path.relative(realRoot, resolved);
  if (!relative || path.isAbsolute(relative) || relative === ".." || relative.startsWith(".." + path.sep) ||
      !allowedExtension(resolved) || !fs.statSync(resolved).isFile()) {
    throw new Error("Asset outside allowed root or not an image/manifest");
  }
  return resolved;
}

function findOpenPetManifest(allowedRoots = ASSET_ROOTS) {
  for (const root of allowedRoots) {
    if (!fs.existsSync(root) || fs.lstatSync(root).isSymbolicLink()) continue;
    const base = "lingpaw-asset://" + path.basename(root) + "/";
    const folders = fs.readdirSync(root, { withFileTypes: true }).filter(item => item.isDirectory());
    for (const prefix of ["", ...folders.map(folder => encodeURIComponent(folder.name) + "/")]) {
      const url = base + prefix + "openpet.json";
      try {
        resolveSafeAssetPath(url, allowedRoots);
        return url;
      } catch {
        continue;
      }
    }
  }
  return null;
}

async function serveAsset(request, allowedRoots = ASSET_ROOTS) {
  if (request.method !== "GET") return new Response(null, { status: 405 });
  try {
    const filename = resolveSafeAssetPath(request.url, allowedRoots);
    const bytes = await fs.promises.readFile(filename);
    return new Response(bytes, { headers: {
      "Content-Type": mimeTypes.get(path.extname(filename).toLowerCase()),
      "X-Content-Type-Options": "nosniff",
      "Access-Control-Allow-Origin": "*",
    } });
  } catch {
    return new Response(null, { status: 404 });
  }
}

module.exports = { resolveSafeAssetPath, findOpenPetManifest, serveAsset };
