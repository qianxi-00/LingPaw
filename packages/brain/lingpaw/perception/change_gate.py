"""Fast frame change gate, ROI delta metric, and compact JPEG frame encoding (M2)."""

from __future__ import annotations

import base64
import time
from typing import Final

import cv2
import numpy as np

from lingpaw.perception.models import NormalizedBox

_THUMB_WIDTH: Final[int] = 320
_THUMB_HEIGHT: Final[int] = 180


def _to_grayscale_thumb(bgr_frame: np.ndarray) -> np.ndarray:
    """Convert an input BGR/BGRA/gray frame to a 320x180 grayscale thumbnail."""
    if bgr_frame.size == 0 or bgr_frame.ndim not in (2, 3):
        raise ValueError(f"Expected non-empty 2D/3D image array, got shape={bgr_frame.shape}")

    if bgr_frame.ndim == 2:
        gray = bgr_frame
    elif bgr_frame.shape[2] == 4:
        gray = cv2.cvtColor(bgr_frame, cv2.COLOR_BGRA2GRAY)
    elif bgr_frame.shape[2] == 3:
        gray = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2GRAY)
    else:
        raise ValueError(f"Unsupported channel count: {bgr_frame.shape[2]}")

    return cv2.resize(gray, (_THUMB_WIDTH, _THUMB_HEIGHT), interpolation=cv2.INTER_AREA)


class ChangeGate:
    """Downsampled 320x180 grayscale MAE diff gate with debounce window (plan §4.4)."""

    def __init__(self, diff_threshold: float = 2.5, debounce_s: float = 0.15) -> None:
        if diff_threshold < 0.0:
            raise ValueError(f"diff_threshold must be >= 0.0, got {diff_threshold}")
        if debounce_s < 0.0:
            raise ValueError(f"debounce_s must be >= 0.0, got {debounce_s}")
        self._diff_threshold = diff_threshold
        self._debounce_s = debounce_s
        self._last_thumb: np.ndarray | None = None
        self._last_accepted_at: float | None = None

    @property
    def diff_threshold(self) -> float:
        return self._diff_threshold

    @property
    def debounce_s(self) -> float:
        return self._debounce_s

    def reset(self) -> None:
        """Clear accepted frame history so the next frame is accepted unconditionally."""
        self._last_thumb = None
        self._last_accepted_at = None

    def should_observe(
        self,
        bgr_frame: np.ndarray,
        now_monotonic: float | None = None,
        *,
        force: bool = False,
    ) -> tuple[bool, float]:
        """Decide whether `bgr_frame` warrants running the full observation pipeline.

        Returns `(accepted, mae_diff)`.
        """
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        thumb = _to_grayscale_thumb(bgr_frame)

        if self._last_thumb is None or self._last_accepted_at is None:
            self._last_thumb = thumb
            self._last_accepted_at = now
            return True, 255.0

        mae = float(cv2.absdiff(thumb, self._last_thumb).mean())

        if force:
            self._last_thumb = thumb
            self._last_accepted_at = now
            return True, mae

        if mae < self._diff_threshold:
            return False, mae

        if (now - self._last_accepted_at) < self._debounce_s:
            return False, mae

        self._last_thumb = thumb
        self._last_accepted_at = now
        return True, mae


def _crop_normalized_roi(
    frame: np.ndarray,
    roi: tuple[float, float, float, float],
) -> np.ndarray:
    if frame.size == 0 or frame.ndim not in (2, 3):
        raise ValueError(f"Expected non-empty 2D/3D frame, got shape={frame.shape}")
    nx1, ny1, nx2, ny2 = roi
    if not (0.0 <= nx1 < nx2 <= 1.0 and 0.0 <= ny1 < ny2 <= 1.0):
        raise ValueError(f"Invalid normalized ROI {roi}: expected 0<=x1<x2<=1 and 0<=y1<y2<=1")

    h, w = frame.shape[:2]
    x1 = min(w - 1, max(0, round(nx1 * w)))
    x2 = min(w, max(x1 + 1, round(nx2 * w)))
    y1 = min(h - 1, max(0, round(ny1 * h)))
    y2 = min(h, max(y1 + 1, round(ny2 * h)))
    return frame[y1:y2, x1:x2]


def roi_mae_diff(
    frame_a: np.ndarray,
    frame_b: np.ndarray,
    roi_norm: tuple[float, float, float, float] | NormalizedBox,
) -> float:
    """Compute fast pixel MAE inside a normalized ROI for post-action verification."""
    roi_tuple = roi_norm.as_tuple() if isinstance(roi_norm, NormalizedBox) else roi_norm
    crop_a = _crop_normalized_roi(frame_a, roi_tuple)
    crop_b = _crop_normalized_roi(frame_b, roi_tuple)

    if crop_a.shape[:2] != crop_b.shape[:2]:
        crop_b = cv2.resize(
            crop_b,
            (crop_a.shape[1], crop_a.shape[0]),
            interpolation=cv2.INTER_AREA,
        )
    return float(cv2.absdiff(crop_a, crop_b).mean())


def encode_frame_jpeg_b64(
    bgr_frame: np.ndarray,
    *,
    max_width: int = 1280,
    quality: int = 82,
) -> str:
    """Resize preserving aspect ratio (without upscaling) and encode as compact JPEG base64."""
    if bgr_frame.size == 0 or bgr_frame.ndim not in (2, 3):
        raise ValueError(f"Expected non-empty 2D/3D frame, got shape={bgr_frame.shape}")
    if max_width < 1:
        raise ValueError(f"max_width must be >= 1, got {max_width}")
    if not 1 <= quality <= 100:
        raise ValueError(f"quality must be in [1, 100], got {quality}")

    h, w = bgr_frame.shape[:2]
    target = bgr_frame
    if w > max_width:
        scale = max_width / float(w)
        new_h = max(1, round(h * scale))
        target = cv2.resize(bgr_frame, (max_width, new_h), interpolation=cv2.INTER_AREA)

    ok, encoded = cv2.imencode(".jpg", target, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RuntimeError("Failed to encode frame as JPEG.")
    return base64.b64encode(encoded.tobytes()).decode("ascii")


__all__ = [
    "ChangeGate",
    "encode_frame_jpeg_b64",
    "roi_mae_diff",
]
