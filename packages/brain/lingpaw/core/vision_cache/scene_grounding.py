"""Universal millisecond-scale visual grounding (2D lattice, strips, controls, local OCR).

Core invariants:
- Strictly generic visual primitives (zero domain- or application-specific logic or vocabulary).
- Pure OpenCV structural detectors (grid lattice, overlapping item strips, interactive controls)
  with optional lazy Apache-2.0 RapidOCR bridge that gracefully degrades to pure OpenCV.
- Immutable normalized ``0..1000`` perception packet suitable for LLM prompts, local diffing,
  and deterministic sandbox analysis.
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, cast

import cv2
import numpy as np
from numpy.typing import NDArray

logger = logging.getLogger(__name__)

MarkKind = Literal["button", "strip_item", "text_anchor", "grid_cell"]
OcrMode = Literal["full", "roi"]

_GRID_COORD_RE: Final[re.Pattern[str]] = re.compile(r"^\s*([A-Za-z])(\d{1,2})\s*$")
_MULTI_SLICE_UNIT_RE: Final[re.Pattern[str]] = re.compile(
    r"10|[A-Za-z]|\d|[\u4e00-\u9fff]"
)

_DEAD_ZONE_BGR: Final[tuple[int, int, int]] = (24, 24, 24)
_TICK_BGR: Final[tuple[int, int, int]] = (0, 230, 255)
_OUTLINE_BGR: Final[tuple[int, int, int]] = (16, 16, 16)
_BUTTON_BGR: Final[tuple[int, int, int]] = (0, 215, 255)
_ACTION_BUTTON_BGR: Final[tuple[int, int, int]] = (255, 210, 40)
_STRIP_BGR: Final[tuple[int, int, int]] = (235, 195, 70)
_RAISED_BGR: Final[tuple[int, int, int]] = (50, 235, 70)
_GRID_BORDER_BGR: Final[tuple[int, int, int]] = (0, 225, 255)
_CLUSTER_A_BGR: Final[tuple[int, int, int]] = (255, 120, 40)
_CLUSTER_B_BGR: Final[tuple[int, int, int]] = (80, 240, 255)


def _clamp_norm(value: int) -> int:
    return max(0, min(1000, value))


def _to_bgr(frame: NDArray[np.uint8]) -> NDArray[np.uint8]:
    if frame.size == 0 or frame.dtype != np.uint8:
        raise ValueError("Expected a nonempty uint8 image frame")
    if frame.ndim == 2:
        return np.asarray(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR), dtype=np.uint8)
    if frame.ndim == 3 and frame.shape[2] == 3:
        return frame
    if frame.ndim == 3 and frame.shape[2] == 4:
        return np.asarray(cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR), dtype=np.uint8)
    raise ValueError("Expected gray, BGR, or BGRA uint8 image frame")


def compute_scene_hash(frame_bgr: NDArray[np.uint8]) -> str:
    """Compute a fast, deterministic 24-hex-char perceptual hash over intensity + edges."""
    bgr = _to_bgr(frame_bgr)
    small_bgr = cv2.resize(bgr, (32, 18), interpolation=cv2.INTER_AREA)
    thumb = np.asarray(cv2.cvtColor(small_bgr, cv2.COLOR_BGR2GRAY), dtype=np.uint8)
    edges = np.asarray(cv2.convertScaleAbs(cv2.Laplacian(thumb, cv2.CV_16S)), dtype=np.uint8)
    payload = bytes((thumb >> 4).tobytes()) + bytes((edges >> 5).tobytes())
    return hashlib.blake2b(payload, digest_size=12).hexdigest()


def grid_coord_name(col_idx: int, row_idx: int) -> str:
    """Format 0-based (col, row) indices into canonical A1..Z99 notation."""
    if not (0 <= col_idx < 26 and 0 <= row_idx < 99):
        raise ValueError(f"Grid index out of A1..Z99 bounds: ({col_idx}, {row_idx})")
    return f"{chr(ord('A') + col_idx)}{row_idx + 1}"


@dataclass(frozen=True, slots=True)
class VisualMark:
    """A single grounded visual target in normalized 0..1000 coordinates."""

    mark_id: str
    kind: MarkKind
    center_norm: tuple[int, int]
    bbox_norm: tuple[int, int, int, int]
    label: str = ""
    raised: bool = False
    strip_index: int | None = None
    confidence: float = 1.0
    action_bar: bool = False


@dataclass(frozen=True, slots=True)
class DetectedGrid:
    """Detected regular 2D lattice (uniform or split-half) with sub-pixel intersections."""

    cols: int
    rows: int
    col_centers_norm: tuple[int, ...]
    row_centers_norm: tuple[int, ...]
    cells: dict[str, dict[str, Any]]
    bbox_norm: tuple[int, int, int, int]

    def resolve(self, coord: str) -> tuple[int, int] | None:
        """Resolve an A1..Z99 coordinate string into a normalized (x, y) intersection."""
        match = _GRID_COORD_RE.match(coord)
        if match is None:
            return None
        col_idx = ord(match.group(1).upper()) - ord("A")
        row_num = int(match.group(2))
        row_idx = row_num - 1
        if 0 <= col_idx < len(self.col_centers_norm) and 0 <= row_idx < len(self.row_centers_norm):
            return (self.col_centers_norm[col_idx], self.row_centers_norm[row_idx])
        return None


@dataclass(frozen=True, slots=True)
class ScenePerceptionPacket:
    """Unified visual grounding snapshot for prompt injection, local diff, and compute sandbox."""

    scene_hash: str
    width: int
    height: int
    marks: dict[str, VisualMark]
    grid: DetectedGrid | None
    ocr_tokens: tuple[dict[str, Any], ...]
    cv_ms: float
    ocr_ms: float

    @property
    def buttons(self) -> tuple[VisualMark, ...]:
        return tuple(m for m in self.marks.values() if m.kind == "button")

    @property
    def action_bar_buttons(self) -> tuple[VisualMark, ...]:
        return tuple(m for m in self.marks.values() if m.kind == "button" and m.action_bar)

    @property
    def strip_items(self) -> tuple[VisualMark, ...]:
        items = [m for m in self.marks.values() if m.kind == "strip_item"]
        items.sort(key=lambda m: m.strip_index if m.strip_index is not None else 0)
        return tuple(items)

    @property
    def text_anchors(self) -> tuple[VisualMark, ...]:
        return tuple(m for m in self.marks.values() if m.kind == "text_anchor")

    def control_signature(self) -> frozenset[str]:
        """Return a quantized, jitter-resistant signature of detected action-bar controls."""
        return _control_signature_from_marks(self.action_bar_buttons)

    def resolve_target(
        self,
        *,
        mark: str | None = None,
        grid: str | None = None,
    ) -> tuple[int, int] | None:
        """Resolve a symbolic mark ID (e.g. 'B1', 'S4', 'T2') or grid coord (e.g. 'H8')."""
        if mark is not None:
            key = mark.strip().upper()
            found = self.marks.get(key)
            if found is not None:
                return found.center_norm
        if grid is not None and self.grid is not None:
            return self.grid.resolve(grid)
        return None

    def diff_against(self, prev: ScenePerceptionPacket | None) -> str:
        """Compute a concise semantic diff against the previous perception packet."""
        if prev is None:
            return "Initial grounded frame."
        if prev.scene_hash == self.scene_hash:
            return "Scene unchanged (identical scene_hash)."

        parts: list[str] = []

        # 1. Button changes
        prev_btns = {
            (b.label or f"@{b.center_norm[0] // 40},{b.center_norm[1] // 40}")
            for b in prev.buttons
        }
        curr_btns = {
            (b.label or f"@{b.center_norm[0] // 40},{b.center_norm[1] // 40}")
            for b in self.buttons
        }
        added_btns = sorted(curr_btns - prev_btns)
        removed_btns = sorted(prev_btns - curr_btns)
        if added_btns or removed_btns:
            seg = []
            if added_btns:
                seg.append("+" + ",".join(added_btns[:6]))
            if removed_btns:
                seg.append("-" + ",".join(removed_btns[:6]))
            parts.append("buttons(" + " ".join(seg) + ")")

        # 2. Strip count and raised-item changes
        prev_strip = prev.strip_items
        curr_strip = self.strip_items
        prev_raised = [m.mark_id for m in prev_strip if m.raised]
        curr_raised = [m.mark_id for m in curr_strip if m.raised]
        if len(prev_strip) != len(curr_strip) or prev_raised != curr_raised:
            s_desc = f"strip({len(prev_strip)}->{len(curr_strip)}"
            if prev_raised != curr_raised:
                s_desc += f" raised={curr_raised}"
            s_desc += ")"
            parts.append(s_desc)

        # 3. Grid cell deltas
        prev_cells = prev.grid.cells if prev.grid is not None else {}
        curr_cells = self.grid.cells if self.grid is not None else {}
        if prev_cells != curr_cells:
            added_c = [
                f"+{k}({curr_cells[k].get('label') or curr_cells[k].get('state', '')})"
                for k in sorted(curr_cells)
                if k not in prev_cells
            ]
            removed_c = [f"-{k}" for k in sorted(prev_cells) if k not in curr_cells]
            changed_c = [
                f"~{k}({curr_cells[k].get('label') or curr_cells[k].get('state', '')})"
                for k in sorted(curr_cells)
                if k in prev_cells
                and (
                    curr_cells[k].get("state") != prev_cells[k].get("state")
                    or curr_cells[k].get("label") != prev_cells[k].get("label")
                )
            ]
            grid_changes = (added_c + changed_c + removed_c)[:8]
            if grid_changes:
                parts.append("grid(" + " ".join(grid_changes) + ")")

        # 4. Prominent text anchor deltas
        prev_texts = {t.label for t in prev.text_anchors if t.label}
        curr_texts = {t.label for t in self.text_anchors if t.label}
        new_texts = sorted(curr_texts - prev_texts)
        gone_texts = sorted(prev_texts - curr_texts)
        if new_texts or gone_texts:
            t_seg: list[str] = []
            if new_texts:
                t_seg.append("+" + ",".join(repr(x[:24]) for x in new_texts[:5]))
            if gone_texts:
                t_seg.append("-" + ",".join(repr(x[:24]) for x in gone_texts[:4]))
            parts.append("text(" + " ".join(t_seg) + ")")

        if not parts:
            return "Visual pixels changed; structural marks unchanged."
        summary = "; ".join(parts)
        return summary if len(summary) <= 500 else summary[:497] + "..."

    def to_compact_prompt_text(self, *, max_chars: int = 2400) -> str:
        """Render a compact, token-efficient symbolic grounding block for VLM prompts."""
        if max_chars <= 0:
            return ""
        lines: list[str] = [
            f"[SCENE_GROUNDING] {self.width}x{self.height} hash={self.scene_hash[:12]} "
            f"cv={self.cv_ms:.1f}ms ocr={self.ocr_ms:.1f}ms"
        ]

        btns = sorted(
            self.buttons,
            key=lambda b: (not b.action_bar, b.center_norm[1] // 60, b.center_norm[0]),
        )
        if btns:
            btn_parts = []
            for b in btns:
                tag = "*" if b.action_bar else ""
                lbl = f'"{b.label}" ' if b.label else ""
                btn_parts.append(f"{b.mark_id}{tag}({lbl}@{b.center_norm[0]},{b.center_norm[1]})")
            lines.append("Buttons (*=action_bar): " + " ".join(btn_parts))

        strip = self.strip_items
        if strip:
            raised_ids = [m.mark_id for m in strip if m.raised]
            header = f"Strip ({len(strip)} items"
            if raised_ids:
                header += f", raised={','.join(raised_ids)}"
            header += "): "
            item_parts = []
            for m in strip:
                lbl = f'"{m.label}" ' if m.label else ""
                r_flag = " RAISED" if m.raised else ""
                item_parts.append(
                    f"{m.mark_id}({lbl}@{m.center_norm[0]},{m.center_norm[1]}{r_flag})"
                )
            lines.append(header + " ".join(item_parts))

        if self.grid is not None:
            g = self.grid
            last_col = chr(ord("A") + min(25, g.cols - 1))
            cell_strs: list[str] = []
            for coord in sorted(g.cells):
                info = g.cells[coord]
                st = str(info.get("state", ""))
                lbl = str(info.get("label", ""))
                desc = f"{st}:{lbl}" if lbl and st else (lbl or st or "occ")
                cell_strs.append(f"{coord}={desc}")
            occ_body = " ".join(cell_strs[:60]) if cell_strs else "none"
            if len(cell_strs) > 60:
                occ_body += f" (+{len(cell_strs) - 60} more)"
            lines.append(
                f"Grid {g.cols}x{g.rows} (A..{last_col}, 1..{g.rows}) "
                f"occupied={len(g.cells)}: {occ_body}"
            )

        anchors = self.text_anchors
        if anchors:
            t_parts = [
                f'{t.mark_id}("{t.label}" @{t.center_norm[0]},{t.center_norm[1]})'
                for t in anchors[:28]
                if t.label
            ]
            if t_parts:
                lines.append("Text: " + " ".join(t_parts))

        text = "\n".join(lines)
        if len(text) > max_chars:
            return text[: max(0, max_chars - 3)] + "..."
        return text

    def to_sandbox_dict(self) -> dict[str, Any]:
        """Return a pure JSON-serializable dict representation for the compute sandbox."""
        buttons_list = [
            {
                "id": m.mark_id,
                "label": m.label,
                "x": m.center_norm[0],
                "y": m.center_norm[1],
                "bbox": list(m.bbox_norm),
                "action_bar": m.action_bar,
                "confidence": round(m.confidence, 3),
            }
            for m in self.buttons
        ]
        strip_list = [
            {
                "id": m.mark_id,
                "index": m.strip_index,
                "label": m.label,
                "x": m.center_norm[0],
                "y": m.center_norm[1],
                "bbox": list(m.bbox_norm),
                "raised": m.raised,
                "confidence": round(m.confidence, 3),
            }
            for m in self.strip_items
        ]
        text_list = [
            {
                "id": m.mark_id,
                "label": m.label,
                "x": m.center_norm[0],
                "y": m.center_norm[1],
                "bbox": list(m.bbox_norm),
                "confidence": round(m.confidence, 3),
            }
            for m in self.text_anchors
        ]
        marks_dict = {
            k: {
                "kind": m.kind,
                "label": m.label,
                "x": m.center_norm[0],
                "y": m.center_norm[1],
                "bbox": list(m.bbox_norm),
                "raised": m.raised,
                "strip_index": m.strip_index,
                "action_bar": m.action_bar,
                "confidence": round(m.confidence, 3),
            }
            for k, m in self.marks.items()
        }
        grid_dict: dict[str, Any] | None = None
        if self.grid is not None:
            grid_dict = {
                "cols": self.grid.cols,
                "rows": self.grid.rows,
                "col_centers_norm": list(self.grid.col_centers_norm),
                "row_centers_norm": list(self.grid.row_centers_norm),
                "bbox": list(self.grid.bbox_norm),
                "cells": {
                    coord: {
                        "state": str(info.get("state", "")),
                        "label": str(info.get("label", "")),
                        "xy": list(info.get("xy", [])),
                    }
                    for coord, info in self.grid.cells.items()
                },
            }
        return {
            "scene_hash": self.scene_hash,
            "width": self.width,
            "height": self.height,
            "cv_ms": round(self.cv_ms, 2),
            "ocr_ms": round(self.ocr_ms, 2),
            "buttons": buttons_list,
            "strip": strip_list,
            "text": text_list,
            "marks": marks_dict,
            "grid": grid_dict,
            "ocr_tokens": [dict(tok) for tok in self.ocr_tokens],
        }


def _control_signature_from_marks(marks: Sequence[VisualMark]) -> frozenset[str]:
    return frozenset(
        f"btn:{m.center_norm[0] // 40},{m.center_norm[1] // 40}"
        for m in marks
        if m.kind == "button" and m.action_bar
    )


# ---------------------------------------------------------------------------
# 1. GridLatticeDetector (OpenCV Sobel/projection periodicity + HSV clustering)
# ---------------------------------------------------------------------------


def _smooth_1d(arr: NDArray[np.float32]) -> NDArray[np.float32]:
    if arr.size < 3:
        return arr.copy()
    kernel = np.array([0.25, 0.5, 0.25], dtype=np.float32)
    return np.convolve(arr, kernel, mode="same").astype(np.float32)


def _refine_subpixel_peak(arr: NDArray[np.float32], idx: int) -> float:
    if idx <= 0 or idx >= arr.size - 1:
        return float(idx)
    y0 = float(arr[idx - 1])
    y1 = float(arr[idx])
    y2 = float(arr[idx + 1])
    denom = y0 - 2.0 * y1 + y2
    if abs(denom) < 1e-6:
        return float(idx)
    delta = 0.5 * (y0 - y2) / denom
    delta = max(-0.5, min(0.5, delta))
    return float(idx) + delta


def _estimate_fundamental_pitch(
    proj: NDArray[np.float32],
    min_pitch: int,
    max_pitch: int,
) -> tuple[float, float] | None:
    n = int(proj.size)
    if n < min_pitch * 4 or max_pitch <= min_pitch:
        return None
    hi = min(max_pitch, n // 4)
    if hi <= min_pitch:
        return None
    centered = proj - float(np.mean(proj))
    energy = float(np.dot(centered, centered))
    if energy < 1e-5:
        return None
    ac_full = np.correlate(centered, centered, mode="full")[n - 1 :]
    ac_norm = (ac_full[: hi + 1] / energy).astype(np.float32)

    # Collect local maxima of normalized autocorrelation.
    peak_lags: list[tuple[int, float]] = []
    for lag in range(max(2, min_pitch), hi):
        val = float(ac_norm[lag])
        if val >= 0.16 and val >= float(ac_norm[lag - 1]) and val >= float(ac_norm[lag + 1]):
            peak_lags.append((lag, val))
    if not peak_lags:
        best_lag = min_pitch + int(np.argmax(ac_norm[min_pitch : hi + 1]))
        best_val = float(ac_norm[best_lag])
        if best_val < 0.16:
            return None
        return float(best_lag), best_val

    # Start at the strongest autocorrelation peak and step down only to approximate integer
    # divisors (k >= 2, checking largest divisor first) so 2x/3x harmonics fold back to the true
    # fundamental while non-divisor sub-harmonic ripples (e.g. 2/3*pitch) never displace it.
    chosen_lag, chosen_val = max(peak_lags, key=lambda item: item[1])
    while True:
        stepped = False
        for lag, val in reversed(peak_lags):
            if lag >= chosen_lag:
                continue
            k = round(chosen_lag / float(lag))
            if k < 2:
                continue
            if abs(chosen_lag - k * lag) <= max(2.5, lag * 0.14) and val >= max(
                0.20, chosen_val * 0.62
            ):
                chosen_lag, chosen_val = lag, val
                stepped = True
                break
        if not stepped:
            break
    return _refine_subpixel_peak(ac_norm, chosen_lag), chosen_val


def _extract_periodic_peaks(
    proj: NDArray[np.float32],
    pitch: float,
    *,
    min_lines: int,
    max_lines: int,
    allow_single_gap: bool = False,
) -> list[float]:
    n = int(proj.size)
    if n < 10 or pitch < 4.0:
        return []
    smooth = _smooth_1d(proj)
    max_v = float(np.max(smooth))
    med_v = float(np.median(smooth))
    std_v = float(np.std(smooth))
    if max_v <= med_v + 1e-4:
        return []
    thr = max(med_v + 0.9 * std_v, med_v + 0.22 * (max_v - med_v))
    min_dist = max(3, int(pitch * 0.62))

    raw_peaks: list[tuple[int, float]] = []
    for i in range(1, n - 1):
        val = float(smooth[i])
        if val >= thr and val >= float(smooth[i - 1]) and val >= float(smooth[i + 1]):
            if not raw_peaks or i - raw_peaks[-1][0] >= min_dist:
                raw_peaks.append((i, val))
            elif val > raw_peaks[-1][1]:
                raw_peaks[-1] = (i, val)
    if len(raw_peaks) < min_lines:
        return []

    positions = [_refine_subpixel_peak(smooth, idx) for idx, _ in raw_peaks]
    tol = max(2.2, pitch * 0.22)

    # Extract all contiguous runs of regular pitch spacing.
    runs: list[list[float]] = []
    cur: list[float] = [positions[0]]
    for pos in positions[1:]:
        gap = pos - cur[-1]
        if abs(gap - pitch) <= tol:
            cur.append(pos)
        else:
            runs.append(cur)
            cur = [pos]
    runs.append(cur)

    best_chain: list[float] = max(runs, key=len)

    # Optionally join two aligned halves separated by a single central divider gap
    # (e.g., split-half 9x10 lattices with an open band in the middle).
    if allow_single_gap and len(runs) >= 2:
        for i in range(len(runs) - 1):
            left_run = runs[i]
            right_run = runs[i + 1]
            if len(left_run) < 2 or len(right_run) < 2:
                continue
            middle_gap = right_run[0] - left_run[-1]
            if 0.78 * pitch <= middle_gap <= 2.45 * pitch:
                combined = left_run + right_run
                if len(combined) > len(best_chain):
                    best_chain = combined

    if len(best_chain) < min_lines or len(best_chain) > max_lines:
        return []
    return best_chain


def _line_contrast_ratio(proj: NDArray[np.float32], lines: Sequence[float]) -> float:
    if len(lines) < 2:
        return 0.0
    n = int(proj.size)
    on_vals = [float(proj[max(0, min(n - 1, round(pos)))]) for pos in lines]
    off_vals = [
        float(proj[max(0, min(n - 1, round(0.5 * (lines[i] + lines[i + 1]))))])
        for i in range(len(lines) - 1)
    ]
    on_med = float(np.median(on_vals))
    off_med = float(np.median(off_vals))
    return on_med / max(0.5, off_med)


class GridLatticeDetector:
    """OpenCV detector for regular >=5x5 2D grids (uniform or split-half) + HSV clustering."""

    def __init__(
        self,
        *,
        min_cols: int = 5,
        min_rows: int = 5,
        max_cols: int = 26,
        max_rows: int = 99,
        max_work_side: int = 720,
    ) -> None:
        self._min_cols = min_cols
        self._min_rows = min_rows
        self._max_cols = max_cols
        self._max_rows = max_rows
        self._max_work_side = max_work_side

    def detect(self, frame_bgr: NDArray[np.uint8]) -> DetectedGrid | None:
        bgr = _to_bgr(frame_bgr)
        orig_h, orig_w = int(bgr.shape[0]), int(bgr.shape[1])
        if orig_w < 64 or orig_h < 64:
            return None

        scale = min(1.0, float(self._max_work_side) / float(max(orig_w, orig_h)))
        work_w = max(1, round(orig_w * scale))
        work_h = max(1, round(orig_h * scale))
        work_bgr = (
            bgr
            if scale >= 0.999
            else np.asarray(
                cv2.resize(bgr, (work_w, work_h), interpolation=cv2.INTER_AREA),
                dtype=np.uint8,
            )
        )
        gray = cv2.cvtColor(work_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)

        # Symmetric 1D line-ridge response: strong on thin grid lines (same surface on both sides),
        # suppresses outer board/window step edges (different surface on left vs right).
        d = max(3, min(6, round(min(work_w, work_h) * 0.005)))
        v_map = np.zeros_like(gray)
        h_map = np.zeros_like(gray)
        if work_w > 2 * d + 2:
            v_left = gray[:, : -2 * d]
            v_mid = gray[:, d:-d]
            v_right = gray[:, 2 * d :]
            v_ridge = np.abs(v_mid - 0.5 * (v_left + v_right)) - 0.75 * np.abs(v_left - v_right)
            v_map[:, d:-d] = np.clip(v_ridge, 0.0, 120.0)
        if work_h > 2 * d + 2:
            h_top = gray[: -2 * d, :]
            h_mid = gray[d:-d, :]
            h_bot = gray[2 * d :, :]
            h_ridge = np.abs(h_mid - 0.5 * (h_top + h_bot)) - 0.75 * np.abs(h_top - h_bot)
            h_map[d:-d, :] = np.clip(h_ridge, 0.0, 120.0)

        # Cross-suppress isotropic blobs/text so clean orthogonal grid lines stand out.
        v_clean = np.maximum(0.0, v_map - 0.45 * h_map)
        h_clean = np.maximum(0.0, h_map - 0.45 * v_map)

        col_proj = np.mean(v_clean, axis=0).astype(np.float32)
        row_proj = np.mean(h_clean, axis=1).astype(np.float32)

        min_px = max(8, int(min(work_w, work_h) * 0.018))
        max_px = max(min_px + 4, int(min(work_w, work_h) * 0.22))

        col_pitch_info = _estimate_fundamental_pitch(col_proj, min_px, max_px)
        row_pitch_info = _estimate_fundamental_pitch(row_proj, min_px, max_px)
        if col_pitch_info is None or row_pitch_info is None:
            return None

        col_pitch, _ = col_pitch_info
        row_pitch, _ = row_pitch_info
        # Real 2D lattices have reasonably consistent cell aspect ratios (<= 2.2:1).
        if max(col_pitch, row_pitch) / max(1.0, min(col_pitch, row_pitch)) > 2.2:
            return None

        cols_coarse = _extract_periodic_peaks(
            col_proj,
            col_pitch,
            min_lines=self._min_cols,
            max_lines=self._max_cols,
            allow_single_gap=False,
        )
        rows_coarse = _extract_periodic_peaks(
            row_proj,
            row_pitch,
            min_lines=self._min_rows,
            max_lines=self._max_rows,
            allow_single_gap=True,
        )
        if not cols_coarse or not rows_coarse:
            return None

        # Pass 2: Restrict projections strictly to the detected lattice bounding box to reject
        # external UI chrome and sharpen sub-pixel line locations.
        x1 = max(0, int(cols_coarse[0] - col_pitch * 0.35))
        x2 = min(work_w, int(cols_coarse[-1] + col_pitch * 0.35) + 1)
        y1 = max(0, int(rows_coarse[0] - row_pitch * 0.35))
        y2 = min(work_h, int(rows_coarse[-1] + row_pitch * 0.35) + 1)
        if x2 - x1 < 40 or y2 - y1 < 40:
            return None

        col_proj_roi = np.mean(v_clean[y1:y2, x1:x2], axis=0).astype(np.float32)
        row_proj_roi = np.mean(h_clean[y1:y2, x1:x2], axis=1).astype(np.float32)

        cols_roi = _extract_periodic_peaks(
            col_proj_roi,
            col_pitch,
            min_lines=self._min_cols,
            max_lines=self._max_cols,
            allow_single_gap=False,
        )
        rows_roi = _extract_periodic_peaks(
            row_proj_roi,
            row_pitch,
            min_lines=self._min_rows,
            max_lines=self._max_rows,
            allow_single_gap=True,
        )
        if not cols_roi or not rows_roi:
            return None

        # Verify crisp line contrast inside the lattice box (prevents non-grid false positives).
        col_contrast = _line_contrast_ratio(col_proj_roi, cols_roi)
        row_contrast = _line_contrast_ratio(row_proj_roi, rows_roi)
        if col_contrast < 1.55 or row_contrast < 1.55:
            return None

        col_xs = [x1 + c for c in cols_roi]
        row_ys = [y1 + r for r in rows_roi]

        col_norm = tuple(_clamp_norm(round(cx * 1000.0 / max(1, work_w - 1))) for cx in col_xs)
        row_norm = tuple(_clamp_norm(round(ry * 1000.0 / max(1, work_h - 1))) for ry in row_ys)
        bbox_norm = (
            min(col_norm),
            min(row_norm),
            max(col_norm),
            max(row_norm),
        )

        cells = self._classify_intersections(work_bgr, col_xs, row_ys, col_norm, row_norm)
        return DetectedGrid(
            cols=len(col_norm),
            rows=len(row_norm),
            col_centers_norm=col_norm,
            row_centers_norm=row_norm,
            cells=cells,
            bbox_norm=bbox_norm,
        )

    def _classify_intersections(
        self,
        work_bgr: NDArray[np.uint8],
        col_xs: Sequence[float],
        row_ys: Sequence[float],
        col_norm: Sequence[int],
        row_norm: Sequence[int],
    ) -> dict[str, dict[str, Any]]:
        work_h, work_w = int(work_bgr.shape[0]), int(work_bgr.shape[1])
        lab = cv2.cvtColor(work_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
        hsv = cv2.cvtColor(work_bgr, cv2.COLOR_BGR2HSV).astype(np.float32)

        pitch_x = float(np.median(np.diff(col_xs))) if len(col_xs) > 1 else 20.0
        pitch_y = float(np.median(np.diff(row_ys))) if len(row_ys) > 1 else 20.0
        radius = max(3, int(min(pitch_x, pitch_y) * 0.36))

        # Estimate bare surface background LAB from cell midpoints (off-intersection centers).
        bg_samples: list[NDArray[np.float32]] = []
        for ci in range(len(col_xs) - 1):
            mx = max(0, min(work_w - 1, round(0.5 * (col_xs[ci] + col_xs[ci + 1]))))
            for ri in range(len(row_ys) - 1):
                if row_ys[ri + 1] - row_ys[ri] > pitch_y * 1.45:
                    continue
                my = max(0, min(work_h - 1, round(0.5 * (row_ys[ri] + row_ys[ri + 1]))))
                bg_samples.append(lab[my, mx])
        if not bg_samples:
            return {}
        bg_lab = np.median(np.stack(bg_samples, axis=0), axis=0)

        # Build circular disk offsets once.
        yy, xx = np.ogrid[-radius : radius + 1, -radius : radius + 1]
        disk_mask = (xx * xx + yy * yy) <= (radius * radius)

        occupied_coords: list[tuple[str, int, int, NDArray[np.float32]]] = []
        for ci, cx_f in enumerate(col_xs):
            cx = round(cx_f)
            for ri, ry_f in enumerate(row_ys):
                cy = round(ry_f)
                x0, x1 = cx - radius, cx + radius + 1
                y0, y1 = cy - radius, cy + radius + 1
                if x0 < 0 or y0 < 0 or x1 > work_w or y1 > work_h:
                    # Clip safely near frame border.
                    cx0, cx1 = max(0, x0), min(work_w, x1)
                    cy0, cy1 = max(0, y0), min(work_h, y1)
                    sub_mask = disk_mask[cy0 - y0 : cy1 - y0, cx0 - x0 : cx1 - x0]
                    patch_lab = lab[cy0:cy1, cx0:cx1][sub_mask]
                    patch_hsv = hsv[cy0:cy1, cx0:cx1][sub_mask]
                else:
                    patch_lab = lab[y0:y1, x0:x1][disk_mask]
                    patch_hsv = hsv[y0:y1, x0:x1][disk_mask]
                if patch_lab.size == 0:
                    continue

                # Measure fraction of pixels inside the disk strongly differing from bare surface.
                dists = np.linalg.norm(patch_lab - bg_lab, axis=1)
                changed_frac = float(np.mean(dists >= 20.0))
                med_lab = np.median(patch_lab, axis=0)
                med_dist = float(np.linalg.norm(med_lab - bg_lab))
                if med_dist < 18.0 and changed_frac < 0.42:
                    continue

                # 4D descriptor separates both dark-vs-light discs and colored-vs-dark tokens.
                mean_v = float(np.mean(patch_hsv[:, 2]))
                mean_s = float(np.mean(patch_hsv[:, 1]))
                p95_a = float(np.percentile(patch_lab[:, 1], 95))
                p10_l = float(np.percentile(patch_lab[:, 0], 10))
                feat = np.array([mean_v, mean_s, p95_a, p10_l], dtype=np.float32)
                coord = grid_coord_name(ci, ri)
                occupied_coords.append((coord, col_norm[ci], row_norm[ri], feat))

        if not occupied_coords:
            return {}

        labels = self._cluster_two_classes([f for _, _, _, f in occupied_coords])
        cells: dict[str, dict[str, Any]] = {}
        for (coord, nx, ny, _), state in zip(occupied_coords, labels, strict=True):
            cells[coord] = {"state": state, "label": "", "xy": [nx, ny]}
        return cells

    @staticmethod
    def _cluster_two_classes(features: Sequence[NDArray[np.float32]]) -> list[str]:
        n = len(features)
        if n == 0:
            return []
        if n == 1:
            return ["cluster_a"]
        mat = np.stack(features, axis=0)
        # Find the pair with maximal pairwise distance as deterministic seeds.
        diff = mat[:, None, :] - mat[None, :, :]
        dmat = np.linalg.norm(diff, axis=2)
        flat_idx = int(np.argmax(dmat))
        max_sep = float(dmat.reshape(-1)[flat_idx])
        if max_sep < 28.0:
            return ["cluster_a"] * n

        i0, i1 = divmod(flat_idx, n)
        c0 = mat[i0].copy()
        c1 = mat[i1].copy()
        assign = np.zeros(n, dtype=np.int32)
        for _ in range(10):
            d0 = np.linalg.norm(mat - c0, axis=1)
            d1 = np.linalg.norm(mat - c1, axis=1)
            new_assign = (d1 < d0).astype(np.int32)
            if np.array_equal(new_assign, assign) and _ > 0:
                break
            assign = new_assign
            if np.any(assign == 0):
                c0 = np.mean(mat[assign == 0], axis=0)
            if np.any(assign == 1):
                c1 = np.mean(mat[assign == 1], axis=0)

        both_populated = bool(np.any(assign == 0) and np.any(assign == 1))
        if float(np.linalg.norm(c0 - c1)) < 22.0 or not both_populated:
            return ["cluster_a"] * n

        # Canonical ordering: darker (or lower redness if equal luminance) centroid is cluster_a.
        score0 = (float(c0[0]), float(c0[2]))
        score1 = (float(c1[0]), float(c1[2]))
        if score1 < score0:
            assign = 1 - assign
        return ["cluster_a" if a == 0 else "cluster_b" for a in assign]


# ---------------------------------------------------------------------------
# 2. StripAndControlDetector (Overlapping item strips + salient controls)
# ---------------------------------------------------------------------------

_STRIP_HINT_TTL_S: Final[float] = 120.0
_STRIP_HINT_MAX_MISS_STREAK: Final[int] = 2


@dataclass(frozen=True, slots=True)
class _LastStripHint:
    """Immutable geometry and appearance hint cached from trusted >=3 strip detection."""

    frame_wh: tuple[int, int]
    by0: int
    by1: int
    pitch: float
    item_width_px: float
    fg_lab: tuple[float, float, float]
    bg_lab: tuple[float, float, float]
    fg_luma: float
    baseline_top: float
    baseline_bot: float
    tray_x1: int
    tray_x2: int
    updated_mono: float
    miss_streak: int = 0


def _extract_horizontal_runs(
    active: NDArray[np.bool_],
    *,
    scale: float,
    x_offset_px: int = 0,
    max_x_px: int | None = None,
    max_gap_px: int = 6,
) -> list[tuple[int, int]]:
    """Convert a 1D boolean mask on a scaled strip to merged full-res [x1, x2) runs."""
    n = int(active.size)
    raw: list[tuple[int, int]] = []
    in_run = False
    start = 0
    for i in range(n):
        if bool(active[i]):
            if not in_run:
                start = i
                in_run = True
        elif in_run:
            raw.append((start, i))
            in_run = False
    if in_run:
        raw.append((start, n))
    if not raw:
        return []

    inv_scale = 1.0 / max(1e-6, scale)
    full_runs: list[tuple[int, int]] = []
    for s1, s2 in raw:
        rx1 = x_offset_px + int(round(s1 * inv_scale))
        rx2 = x_offset_px + int(round(s2 * inv_scale))
        if max_x_px is not None:
            rx2 = min(max_x_px, rx2)
        if rx2 > rx1:
            full_runs.append((rx1, rx2))
    if not full_runs:
        return []

    merged: list[tuple[int, int]] = [full_runs[0]]
    for rx1, rx2 in full_runs[1:]:
        prev_x1, prev_x2 = merged[-1]
        if (rx1 - prev_x2) < max_gap_px:
            merged[-1] = (prev_x1, max(prev_x2, rx2))
        else:
            merged.append((rx1, rx2))
    return merged


class StripAndControlDetector:
    """Pure OpenCV detector for overlapping horizontal item strips (S*) and UI buttons (B*)."""

    def __init__(
        self,
        *,
        raised_threshold_norm: int = 12,
        button_max_work_side: int = 512,
    ) -> None:
        self._raised_threshold_norm = raised_threshold_norm
        self._button_max_work_side = button_max_work_side
        self._hint_lock = threading.Lock()
        self._last_strip_hint: _LastStripHint | None = None

    def reset_hint(self) -> None:
        """Clear any cached strip hint (e.g. on window switch or session reset)."""
        with self._hint_lock:
            self._last_strip_hint = None

    def detect_strip(
        self,
        frame_bgr: NDArray[np.uint8],
        *,
        update_hint: bool = True,
    ) -> tuple[list[VisualMark], tuple[int, int, int, int] | None]:
        """Detect an overlapping horizontal item strip with exposed centers and raised flags."""
        bgr = _to_bgr(frame_bgr)
        h, w = int(bgr.shape[0]), int(bgr.shape[1])
        if w < 120 or h < 80:
            return [], None

        primary_marks, primary_bbox, primary_hint_data = self._detect_periodic_strip(bgr)
        if primary_marks and primary_bbox is not None:
            if update_hint and primary_hint_data is not None:
                self._maybe_update_hint(primary_hint_data, h=h)
            return primary_marks, primary_bbox

        # Primary periodic >=3 detection returned empty: consult warm hint or cold-start 2-item.
        now_mono = time.monotonic()
        hint: _LastStripHint | None = None
        with self._hint_lock:
            cached = self._last_strip_hint
            if cached is not None:
                if (
                    cached.frame_wh != (w, h)
                    or (now_mono - cached.updated_mono) > _STRIP_HINT_TTL_S
                ):
                    if update_hint:
                        self._last_strip_hint = None
                else:
                    hint = cached

        if hint is not None:
            res_marks, res_bbox = self._detect_residual_strip_items(bgr, hint)
            if res_marks and res_bbox is not None:
                if update_hint:
                    with self._hint_lock:
                        if self._last_strip_hint is hint:
                            self._last_strip_hint = replace(
                                hint,
                                updated_mono=time.monotonic(),
                                miss_streak=0,
                            )
                return res_marks, res_bbox
            if update_hint:
                with self._hint_lock:
                    if self._last_strip_hint is hint:
                        next_miss = hint.miss_streak + 1
                        if next_miss >= _STRIP_HINT_MAX_MISS_STREAK:
                            self._last_strip_hint = None
                        else:
                            self._last_strip_hint = replace(hint, miss_streak=next_miss)
            return [], None

        return self._detect_cold_two_item_strip(bgr)

    def _maybe_update_hint(
        self,
        candidate: tuple[_LastStripHint, int, float, float],
        *,
        h: int,
    ) -> None:
        """Update cached strip hint only when resting baseline is trustworthy."""
        new_hint, resting_support, raised_delta_px, max_raised_px = candidate
        item_height = new_hint.baseline_bot - new_hint.baseline_top
        in_resting_band = (
            (new_hint.by0 - h * 0.03) <= new_hint.baseline_top <= (new_hint.by1 - h * 0.08)
            and item_height >= h * 0.14
        )
        trusted = resting_support >= 2 and in_resting_band
        now_mono = time.monotonic()

        with self._hint_lock:
            prev = self._last_strip_hint
            prev_valid = (
                prev is not None
                and prev.frame_wh == new_hint.frame_wh
                and (now_mono - prev.updated_mono) <= _STRIP_HINT_TTL_S
            )
            if prev_valid and prev is not None:
                same_strip_appearance = (
                    prev.by0 == new_hint.by0
                    and float(
                        np.linalg.norm(
                            np.array(prev.fg_lab, dtype=np.float32)
                            - np.array(new_hint.fg_lab, dtype=np.float32)
                        )
                    )
                    < 18.0
                    and abs(prev.pitch - new_hint.pitch) <= max(6.0, prev.pitch * 0.25)
                )
                shifted_all_up = (
                    same_strip_appearance
                    and raised_delta_px
                    <= (prev.baseline_top - new_hint.baseline_top)
                    <= max_raised_px
                )
                if not trusted or shifted_all_up:
                    # Keep the established resting baseline rather than poisoning it with an
                    # all-raised strip, while refreshing liveness and clearing miss_streak.
                    self._last_strip_hint = replace(prev, updated_mono=now_mono, miss_streak=0)
                    return

            if trusted:
                self._last_strip_hint = replace(new_hint, updated_mono=now_mono, miss_streak=0)

    @staticmethod
    def _measure_slice_vertical_bounds(
        fg_mask: NDArray[np.bool_],
        bg_mask: NDArray[np.bool_],
        *,
        ix1_s: int,
        ix2_s: int,
        core_ry0: int,
        core_ry1: int,
        body_anchor_s: int,
        search_y0: int,
        bot_clamp_px: int,
        scale: float,
        frame_h: int,
    ) -> tuple[bool, int, int]:
        """Walk upward/downward inside a slice interior to measure exact (top_y, bot_y)."""
        rh = int(fg_mask.shape[0])
        fg_prof = np.mean(fg_mask[:, ix1_s:ix2_s], axis=1)
        bg_prof = np.mean(bg_mask[:, ix1_s:ix2_s], axis=1)

        body_fg = fg_prof[core_ry0:core_ry1]
        body_bg = bg_prof[core_ry0:core_ry1]
        non_bg_ok = body_bg.size > 0 and float(np.mean(body_bg < 0.45)) >= 0.45
        if body_fg.size == 0 or (
            float(np.mean(body_fg >= 0.30)) < 0.30
            and not (non_bg_ok and float(np.mean(body_fg >= 0.16)) >= 0.16)
        ):
            return False, search_y0, bot_clamp_px

        anchor = body_anchor_s
        if float(bg_prof[anchor]) >= 0.50:
            hits = np.where(fg_prof[core_ry0:core_ry1] >= 0.30)[0]
            if hits.size > 0:
                anchor = core_ry0 + int(hits[hits.size // 2])

        max_fg_gap = max(4, round(frame_h * 0.055 * scale))
        top_rel = anchor
        no_fg_streak = 0
        for ry in range(anchor, -1, -1):
            if float(bg_prof[ry]) >= 0.55:
                break
            if float(fg_prof[ry]) >= 0.25:
                top_rel = ry
                no_fg_streak = 0
            else:
                no_fg_streak += 1
                if no_fg_streak > max_fg_gap:
                    break

        bot_rel = anchor
        no_fg_streak = 0
        for ry in range(anchor, rh):
            if float(bg_prof[ry]) >= 0.55:
                break
            if float(fg_prof[ry]) >= 0.25:
                bot_rel = ry
                no_fg_streak = 0
            else:
                no_fg_streak += 1
                if no_fg_streak > max_fg_gap:
                    break

        top_y = search_y0 + round(top_rel / scale)
        bot_y = min(bot_clamp_px, search_y0 + round(bot_rel / scale))
        return True, top_y, bot_y

    @staticmethod
    def _has_neighbor_peek_border(
        sub_gray: NDArray[np.float32],
        fg_mask: NDArray[np.bool_],
        *,
        bx1_s: int,
        bx2_s: int,
        seam_r0: int,
        seam_r1: int,
        fg_luma: float,
    ) -> bool:
        """Detect a crisp unraised horizontal top border sandwiched by foreground above/below."""
        if seam_r1 <= seam_r0 or bx2_s <= bx1_s:
            return False
        rh = int(sub_gray.shape[0])
        border_band = np.abs(sub_gray[seam_r0:seam_r1, bx1_s:bx2_s] - fg_luma) >= 24.0
        row_fracs = np.mean(border_band, axis=1)
        best_offset = int(np.argmax(row_fracs))
        peak_ry = seam_r0 + best_offset
        above_ok = (
            peak_ry >= 3
            and float(np.mean(fg_mask[peak_ry - 3, bx1_s:bx2_s])) >= 0.65
        )
        below_ok = (
            peak_ry + 3 < rh
            and float(np.mean(fg_mask[peak_ry + 3, bx1_s:bx2_s])) >= 0.65
        )
        return float(row_fracs[best_offset]) >= 0.88 and above_ok and below_ok

    @staticmethod
    def _find_internal_sobel_seam(
        gray_slab: NDArray[np.uint8],
        *,
        search_rel_x1: int,
        search_rel_x2: int,
        min_support_ratio: float = 0.50,
        min_edge_strength: float = 32.0,
        min_peak_mult: float = 2.2,
        reject_multi_seam_dist: int | None = None,
    ) -> int | None:
        """Locate a single strong continuous vertical Sobel seam inside a foreground slab."""
        slab_h, slab_w = int(gray_slab.shape[0]), int(gray_slab.shape[1])
        if slab_h < 16 or slab_w < 16:
            return None
        lo = max(2, search_rel_x1)
        hi = min(slab_w - 2, search_rel_x2)
        if hi <= lo:
            return None

        gx_abs = np.abs(cv2.Sobel(gray_slab, cv2.CV_32F, 1, 0, ksize=3))
        kernel = np.ones((1, 3), dtype=np.uint8)
        gx_dil = cv2.dilate(gx_abs, kernel)

        p75 = float(np.percentile(gx_abs, 75))
        edge_thr = max(min_edge_strength, p75 * 1.45)
        col_support = np.mean(gx_dil >= edge_thr, axis=0)
        col_strength = _smooth_1d(np.mean(gx_dil, axis=0).astype(np.float32))
        med_strength = float(np.median(col_strength))
        peak_thr = max(min_edge_strength, med_strength * min_peak_mult)

        valid_xs: list[int] = [
            x
            for x in range(lo, hi + 1)
            if float(col_support[x]) >= min_support_ratio
            and float(col_strength[x]) >= peak_thr
        ]
        if not valid_xs:
            return None

        best_x = max(valid_xs, key=lambda x: (float(col_strength[x]), float(col_support[x])))
        best_val = float(col_strength[best_x])

        if reject_multi_seam_dist is not None and reject_multi_seam_dist > 0:
            for x in valid_xs:
                if abs(x - best_x) >= reject_multi_seam_dist and float(col_strength[x]) >= (
                    best_val * 0.70
                ):
                    return None
        return best_x

    @staticmethod
    def _has_vertical_boundary_support(
        gray_band: NDArray[np.uint8],
        x_px: int,
        *,
        min_support_ratio: float = 0.50,
        min_edge_strength: float = 32.0,
    ) -> bool:
        """Check whether a vertical column x_px has continuous Sobel edge support across rows."""
        band_h, band_w = int(gray_band.shape[0]), int(gray_band.shape[1])
        if band_h < 16 or band_w < 8:
            return False
        x0 = max(0, x_px - 4)
        x1 = min(band_w, x_px + 5)
        if x1 - x0 < 3:
            return False
        patch = gray_band[:, x0:x1]
        gx_abs = np.abs(cv2.Sobel(patch, cv2.CV_32F, 1, 0, ksize=3))
        row_max = np.max(gx_abs[:, 1:-1], axis=1) if gx_abs.shape[1] > 2 else np.max(gx_abs, axis=1)
        return float(np.mean(row_max >= min_edge_strength)) >= min_support_ratio

    def _detect_periodic_strip(
        self,
        bgr: NDArray[np.uint8],
    ) -> tuple[
        list[VisualMark],
        tuple[int, int, int, int] | None,
        tuple[_LastStripHint, int, float, float] | None,
    ]:
        """Primary >=3 periodic overlapping strip detector."""
        h, w = int(bgr.shape[0]), int(bgr.shape[1])

        # Search candidate horizontal bands (lower interactive tray first, then mid-lower).
        # Slice BGR before converting to gray so full-width horizontal resolution stays sharp
        # while avoiding whole-frame color conversion overhead.
        bands = (
            (int(h * 0.68), int(h * 0.91)),
            (int(h * 0.56), int(h * 0.84)),
        )
        best_result: tuple[float, list[float], float, int, int] | None = None
        min_pitch = max(24, int(w * 0.028))
        max_pitch = max(min_pitch + 6, int(w * 0.14))

        for by0, by1 in bands:
            if by1 - by0 < 20:
                continue
            band_gray = cv2.cvtColor(bgr[by0:by1, :], cv2.COLOR_BGR2GRAY)
            gx_abs = np.abs(cv2.Sobel(band_gray, cv2.CV_32F, 1, 0, ksize=3))
            col_gx = np.mean(gx_abs, axis=0).astype(np.float32)
            pitch_info = _estimate_fundamental_pitch(col_gx, min_pitch, max_pitch)
            if pitch_info is None:
                continue
            pitch, ac_score = pitch_info
            if ac_score < 0.22:
                continue
            chain = self._extract_strip_boundaries(col_gx, pitch)
            if len(chain) < 3:
                continue
            # Score by covered horizontal span (not raw sliver count) so narrow sub-harmonics
            # never outscore the true strip pitch. Prefer the primary lower tray band when it
            # yields a valid strip so raised-top headroom in the upper fallback band cannot
            # pollute foreground/background sampling.
            covered_span_px = (chain[-1] - chain[0]) + pitch
            quality = ac_score * covered_span_px
            if best_result is None or quality > best_result[0]:
                best_result = (quality, chain, pitch, by0, by1)
            break

        if best_result is None:
            return [], None, None

        _, peaks, pitch, by0, by1 = best_result

        # Estimate foreground vs background LAB strictly on a downscaled strip+headroom ROI
        # (< 3 ms on 1400x855 while keeping full-res boundary peaks).
        search_y0 = max(0, by0 - int(h * 0.26))
        search_y1 = min(h, by1 + int(h * 0.08))
        roi_bgr = bgr[search_y0:search_y1, :]
        roi_h = int(roi_bgr.shape[0])
        scale = min(1.0, 640.0 / float(max(1, w)))
        rw = max(1, round(w * scale))
        rh = max(1, round(roi_h * scale))
        roi_small = (
            roi_bgr
            if scale >= 0.999
            else np.asarray(
                cv2.resize(roi_bgr, (rw, rh), interpolation=cv2.INTER_AREA),
                dtype=np.uint8,
            )
        )
        sub_lab = cv2.cvtColor(roi_small, cv2.COLOR_BGR2LAB).astype(np.float32)

        def _sx(px_x: float) -> int:
            return max(0, min(rw - 1, round(px_x * scale)))

        def _sy(px_y: float) -> int:
            return max(0, min(rh - 1, round((px_y - search_y0) * scale)))

        xl_s = _sx(peaks[0])
        xr_s = min(rw, max(xl_s + 4, _sx(peaks[-1] + pitch * 0.5)))
        core_ry0 = _sy(by0)
        core_ry1 = max(core_ry0 + 2, _sy(by1))
        core_patch = sub_lab[core_ry0:core_ry1, xl_s:xr_s]
        if core_patch.size == 0:
            return [], None, None
        fg_lab = np.median(core_patch[::2, ::2].reshape(-1, 3), axis=0)

        # Sample background reference across full width in the headroom strip above the tray.
        bg_ry0 = 0
        bg_ry1 = max(2, _sy(by0 - int(h * 0.14)))
        bg_patch = sub_lab[bg_ry0:bg_ry1, :]
        bg_lab = (
            np.median(bg_patch[::2, ::2].reshape(-1, 3), axis=0)
            if bg_patch.size > 0
            else np.array([128.0, 128.0, 128.0], dtype=np.float32)
        )

        # Require meaningful foreground-vs-background contrast to avoid textured backdrops.
        if float(np.linalg.norm(fg_lab - bg_lab)) < 16.0:
            return [], None, None

        dist_fg = np.linalg.norm(sub_lab - fg_lab, axis=2)
        dist_bg = np.linalg.norm(sub_lab - bg_lab, axis=2)
        fg_mask = (dist_fg < dist_bg * 0.85) & (dist_fg < 58.0)
        # Background mask: matches surrounding background (NOT item ink/glyphs/surface!).
        bg_mask = (dist_bg < 26.0) & (dist_bg < dist_fg)
        sub_gray = cv2.cvtColor(roi_small, cv2.COLOR_BGR2GRAY).astype(np.float32)
        fg_luma = float(np.median(sub_gray[core_ry0:core_ry1, xl_s:xr_s][::2, ::2]))

        # Determine rightmost extent of the last (fully exposed) strip item.
        col_fg_ratio = np.mean(fg_mask[core_ry0:core_ry1, :], axis=0)
        peaks = list(peaks)
        explicit_right: int | None = None
        # If the final detected peak has no foreground to its right, it is the outer right edge
        # of the last item rather than the left edge of an extra item.
        if len(peaks) >= 4:
            probe_x1 = _sx(peaks[-1] + pitch * 0.15)
            probe_x2 = max(probe_x1 + 1, _sx(peaks[-1] + pitch * 0.65))
            if float(np.mean(col_fg_ratio[probe_x1:probe_x2])) < 0.25:
                explicit_right = int(round(peaks.pop()))

        last_left = int(round(peaks[-1]))
        max_last_right = min(w - 1, int(round(last_left + pitch * 2.6)))

        if explicit_right is not None:
            last_right = min(w - 1, max(last_left + max(8, int(pitch * 0.65)), explicit_right))
        else:
            last_right = min(w - 1, int(round(last_left + pitch * 1.75)))
            walk_start_s = _sx(last_left + pitch * 0.6)
            walk_end_s = _sx(max_last_right)
            found_end = False
            for xs in range(walk_start_s, walk_end_s + 1):
                if float(col_fg_ratio[xs]) < 0.20:
                    last_right = max(last_left + max(8, int(pitch * 0.65)), round(xs / scale))
                    found_end = True
                    break
            if not found_end:
                last_right = max_last_right

        # Build slice bounds [x1, x2] for each item and walk upward/downward from the solid
        # interior until hitting surrounding background (immune to interior dark/colored glyphs
        # AND immune to floating controls above the strip).
        slices: list[tuple[int, int]] = []
        for idx, left_f in enumerate(peaks):
            sx1 = max(0, int(round(left_f)))
            sx2 = (
                max(sx1 + 4, int(round(peaks[idx + 1])))
                if idx + 1 < len(peaks)
                else max(sx1 + 4, last_right)
            )
            slices.append((sx1, min(w - 1, sx2)))

        body_anchor_s = max(core_ry0, min(core_ry1 - 1, (core_ry0 + core_ry1) // 2))
        top_ys: list[int] = []
        bot_ys: list[int] = []
        raw_bot_ys: list[int] = []
        valid_slice_flags: list[bool] = []

        for idx, (sx1, sx2) in enumerate(slices):
            # For the rightmost item, sample its left pitch-wide portion so any far-right
            # corner decoration never skews the measured top edge.
            sample_right = sx2 if idx + 1 < len(slices) else min(sx2, sx1 + int(round(pitch)))
            span = max(1, sample_right - sx1)
            ix1_s = _sx(sx1 + span * 0.22)
            ix2_s = max(ix1_s + 1, _sx(sample_right - span * 0.22))
            ok, ty_meas, raw_by_meas = self._measure_slice_vertical_bounds(
                fg_mask,
                bg_mask,
                ix1_s=ix1_s,
                ix2_s=ix2_s,
                core_ry0=core_ry0,
                core_ry1=core_ry1,
                body_anchor_s=body_anchor_s,
                search_y0=search_y0,
                bot_clamp_px=search_y1 - 1,
                scale=scale,
                frame_h=h,
            )
            if not ok:
                valid_slice_flags.append(False)
                top_ys.append(by0)
                bot_ys.append(by1)
                raw_bot_ys.append(by1)
                continue
            valid_slice_flags.append(True)
            top_ys.append(ty_meas)
            bot_ys.append(min(by1, raw_by_meas))
            raw_bot_ys.append(raw_by_meas)

        # Trim any trailing/leading non-foreground slices.
        kept_indices = [i for i, ok in enumerate(valid_slice_flags) if ok]
        if len(kept_indices) < 3:
            return [], None, None

        kept_tops = [top_ys[i] for i in kept_indices]
        # Resting baseline: discrete upper quantile (85th nearest) of top edges so majority-raised
        # strips still snap to the true resting level rather than interpolating between levels.
        med_top = float(np.median(kept_tops))
        plausible_tops = sorted(y for y in kept_tops if y <= med_top + h * 0.055)
        ref_tops = plausible_tops or sorted(kept_tops)
        q85_idx = min(len(ref_tops) - 1, int(round((len(ref_tops) - 1) * 0.85)))
        baseline_top = float(ref_tops[q85_idx])
        raised_delta_px = max(4.0, h * (self._raised_threshold_norm / 1000.0))
        max_raised_px = max(raised_delta_px * 3.0, h * 0.085)

        # Disambiguate overlapping neighbor peek: if an unraised item sits in front of a raised
        # neighbor peeking behind it, the unraised item shows a thin, full-width horizontal top
        # border line right at baseline_top sandwiched by item surface above and below.
        base_ry = _sy(baseline_top)
        seam_r0 = max(0, base_ry - 2)
        seam_r1 = min(rh, base_ry + 3)

        marks: list[VisualMark] = []
        strip_x1_n = 1000
        strip_y1_n = 1000
        strip_x2_n = 0
        strip_y2_n = 0
        resting_bots: list[int] = []
        resting_support = 0

        for out_idx, src_idx in enumerate(kept_indices, start=1):
            sx1, sx2 = slices[src_idx]
            raw_ty = top_ys[src_idx]
            # Clamp extreme upward bleeds (> 8.5% frame height above baseline) back to baseline.
            delta_up = baseline_top - float(raw_ty)
            if delta_up > max_raised_px:
                ty = round(baseline_top)
                is_raised = False
            else:
                ty = raw_ty
                is_raised = delta_up >= raised_delta_px
            if is_raised and seam_r1 > seam_r0:
                sample_right = (
                    sx2 if src_idx + 1 < len(slices) else min(sx2, sx1 + int(round(pitch)))
                )
                bx1_s = _sx(sx1 + 3)
                bx2_s = max(bx1_s + 1, _sx(sample_right - 3))
                if self._has_neighbor_peek_border(
                    sub_gray,
                    fg_mask,
                    bx1_s=bx1_s,
                    bx2_s=bx2_s,
                    seam_r0=seam_r0,
                    seam_r1=seam_r1,
                    fg_luma=fg_luma,
                ):
                    ty = round(baseline_top)
                    is_raised = False
            by = max(ty + 10, bot_ys[src_idx])
            raw_by = max(ty + 10, raw_bot_ys[src_idx])
            if not is_raised and abs(float(ty) - baseline_top) < raised_delta_px:
                resting_support += 1
                resting_bots.append(raw_by)

            # Exposed safe click point: horizontal center of exposed slice, upper-middle vertically.
            if out_idx < len(kept_indices):
                cx_px = round(0.5 * (sx1 + sx2))
            else:
                cx_px = round(sx1 + min(sx2 - sx1, int(round(pitch * 1.4))) * 0.5)
            cy_px = round(ty + (by - ty) * 0.48)

            nx1 = _clamp_norm(round(sx1 * 1000.0 / max(1, w - 1)))
            ny1 = _clamp_norm(round(ty * 1000.0 / max(1, h - 1)))
            nx2 = _clamp_norm(round(sx2 * 1000.0 / max(1, w - 1)))
            ny2 = _clamp_norm(round(by * 1000.0 / max(1, h - 1)))
            cnx = _clamp_norm(round(cx_px * 1000.0 / max(1, w - 1)))
            cny = _clamp_norm(round(cy_px * 1000.0 / max(1, h - 1)))

            strip_x1_n = min(strip_x1_n, nx1)
            strip_y1_n = min(strip_y1_n, ny1)
            strip_x2_n = max(strip_x2_n, nx2)
            strip_y2_n = max(strip_y2_n, ny2)

            marks.append(
                VisualMark(
                    mark_id=f"S{out_idx}",
                    kind="strip_item",
                    center_norm=(cnx, cny),
                    bbox_norm=(nx1, ny1, nx2, ny2),
                    label="",
                    raised=is_raised,
                    strip_index=out_idx,
                    confidence=0.9,
                )
            )

        baseline_bot = (
            float(np.median(resting_bots))
            if resting_bots
            else float(np.median([max(top_ys[i] + 10, raw_bot_ys[i]) for i in kept_indices]))
        )
        hint_item_width = float(max(8, last_right - last_left))
        hint = _LastStripHint(
            frame_wh=(w, h),
            by0=by0,
            by1=by1,
            pitch=float(pitch),
            item_width_px=hint_item_width,
            fg_lab=(float(fg_lab[0]), float(fg_lab[1]), float(fg_lab[2])),
            bg_lab=(float(bg_lab[0]), float(bg_lab[1]), float(bg_lab[2])),
            fg_luma=fg_luma,
            baseline_top=baseline_top,
            baseline_bot=baseline_bot,
            tray_x1=slices[kept_indices[0]][0],
            tray_x2=slices[kept_indices[-1]][1],
            updated_mono=0.0,
            miss_streak=0,
        )
        return (
            marks,
            (strip_x1_n, strip_y1_n, strip_x2_n, strip_y2_n),
            (hint, resting_support, raised_delta_px, max_raised_px),
        )

    def _detect_residual_strip_items(
        self,
        bgr: NDArray[np.uint8],
        hint: _LastStripHint,
    ) -> tuple[list[VisualMark], tuple[int, int, int, int] | None]:
        """Warm-hint residual detector for 1-2 remaining strip items after a >=3 strip shrinks."""
        h, w = int(bgr.shape[0]), int(bgr.shape[1])
        headroom_bot = min(hint.by0, int(hint.baseline_top - h * 0.10))
        search_y0 = max(0, headroom_bot - int(h * 0.08))
        search_y1 = min(h, max(hint.by1, int(round(hint.baseline_bot))) + int(h * 0.06))
        if search_y1 - search_y0 < 24:
            return [], None

        roi_bgr = bgr[search_y0:search_y1, :]
        roi_h = int(roi_bgr.shape[0])
        scale = min(1.0, 640.0 / float(max(1, w)))
        rw = max(1, round(w * scale))
        rh = max(1, round(roi_h * scale))
        roi_small = (
            roi_bgr
            if scale >= 0.999
            else np.asarray(
                cv2.resize(roi_bgr, (rw, rh), interpolation=cv2.INTER_AREA),
                dtype=np.uint8,
            )
        )
        sub_lab = cv2.cvtColor(roi_small, cv2.COLOR_BGR2LAB).astype(np.float32)

        def _sx(px_x: float) -> int:
            return max(0, min(rw - 1, round(px_x * scale)))

        def _sy(px_y: float) -> int:
            return max(0, min(rh - 1, round((px_y - search_y0) * scale)))

        bg_ry0 = 0
        bg_ry1 = max(2, _sy(max(search_y0 + 4, headroom_bot)))
        bg_patch = sub_lab[bg_ry0:bg_ry1, :]
        if bg_patch.size == 0:
            return [], None
        live_bg_lab = np.median(bg_patch[::2, ::2].reshape(-1, 3), axis=0)
        fg_lab = np.array(hint.fg_lab, dtype=np.float32)

        # Require live headroom contrast against cached foreground (blocks full-screen modals).
        if float(np.linalg.norm(fg_lab - live_bg_lab)) < 14.0:
            return [], None

        dist_fg = np.linalg.norm(sub_lab - fg_lab, axis=2)
        dist_bg = np.linalg.norm(sub_lab - live_bg_lab, axis=2)
        fg_mask = (dist_fg < dist_bg * 0.85) & (dist_fg < 58.0)
        bg_mask = (dist_bg < 26.0) & (dist_bg < dist_fg)
        sub_gray = cv2.cvtColor(roi_small, cv2.COLOR_BGR2GRAY).astype(np.float32)

        core_y0 = max(search_y0, int(round(hint.baseline_top)))
        core_y1 = min(search_y1, max(core_y0 + 8, hint.by1, int(round(hint.baseline_bot))))
        core_ry0 = _sy(core_y0)
        core_ry1 = max(core_ry0 + 2, _sy(core_y1))

        # Tray envelope: cached tray bounds padded for slight recentering of residual items.
        pad_x = max(
            int(round(hint.item_width_px * 0.75)),
            int(round(hint.pitch)),
            int(round(w * 0.05)),
        )
        env_x1 = max(0, hint.tray_x1 - pad_x)
        env_x2 = min(w, hint.tray_x2 + pad_x)
        env_sx1 = _sx(env_x1)
        env_sx2 = min(rw, max(env_sx1 + 2, _sx(env_x2) + 1))

        col_fg_ratio = np.mean(fg_mask[core_ry0:core_ry1, env_sx1:env_sx2], axis=0)
        raw_runs = _extract_horizontal_runs(
            col_fg_ratio >= 0.35,
            scale=scale,
            x_offset_px=int(round(env_sx1 / scale)),
            max_x_px=env_x2,
            max_gap_px=6,
        )
        if not raw_runs:
            return [], None

        min_run_w = max(18, int(hint.item_width_px * 0.50))
        max_run_w = int(hint.item_width_px * 2.5 + hint.pitch)
        min_item_h = max(int(h * 0.14) + 1, int((hint.baseline_bot - hint.baseline_top) * 0.50))
        bot_clamp_px = search_y1 - 1
        body_anchor_s = max(core_ry0, min(core_ry1 - 1, (core_ry0 + core_ry1) // 2))

        plausible_runs: list[tuple[int, int]] = []
        for rx1, rx2 in raw_runs:
            run_w = rx2 - rx1
            if not (min_run_w <= run_w <= max_run_w):
                continue
            # Pre-check vertical height over run interior to discard short pill buttons/banners.
            ix1_s = _sx(rx1 + run_w * 0.18)
            ix2_s = max(ix1_s + 1, _sx(rx2 - run_w * 0.18))
            ok, ty_r, by_r = self._measure_slice_vertical_bounds(
                fg_mask,
                bg_mask,
                ix1_s=ix1_s,
                ix2_s=ix2_s,
                core_ry0=core_ry0,
                core_ry1=core_ry1,
                body_anchor_s=body_anchor_s,
                search_y0=search_y0,
                bot_clamp_px=bot_clamp_px,
                scale=scale,
                frame_h=h,
            )
            if not ok or (by_r - ty_r) < min_item_h:
                continue
            if by_r < int(hint.baseline_bot - h * 0.15) or ty_r > int(hint.baseline_top + h * 0.12):
                continue
            plausible_runs.append((rx1, rx2))

        if not plausible_runs or len(plausible_runs) > 2:
            return [], None

        single_max_w = hint.item_width_px * 1.28
        slices: list[tuple[int, int]] = []
        is_overlapping_pair = False

        if len(plausible_runs) == 1:
            rx1, rx2 = plausible_runs[0]
            run_w = rx2 - rx1
            if float(run_w) <= single_max_w:
                slices = [(rx1, rx2)]
            else:
                gray_slab = np.asarray(
                    cv2.cvtColor(bgr[core_y0:core_y1, rx1:rx2], cv2.COLOR_BGR2GRAY),
                    dtype=np.uint8,
                )
                rel_lo = max(12, int(0.50 * hint.pitch))
                rel_hi = run_w - max(12, int(0.50 * hint.item_width_px))
                seam_rel = self._find_internal_sobel_seam(
                    gray_slab,
                    search_rel_x1=rel_lo,
                    search_rel_x2=rel_hi,
                    min_support_ratio=0.50,
                    min_edge_strength=32.0,
                    min_peak_mult=2.2,
                )
                if seam_rel is None:
                    return [], None
                seam_x = rx1 + seam_rel
                left_w = seam_x - rx1
                right_w = rx2 - seam_x
                if (
                    left_w < max(18, int(0.50 * hint.pitch))
                    or right_w < min_run_w
                    or float(left_w) > single_max_w
                    or float(right_w) > single_max_w
                    or (max(left_w, right_w) / float(min(left_w, right_w))) > 2.2
                ):
                    return [], None
                slices = [(rx1, seam_x), (seam_x, rx2)]
                is_overlapping_pair = True
        else:
            # 2 separate runs: neither may be too wide for a single item.
            for rx1, rx2 in plausible_runs:
                if float(rx2 - rx1) > single_max_w:
                    return [], None
            slices = plausible_runs

        raised_delta_px = max(4.0, h * (self._raised_threshold_norm / 1000.0))
        max_raised_px = max(raised_delta_px * 3.0, h * 0.085)
        base_ry = _sy(hint.baseline_top)
        seam_r0 = max(0, base_ry - 2)
        seam_r1 = min(rh, base_ry + 3)

        marks: list[VisualMark] = []
        strip_x1_n = 1000
        strip_y1_n = 1000
        strip_x2_n = 0
        strip_y2_n = 0

        for out_idx, (sx1, sx2) in enumerate(slices, start=1):
            span = max(1, sx2 - sx1)
            # For the rightmost item of an overlapping 2-item split, sample its rightmost
            # unobstructed exposed region so a raised S1 behind S2 never biases S2's top edge.
            if is_overlapping_pair and out_idx == 2:
                left_exposed_w = slices[0][1] - slices[0][0]
                clear_x1 = max(sx1, sx2 - max(18, left_exposed_w))
                clear_span = max(1, sx2 - clear_x1)
                ix1_s = _sx(clear_x1 + clear_span * 0.18)
                ix2_s = max(ix1_s + 1, _sx(sx2 - clear_span * 0.18))
            else:
                ix1_s = _sx(sx1 + span * 0.22)
                ix2_s = max(ix1_s + 1, _sx(sx2 - span * 0.22))

            ok, raw_ty, by_meas = self._measure_slice_vertical_bounds(
                fg_mask,
                bg_mask,
                ix1_s=ix1_s,
                ix2_s=ix2_s,
                core_ry0=core_ry0,
                core_ry1=core_ry1,
                body_anchor_s=body_anchor_s,
                search_y0=search_y0,
                bot_clamp_px=bot_clamp_px,
                scale=scale,
                frame_h=h,
            )
            if not ok and is_overlapping_pair and out_idx == 2:
                # Fall back to standard interior sample if far-right region had heavy ink.
                ix1_s = _sx(sx1 + span * 0.22)
                ix2_s = max(ix1_s + 1, _sx(sx2 - span * 0.22))
                ok, raw_ty, by_meas = self._measure_slice_vertical_bounds(
                    fg_mask,
                    bg_mask,
                    ix1_s=ix1_s,
                    ix2_s=ix2_s,
                    core_ry0=core_ry0,
                    core_ry1=core_ry1,
                    body_anchor_s=body_anchor_s,
                    search_y0=search_y0,
                    bot_clamp_px=bot_clamp_px,
                    scale=scale,
                    frame_h=h,
                )
            if not ok or (by_meas - raw_ty) < min_item_h:
                return [], None

            delta_up = hint.baseline_top - float(raw_ty)
            if delta_up > max_raised_px:
                ty = round(hint.baseline_top)
                is_raised = False
            else:
                ty = raw_ty
                is_raised = delta_up >= raised_delta_px

            if is_raised and is_overlapping_pair and out_idx == 2 and seam_r1 > seam_r0:
                overlap_w = max(12, int(round(hint.item_width_px - hint.pitch)))
                bx1_s = _sx(sx1 + 3)
                bx2_s = max(bx1_s + 1, _sx(min(sx2 - 3, sx1 + overlap_w - 3)))
                if self._has_neighbor_peek_border(
                    sub_gray,
                    fg_mask,
                    bx1_s=bx1_s,
                    bx2_s=bx2_s,
                    seam_r0=seam_r0,
                    seam_r1=seam_r1,
                    fg_luma=hint.fg_luma,
                ):
                    ty = round(hint.baseline_top)
                    is_raised = False

            by = max(ty + 10, by_meas)
            if by - ty < min_item_h:
                return [], None

            if out_idx < len(slices) or len(slices) == 1:
                cx_px = round(0.5 * (sx1 + sx2))
            else:
                cx_px = round(sx1 + min(sx2 - sx1, int(round(hint.pitch * 1.4))) * 0.5)
            cy_px = round(ty + (by - ty) * 0.48)

            nx1 = _clamp_norm(round(sx1 * 1000.0 / max(1, w - 1)))
            ny1 = _clamp_norm(round(ty * 1000.0 / max(1, h - 1)))
            nx2 = _clamp_norm(round(sx2 * 1000.0 / max(1, w - 1)))
            ny2 = _clamp_norm(round(by * 1000.0 / max(1, h - 1)))
            cnx = _clamp_norm(round(cx_px * 1000.0 / max(1, w - 1)))
            cny = _clamp_norm(round(cy_px * 1000.0 / max(1, h - 1)))

            strip_x1_n = min(strip_x1_n, nx1)
            strip_y1_n = min(strip_y1_n, ny1)
            strip_x2_n = max(strip_x2_n, nx2)
            strip_y2_n = max(strip_y2_n, ny2)

            marks.append(
                VisualMark(
                    mark_id=f"S{out_idx}",
                    kind="strip_item",
                    center_norm=(cnx, cny),
                    bbox_norm=(nx1, ny1, nx2, ny2),
                    label="",
                    raised=is_raised,
                    strip_index=out_idx,
                    confidence=0.85,
                )
            )

        return marks, (strip_x1_n, strip_y1_n, strip_x2_n, strip_y2_n)

    def _detect_cold_two_item_strip(
        self,
        bgr: NDArray[np.uint8],
    ) -> tuple[list[VisualMark], tuple[int, int, int, int] | None]:
        """Conservative cold-start detector for a 2-item strip without any prior hint."""
        h, w = int(bgr.shape[0]), int(bgr.shape[1])
        by0 = int(h * 0.68)
        by1 = int(h * 0.91)
        if by1 - by0 < 24:
            return [], None

        min_pitch = max(24, int(w * 0.028))
        max_pitch = max(min_pitch + 6, int(w * 0.14))
        max_slice_w = int(round(max_pitch * 2.4))
        min_item_h = int(h * 0.14) + 1
        max_bot_diff = max(4, int(round(h * 0.045)))

        search_y0 = max(0, by0 - int(h * 0.26))
        search_y1 = min(h, by1 + int(h * 0.09))
        roi_bgr = bgr[search_y0:search_y1, :]
        roi_h = int(roi_bgr.shape[0])
        scale = min(1.0, 640.0 / float(max(1, w)))
        rw = max(1, round(w * scale))
        rh = max(1, round(roi_h * scale))
        roi_small = (
            roi_bgr
            if scale >= 0.999
            else np.asarray(
                cv2.resize(roi_bgr, (rw, rh), interpolation=cv2.INTER_AREA),
                dtype=np.uint8,
            )
        )
        sub_lab = cv2.cvtColor(roi_small, cv2.COLOR_BGR2LAB).astype(np.float32)

        def _sx(px_x: float) -> int:
            return max(0, min(rw - 1, round(px_x * scale)))

        def _sy(px_y: float) -> int:
            return max(0, min(rh - 1, round((px_y - search_y0) * scale)))

        scan_y1 = min(search_y1, max(by1, int(h * 0.96)))
        core_ry0 = _sy(by0)
        core_ry1 = max(core_ry0 + 2, _sy(scan_y1))
        bg_ry0 = 0
        bg_ry1 = max(2, _sy(by0 - int(h * 0.14)))
        bg_patch = sub_lab[bg_ry0:bg_ry1, :]
        if bg_patch.size == 0:
            return [], None
        bg_lab = np.median(bg_patch[::2, ::2].reshape(-1, 3), axis=0)

        dist_bg = np.linalg.norm(sub_lab - bg_lab, axis=2)
        env_x1 = int(w * 0.06)
        env_x2 = int(w * 0.94)
        env_sx1 = _sx(env_x1)
        env_sx2 = min(rw, max(env_sx1 + 2, _sx(env_x2)))

        non_bg_ratio = np.mean(dist_bg[core_ry0:core_ry1, env_sx1:env_sx2] >= 22.0, axis=0)
        raw_runs = _extract_horizontal_runs(
            non_bg_ratio >= 0.40,
            scale=scale,
            x_offset_px=int(round(env_sx1 / scale)),
            max_x_px=env_x2,
            max_gap_px=6,
        )
        runs = [
            (rx1, rx2)
            for rx1, rx2 in raw_runs
            if min_pitch <= (rx2 - rx1) <= int(round(max_pitch * 3.4))
        ]
        if len(runs) not in (1, 2):
            return [], None

        # Estimate dominant foreground LAB from non-background pixels inside candidate slab(s)
        # and enforce >=22 LAB contrast against headroom background.
        fg_samples: list[NDArray[np.float32]] = []
        for rx1, rx2 in runs:
            sx1_s = _sx(rx1)
            sx2_s = max(sx1_s + 1, _sx(rx2))
            patch_lab = sub_lab[core_ry0:core_ry1, sx1_s:sx2_s]
            patch_non_bg = dist_bg[core_ry0:core_ry1, sx1_s:sx2_s] >= 22.0
            fg_px = patch_lab[patch_non_bg]
            if fg_px.size > 0:
                fg_samples.append(fg_px[::2])
        if not fg_samples:
            return [], None
        fg_lab = np.median(np.concatenate(fg_samples, axis=0), axis=0)
        if float(np.linalg.norm(fg_lab - bg_lab)) < 22.0:
            return [], None

        dist_fg = np.linalg.norm(sub_lab - fg_lab, axis=2)
        fg_mask = (dist_fg < dist_bg * 0.85) & (dist_fg < 58.0)
        bg_mask = (dist_bg < 26.0) & (dist_bg < dist_fg)
        sub_gray = cv2.cvtColor(roi_small, cv2.COLOR_BGR2GRAY).astype(np.float32)

        # Locate the active vertical body span of candidate slab(s) so Sobel seam checks run
        # over real item rows rather than empty headroom above lower-mounted trays.
        active_row_spans: list[tuple[int, int]] = []
        for rx1, rx2 in runs:
            sx1_s = _sx(rx1)
            sx2_s = max(sx1_s + 1, _sx(rx2))
            row_fg = np.mean(fg_mask[core_ry0:, sx1_s:sx2_s], axis=1)
            hits = np.where(row_fg >= 0.35)[0]
            if hits.size < 4:
                return [], None
            hit_ry0 = core_ry0 + int(hits[0])
            hit_ry1 = core_ry0 + int(hits[-1]) + 1
            if float(np.mean(fg_mask[hit_ry0:hit_ry1, sx1_s:sx2_s])) < 0.40:
                return [], None
            r0 = search_y0 + round(hit_ry0 / scale)
            r1 = search_y0 + round(hit_ry1 / scale)
            active_row_spans.append((max(search_y0, r0), min(search_y1, r1)))

        slab_y0 = max(search_y0, min(r0 for r0, _ in active_row_spans))
        slab_y1 = min(search_y1, max(r1 for _, r1 in active_row_spans))
        if slab_y1 - slab_y0 < min_item_h:
            return [], None

        band_gray_full = np.asarray(
            cv2.cvtColor(bgr[slab_y0:slab_y1, :], cv2.COLOR_BGR2GRAY), dtype=np.uint8
        )
        slices: list[tuple[int, int]] = []
        is_overlapping_pair = False

        if len(runs) == 1:
            rx1, rx2 = runs[0]
            run_w = rx2 - rx1
            if run_w < int(min_pitch * 1.9):
                return [], None
            if not self._has_vertical_boundary_support(
                band_gray_full, rx1, min_support_ratio=0.50, min_edge_strength=32.0
            ):
                return [], None
            slab_gray = band_gray_full[:, rx1:rx2]
            seam_rel = self._find_internal_sobel_seam(
                slab_gray,
                search_rel_x1=min_pitch,
                search_rel_x2=run_w - min_pitch,
                min_support_ratio=0.50,
                min_edge_strength=36.0,
                min_peak_mult=2.5,
                reject_multi_seam_dist=min_pitch,
            )
            if seam_rel is None:
                return [], None
            seam_x = rx1 + seam_rel
            left_w = seam_x - rx1
            right_w = rx2 - seam_x
            if (
                not (min_pitch <= left_w <= max_slice_w)
                or not (min_pitch <= right_w <= max_slice_w)
                or (max(left_w, right_w) / float(min(left_w, right_w))) > 2.2
            ):
                return [], None
            slices = [(rx1, seam_x), (seam_x, rx2)]
            is_overlapping_pair = True
        else:
            (rx1_a, rx2_a), (rx1_b, rx2_b) = runs
            w_a = rx2_a - rx1_a
            w_b = rx2_b - rx1_b
            gap = rx1_b - rx2_a
            if (
                not (min_pitch <= w_a <= max_slice_w)
                or not (min_pitch <= w_b <= max_slice_w)
                or (max(w_a, w_b) / float(min(w_a, w_b))) > 1.35
                or gap > int(round(max(w_a, w_b) * 1.8))
            ):
                return [], None
            if not (
                self._has_vertical_boundary_support(
                    band_gray_full, rx1_a, min_support_ratio=0.50, min_edge_strength=32.0
                )
                and self._has_vertical_boundary_support(
                    band_gray_full, rx1_b, min_support_ratio=0.50, min_edge_strength=32.0
                )
            ):
                return [], None
            # Reject if either separate slab itself splits into multiple items.
            for rx1, rx2 in runs:
                rw_run = rx2 - rx1
                if rw_run >= int(min_pitch * 2.1):
                    inner_seam = self._find_internal_sobel_seam(
                        band_gray_full[:, rx1:rx2],
                        search_rel_x1=min_pitch,
                        search_rel_x2=rw_run - min_pitch,
                        min_support_ratio=0.50,
                        min_edge_strength=36.0,
                        min_peak_mult=2.5,
                    )
                    if inner_seam is not None:
                        return [], None
            slices = runs

        slab_ry0 = _sy(slab_y0)
        slab_ry1 = max(slab_ry0 + 2, _sy(slab_y1))
        body_anchor_s = max(slab_ry0, min(slab_ry1 - 1, (slab_ry0 + slab_ry1) // 2))
        top_ys: list[int] = []
        bot_ys: list[int] = []

        for idx, (sx1, sx2) in enumerate(slices):
            span = max(1, sx2 - sx1)
            if is_overlapping_pair and idx == 1:
                left_exposed_w = slices[0][1] - slices[0][0]
                clear_x1 = max(sx1, sx2 - max(18, left_exposed_w))
                clear_span = max(1, sx2 - clear_x1)
                ix1_s = _sx(clear_x1 + clear_span * 0.18)
                ix2_s = max(ix1_s + 1, _sx(sx2 - clear_span * 0.18))
            else:
                ix1_s = _sx(sx1 + span * 0.22)
                ix2_s = max(ix1_s + 1, _sx(sx2 - span * 0.22))

            ok, ty_meas, by_meas = self._measure_slice_vertical_bounds(
                fg_mask,
                bg_mask,
                ix1_s=ix1_s,
                ix2_s=ix2_s,
                core_ry0=slab_ry0,
                core_ry1=slab_ry1,
                body_anchor_s=body_anchor_s,
                search_y0=search_y0,
                bot_clamp_px=search_y1 - 1,
                scale=scale,
                frame_h=h,
            )
            if not ok and is_overlapping_pair and idx == 1:
                ix1_s = _sx(sx1 + span * 0.22)
                ix2_s = max(ix1_s + 1, _sx(sx2 - span * 0.22))
                ok, ty_meas, by_meas = self._measure_slice_vertical_bounds(
                    fg_mask,
                    bg_mask,
                    ix1_s=ix1_s,
                    ix2_s=ix2_s,
                    core_ry0=slab_ry0,
                    core_ry1=slab_ry1,
                    body_anchor_s=body_anchor_s,
                    search_y0=search_y0,
                    bot_clamp_px=search_y1 - 1,
                    scale=scale,
                    frame_h=h,
                )
            item_h = by_meas - ty_meas
            if (
                not ok
                or item_h < min_item_h
                or ty_meas < int(h * 0.42)
                or (item_h / float(max(1, span))) < 0.45
            ):
                return [], None
            top_ys.append(ty_meas)
            bot_ys.append(by_meas)

        # Bottom edges and heights must align closely (handles ~26px raised item at 720h).
        if abs(bot_ys[0] - bot_ys[1]) > max_bot_diff:
            return [], None
        h0 = bot_ys[0] - top_ys[0]
        h1 = bot_ys[1] - top_ys[1]
        if abs(h0 - h1) > max(8, max_bot_diff):
            return [], None

        baseline_top = float(max(top_ys[0], top_ys[1]))
        raised_delta_px = max(4.0, h * (self._raised_threshold_norm / 1000.0))
        max_raised_px = max(raised_delta_px * 3.0, h * 0.085)
        fg_luma = float(
            np.median(
                sub_gray[
                    core_ry0:core_ry1,
                    _sx(slices[0][0]) : max(_sx(slices[0][0]) + 1, _sx(slices[-1][1])),
                ][::2, ::2]
            )
        )
        base_ry = _sy(baseline_top)
        seam_r0 = max(0, base_ry - 2)
        seam_r1 = min(rh, base_ry + 3)

        marks: list[VisualMark] = []
        strip_x1_n = 1000
        strip_y1_n = 1000
        strip_x2_n = 0
        strip_y2_n = 0
        pitch_est = float(slices[1][0] - slices[0][0])

        for out_idx, (sx1, sx2) in enumerate(slices, start=1):
            raw_ty = top_ys[out_idx - 1]
            delta_up = baseline_top - float(raw_ty)
            if delta_up > max_raised_px:
                ty = round(baseline_top)
                is_raised = False
            else:
                ty = raw_ty
                is_raised = delta_up >= raised_delta_px
            if is_raised and is_overlapping_pair and out_idx == 2 and seam_r1 > seam_r0:
                bx1_s = _sx(sx1 + 3)
                bx2_s = max(bx1_s + 1, _sx(min(sx2 - 3, sx1 + int(round(pitch_est)) - 3)))
                if self._has_neighbor_peek_border(
                    sub_gray,
                    fg_mask,
                    bx1_s=bx1_s,
                    bx2_s=bx2_s,
                    seam_r0=seam_r0,
                    seam_r1=seam_r1,
                    fg_luma=fg_luma,
                ):
                    ty = round(baseline_top)
                    is_raised = False

            by = max(ty + 10, bot_ys[out_idx - 1])
            if out_idx == 1:
                cx_px = round(0.5 * (sx1 + sx2))
            else:
                cx_px = round(sx1 + min(sx2 - sx1, int(round(pitch_est * 1.4))) * 0.5)
            cy_px = round(ty + (by - ty) * 0.48)

            nx1 = _clamp_norm(round(sx1 * 1000.0 / max(1, w - 1)))
            ny1 = _clamp_norm(round(ty * 1000.0 / max(1, h - 1)))
            nx2 = _clamp_norm(round(sx2 * 1000.0 / max(1, w - 1)))
            ny2 = _clamp_norm(round(by * 1000.0 / max(1, h - 1)))
            cnx = _clamp_norm(round(cx_px * 1000.0 / max(1, w - 1)))
            cny = _clamp_norm(round(cy_px * 1000.0 / max(1, h - 1)))

            strip_x1_n = min(strip_x1_n, nx1)
            strip_y1_n = min(strip_y1_n, ny1)
            strip_x2_n = max(strip_x2_n, nx2)
            strip_y2_n = max(strip_y2_n, ny2)

            marks.append(
                VisualMark(
                    mark_id=f"S{out_idx}",
                    kind="strip_item",
                    center_norm=(cnx, cny),
                    bbox_norm=(nx1, ny1, nx2, ny2),
                    label="",
                    raised=is_raised,
                    strip_index=out_idx,
                    confidence=0.80,
                )
            )

        return marks, (strip_x1_n, strip_y1_n, strip_x2_n, strip_y2_n)

    @staticmethod
    def _extract_strip_boundaries(col_gx: NDArray[np.float32], pitch: float) -> list[float]:
        smooth = _smooth_1d(col_gx)
        n = int(smooth.size)
        pos_vals = smooth[smooth > 0]
        if pos_vals.size == 0:
            return []
        thr = max(float(np.percentile(pos_vals, 72)), float(np.max(smooth)) * 0.18)
        min_dist = max(4, int(pitch * 0.65))

        peaks: list[tuple[int, float]] = []
        for x in range(2, n - 2):
            v = float(smooth[x])
            if v >= thr and v >= float(smooth[x - 1]) and v >= float(smooth[x + 1]):
                if not peaks or x - peaks[-1][0] >= min_dist:
                    peaks.append((x, v))
                elif v > peaks[-1][1]:
                    peaks[-1] = (x, v)
        if len(peaks) < 3:
            return []

        xs = [_refine_subpixel_peak(smooth, idx) for idx, _ in peaks]
        tol = max(2.5, pitch * 0.22)

        # Build phase-aligned modular lattices across interior gaps up to 5*pitch so a toast or
        # highlighted region in the middle of a strip never truncates the rest of the items.
        best_chain: list[float] = []
        best_support = 0
        for anchor in xs:
            aligned: list[float] = []
            for pos_x in xs:
                offset = pos_x - anchor
                k_float = offset / pitch
                k_int = round(k_float)
                if abs(offset - k_int * pitch) <= tol:
                    aligned.append(pos_x)
            if len(aligned) < 3:
                continue

            # Split aligned peaks only on large breaks (> 5.5*pitch) and bridge interior gaps.
            runs: list[tuple[int, list[float]]] = []
            cur: list[float] = [aligned[0]]
            support = 1
            for idx_x in range(1, len(aligned)):
                pos_x = aligned[idx_x]
                gap = pos_x - cur[-1]
                steps = round(gap / pitch)
                has_next_step = (
                    idx_x + 1 < len(aligned)
                    and 1 <= round((aligned[idx_x + 1] - pos_x) / pitch) <= 2
                    and abs(
                        (aligned[idx_x + 1] - pos_x)
                        - round((aligned[idx_x + 1] - pos_x) / pitch) * pitch
                    )
                    <= tol
                )
                if steps == 1 and abs(gap - pitch) <= tol:
                    cur.append(pos_x)
                    support += 1
                elif (
                    2 <= steps <= 5
                    and abs(gap - steps * pitch) <= max(tol, pitch * 0.18 * steps)
                    and (steps <= 2 or has_next_step or len(cur) >= 3)
                ):
                    step_w = gap / float(steps)
                    for _j in range(1, steps):
                        cur.append(cur[-1] + step_w)
                    cur.append(pos_x)
                    support += 1
                else:
                    runs.append((support, cur))
                    cur = [pos_x]
                    support = 1
            runs.append((support, cur))
            cand_support, cand_chain = max(runs, key=lambda item: (item[0], len(item[1])))
            if (cand_support, len(cand_chain)) > (best_support, len(best_chain)):
                best_support = cand_support
                best_chain = cand_chain
        return best_chain if len(best_chain) >= 3 else []

    def detect_buttons(
        self,
        frame_bgr: NDArray[np.uint8],
        *,
        exclude_boxes: Sequence[tuple[int, int, int, int]] = (),
        strip_bbox: tuple[int, int, int, int] | None = None,
    ) -> list[VisualMark]:
        """Detect salient interactive controls (rounded/pill buttons) in < 10 ms pure CV."""
        bgr = _to_bgr(frame_bgr)
        h, w = int(bgr.shape[0]), int(bgr.shape[1])
        if w < 64 or h < 64:
            return []

        scale = min(1.0, float(self._button_max_work_side) / float(max(w, h)))
        sw = max(1, round(w * scale))
        sh = max(1, round(h * scale))
        small = (
            bgr
            if scale >= 0.999
            else np.asarray(cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA), dtype=np.uint8)
        )
        lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB).astype(np.float32)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        blur = cv2.GaussianBlur(gray, (3, 3), 0)

        # Pass A: LAB chroma + luminance gradient catches high-contrast colored controls.
        gx_l = cv2.Sobel(lab[:, :, 0], cv2.CV_32F, 1, 0, ksize=3)
        gy_l = cv2.Sobel(lab[:, :, 0], cv2.CV_32F, 0, 1, ksize=3)
        gx_a = cv2.Sobel(lab[:, :, 1], cv2.CV_32F, 1, 0, ksize=3)
        gy_a = cv2.Sobel(lab[:, :, 1], cv2.CV_32F, 0, 1, ksize=3)
        gx_b = cv2.Sobel(lab[:, :, 2], cv2.CV_32F, 1, 0, ksize=3)
        gy_b = cv2.Sobel(lab[:, :, 2], cv2.CV_32F, 0, 1, ksize=3)
        grad = np.sqrt(
            gx_l * gx_l
            + gy_l * gy_l
            + 2.0 * (gx_a * gx_a + gy_a * gy_a + gx_b * gx_b + gy_b * gy_b)
        )
        thr = max(30.0, float(np.percentile(grad, 84)))
        edges_a = (grad > thr).astype(np.uint8) * 255

        # Pass B: Luminance Canny catches same-hue brighter/darker pill buttons.
        edges_b = cv2.Canny(blur, 35, 105)
        k3 = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))

        raw_cands: list[tuple[int, int, int, int, float]] = []
        for mask in (
            cv2.morphologyEx(edges_a, cv2.MORPH_CLOSE, k3),
            cv2.morphologyEx(edges_b, cv2.MORPH_CLOSE, k3),
        ):
            cnts, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
            for c in cnts:
                x, y, bw, bh = cv2.boundingRect(c)
                wn = bw / float(sw)
                hn = bh / float(sh)
                ar = bw / float(max(1, bh))
                if not (0.045 <= wn <= 0.28 and 0.035 <= hn <= 0.14 and 1.15 <= ar <= 5.5):
                    continue
                area = float(cv2.contourArea(c))
                fill = area / float(max(1, bw * bh))
                if fill < 0.72:
                    continue

                nx1 = _clamp_norm(round(x * 1000.0 / max(1, sw - 1)))
                ny1 = _clamp_norm(round(y * 1000.0 / max(1, sh - 1)))
                nx2 = _clamp_norm(round((x + bw) * 1000.0 / max(1, sw - 1)))
                ny2 = _clamp_norm(round((y + bh) * 1000.0 / max(1, sh - 1)))
                cnx = (nx1 + nx2) // 2
                cny = (ny1 + ny2) // 2

                if any(
                    ex1 <= cnx <= ex2 and ey1 <= cny <= ey2
                    for ex1, ey1, ex2, ey2 in exclude_boxes
                ):
                    continue
                if (
                    strip_bbox is not None
                    and (strip_bbox[0] - 20) <= cnx <= (strip_bbox[2] + 20)
                    and cny >= (strip_bbox[3] - 25)
                ):
                    continue

                pad = max(3, round(min(bw, bh) * 0.28))
                rx1, ry1 = max(0, x - pad), max(0, y - pad)
                rx2, ry2 = min(sw, x + bw + pad), min(sh, y + bh + pad)
                inner = lab[y + 2 : max(y + 3, y + bh - 2), x + 2 : max(x + 3, x + bw - 2)]
                if inner.size == 0:
                    continue
                halo_means: list[NDArray[np.float32]] = []
                if ry1 < y:
                    halo_means.append(np.mean(lab[ry1:y, rx1:rx2], axis=(0, 1)))
                if y + bh < ry2:
                    halo_means.append(np.mean(lab[y + bh : ry2, rx1:rx2], axis=(0, 1)))
                if rx1 < x:
                    halo_means.append(np.mean(lab[y : y + bh, rx1:x], axis=(0, 1)))
                if x + bw < rx2:
                    halo_means.append(np.mean(lab[y : y + bh, x + bw : rx2], axis=(0, 1)))
                if not halo_means:
                    continue
                in_mean = np.mean(inner, axis=(0, 1))
                ha_med = np.median(np.stack(halo_means, axis=0), axis=0)
                delta_e = float(np.linalg.norm(in_mean - ha_med))
                if delta_e < 14.0:
                    continue
                # Solid interactive controls have cohesive non-background interior and top/bottom
                # pill edges; borderless floating text stamps leak backdrop pixels between strokes.
                inner_dists = np.linalg.norm(inner - ha_med, axis=2)
                ih, iw = int(inner.shape[0]), int(inner.shape[1])
                c0, c1 = iw // 6, max(iw // 6 + 1, (iw * 5) // 6)
                top_band = inner_dists[: max(1, ih // 5), c0:c1]
                bot_band = inner_dists[min(ih - 1, (ih * 4) // 5) :, c0:c1]
                if (
                    float(np.mean(inner_dists >= 16.0)) < 0.78
                    or float(np.mean(top_band >= 16.0)) < 0.82
                    or float(np.mean(bot_band >= 16.0)) < 0.82
                ):
                    continue
                raw_cands.append((nx1, ny1, nx2, ny2, delta_e))

        # Non-maximum suppression keeping highest-contrast controls.
        raw_cands.sort(key=lambda item: -item[4])
        kept: list[tuple[int, int, int, int, float]] = []
        for cand in raw_cands:
            x1, y1, x2, y2, _ = cand
            area_c = max(1, (x2 - x1) * (y2 - y1))
            if any(
                (
                    max(0, min(x2, k[2]) - max(x1, k[0]))
                    * max(0, min(y2, k[3]) - max(y1, k[1]))
                    / float(min(area_c, max(1, (k[2] - k[0]) * (k[3] - k[1]))))
                )
                > 0.45
                for k in kept
            ):
                continue
            kept.append(cand)

        kept.sort(key=lambda b: (b[1] // 60, b[0]))

        marks: list[VisualMark] = []
        for idx, (nx1, ny1, nx2, ny2, delta_e) in enumerate(kept[:16], start=1):
            cnx = (nx1 + nx2) // 2
            cny = (ny1 + ny2) // 2
            # Primary workspace action controls: when a bottom strip exists, bind tightly to
            # the control band directly above it; otherwise exclude upper status banners (y<450).
            if strip_bbox is not None:
                is_action_bar = (
                    max(450, strip_bbox[1] - 210) <= cny <= (strip_bbox[1] - 12)
                    and (90 <= cnx <= 910)
                )
            else:
                is_action_bar = (450 <= cny <= 905) and (90 <= cnx <= 910)
            conf = min(1.0, max(0.55, delta_e / 80.0))
            marks.append(
                VisualMark(
                    mark_id=f"B{idx}",
                    kind="button",
                    center_norm=(cnx, cny),
                    bbox_norm=(nx1, ny1, nx2, ny2),
                    label="",
                    raised=False,
                    strip_index=None,
                    confidence=conf,
                    action_bar=is_action_bar,
                )
            )
        return marks


# ---------------------------------------------------------------------------
# 3. LocalOcrBridge (Lazy RapidOCR singleton + graceful pure-OpenCV fallback)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RawOcrBox:
    text: str
    score: float
    bbox_norm: tuple[int, int, int, int]
    center_norm: tuple[int, int]


_SINGLETON_LOCK = threading.Lock()
_SINGLETON_ENGINE: Any | None = None
_SINGLETON_INIT_FAILED = False


def _get_shared_rapidocr_engine(max_side: int) -> Any | None:
    global _SINGLETON_ENGINE, _SINGLETON_INIT_FAILED
    if _SINGLETON_ENGINE is not None:
        return _SINGLETON_ENGINE
    if _SINGLETON_INIT_FAILED:
        return None
    with _SINGLETON_LOCK:
        if _SINGLETON_ENGINE is not None:
            return _SINGLETON_ENGINE
        if _SINGLETON_INIT_FAILED:
            return None
        try:
            mod = importlib.import_module("rapidocr_onnxruntime")
            rapid_cls = cast(Any, mod).RapidOCR
            threads = min(8, max(2, (os.cpu_count() or 4) // 2))
            _SINGLETON_ENGINE = rapid_cls(
                use_cls=False,
                intra_op_num_threads=threads,
                inter_op_num_threads=1,
                det_limit_side_len=max_side,
                rec_batch_num=6,
            )
            return _SINGLETON_ENGINE
        except Exception as exc:
            _SINGLETON_INIT_FAILED = True
            logger.warning("RapidOCR unavailable; falling back to pure OpenCV grounding: %s", exc)
            return None


class LocalOcrBridge:
    """Lazy Apache-2.0 RapidOCR wrapper mapping boxes to [0..1000] with graceful fallback."""

    def __init__(
        self,
        *,
        enable_ocr: bool = True,
        max_side: int = 736,
        min_score: float = 0.50,
        engine_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._enable_ocr = enable_ocr
        self._max_side = max(256, max_side)
        self._min_score = min_score
        self._engine_factory = engine_factory
        self._custom_engine: Any | None = None
        self._custom_failed = False
        self._lock = threading.Lock()
        self._last_cache: tuple[str, tuple[RawOcrBox, ...]] | None = None
        self._crop_cache: OrderedDict[bytes, tuple[str, float]] = OrderedDict()
        self._max_crop_cache = 128

    def clear_cache(self) -> None:
        """Clear in-memory full-frame and ROI crop OCR caches."""
        self._last_cache = None
        with self._lock:
            self._crop_cache.clear()

    def _resolve_engine(self) -> Any | None:
        if self._engine_factory is None:
            return _get_shared_rapidocr_engine(self._max_side)
        if self._custom_engine is not None:
            return self._custom_engine
        if self._custom_failed:
            return None
        with self._lock:
            if self._custom_engine is not None:
                return self._custom_engine
            if self._custom_failed:
                return None
            try:
                self._custom_engine = self._engine_factory()
                return self._custom_engine
            except Exception as exc:
                self._custom_failed = True
                logger.warning("Custom OCR engine failed to initialize: %s", exc)
                return None

    def recognize(
        self,
        frame_bgr: NDArray[np.uint8],
        *,
        scene_hash: str | None = None,
        enable_ocr: bool | None = None,
    ) -> tuple[tuple[RawOcrBox, ...], float]:
        """Run local OCR and return normalized boxes plus elapsed milliseconds."""
        active = self._enable_ocr if enable_ocr is None else enable_ocr
        if not active:
            return (), 0.0

        cache = self._last_cache
        if scene_hash is not None and cache is not None and cache[0] == scene_hash:
            return cache[1], 0.0

        engine = self._resolve_engine()
        if engine is None:
            return (), 0.0

        bgr = _to_bgr(frame_bgr)
        h, w = int(bgr.shape[0]), int(bgr.shape[1])
        scale = min(1.0, float(self._max_side) / float(max(w, h)))
        sw = max(1, round(w * scale))
        sh = max(1, round(h * scale))
        work = (
            bgr
            if scale >= 0.999
            else np.asarray(cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA), dtype=np.uint8)
        )

        t0 = time.perf_counter()
        try:
            raw_out = engine(work, use_det=True, use_cls=False, use_rec=True)
        except TypeError:
            try:
                raw_out = engine(work)
            except Exception as exc:
                logger.warning("OCR inference failed; degrading gracefully: %s", exc)
                return (), (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            logger.warning("OCR inference failed; degrading gracefully: %s", exc)
            return (), (time.perf_counter() - t0) * 1000.0
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        items = raw_out[0] if isinstance(raw_out, tuple) and len(raw_out) >= 1 else raw_out
        if not items:
            boxes: tuple[RawOcrBox, ...] = ()
        else:
            parsed: list[RawOcrBox] = []
            for entry in items:
                if not isinstance(entry, (list, tuple)) or len(entry) < 3:
                    continue
                pts, text_raw, score_raw = entry[0], entry[1], entry[2]
                text = str(text_raw).strip()
                if not text:
                    continue
                try:
                    score = float(score_raw)
                except (TypeError, ValueError):
                    continue
                if score < self._min_score:
                    continue
                try:
                    xs = [float(p[0]) for p in pts]
                    ys = [float(p[1]) for p in pts]
                except Exception:
                    continue
                if not xs or not ys:
                    continue
                nx1 = _clamp_norm(round(min(xs) * 1000.0 / max(1, sw - 1)))
                ny1 = _clamp_norm(round(min(ys) * 1000.0 / max(1, sh - 1)))
                nx2 = _clamp_norm(round(max(xs) * 1000.0 / max(1, sw - 1)))
                ny2 = _clamp_norm(round(max(ys) * 1000.0 / max(1, sh - 1)))
                parsed.append(
                    RawOcrBox(
                        text=text,
                        score=score,
                        bbox_norm=(nx1, ny1, nx2, ny2),
                        center_norm=((nx1 + nx2) // 2, (ny1 + ny2) // 2),
                    )
                )
            boxes = tuple(parsed)

        if scene_hash is not None:
            self._last_cache = (scene_hash, boxes)
        return boxes, elapsed_ms

    def recognize_crops(
        self,
        crops: Sequence[tuple[str, NDArray[np.uint8], tuple[int, int, int, int]]],
        *,
        enable_ocr: bool | None = None,
    ) -> tuple[dict[str, tuple[str, float]], tuple[dict[str, Any], ...], float]:
        """Run rec-only OCR (skipping full-frame det) on CV-detected ROI crops.

        Each entry in ``crops`` is ``(target_id, crop_bgr, bbox_norm)``.
        Returns ``(labels_by_id, ocr_token_dicts, elapsed_ms)``.
        """
        active = self._enable_ocr if enable_ocr is None else enable_ocr
        if not active or not crops:
            return {}, (), 0.0

        engine = self._resolve_engine()
        if engine is None:
            return {}, (), 0.0

        t0 = time.perf_counter()
        labels: dict[str, tuple[str, float]] = {}
        token_dicts: list[dict[str, Any]] = []

        for target_id, crop_bgr, bbox_norm in crops:
            if crop_bgr.size == 0 or crop_bgr.shape[0] < 4 or crop_bgr.shape[1] < 4:
                continue
            crop_key = hashlib.blake2b(
                f"{crop_bgr.shape[0]}x{crop_bgr.shape[1]}:".encode("ascii") + crop_bgr.tobytes(),
                digest_size=12,
            ).digest()

            cached: tuple[str, float] | None = None
            with self._lock:
                if crop_key in self._crop_cache:
                    self._crop_cache.move_to_end(crop_key)
                    cached = self._crop_cache[crop_key]

            if cached is not None:
                text, score = cached
            else:
                text, score = self._rec_single_crop(engine, crop_bgr)
                with self._lock:
                    self._crop_cache[crop_key] = (text, score)
                    self._crop_cache.move_to_end(crop_key)
                    while len(self._crop_cache) > self._max_crop_cache:
                        self._crop_cache.popitem(last=False)

            if not text or score < self._min_score:
                continue

            labels[target_id] = (text, score)
            nx1, ny1, nx2, ny2 = bbox_norm
            token_dicts.append(
                {
                    "text": text,
                    "score": round(score, 3),
                    "center": [(nx1 + nx2) // 2, (ny1 + ny2) // 2],
                    "bbox": [nx1, ny1, nx2, ny2],
                    "bound_to": target_id,
                }
            )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return labels, tuple(token_dicts), elapsed_ms

    @staticmethod
    def _rec_single_crop(engine: Any, crop_bgr: NDArray[np.uint8]) -> tuple[str, float]:
        try:
            raw_out = engine(crop_bgr, use_det=False, use_cls=False, use_rec=True)
        except TypeError:
            try:
                raw_out = engine(crop_bgr)
            except Exception as exc:
                logger.warning("ROI OCR inference failed; degrading gracefully: %s", exc)
                return "", 0.0
        except Exception as exc:
            logger.warning("ROI OCR inference failed; degrading gracefully: %s", exc)
            return "", 0.0

        items = raw_out[0] if isinstance(raw_out, tuple) and len(raw_out) >= 1 else raw_out
        if not items or not isinstance(items, (list, tuple)):
            return "", 0.0
        first = items[0]
        if not isinstance(first, (list, tuple)):
            return "", 0.0
        if len(first) == 2:
            text_raw, score_raw = first[0], first[1]
        elif len(first) >= 3:
            text_raw, score_raw = first[1], first[2]
        else:
            return "", 0.0
        text = str(text_raw).strip()
        try:
            score = float(score_raw)
        except (TypeError, ValueError):
            return "", 0.0
        return text, score


def _bind_ocr_tokens(
    ocr_boxes: Sequence[RawOcrBox],
    buttons: list[VisualMark],
    strip_items: list[VisualMark],
    grid: DetectedGrid | None,
) -> tuple[
    list[VisualMark],
    list[VisualMark],
    DetectedGrid | None,
    list[VisualMark],
    tuple[dict[str, Any], ...],
]:
    """Bind OCR boxes to buttons, strip items, and grid intersections; emit remainder as T*."""
    btn_labels: dict[str, list[tuple[int, str]]] = {b.mark_id: [] for b in buttons}
    strip_labels: dict[str, list[tuple[int, str]]] = {s.mark_id: [] for s in strip_items}
    grid_cells = {k: dict(v) for k, v in grid.cells.items()} if grid is not None else {}

    token_dicts: list[dict[str, Any]] = []
    unattached: list[RawOcrBox] = []

    for box in ocr_boxes:
        bx1, by1, bx2, by2 = box.bbox_norm
        cx, cy = box.center_norm
        bound_to: str | None = None

        # 1. Bind to buttons (with gentle padding so text near pill edges attaches cleanly).
        for b in buttons:
            x1, y1, x2, y2 = b.bbox_norm
            if (x1 - 12) <= cx <= (x2 + 12) and (y1 - 10) <= cy <= (y2 + 10):
                btn_labels[b.mark_id].append((cx, box.text))
                bound_to = b.mark_id
                break

        # 2. Bind to strip items (supporting both single-slice and wide multi-slice OCR boxes).
        if bound_to is None and strip_items:
            strip_y1 = min(s.bbox_norm[1] for s in strip_items) - 10
            strip_y2 = max(s.bbox_norm[3] for s in strip_items) - 4
            if strip_y1 <= cy <= strip_y2:
                covered = [
                    s
                    for s in strip_items
                    if (
                        (s.bbox_norm[1] - 10) <= cy <= (s.bbox_norm[3] - 4)
                        and (
                            min(bx2, s.bbox_norm[2]) - max(bx1, s.bbox_norm[0])
                            >= max(4, int((s.bbox_norm[2] - s.bbox_norm[0]) * 0.25))
                        )
                    )
                ]
                if len(covered) == 1:
                    target = covered[0]
                    strip_labels[target.mark_id].append((by1, box.text))
                    bound_to = target.mark_id
                elif len(covered) >= 2:
                    ws_parts = [p for p in box.text.split() if p]
                    unit_parts = _MULTI_SLICE_UNIT_RE.findall(box.text)
                    assigned: list[str] | None = None
                    if len(ws_parts) == len(covered):
                        assigned = ws_parts
                    elif len(unit_parts) == len(covered):
                        assigned = unit_parts
                    if assigned is not None:
                        for item, piece in zip(covered, assigned, strict=True):
                            strip_labels[item.mark_id].append((by1, piece))
                        bound_to = f"{covered[0].mark_id}..{covered[-1].mark_id}"

        # 3. Bind to nearest grid intersection if within 0.45 pitch.
        if bound_to is None and grid is not None:
            gx1, gy1, gx2, gy2 = grid.bbox_norm
            col_pitch = (
                float(np.median(np.diff(grid.col_centers_norm)))
                if len(grid.col_centers_norm) > 1
                else 40.0
            )
            row_pitch = (
                float(np.median(np.diff(grid.row_centers_norm)))
                if len(grid.row_centers_norm) > 1
                else 40.0
            )
            pad_x = max(12.0, col_pitch * 0.45)
            pad_y = max(12.0, row_pitch * 0.45)
            if (gx1 - pad_x) <= cx <= (gx2 + pad_x) and (gy1 - pad_y) <= cy <= (gy2 + pad_y):
                best_ci = min(
                    range(len(grid.col_centers_norm)),
                    key=lambda i: abs(grid.col_centers_norm[i] - cx),
                )
                best_ri = min(
                    range(len(grid.row_centers_norm)),
                    key=lambda i: abs(grid.row_centers_norm[i] - cy),
                )
                if (
                    abs(grid.col_centers_norm[best_ci] - cx) <= pad_x
                    and abs(grid.row_centers_norm[best_ri] - cy) <= pad_y
                ):
                    coord = grid_coord_name(best_ci, best_ri)
                    cell = grid_cells.get(coord)
                    if cell is None:
                        cell = {
                            "state": "labeled",
                            "label": box.text,
                            "xy": [grid.col_centers_norm[best_ci], grid.row_centers_norm[best_ri]],
                        }
                    else:
                        prev_lbl = str(cell.get("label", ""))
                        cell["label"] = f"{prev_lbl} {box.text}".strip() if prev_lbl else box.text
                    grid_cells[coord] = cell
                    bound_to = coord

        token_dicts.append(
            {
                "text": box.text,
                "score": round(box.score, 3),
                "center": [cx, cy],
                "bbox": [bx1, by1, bx2, by2],
                "bound_to": bound_to,
            }
        )
        if bound_to is None:
            unattached.append(box)

    bound_buttons = [
        replace(
            b,
            label=" ".join(
                text for _, text in sorted(btn_labels[b.mark_id], key=lambda item: item[0])
            ),
        )
        for b in buttons
    ]
    bound_strip = [
        replace(
            s,
            label=" ".join(
                text for _, text in sorted(strip_labels[s.mark_id], key=lambda item: item[0])
            ),
        )
        for s in strip_items
    ]
    bound_grid = (
        DetectedGrid(
            cols=grid.cols,
            rows=grid.rows,
            col_centers_norm=grid.col_centers_norm,
            row_centers_norm=grid.row_centers_norm,
            cells=grid_cells,
            bbox_norm=grid.bbox_norm,
        )
        if grid is not None
        else None
    )

    unattached.sort(key=lambda b: (b.center_norm[1] // 40, b.center_norm[0]))
    text_marks: list[VisualMark] = []
    for idx, box in enumerate(unattached[:40], start=1):
        text_marks.append(
            VisualMark(
                mark_id=f"T{idx}",
                kind="text_anchor",
                center_norm=box.center_norm,
                bbox_norm=box.bbox_norm,
                label=box.text,
                raised=False,
                strip_index=None,
                confidence=box.score,
            )
        )

    return bound_buttons, bound_strip, bound_grid, text_marks, tuple(token_dicts)


# ---------------------------------------------------------------------------
# 4. SceneGrounder Orchestrator
# ---------------------------------------------------------------------------


class SceneGrounder:
    """Orchestrates GridLatticeDetector, StripAndControlDetector, and LocalOcrBridge."""

    def __init__(
        self,
        *,
        enable_ocr: bool = True,
        ocr_bridge: LocalOcrBridge | None = None,
        grid_detector: GridLatticeDetector | None = None,
        strip_detector: StripAndControlDetector | None = None,
    ) -> None:
        self._enable_ocr = enable_ocr
        self._ocr = ocr_bridge if ocr_bridge is not None else LocalOcrBridge(enable_ocr=enable_ocr)
        self._grid = grid_detector if grid_detector is not None else GridLatticeDetector()
        self._strip = strip_detector if strip_detector is not None else StripAndControlDetector()

    def reset_hint(self) -> None:
        """Clear cached strip hint state so prior-window appearance cannot bleed across switches."""
        self._strip.reset_hint()

    def detect_controls_only(self, frame_bgr: NDArray[np.uint8]) -> tuple[VisualMark, ...]:
        """Fast pure-CV control detection (< 15 ms, zero OCR) for turn-ready idle gating."""
        return tuple(self._strip.detect_buttons(frame_bgr))

    def detect_strip_only(self, frame_bgr: NDArray[np.uint8]) -> tuple[VisualMark, ...]:
        """Fast pure-CV strip detection (< 15 ms, zero OCR) for live multi-select state checks."""
        items, _ = self._strip.detect_strip(frame_bgr, update_hint=False)
        return tuple(items)

    def control_signature(self, frame_bgr: NDArray[np.uint8]) -> frozenset[str]:
        """Fast quantized action-bar signature (< 15 ms) directly compatible with idle gates."""
        return _control_signature_from_marks(self.detect_controls_only(frame_bgr))

    def ground(
        self,
        frame_bgr: NDArray[np.uint8],
        *,
        enable_ocr: bool | None = None,
        ocr_mode: OcrMode = "full",
    ) -> ScenePerceptionPacket:
        """Run full universal grounding and return an immutable ScenePerceptionPacket.

        ``ocr_mode="full"`` runs whole-frame OCR detection + recognition (including unattached
        ``T*`` HUD tokens). ``ocr_mode="roi"`` skips full-frame detection and runs fast
        recognition-only OCR directly on CV-detected ``B*``, ``S*`` corner, and occupied grid
        cell crops.
        """
        if ocr_mode not in ("full", "roi"):
            raise ValueError(f"ocr_mode must be 'full' or 'roi', got {ocr_mode!r}")
        bgr = _to_bgr(frame_bgr)
        h, w = int(bgr.shape[0]), int(bgr.shape[1])

        t_cv0 = time.perf_counter()
        scene_hash = compute_scene_hash(bgr)
        grid = self._grid.detect(bgr)
        strip_items, strip_bbox = self._strip.detect_strip(bgr, update_hint=True)
        exclude_boxes: list[tuple[int, int, int, int]] = []
        if strip_bbox is not None:
            exclude_boxes.append(strip_bbox)
        if grid is not None:
            exclude_boxes.append(grid.bbox_norm)
        buttons = self._strip.detect_buttons(
            bgr, exclude_boxes=exclude_boxes, strip_bbox=strip_bbox
        )
        cv_ms = (time.perf_counter() - t_cv0) * 1000.0

        use_ocr = self._enable_ocr if enable_ocr is None else enable_ocr
        bound_grid: DetectedGrid | None
        if not use_ocr:
            ocr_ms = 0.0
            bound_buttons = buttons
            bound_strip = strip_items
            bound_grid = grid
            text_marks: list[VisualMark] = []
            token_dicts: tuple[dict[str, Any], ...] = ()
        elif ocr_mode == "roi":
            roi_crops = _extract_roi_ocr_crops(bgr, buttons, strip_items, grid)
            roi_labels, token_dicts, ocr_ms = self._ocr.recognize_crops(
                roi_crops,
                enable_ocr=True,
            )
            # Vertical stacked text fallback ONLY for low-confidence or empty narrow strip headers.
            vert_crops = _extract_vertical_strip_fallback_crops(bgr, strip_items, roi_labels)
            if vert_crops:
                vert_labels, vert_tokens, vert_ms = self._ocr.recognize_crops(
                    vert_crops,
                    enable_ocr=True,
                )
                ocr_ms += vert_ms
                updated_tokens = list(token_dicts)
                vert_token_map = {str(t.get("bound_to", "")): t for t in vert_tokens}
                for mark_id, (vtext, vscore) in vert_labels.items():
                    orig_score = roi_labels[mark_id][1] if mark_id in roi_labels else 0.0
                    if len(vtext) >= 2 and vscore >= max(0.78, orig_score + 0.05):
                        roi_labels[mark_id] = (vtext, vscore)
                        updated_tokens = [
                            t for t in updated_tokens if t.get("bound_to") != mark_id
                        ]
                        if mark_id in vert_token_map:
                            updated_tokens.append(vert_token_map[mark_id])
                token_dicts = tuple(updated_tokens)
            bound_buttons = [
                replace(b, label=roi_labels[b.mark_id][0]) if b.mark_id in roi_labels else b
                for b in buttons
            ]
            bound_strip = [
                replace(s, label=roi_labels[s.mark_id][0]) if s.mark_id in roi_labels else s
                for s in strip_items
            ]
            if grid is not None:
                bound_cells = {k: dict(v) for k, v in grid.cells.items()}
                for coord, cell in bound_cells.items():
                    key = f"G:{coord}"
                    if key in roi_labels:
                        cell["label"] = roi_labels[key][0]
                bound_grid = DetectedGrid(
                    cols=grid.cols,
                    rows=grid.rows,
                    col_centers_norm=grid.col_centers_norm,
                    row_centers_norm=grid.row_centers_norm,
                    cells=bound_cells,
                    bbox_norm=grid.bbox_norm,
                )
            else:
                bound_grid = None
            text_marks = []
        else:
            ocr_boxes, ocr_ms = self._ocr.recognize(
                bgr,
                scene_hash=scene_hash,
                enable_ocr=True,
            )
            bound_buttons, bound_strip, bound_grid, text_marks, token_dicts = _bind_ocr_tokens(
                ocr_boxes,
                buttons,
                strip_items,
                grid,
            )

        marks: dict[str, VisualMark] = {}
        for m in bound_buttons:
            marks[m.mark_id] = m
        for m in bound_strip:
            marks[m.mark_id] = m
        for m in text_marks:
            marks[m.mark_id] = m

        return ScenePerceptionPacket(
            scene_hash=scene_hash,
            width=w,
            height=h,
            marks=marks,
            grid=bound_grid,
            ocr_tokens=token_dicts,
            cv_ms=cv_ms,
            ocr_ms=ocr_ms,
        )


def _extract_roi_ocr_crops(
    frame_bgr: NDArray[np.uint8],
    buttons: Sequence[VisualMark],
    strip_items: Sequence[VisualMark],
    grid: DetectedGrid | None,
) -> list[tuple[str, NDArray[np.uint8], tuple[int, int, int, int]]]:
    """Slice tight BGR crops for B* controls, S* top-left corners, and occupied grid cells."""
    h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
    crops: list[tuple[str, NDArray[np.uint8], tuple[int, int, int, int]]] = []

    for b in buttons:
        x1, y1, x2, y2 = b.bbox_norm
        px1 = max(0, round(x1 * (w - 1) / 1000.0))
        py1 = max(0, round(y1 * (h - 1) / 1000.0))
        px2 = min(w, round(x2 * (w - 1) / 1000.0))
        py2 = min(h, round(y2 * (h - 1) / 1000.0))
        if px2 > px1 + 4 and py2 > py1 + 4:
            crops.append((b.mark_id, frame_bgr[py1:py2, px1:px2], b.bbox_norm))

    if strip_items:
        slice_widths = [s.bbox_norm[2] - s.bbox_norm[0] for s in strip_items[:-1]]
        med_w = (
            float(np.median(slice_widths))
            if slice_widths
            else float(strip_items[0].bbox_norm[2] - strip_items[0].bbox_norm[0])
        )
        max_corner_w = max(8, round(med_w * 1.15))
        for s in strip_items:
            x1, y1, x2, y2 = s.bbox_norm
            cx2_n = min(x2, x1 + max_corner_w)
            cy2_n = min(y2, y1 + max(12, round((y2 - y1) * 0.34)))
            px1 = max(0, round(x1 * (w - 1) / 1000.0))
            py1 = max(0, round(y1 * (h - 1) / 1000.0))
            px2 = min(w, round(cx2_n * (w - 1) / 1000.0))
            py2 = min(h, round(cy2_n * (h - 1) / 1000.0))
            if px2 > px1 + 4 and py2 > py1 + 4:
                crops.append((s.mark_id, frame_bgr[py1:py2, px1:px2], (x1, y1, cx2_n, cy2_n)))

    if grid is not None and grid.cells:
        col_pitch = (
            float(np.median(np.diff(grid.col_centers_norm)))
            if len(grid.col_centers_norm) > 1
            else 40.0
        )
        row_pitch = (
            float(np.median(np.diff(grid.row_centers_norm)))
            if len(grid.row_centers_norm) > 1
            else 40.0
        )
        half_w_n = max(8, round(col_pitch * 0.42))
        half_h_n = max(8, round(row_pitch * 0.42))
        for coord in sorted(grid.cells):
            xy = grid.cells[coord].get("xy")
            if not isinstance(xy, (list, tuple)) or len(xy) != 2:
                continue
            cx_n, cy_n = int(xy[0]), int(xy[1])
            nx1 = _clamp_norm(cx_n - half_w_n)
            ny1 = _clamp_norm(cy_n - half_h_n)
            nx2 = _clamp_norm(cx_n + half_w_n)
            ny2 = _clamp_norm(cy_n + half_h_n)
            px1 = max(0, round(nx1 * (w - 1) / 1000.0))
            py1 = max(0, round(ny1 * (h - 1) / 1000.0))
            px2 = min(w, round(nx2 * (w - 1) / 1000.0))
            py2 = min(h, round(ny2 * (h - 1) / 1000.0))
            if px2 > px1 + 4 and py2 > py1 + 4:
                crops.append((f"G:{coord}", frame_bgr[py1:py2, px1:px2], (nx1, ny1, nx2, ny2)))

    return crops


def _extract_vertical_strip_fallback_crops(
    frame_bgr: NDArray[np.uint8],
    strip_items: Sequence[VisualMark],
    roi_labels: Mapping[str, tuple[str, float]],
) -> list[tuple[str, NDArray[np.uint8], tuple[int, int, int, int]]]:
    """Slice 90-deg CCW rotated tall corner crops for low-confidence/empty strip headers."""
    if not strip_items:
        return []
    h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
    slice_widths = [s.bbox_norm[2] - s.bbox_norm[0] for s in strip_items[:-1]]
    med_w = (
        float(np.median(slice_widths))
        if slice_widths
        else float(strip_items[0].bbox_norm[2] - strip_items[0].bbox_norm[0])
    )
    max_corner_w = max(8, round(med_w * 1.15))
    crops: list[tuple[str, NDArray[np.uint8], tuple[int, int, int, int]]] = []
    for s in strip_items:
        existing = roi_labels.get(s.mark_id)
        if existing is not None and existing[1] >= 0.90:
            continue
        x1, y1, x2, y2 = s.bbox_norm
        cx2_n = min(x2, x1 + max_corner_w)
        cy2_n = min(y2, y1 + max(24, round((y2 - y1) * 0.72)))
        px1 = max(0, round(x1 * (w - 1) / 1000.0))
        py1 = max(0, round(y1 * (h - 1) / 1000.0))
        px2 = min(w, round(cx2_n * (w - 1) / 1000.0))
        py2 = min(h, round(cy2_n * (h - 1) / 1000.0))
        if px2 > px1 + 4 and py2 > py1 + 8:
            rotated = np.asarray(
                cv2.rotate(frame_bgr[py1:py2, px1:px2], cv2.ROTATE_90_COUNTERCLOCKWISE),
                dtype=np.uint8,
            )
            crops.append((s.mark_id, rotated, (x1, y1, cx2_n, cy2_n)))
    return crops


# ---------------------------------------------------------------------------
# 5. SoM Frame Renderer (Clean high-contrast B*/S*/Grid + border 0..1000 ticks)
# ---------------------------------------------------------------------------


def _draw_pill_tag(
    img: NDArray[np.uint8],
    text: str,
    origin: tuple[int, int],
    bg_bgr: tuple[int, int, int],
    *,
    font_scale: float = 0.42,
    text_bgr: tuple[int, int, int] = (12, 12, 12),
) -> None:
    font = cv2.FONT_HERSHEY_SIMPLEX
    (tw, th), baseline = cv2.getTextSize(text, font, font_scale, 1)
    h, w = int(img.shape[0]), int(img.shape[1])
    x = max(1, min(max(1, w - tw - 6), origin[0]))
    y = max(th + 4, min(max(th + 4, h - baseline - 2), origin[1]))
    cv2.rectangle(img, (x - 2, y - th - 3), (x + tw + 3, y + baseline + 1), _OUTLINE_BGR, -1)
    cv2.rectangle(img, (x - 1, y - th - 2), (x + tw + 2, y + baseline), bg_bgr, -1)
    cv2.putText(img, text, (x, y), font, font_scale, text_bgr, 1, cv2.LINE_AA)


def _norm_to_px(nx: int, ny: int, cw: int, ch: int) -> tuple[int, int]:
    return (
        max(0, min(cw - 1, round(nx * max(0, cw - 1) / 1000.0))),
        max(0, min(ch - 1, round(ny * max(0, ch - 1) / 1000.0))),
    )


def annotate_som_frame(
    frame_bgr: NDArray[np.uint8],
    packet: ScenePerceptionPacket,
    *,
    canvas_size: int = 1280,
    pad_to_square: bool = False,
) -> tuple[NDArray[np.uint8], tuple[int, int]]:
    """Render clean high-contrast SoM overlays + border 0..1000 ticks onto BGR canvas."""
    if canvas_size <= 0:
        raise ValueError(f"canvas_size must be positive, got {canvas_size!r}")
    bgr = _to_bgr(frame_bgr)
    fh, fw = int(bgr.shape[0]), int(bgr.shape[1])
    max_dim = max(fw, fh)
    cw = min(canvas_size, max(1, round(fw * canvas_size / max_dim)))
    ch = min(canvas_size, max(1, round(fh * canvas_size / max_dim)))
    resized = np.asarray(cv2.resize(bgr, (cw, ch), interpolation=cv2.INTER_AREA), dtype=np.uint8)

    if pad_to_square:
        canvas: NDArray[np.uint8] = np.full(
            (canvas_size, canvas_size, 3),
            _DEAD_ZONE_BGR,
            dtype=np.uint8,
        )
        content = canvas[0:ch, 0:cw]
        content[:, :] = resized
    else:
        canvas = resized.copy()
        content = canvas

    # 1. Subtle perimeter 0..1000 ticks (clean edges without full-screen mesh clutter).
    font = cv2.FONT_HERSHEY_SIMPLEX
    for step in range(50, 1000, 50):
        gx, gy = _norm_to_px(step, step, cw, ch)
        tick_len = 8 if step % 100 == 0 else 4
        cv2.line(content, (gx, 0), (gx, min(ch - 1, tick_len)), _TICK_BGR, 1)
        cv2.line(content, (gx, max(0, ch - 1 - tick_len)), (gx, ch - 1), _TICK_BGR, 1)
        cv2.line(content, (0, gy), (min(cw - 1, tick_len), gy), _TICK_BGR, 1)
        cv2.line(content, (max(0, cw - 1 - tick_len), gy), (cw - 1, gy), _TICK_BGR, 1)
        if step % 100 == 0:
            lbl = str(step)
            top_pt = (max(2, gx - 10), min(ch - 2, 18))
            left_pt = (10, max(12, gy + 4))
            cv2.putText(content, lbl, top_pt, font, 0.34, _OUTLINE_BGR, 2, cv2.LINE_AA)
            cv2.putText(content, lbl, top_pt, font, 0.34, _TICK_BGR, 1, cv2.LINE_AA)
            cv2.putText(content, lbl, left_pt, font, 0.34, _OUTLINE_BGR, 2, cv2.LINE_AA)
            cv2.putText(content, lbl, left_pt, font, 0.34, _TICK_BGR, 1, cv2.LINE_AA)

    # 2. Grid overlays (A..Z on top/bottom, 1..99 on left/right, subtle occupancy dots).
    if packet.grid is not None:
        g = packet.grid
        gx1, gy1 = _norm_to_px(g.bbox_norm[0], g.bbox_norm[1], cw, ch)
        gx2, gy2 = _norm_to_px(g.bbox_norm[2], g.bbox_norm[3], cw, ch)
        cv2.rectangle(content, (gx1, gy1), (gx2, gy2), _GRID_BORDER_BGR, 1)
        for ci, c_norm in enumerate(g.col_centers_norm):
            px, _ = _norm_to_px(c_norm, 0, cw, ch)
            col_ch = chr(ord("A") + ci)
            _draw_pill_tag(
                content, col_ch, (px - 5, max(14, gy1 - 4)), _GRID_BORDER_BGR, font_scale=0.36
            )
            _draw_pill_tag(
                content, col_ch, (px - 5, min(ch - 4, gy2 + 14)), _GRID_BORDER_BGR, font_scale=0.36
            )
        for ri, r_norm in enumerate(g.row_centers_norm):
            _, py = _norm_to_px(0, r_norm, cw, ch)
            row_s = str(ri + 1)
            _draw_pill_tag(
                content, row_s, (max(2, gx1 - 20), py + 4), _GRID_BORDER_BGR, font_scale=0.36
            )
            _draw_pill_tag(
                content, row_s, (min(cw - 18, gx2 + 4), py + 4), _GRID_BORDER_BGR, font_scale=0.36
            )
        for info in g.cells.values():
            xy = info.get("xy")
            if isinstance(xy, (list, tuple)) and len(xy) == 2:
                px, py = _norm_to_px(int(xy[0]), int(xy[1]), cw, ch)
                color = _CLUSTER_A_BGR if info.get("state") == "cluster_a" else _CLUSTER_B_BGR
                cv2.circle(content, (px, py), 4, _OUTLINE_BGR, -1)
                cv2.circle(content, (px, py), 3, color, -1)

    # 3. Strip overlays (staggered S* tags + bright green border/badge for raised=True).
    for idx, m in enumerate(packet.strip_items):
        x1, y1 = _norm_to_px(m.bbox_norm[0], m.bbox_norm[1], cw, ch)
        x2, y2 = _norm_to_px(m.bbox_norm[2], m.bbox_norm[3], cw, ch)
        cx, cy = _norm_to_px(m.center_norm[0], m.center_norm[1], cw, ch)
        if m.raised:
            cv2.rectangle(content, (x1, y1), (x2, y2), _RAISED_BGR, 2)
            tag_bg = _RAISED_BGR
            tag_text = f"{m.mark_id}^"
        else:
            cv2.line(content, (x1, y1), (x1, y2), _STRIP_BGR, 1)
            tag_bg = _STRIP_BGR
            tag_text = m.mark_id
        # Stagger vertical placement near bottom of exposed slice so packed labels stay legible.
        tag_y = y2 - 6 if idx % 2 == 0 else max(y1 + 16, y2 - 24)
        _draw_pill_tag(content, tag_text, (max(x1 + 1, cx - 10), tag_y), tag_bg, font_scale=0.38)

    # 4. Button overlays (top-left pill tag so center text remains completely legible).
    for b in packet.buttons:
        x1, y1 = _norm_to_px(b.bbox_norm[0], b.bbox_norm[1], cw, ch)
        x2, y2 = _norm_to_px(b.bbox_norm[2], b.bbox_norm[3], cw, ch)
        color = _ACTION_BUTTON_BGR if b.action_bar else _BUTTON_BGR
        cv2.rectangle(content, (x1, y1), (x2, y2), color, 2)
        _draw_pill_tag(content, b.mark_id, (x1 + 2, max(14, y1 - 2)), color, font_scale=0.42)

    out_h, out_w = int(canvas.shape[0]), int(canvas.shape[1])
    return canvas, (out_w, out_h)


def render_som_frame(
    frame_bgr: NDArray[np.uint8],
    packet: ScenePerceptionPacket,
    *,
    canvas_size: int = 1280,
    pad_to_square: bool = False,
    quality: int = 82,
) -> tuple[str, tuple[int, int]]:
    """Render SoM-annotated frame and return (base64_ascii_jpeg, (rendered_w, rendered_h))."""
    canvas, dims = annotate_som_frame(
        frame_bgr,
        packet,
        canvas_size=canvas_size,
        pad_to_square=pad_to_square,
    )
    clamped_q = max(1, min(100, int(quality)))
    ok, encoded = cv2.imencode(".jpg", canvas, [int(cv2.IMWRITE_JPEG_QUALITY), clamped_q])
    if not ok:
        return "", dims
    return base64.b64encode(encoded.tobytes()).decode("ascii"), dims


__all__ = [
    "DetectedGrid",
    "GridLatticeDetector",
    "LocalOcrBridge",
    "MarkKind",
    "OcrMode",
    "RawOcrBox",
    "SceneGrounder",
    "ScenePerceptionPacket",
    "StripAndControlDetector",
    "VisualMark",
    "annotate_som_frame",
    "compute_scene_hash",
    "grid_coord_name",
    "render_som_frame",
]
