"""Unified screen capture and input transport protocol shared across desktop and emulators."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np
from numpy.typing import NDArray

from lingpaw.core.ptc.models import ToolResult
from lingpaw.safety.stop_signal import StopSignal

TransportKind = Literal["windows_desktop", "mumu_emulator"]

DEFAULT_MAX_ACTIONS_PER_WINDOW = 6
DEFAULT_RATE_WINDOW_S = 1.0
DEFAULT_MIN_ACTION_INTERVAL_S = 0.16


@dataclass(frozen=True, slots=True)
class FrameGeometry:
    """Target surface physical screen geometry and privilege state.

    Structurally compatible with ``WindowGeometry`` while keeping ``core/``
    free of ``cartridges/`` imports.
    """

    hwnd: int
    title: str = ""
    class_name: str = ""
    client_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    window_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    is_elevated: bool = False
    is_secure_desktop: bool = False
    dpi: int = 96
    per_monitor_v2: bool = True
    pid: int = 0

    @property
    def client_width(self) -> int:
        return max(0, self.client_rect[2] - self.client_rect[0])

    @property
    def client_height(self) -> int:
        return max(0, self.client_rect[3] - self.client_rect[1])

    @classmethod
    def from_geometry(cls, geom: Any, *, pid: int = 0) -> FrameGeometry:
        """Convert any WindowGeometry-like object into an immutable ``FrameGeometry``."""
        if isinstance(geom, cls):
            if pid and geom.pid != pid:
                return cls(
                    hwnd=geom.hwnd,
                    title=geom.title,
                    class_name=geom.class_name,
                    client_rect=geom.client_rect,
                    window_rect=geom.window_rect,
                    is_elevated=geom.is_elevated,
                    is_secure_desktop=geom.is_secure_desktop,
                    dpi=geom.dpi,
                    per_monitor_v2=geom.per_monitor_v2,
                    pid=int(pid),
                )
            return geom
        crect = tuple(int(v) for v in geom.client_rect)
        wrect = tuple(int(v) for v in geom.window_rect)
        return cls(
            hwnd=int(geom.hwnd),
            title=str(geom.title),
            class_name=str(geom.class_name),
            client_rect=(crect[0], crect[1], crect[2], crect[3]),
            window_rect=(wrect[0], wrect[1], wrect[2], wrect[3]),
            is_elevated=bool(geom.is_elevated),
            is_secure_desktop=bool(geom.is_secure_desktop),
            dpi=int(geom.dpi),
            per_monitor_v2=bool(geom.per_monitor_v2),
            pid=int(pid if pid else getattr(geom, "pid", 0)),
        )


@dataclass(frozen=True, slots=True)
class TransportFrame:
    """Captured BGR frame alongside geometry, epoch status, occlusion, and error metadata."""

    frame_bgr: NDArray[np.uint8] | None
    geometry: FrameGeometry
    epoch_id: int
    epoch_invalidated: bool
    captured_at_mono: float
    occluded: bool = False
    capture_path: str = ""
    error: str = ""


class RollingActionRateLimiter:
    """Thread-safe atomic rolling-window APM fuse (default <= 6 actions/1000ms, >= 160ms gap).

    Emergency cleanup (`release_all`) must never call this limiter.
    """

    def __init__(
        self,
        *,
        max_actions_per_window: int = DEFAULT_MAX_ACTIONS_PER_WINDOW,
        window_s: float = DEFAULT_RATE_WINDOW_S,
        min_interval_s: float = DEFAULT_MIN_ACTION_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
        wait_fn: Callable[[StopSignal, float], bool] | None = None,
    ) -> None:
        if max_actions_per_window < 1:
            raise ValueError("max_actions_per_window must be >= 1")
        if window_s <= 0.0:
            raise ValueError("window_s must be > 0.0")
        if min_interval_s < 0.0:
            raise ValueError("min_interval_s must be >= 0.0")
        self._max_actions = int(max_actions_per_window)
        self._window_s = float(window_s)
        self._min_interval_s = float(min_interval_s)
        self._clock = clock
        self._wait_fn = wait_fn
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque()

    @property
    def max_actions_per_window(self) -> int:
        return self._max_actions

    @property
    def window_s(self) -> float:
        return self._window_s

    @property
    def min_interval_s(self) -> float:
        return self._min_interval_s

    def _compute_wait_locked(self, now: float) -> float:
        cutoff = now - self._window_s
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
        wait_s = 0.0
        if self._timestamps and self._min_interval_s > 0.0:
            gap_remaining = (self._timestamps[-1] + self._min_interval_s) - now
            if gap_remaining > wait_s:
                wait_s = gap_remaining
        if len(self._timestamps) >= self._max_actions:
            window_remaining = (self._timestamps[0] + self._window_s) - now
            if window_remaining > wait_s:
                wait_s = window_remaining
        return wait_s

    def wait_until_ready(self, stop_signal: StopSignal) -> bool:
        """Wait interruptibly until a rate-limit slot is ready without reserving it."""
        while True:
            if stop_signal.is_stopped:
                return False
            with self._lock:
                if stop_signal.is_stopped:
                    return False
                wait_s = self._compute_wait_locked(self._clock())
                if wait_s <= 0.0:
                    return True
            if self._wait_fn is not None:
                if self._wait_fn(stop_signal, wait_s) or stop_signal.is_stopped:
                    return False
            elif stop_signal.event.wait(wait_s):
                return False

    def try_commit_slot(self, stop_signal: StopSignal) -> bool:
        """Atomically verify window & min interval and commit a write timestamp."""
        if stop_signal.is_stopped:
            return False
        with self._lock:
            if stop_signal.is_stopped:
                return False
            now = self._clock()
            if self._compute_wait_locked(now) > 0.0:
                return False
            self._timestamps.append(now)
            return True

    def acquire_slot(self, stop_signal: StopSignal) -> bool:
        """Reserve one write-action slot, waiting interruptibly on ``stop_signal``.

        Returns ``True`` when the slot is granted, or ``False`` if ``stop_signal`` fires.
        """
        while True:
            if not self.wait_until_ready(stop_signal):
                return False
            if self.try_commit_slot(stop_signal):
                return True

    def reset(self) -> None:
        with self._lock:
            self._timestamps.clear()


@runtime_checkable
class ScreenTransport(Protocol):
    """Unified capture + normalized 0..1000 input contract across desktop and emulator targets."""

    transport_kind: TransportKind

    def bind_target(self, window_id: int) -> None: ...

    def current_target_id(self) -> int: ...

    def capture(self, *, encode_jpeg: bool = False) -> TransportFrame: ...

    def is_norm_point_occluded(
        self, nx: int, ny: int, client_rect: tuple[int, int, int, int]
    ) -> bool: ...

    def click(
        self,
        nx: int,
        ny: int,
        *,
        button: Literal["left", "right"] = "left",
        clicks: int = 1,
        hold_ms: int = 70,
    ) -> ToolResult: ...

    def drag(
        self,
        nx1: int,
        ny1: int,
        nx2: int,
        ny2: int,
        *,
        hold_ms: int = 130,
        move_ms: int = 380,
        release_ms: int = 100,
    ) -> ToolResult: ...

    def hover(self, nx: int, ny: int, *, duration_ms: int = 400) -> ToolResult: ...

    def scroll(self, nx: int, ny: int, delta: int) -> ToolResult: ...

    def press_key(self, key: str) -> ToolResult: ...

    def hotkey(self, keys: Sequence[str]) -> ToolResult: ...

    def type_text(self, text: str) -> ToolResult: ...

    def release_all(self) -> None: ...


__all__ = [
    "DEFAULT_MAX_ACTIONS_PER_WINDOW",
    "DEFAULT_MIN_ACTION_INTERVAL_S",
    "DEFAULT_RATE_WINDOW_S",
    "FrameGeometry",
    "RollingActionRateLimiter",
    "ScreenTransport",
    "TransportFrame",
    "TransportKind",
]
