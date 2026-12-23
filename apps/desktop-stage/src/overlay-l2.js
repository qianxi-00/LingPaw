"use strict";

function isNormalizedBox(box) {
  return Array.isArray(box) && box.length === 4 && Array.from(box).every(Number.isFinite) &&
    box[0] >= 0 && box[0] < box[2] && box[2] <= 1000 &&
    box[1] >= 0 && box[1] < box[3] && box[3] <= 1000;
}

function mapClientNormBoxToVirtualDesktop(normBox0to1000, clientRectPhys, displayScaleFactor) {
  const { x, y, width, height, physicalOrigin = { x: 0, y: 0 }, dipOrigin = { x: 0, y: 0 } } = clientRectPhys;
  if (!isNormalizedBox(normBox0to1000) || ![x, y, width, height, displayScaleFactor,
    physicalOrigin.x, physicalOrigin.y, dipOrigin.x, dipOrigin.y].every(Number.isFinite) ||
    width <= 0 || height <= 0 || displayScaleFactor <= 0) {
    throw new RangeError("Invalid ClientRect, DPI or normalized box");
  }
  return normBox0to1000.map((value, index) => {
    const vertical = index % 2 === 1;
    const axis = vertical ? "y" : "x";
    const physical = (vertical ? y : x) + value * (vertical ? height : width) / 1000;
    return dipOrigin[axis] + (physical - physicalOrigin[axis]) / displayScaleFactor;
  });
}

function virtualDesktopBounds(displays) {
  const left = Math.min(...displays.map(display => display.bounds.x));
  const top = Math.min(...displays.map(display => display.bounds.y));
  const right = Math.max(...displays.map(({ bounds }) => bounds.x + bounds.width));
  const bottom = Math.max(...displays.map(({ bounds }) => bounds.y + bounds.height));
  return { x: left, y: top, width: right - left, height: bottom - top };
}

class OverlayScene {
  constructor() {
    this.items = new Map();
  }

  draw(primitive, now = performance.now()) {
    const { overlay_id, ttl_ms = 2000 } = primitive;
    if (!Number.isFinite(ttl_ms) || ttl_ms <= 0) return this.clear(overlay_id);
    this.items.set(overlay_id, { ...primitive, expires: now + ttl_ms });
  }

  clear(overlayId) {
    if (overlayId === null) this.items.clear();
    else this.items.delete(overlayId);
  }

  prune(now = performance.now()) {
    let nextExpiry = Infinity;
    for (const [id, item] of this.items) {
      if (item.expires <= now) this.items.delete(id);
      else nextExpiry = Math.min(nextExpiry, item.expires);
    }
    return nextExpiry;
  }
}

if (typeof module !== "undefined") {
  module.exports = { isNormalizedBox, mapClientNormBoxToVirtualDesktop, virtualDesktopBounds, OverlayScene };
}
