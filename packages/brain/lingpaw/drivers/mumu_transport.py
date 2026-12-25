"""Generic MuMu 12 IPC ScreenTransport implementation (zero game rules or host cursor moves)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from typing import Literal, Protocol

import numpy as np
from numpy.typing import NDArray

from lingpaw.core.ptc.models import ToolResult
from lingpaw.core.runtime.transport import (
    FrameGeometry,
    RollingActionRateLimiter,
    TransportFrame,
    TransportKind,
)
from lingpaw.safety.models import DriverIoError, EmulatorDriver
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import IdempotentTouchGuard


class MuMuCaptureDriver(EmulatorDriver, Protocol):
    """Minimal structural contract satisfied by ``MuMuIpcDriver`` and test stubs."""

    def capture_bgr(self) -> tuple[NDArray[np.uint8], int, int]: ...


def _validate_norm_xy(nx: int, ny: int) -> tuple[int, int] | None:
    if type(nx) is not int or type(ny) is not int:
        return None
    if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
        return None
    return (nx, ny)


def _norm_to_emulator_px(nx: int, ny: int, width: int, height: int) -> tuple[int, int]:
    """Map normalized 0..1000 coords to emulator pixels via ``round(n * (dim - 1) / 1000)``."""
    return (
        max(0, min(width - 1, round(nx * max(0, width - 1) / 1000))),
        max(0, min(height - 1, round(ny * max(0, height - 1) / 1000))),
    )


class MuMuEmulatorTransport:
    """App-agnostic ``ScreenTransport`` over MuMu 12 IPC with ``IdempotentTouchGuard`` & APM fuse.

    - Zero host mouse movement (all input goes through 1-based IPC multi-touch).
    - Enforces rolling APM rate limit (<= 3 normal actions / 1000ms, >= 340ms interval).
    - Registers a ``StopSignal`` callback that calls ``release_all()`` immediately (< 50ms)
      without ever passing through the rate limiter.
    - Returns honest ``unsupported_on_touch_transport`` for desktop-only primitives
      (``right_click``, ``hover``, ``hotkey``, ``press_key``, ``type_text``).
    """

    transport_kind: TransportKind = "mumu_emulator"

    def __init__(
        self,
        driver: MuMuCaptureDriver,
        *,
        stop_signal: StopSignal,
        touch_guard: IdempotentTouchGuard | None = None,
        rate_limiter: RollingActionRateLimiter | None = None,
        contact_id: int = 1,
        window_title: str = "MuMu Emulator",
        target_id: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if type(contact_id) is not int or contact_id < 1:
            raise ValueError(f"contact_id must be a 1-based positive int, got {contact_id!r}")
        self._driver = driver
        self._stop = stop_signal
        self._touch_guard = touch_guard if touch_guard is not None else IdempotentTouchGuard(driver)
        self._rate_limiter = (
            rate_limiter if rate_limiter is not None else RollingActionRateLimiter(clock=clock)
        )
        self._contact_id = contact_id
        self._window_title = window_title
        self._target_id = int(target_id)
        self._clock = clock
        self._lock = threading.RLock()
        self._touch_lock = threading.Lock()
        self._epoch_id = 0
        self._frame_size: tuple[int, int] | None = None
        self._closed = False
        self._stop.register_callback(self._on_stop)

    @property
    def touch_guard(self) -> IdempotentTouchGuard:
        return self._touch_guard

    @property
    def rate_limiter(self) -> RollingActionRateLimiter:
        return self._rate_limiter

    def _on_stop(self, _reason: str, _session: int) -> None:
        self.release_all()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._stop.unregister_callback(self._on_stop)
        self.release_all()

    def bind_target(self, window_id: int) -> None:
        new_id = int(window_id)
        with self._lock:
            if new_id != self._target_id:
                self._target_id = new_id
                self._frame_size = None
                self._epoch_id += 1

    def current_target_id(self) -> int:
        with self._lock:
            return self._target_id

    def _geometry_for(self, width: int, height: int) -> FrameGeometry:
        return FrameGeometry(
            hwnd=self._target_id,
            title=self._window_title,
            class_name="MuMuEmulator",
            client_rect=(0, 0, max(0, width), max(0, height)),
            window_rect=(0, 0, max(0, width), max(0, height)),
            is_elevated=False,
            is_secure_desktop=False,
            dpi=96,
            per_monitor_v2=True,
            pid=0,
        )

    def capture(self, *, encode_jpeg: bool = False) -> TransportFrame:
        _ = encode_jpeg
        now = self._clock()
        try:
            frame_bgr, width, height = self._driver.capture_bgr()
        except (DriverIoError, Exception) as exc:
            with self._lock:
                prev_w, prev_h = self._frame_size if self._frame_size is not None else (0, 0)
                epoch_id = self._epoch_id
            return TransportFrame(
                frame_bgr=None,
                geometry=self._geometry_for(prev_w, prev_h),
                epoch_id=epoch_id,
                epoch_invalidated=False,
                captured_at_mono=now,
                occluded=False,
                capture_path="mumu_ipc",
                error=str(exc) or "mumu_capture_failed",
            )

        w, h = int(width), int(height)
        with self._lock:
            if self._frame_size != (w, h):
                self._frame_size = (w, h)
                self._epoch_id += 1
            epoch_id = self._epoch_id
        return TransportFrame(
            frame_bgr=frame_bgr,
            geometry=self._geometry_for(w, h),
            epoch_id=epoch_id,
            epoch_invalidated=False,
            captured_at_mono=self._clock(),
            occluded=False,
            capture_path="mumu_ipc",
            error="",
        )

    def is_norm_point_occluded(
        self, nx: int, ny: int, client_rect: tuple[int, int, int, int]
    ) -> bool:
        _ = (nx, ny, client_rect)
        return False

    def _ensure_frame_size(self) -> tuple[int, int] | None:
        with self._lock:
            if self._frame_size is not None and self._frame_size[0] > 0 and self._frame_size[1] > 0:
                return self._frame_size
        frame = self.capture()
        if frame.frame_bgr is None:
            return None
        with self._lock:
            return self._frame_size

    def _interruptible_wait(self, seconds: float) -> bool:
        if seconds <= 0.0:
            return self._stop.is_stopped
        return self._stop.event.wait(seconds)

    def click(
        self,
        nx: int,
        ny: int,
        *,
        button: Literal["left", "right"] = "left",
        clicks: int = 1,
        hold_ms: int = 70,
    ) -> ToolResult:
        if button != "left":
            return ToolResult(
                ok=False,
                code="unsupported_on_touch_transport",
                message="Right-click is unsupported on touch transport",
            )
        coords = _validate_norm_xy(nx, ny)
        if coords is None:
            return ToolResult(
                ok=False,
                code="invalid_coordinates",
                message="Normalized coordinates must be ints within 0..1000",
            )
        if type(clicks) is not int or clicks < 1 or clicks > 2:
            return ToolResult(
                ok=False,
                code="invalid_clicks",
                message="clicks must be 1 or 2",
            )
        if self._stop.is_stopped:
            return ToolResult(ok=False, code="stopped", message="Transport stopped")

        size = self._ensure_frame_size()
        if size is None:
            return ToolResult(
                ok=False,
                code="no_frame_geometry",
                message="Unable to resolve emulator frame dimensions",
            )
        px, py = _norm_to_emulator_px(coords[0], coords[1], size[0], size[1])

        if not self._rate_limiter.acquire_slot(self._stop):
            return ToolResult(ok=False, code="stopped", message="Stopped during rate-limit wait")

        hold_s = max(0.0, float(hold_ms) / 1000.0)
        interrupted = False
        try:
            for idx in range(clicks):
                if self._stop.is_stopped:
                    interrupted = True
                    break
                with self._touch_lock:
                    if self._stop.is_stopped:
                        interrupted = True
                        break
                    self._touch_guard.touch_down_or_move(self._contact_id, px, py)
                try:
                    if self._interruptible_wait(hold_s):
                        interrupted = True
                finally:
                    with self._touch_lock:
                        if interrupted or self._stop.is_stopped:
                            self._touch_guard.release_all_active()
                        else:
                            self._touch_guard.touch_up(self._contact_id)
                if interrupted:
                    break
                if idx + 1 < clicks and self._interruptible_wait(0.06):
                    interrupted = True
                    break
        except DriverIoError as exc:
            self.release_all()
            return ToolResult(ok=False, code="driver_io_error", message=str(exc))

        if interrupted or self._stop.is_stopped:
            self.release_all()
            return ToolResult(ok=False, code="stopped", message="Click interrupted by stop")
        return ToolResult(
            ok=True,
            code="click_ok",
            data={"x": px, "y": py, "clicks": clicks},
        )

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
        steps: int = 12,
    ) -> ToolResult:
        p1 = _validate_norm_xy(nx1, ny1)
        p2 = _validate_norm_xy(nx2, ny2)
        if p1 is None or p2 is None:
            return ToolResult(
                ok=False,
                code="invalid_coordinates",
                message="Normalized coordinates must be ints within 0..1000",
            )
        if self._stop.is_stopped:
            return ToolResult(ok=False, code="stopped", message="Transport stopped")

        size = self._ensure_frame_size()
        if size is None:
            return ToolResult(
                ok=False,
                code="no_frame_geometry",
                message="Unable to resolve emulator frame dimensions",
            )
        x1, y1 = _norm_to_emulator_px(p1[0], p1[1], size[0], size[1])
        x2, y2 = _norm_to_emulator_px(p2[0], p2[1], size[0], size[1])

        if not self._rate_limiter.acquire_slot(self._stop):
            return ToolResult(ok=False, code="stopped", message="Stopped during rate-limit wait")

        n_steps = max(1, int(steps))
        step_sleep_s = max(0.0, float(move_ms) / 1000.0) / float(n_steps)
        interrupted = False
        try:
            with self._touch_lock:
                if self._stop.is_stopped:
                    return ToolResult(ok=False, code="stopped", message="Transport stopped")
                self._touch_guard.touch_down_or_move(self._contact_id, x1, y1)
            try:
                if hold_ms > 0 and self._interruptible_wait(float(hold_ms) / 1000.0):
                    interrupted = True
                if not interrupted:
                    for idx in range(1, n_steps + 1):
                        if self._stop.is_stopped:
                            interrupted = True
                            break
                        ix = round(x1 + (x2 - x1) * idx / n_steps)
                        iy = round(y1 + (y2 - y1) * idx / n_steps)
                        with self._touch_lock:
                            if self._stop.is_stopped:
                                interrupted = True
                                break
                            self._touch_guard.touch_down_or_move(self._contact_id, ix, iy)
                        if step_sleep_s > 0.0 and self._interruptible_wait(step_sleep_s):
                            interrupted = True
                            break
                if (
                    not interrupted
                    and release_ms > 0
                    and self._interruptible_wait(float(release_ms) / 1000.0)
                ):
                    interrupted = True
            finally:
                with self._touch_lock:
                    if interrupted or self._stop.is_stopped:
                        self._touch_guard.release_all_active()
                    else:
                        self._touch_guard.touch_up(self._contact_id)
        except DriverIoError as exc:
            self.release_all()
            return ToolResult(ok=False, code="driver_io_error", message=str(exc))

        if interrupted or self._stop.is_stopped:
            self.release_all()
            return ToolResult(ok=False, code="stopped", message="Drag interrupted by stop")
        return ToolResult(
            ok=True,
            code="drag_ok",
            data={"from": [x1, y1], "to": [x2, y2]},
        )

    def hover(self, nx: int, ny: int, *, duration_ms: int = 400) -> ToolResult:
        _ = (nx, ny, duration_ms)
        return ToolResult(
            ok=False,
            code="unsupported_on_touch_transport",
            message="Pointer hover is unsupported on touch transport",
        )

    def scroll(self, nx: int, ny: int, delta: int) -> ToolResult:
        coords = _validate_norm_xy(nx, ny)
        if coords is None:
            return ToolResult(
                ok=False,
                code="invalid_coordinates",
                message="Normalized coordinates must be ints within 0..1000",
            )
        if delta == 0:
            return ToolResult(ok=True, code="scroll_noop", data={"delta": 0})
        span = min(220, max(60, abs(int(delta))))
        direction = 1 if delta > 0 else -1
        ny1 = max(0, min(1000, coords[1] - direction * (span // 2)))
        ny2 = max(0, min(1000, coords[1] + direction * (span // 2)))
        return self.drag(
            coords[0],
            ny1,
            coords[0],
            ny2,
            hold_ms=40,
            move_ms=180,
            release_ms=40,
            steps=8,
        )

    def press_key(self, key: str) -> ToolResult:
        _ = key
        return ToolResult(
            ok=False,
            code="unsupported_on_touch_transport",
            message="Keyboard key press is unsupported on touch transport",
        )

    def hotkey(self, keys: Sequence[str]) -> ToolResult:
        _ = keys
        return ToolResult(
            ok=False,
            code="unsupported_on_touch_transport",
            message="Keyboard hotkey is unsupported on touch transport",
        )

    def type_text(self, text: str) -> ToolResult:
        _ = text
        return ToolResult(
            ok=False,
            code="unsupported_on_touch_transport",
            message="Keyboard text entry is unsupported on touch transport",
        )

    def release_all(self) -> None:
        """Immediately release all active emulator touch contacts (idempotent, never throttled)."""
        with self._touch_lock:
            self._touch_guard.release_all_active()


__all__ = ["MuMuCaptureDriver", "MuMuEmulatorTransport"]
