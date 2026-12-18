"""v2 annotated grid overlay and lightweight local visual feature detectors (R-V2-03/04/06)."""

from __future__ import annotations

from typing import Final

import cv2
import numpy as np

from lingpaw.perception.change_gate import roi_mae_diff
from lingpaw.perception.models import NormalizedBox, SlotMap

_GRID_ALPHA: Final[float] = 0.16
_DOT_ALPHA: Final[float] = 0.50
_DEFAULT_HUD_TOP: Final[NormalizedBox] = NormalizedBox(x1=0.25, y1=0.0, x2=0.75, y2=0.10)
_DEFAULT_MODAL_CENTER: Final[NormalizedBox] = NormalizedBox(x1=0.12, y1=0.18, x2=0.88, y2=0.88)
_DEFAULT_MODAL_WING_LEFT: Final[NormalizedBox] = NormalizedBox(x1=0.01, y1=0.64, x2=0.14, y2=0.76)
_DEFAULT_MODAL_WING_RIGHT: Final[NormalizedBox] = NormalizedBox(x1=0.86, y1=0.64, x2=0.99, y2=0.76)


def _ensure_bgr(frame: np.ndarray) -> np.ndarray:
    """Validate and return a 3-channel BGR view/copy without mutating the input."""
    if frame.size == 0 or frame.ndim not in (2, 3):
        raise ValueError(f"Expected non-empty 2D/3D image array, got shape={frame.shape}")
    if frame.ndim == 2:
        return cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    channels = frame.shape[2]
    if channels == 3:
        return frame
    if channels == 4:
        return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
    raise ValueError(f"Unsupported channel count: {channels}")


def _draw_outlined_text(
    canvas: np.ndarray,
    text: str,
    org: tuple[int, int],
    *,
    scale: float = 0.36,
    color: tuple[int, int, int] = (245, 245, 245),
) -> None:
    """Draw crisp small text with a 1px dark halo for legibility on bright/dark backgrounds."""
    cv2.putText(
        canvas,
        text,
        org,
        cv2.FONT_HERSHEY_SIMPLEX,
        scale,
        (10, 10, 10),
        2,
        cv2.LINE_AA,
    )
    cv2.putText(
        canvas,
        text,
        org,
        cv2.FONT_HERSHEY_SIMPLEX,
        scale,
        color,
        1,
        cv2.LINE_AA,
    )


def render_annotated_frame(
    bgr_frame: np.ndarray,
    slot_map: SlotMap,
    *,
    target_width: int = 1280,
    draw_board_dots: bool = True,
) -> np.ndarray:
    """Proportionally resize (zero letterbox) and overlay `0..1000` ticks + calibrated base dots.

    Produces an in-memory annotated copy without mutating ``bgr_frame``:
    - ``1920x1092 -> 1280x728`` and ``1920x1080 -> 1280x720`` (exact aspect ratio).
    - Subtle ``alpha=0.16`` reference grid lines at ``100..900`` + crisp ``0..1000`` edge ticks.
    - When ``draw_board_dots=True``, overlays translucent calibrated ``4x7`` hex board base dots
      and ``B0..B8`` bench base dots so smooth S19 floors have unambiguous lower-body anchors.
    """
    if target_width < 1:
        raise ValueError(f"target_width must be >= 1, got {target_width}")

    src = _ensure_bgr(bgr_frame)
    src_h, src_w = src.shape[:2]
    if src_w != target_width:
        scale = target_width / float(src_w)
        new_h = max(1, round(src_h * scale))
        interp = cv2.INTER_AREA if target_width < src_w else cv2.INTER_LINEAR
        canvas = cv2.resize(src, (target_width, new_h), interpolation=interp)
    else:
        canvas = src.copy()

    h, w = canvas.shape[:2]

    # 1. Subtle alpha=0.16 reference grid lines at 100..900.
    grid_overlay = canvas.copy()
    grid_color = (220, 235, 245)
    for tick in range(100, 1000, 100):
        x = min(w - 1, max(0, round((tick / 1000.0) * w)))
        y = min(h - 1, max(0, round((tick / 1000.0) * h)))
        cv2.line(grid_overlay, (x, 0), (x, h - 1), grid_color, 1, cv2.LINE_AA)
        cv2.line(grid_overlay, (0, y), (w - 1, y), grid_color, 1, cv2.LINE_AA)
    cv2.addWeighted(grid_overlay, _GRID_ALPHA, canvas, 1.0 - _GRID_ALPHA, 0.0, dst=canvas)

    # 2. Translucent calibrated 4x7 board base dots and B0..B8 bench base dots.
    if draw_board_dots:
        dot_overlay = canvas.copy()
        board_radius = max(3, round(w * 0.0042))
        bench_radius = max(3, round(w * 0.0045))

        for row_idx, row in enumerate(slot_map.board_grid):
            for col_idx, pt in enumerate(row):
                px, py = pt.to_pixels(w, h)
                cv2.circle(dot_overlay, (px, py), board_radius + 1, (15, 20, 25), -1, cv2.LINE_AA)
                cv2.circle(dot_overlay, (px, py), board_radius, (55, 225, 255), -1, cv2.LINE_AA)
                if col_idx in (0, 6) or (row_idx in (0, 3) and col_idx == 3):
                    _draw_outlined_text(
                        dot_overlay,
                        f"R{row_idx}C{col_idx}",
                        (min(w - 30, px + board_radius + 2), max(10, py + 3)),
                        scale=0.28,
                        color=(180, 245, 255),
                    )

        for idx, pt in enumerate(slot_map.bench_slots):
            px, py = pt.to_pixels(w, h)
            cv2.circle(dot_overlay, (px, py), bench_radius + 1, (15, 20, 25), -1, cv2.LINE_AA)
            cv2.circle(dot_overlay, (px, py), bench_radius, (110, 255, 150), -1, cv2.LINE_AA)
            _draw_outlined_text(
                dot_overlay,
                f"B{idx}",
                (max(2, px - 8), min(h - 4, py + bench_radius + 11)),
                scale=0.30,
                color=(150, 255, 180),
            )

        cv2.addWeighted(dot_overlay, _DOT_ALPHA, canvas, 1.0 - _DOT_ALPHA, 0.0, dst=canvas)

    # 3. Crisp 0, 100, ..., 1000 ruler ticks on all four edges.
    tick_len = max(5, round(min(w, h) * 0.011))
    tick_color = (245, 245, 245)
    for tick in range(0, 1001, 100):
        x = min(w - 1, max(0, round((tick / 1000.0) * (w - 1))))
        y = min(h - 1, max(0, round((tick / 1000.0) * (h - 1))))

        # Top & bottom x-axis ticks
        cv2.line(canvas, (x, 0), (x, tick_len), (10, 10, 10), 3)
        cv2.line(canvas, (x, 0), (x, tick_len), tick_color, 1)
        cv2.line(canvas, (x, h - 1), (x, max(0, h - 1 - tick_len)), (10, 10, 10), 3)
        cv2.line(canvas, (x, h - 1), (x, max(0, h - 1 - tick_len)), tick_color, 1)

        # Left & right y-axis ticks
        cv2.line(canvas, (0, y), (tick_len, y), (10, 10, 10), 3)
        cv2.line(canvas, (0, y), (tick_len, y), tick_color, 1)
        cv2.line(canvas, (w - 1, y), (max(0, w - 1 - tick_len), y), (10, 10, 10), 3)
        cv2.line(canvas, (w - 1, y), (max(0, w - 1 - tick_len), y), tick_color, 1)

        label = str(tick)
        tx = min(w - 28, max(3, x - (12 if tick > 0 else 0)))
        _draw_outlined_text(canvas, label, (tx, min(h - 4, tick_len + 11)), scale=0.34)
        if tick > 0:
            ty = min(h - 4, max(14, y + 4))
            _draw_outlined_text(canvas, label, (tick_len + 3, ty), scale=0.34)

    return canvas


def shop_slot_cost_bar_roi(slot_idx: int, slot_map: SlotMap) -> NormalizedBox:
    """Return the normalized ROI covering the bottom colored cost bar of shop slot `slot_idx`."""
    if not 0 <= slot_idx < len(slot_map.shop_slots):
        raise ValueError(f"shop slot_idx out of range: {slot_idx}")
    center = slot_map.shop_slots[slot_idx]
    half_w = 0.044
    x1 = max(0.0, center.nx - half_w)
    x2 = min(1.0, center.nx + half_w)
    y1 = min(0.985, max(0.0, center.ny + 0.015))
    y2 = min(1.0, max(y1 + 0.01, center.ny + 0.075))
    return NormalizedBox(x1=x1, y1=y1, x2=x2, y2=y2)


def _crop_box(frame: np.ndarray, box: NormalizedBox) -> np.ndarray:
    h, w = frame.shape[:2]
    x1 = min(w - 1, max(0, round(box.x1 * w)))
    x2 = min(w, max(x1 + 1, round(box.x2 * w)))
    y1 = min(h - 1, max(0, round(box.y1 * h)))
    y2 = min(h, max(y1 + 1, round(box.y2 * h)))
    return frame[y1:y2, x1:x2]


def shop_card_cost_features(
    bgr_frame: np.ndarray,
    slot_idx: int,
    slot_map: SlotMap,
) -> tuple[float, float]:
    """Compute `(mean_hsv_saturation, edge_density)` in the bottom cost bar of `slot_idx`.

    Both metrics are normalized to `[0.0, 1.0]`. Relative drops in color saturation and
    Canny edge density are robust against S19 stage lighting strobes compared to raw pixel MAE.
    """
    bgr = _ensure_bgr(bgr_frame)
    roi = shop_slot_cost_bar_roi(slot_idx, slot_map)
    crop = _crop_box(bgr, roi)

    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    mean_sat = float(hsv[:, :, 1].mean()) / 255.0

    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 50, 150)
    edge_density = float((edges > 0).mean())
    return (mean_sat, edge_density)


def detect_shop_slot_emptied(
    before_bgr: np.ndarray,
    after_bgr: np.ndarray,
    slot_idx: int,
    slot_map: SlotMap,
    *,
    sat_drop_ratio: float = 0.25,
    edge_drop_ratio: float = 0.30,
    min_before_sat: float = 0.12,
    min_before_edge: float = 0.02,
) -> bool:
    """Return True iff shop slot `slot_idx` transitioned from a populated card to an empty slot.

    Triggers when the bottom cost bar shows a relative HSV saturation drop ``>= 25%`` and/or
    Canny edge density drop ``>= 30%`` (immune to uniform S19 stage lighting strobe).
    """
    sat_before, edge_before = shop_card_cost_features(before_bgr, slot_idx, slot_map)
    sat_after, edge_after = shop_card_cost_features(after_bgr, slot_idx, slot_map)

    sat_dropped = (
        sat_before >= min_before_sat
        and ((sat_before - sat_after) / sat_before) >= sat_drop_ratio
    )
    edge_dropped = (
        edge_before >= min_before_edge
        and ((edge_before - edge_after) / edge_before) >= edge_drop_ratio
    )
    return sat_dropped or edge_dropped


def detect_stage_or_modal_shift(
    ref_bgr: np.ndarray,
    live_bgr: np.ndarray,
    slot_map: SlotMap,
    *,
    hud_mae_threshold: float = 18.0,
    modal_mae_threshold: float = 22.0,
    wing_mae_threshold: float = 8.0,
    extreme_modal_mae_threshold: float = 48.0,
) -> str | None:
    """Lightweight local pre-dispatch check for stage transition or sudden modal overlay.

    Compares ``hud_top`` (stage/timer strip), ``modal_center``, and peripheral left/right wing
    bands between the batch reference frame and live IPC frame, returning ``"hud_stage_shift"``,
    ``"modal_popup_shift"``, or ``None``. Requiring side-wing dimming (or extreme full-center
    delta) prevents in-board hex highlights / star-up glow from falsely aborting a batch.
    """
    hud_box = slot_map.rois.get("hud_top", _DEFAULT_HUD_TOP)
    modal_box = slot_map.rois.get("modal_center", _DEFAULT_MODAL_CENTER)

    hud_mae = roi_mae_diff(ref_bgr, live_bgr, hud_box)
    modal_mae = roi_mae_diff(ref_bgr, live_bgr, modal_box)
    wing_mae = 0.5 * (
        roi_mae_diff(ref_bgr, live_bgr, _DEFAULT_MODAL_WING_LEFT)
        + roi_mae_diff(ref_bgr, live_bgr, _DEFAULT_MODAL_WING_RIGHT)
    )

    hud_shifted = hud_mae >= hud_mae_threshold
    modal_shifted = (
        modal_mae >= modal_mae_threshold and wing_mae >= wing_mae_threshold
    ) or (modal_mae >= extreme_modal_mae_threshold)

    if modal_shifted and hud_shifted:
        return "modal_popup_shift" if modal_mae >= hud_mae else "hud_stage_shift"
    if modal_shifted:
        return "modal_popup_shift"
    if hud_shifted:
        return "hud_stage_shift"
    return None


__all__ = [
    "detect_shop_slot_emptied",
    "detect_stage_or_modal_shift",
    "render_annotated_frame",
    "shop_card_cost_features",
    "shop_slot_cost_bar_roi",
]
