"""Cadence-gated dirty-window sampling and a small, epoch-aware snapshot ring."""

from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal

import cv2
import numpy as np
from numpy.typing import NDArray

EmbodimentLevel = Literal["L0", "L1", "L2", "L3"]
ClientRect = tuple[int, int, int, int]
Frame = NDArray[np.uint8]


def cadence_fps(level: EmbodimentLevel, requested_fps: float | None = None) -> float:
    if level == "L0":
        return 0.0
    if level in ("L1", "L2"):
        low, high = 2.0, 5.0
    elif level == "L3":
        low, high = 10.0, 15.0
    else:
        raise ValueError("Unknown embodiment level")
    if requested_fps is None:
        return low
    if not math.isfinite(requested_fps):
        raise ValueError("Expected a finite capture rate")
    return min(high, max(low, requested_fps))


def _grid(frame: Frame) -> Frame:
    if frame.size == 0 or frame.dtype != np.uint8:
        raise ValueError("Expected a nonempty uint8 frame")
    if frame.ndim == 2:
        gray = frame
    elif frame.ndim == 3 and frame.shape[2] in (3, 4):
        gray = np.asarray(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), dtype=np.uint8)
    else:
        raise ValueError("Expected gray, BGR or BGRA pixels")
    thumb = cv2.resize(gray, (160, 90), interpolation=cv2.INTER_AREA)
    edges = cv2.convertScaleAbs(cv2.Laplacian(thumb, cv2.CV_16S))
    return np.stack(
        (
            cv2.resize(thumb, (16, 9), interpolation=cv2.INTER_AREA),
            cv2.resize(edges, (16, 9), interpolation=cv2.INTER_AREA),
        )
    )


class DirtyWindowChangeGate:
    """Single-producer gate: require a new visual state to persist for a full quiet window."""

    def __init__(self, *, threshold: float = 8.0, debounce_ms: float = 80.0) -> None:
        if not 0 < threshold <= 255 or not math.isfinite(debounce_ms) or debounce_ms < 0:
            raise ValueError("Invalid dirty-window threshold or debounce")
        self._threshold = threshold
        self._debounce_s = debounce_ms / 1000
        self.reset()

    def reset(self) -> None:
        self._stable: Frame | None = None
        self._candidate: Frame | None = None
        self._since = 0.0

    def _matches(self, first: Frame | None, second: Frame) -> bool:
        return first is not None and cv2.norm(first, second, cv2.NORM_INF) < self._threshold

    def should_publish(self, frame: Frame, now_mono: float) -> bool:
        if not math.isfinite(now_mono):
            raise ValueError("Expected a finite timestamp")
        signature = _grid(frame)
        if self._matches(self._stable, signature):
            self._candidate = None
            return False
        if not self._matches(self._candidate, signature) or now_mono < self._since:
            self._candidate = signature
            self._since = now_mono
        if now_mono < self._since + self._debounce_s:
            return False
        self._stable = signature
        self._candidate = None
        return True


@dataclass(frozen=True, slots=True)
class HotFrameEntry:
    frame_epoch_id: int
    captured_at_mono: float
    window_hwnd: int
    client_rect_phys: ClientRect
    perceptual_hash: str
    jpeg_b64: str
    meta_snapshot: dict[str, Any] = field(default_factory=dict)
    uia_snapshot: dict[str, Any] = field(default_factory=dict, kw_only=True)

    def __post_init__(self) -> None:
        if self.uia_snapshot and self.meta_snapshot and self.uia_snapshot != self.meta_snapshot:
            raise ValueError("Conflicting snapshot aliases")
        snapshot = self.meta_snapshot or self.uia_snapshot
        object.__setattr__(self, "uia_snapshot", snapshot)
        object.__setattr__(self, "meta_snapshot", snapshot)


class HotFrameRing:
    """Only changed, stabilized frames enter the ring; consumers never block on capture."""

    def __init__(self, capacity: int = 3) -> None:
        if capacity < 1:
            raise ValueError("Ring capacity must be positive")
        self._frames: deque[HotFrameEntry] = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._producer = threading.Lock()
        self._gate = DirtyWindowChangeGate()
        self._last_sample: float | None = None
        self._last_epoch: int | None = None

    def capture_if_due(
        self,
        level: EmbodimentLevel,
        now_mono: float,
        capture: Callable[[], Frame],
        snapshot: Callable[[Frame], HotFrameEntry],
        *,
        requested_fps: float | None = None,
    ) -> bool:
        """Check cadence before reading pixels and stability before encoding a snapshot."""
        fps = cadence_fps(level, requested_fps)
        with self._producer:
            if fps == 0:
                self._last_sample = None
                self._gate.reset()
                return False
            if not math.isfinite(now_mono):
                raise ValueError("Expected a finite timestamp")
            if self._last_sample is not None and now_mono < self._last_sample + 1 / fps:
                return False
            self._last_sample = now_mono
            with self._lock:
                gate = self._gate
            frame = capture()
            if not gate.should_publish(frame, now_mono):
                return False
            try:
                return self._store(snapshot(frame), gate)
            except Exception:
                gate.reset()
                raise

    def push(self, entry: HotFrameEntry) -> bool:
        """An external snapshot has no raw grid; rearm debounce and fence in-flight samples."""
        return self._store(entry, None)

    def _store(self, entry: HotFrameEntry, gate: DirtyWindowChangeGate | None) -> bool:
        if not math.isfinite(entry.captured_at_mono):
            raise ValueError("Expected a finite capture timestamp")
        stored = deepcopy(entry)
        with self._lock:
            if gate is not None and gate is not self._gate:
                return False
            if self._last_epoch is not None and stored.frame_epoch_id <= self._last_epoch:
                return False
            if self._frames:
                previous = self._frames[-1]
                if stored.captured_at_mono < previous.captured_at_mono:
                    return False
                if (
                    stored.window_hwnd != previous.window_hwnd
                    or stored.client_rect_phys != previous.client_rect_phys
                ):
                    self._frames.clear()
                elif stored.perceptual_hash == previous.perceptual_hash:
                    self._frames.pop()
            self._frames.append(stored)
            self._last_epoch = stored.frame_epoch_id
            if gate is None:
                self._gate = DirtyWindowChangeGate()
            return True

    def get_fresh(
        self,
        now_mono: float,
        current_rect: ClientRect,
        max_freshness_ms: float = 150.0,
        *,
        current_hwnd: int | None = None,
    ) -> HotFrameEntry | None:
        """A miss requires a fresh capture. A moved window invalidates the entire epoch."""
        if not math.isfinite(max_freshness_ms) or max_freshness_ms < 0:
            raise ValueError("Invalid freshness window")
        with self._lock:
            if not self._frames:
                return None
            latest = self._frames[-1]
            if latest.client_rect_phys != current_rect or (
                current_hwnd is not None and latest.window_hwnd != current_hwnd
            ):
                self._frames.clear()
                self._gate = DirtyWindowChangeGate()
                return None
            if (
                not latest.captured_at_mono
                <= now_mono
                <= (latest.captured_at_mono + max_freshness_ms / 1000)
            ):
                return None
        return deepcopy(latest)

    def snapshots(self) -> tuple[HotFrameEntry, ...]:
        with self._lock:
            frames = tuple(self._frames)
        return deepcopy(frames)
