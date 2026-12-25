"""Generic Windows Desktop ScreenTransport with capture_lock, APM fuse, and cursor politeness."""

from __future__ import annotations

import contextlib
import ctypes
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any, Literal

from lingpaw.core.ptc.models import ToolResult
from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime
from lingpaw.core.runtime.transport import (
    FrameGeometry,
    RollingActionRateLimiter,
    TransportFrame,
    TransportKind,
)

from .capture import DesktopWindowCapturer
from .coord_canvas import LetterboxCanvas
from .pointer_fallback import DEFAULT_CURSOR_DRIFT_THRESHOLD_PX, SmartCursorSession
from .safety_rules import DesktopSafetyGuard


def _resolve_win32_window_pid(hwnd: int) -> int:
    if sys.platform != "win32" or hwnd <= 0:
        return 0
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowThreadProcessId.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
        pid = ctypes.c_uint32(0)
        user32.GetWindowThreadProcessId(ctypes.c_void_p(int(hwnd)), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


class WindowsDesktopTransport:
    """Unified ``ScreenTransport`` over Win32 DPI-V2 capture and ``Win32SendInputDriver``.

    Features:
    - Serializes GDI capture calls with ``capture_lock``.
    - Enforces rolling APM rate limit (<= 3 normal actions / 1000ms, >= 340ms interval).
    - Validates window grant (primary exact title OR session-owned auxiliary ``(hwnd, pid)``)
      and UAC hard stop before every physical action.
    - Provides smart cursor politeness (``cursor_batch()`` or per-action fallback) checking
      human cursor drift before the first move and before restoring ``saved_pos``.
    - Releases held buttons/keys via ``release_all()`` immediately on ``StopSignal``.
    """

    transport_kind: TransportKind = "windows_desktop"

    def __init__(
        self,
        *,
        capturer: DesktopWindowCapturer,
        driver: Any,
        core_runtime: CoreSafetyRuntime,
        grant_id_provider: Callable[[], str | None],
        target_hwnd: int = 0,
        capture_lock: threading.Lock | None = None,
        rate_limiter: RollingActionRateLimiter | None = None,
        pid_resolver: Callable[[int], int] | None = None,
        cursor_drift_threshold_px: float = DEFAULT_CURSOR_DRIFT_THRESHOLD_PX,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._capturer = capturer
        self._driver = driver
        self._core = core_runtime
        self._grant_id_provider = grant_id_provider
        self._target_hwnd = int(target_hwnd)
        self._capture_lock = capture_lock if capture_lock is not None else threading.Lock()
        self._rate_limiter = (
            rate_limiter if rate_limiter is not None else RollingActionRateLimiter(clock=clock)
        )
        self._pid_resolver = pid_resolver if pid_resolver is not None else _resolve_win32_window_pid
        self._cursor_drift_threshold_px = float(cursor_drift_threshold_px)
        self._clock = clock
        self._state_lock = threading.RLock()
        self._bind_epoch = 0
        self._last_geometry: FrameGeometry | None = None
        self._active_cursor_session: SmartCursorSession | None = None
        self._closed = False
        self._core.stop_signal.register_callback(self._on_stop)

    @property
    def capture_lock(self) -> threading.Lock:
        return self._capture_lock

    @property
    def rate_limiter(self) -> RollingActionRateLimiter:
        return self._rate_limiter

    def _on_stop(self, _reason: str, _session: int) -> None:
        self.release_all()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._core.stop_signal.unregister_callback(self._on_stop)
        self.release_all()

    def bind_target(self, window_id: int) -> None:
        new_hwnd = int(window_id)
        with self._state_lock:
            self._target_hwnd = new_hwnd
            self._last_geometry = None
            self._bind_epoch += 1

    def current_target_id(self) -> int:
        with self._state_lock:
            return self._target_hwnd

    def _resolve_live_geometry(self, hwnd: int) -> FrameGeometry:
        raw_geom = self._capturer.backend.get_window_geometry(hwnd)
        pid = int(self._pid_resolver(hwnd))
        return FrameGeometry.from_geometry(raw_geom, pid=pid)

    def capture(self, *, encode_jpeg: bool = False) -> TransportFrame:
        hwnd = self.current_target_id()
        now = self._clock()
        if hwnd <= 0:
            return TransportFrame(
                frame_bgr=None,
                geometry=FrameGeometry(hwnd=hwnd),
                epoch_id=self._capturer.epoch_id + self._bind_epoch,
                epoch_invalidated=False,
                captured_at_mono=now,
                occluded=False,
                capture_path="failed",
                error="target_hwnd_unbound",
            )
        try:
            with self._capture_lock:
                captured = self._capturer.capture(hwnd, encode_jpeg=encode_jpeg)
            pid = int(self._pid_resolver(hwnd))
            geom = FrameGeometry.from_geometry(captured.geometry, pid=pid)
            with self._state_lock:
                self._last_geometry = geom
                epoch_id = int(captured.epoch_id) + self._bind_epoch
            return TransportFrame(
                frame_bgr=captured.frame_bgr,
                geometry=geom,
                epoch_id=epoch_id,
                epoch_invalidated=captured.epoch_invalidated,
                captured_at_mono=captured.captured_at_mono,
                occluded=captured.occluded,
                capture_path=captured.capture_path,
                error=captured.error,
            )
        except Exception as exc:
            with self._state_lock:
                fallback_geom = self._last_geometry or FrameGeometry(hwnd=hwnd)
                epoch_id = self._capturer.epoch_id + self._bind_epoch
            return TransportFrame(
                frame_bgr=None,
                geometry=fallback_geom,
                epoch_id=epoch_id,
                epoch_invalidated=False,
                captured_at_mono=now,
                occluded=False,
                capture_path="failed",
                error=str(exc) or "desktop_capture_failed",
            )

    def is_norm_point_occluded(
        self, nx: int, ny: int, client_rect: tuple[int, int, int, int]
    ) -> bool:
        hwnd = self.current_target_id()
        if hwnd <= 0:
            return True
        return self._capturer.is_norm_point_occluded(hwnd, (int(nx), int(ny)), client_rect)

    def _make_cursor_session(self) -> SmartCursorSession:
        get_pos = getattr(self._driver, "get_cursor_pos", lambda: None)
        set_pos = getattr(self._driver, "set_cursor_pos", lambda _x, _y: None)
        return SmartCursorSession(
            get_cursor_pos=get_pos,
            set_cursor_pos=set_pos,
            stop_signal=self._core.stop_signal,
            drift_threshold_px=self._cursor_drift_threshold_px,
        )

    @contextlib.contextmanager
    def cursor_batch(self) -> Iterator[SmartCursorSession]:
        """Run a batch of pointer operations with smart cursor politeness (P1-11)."""
        session = self._make_cursor_session()
        prev = self._active_cursor_session
        self._active_cursor_session = session
        session.begin()
        try:
            yield session
        finally:
            try:
                session.finish()
            finally:
                self._active_cursor_session = prev

    def _notify_cursor_move(
        self, px: int, py: int, local_session: SmartCursorSession | None
    ) -> None:
        active = self._active_cursor_session or local_session
        if active is not None:
            active.before_synthetic_move(px, py)

    def _prepare_dispatch(
        self,
        *,
        norm_points: Sequence[tuple[int, int]] = (),
        use_rate_limit: bool = True,
        is_keyboard: bool = False,
    ) -> tuple[FrameGeometry | None, list[tuple[int, int]], Any | None, ToolResult | None]:
        stop = self._core.stop_signal
        if stop.is_stopped:
            return None, [], None, ToolResult(ok=False, code="stopped", message="Transport stopped")

        with self._state_lock:
            initial_hwnd = self._target_hwnd
            initial_bind_epoch = self._bind_epoch
        if initial_hwnd <= 0:
            return (
                None,
                [],
                None,
                ToolResult(ok=False, code="target_hwnd_unbound", message="No window bound"),
            )

        validated_pts: list[tuple[int, int]] = []
        for nx, ny in norm_points:
            valid = LetterboxCanvas.validate_norm_xy(nx, ny)
            if valid is None:
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="invalid_coordinates",
                        message="Normalized coordinates must be ints within 0..1000",
                    ),
                )
            validated_pts.append(valid)

        initial_grant_id = self._grant_id_provider()
        initial_session = stop.session_counter

        while True:
            # Wait outside _capture_lock and physical lease.
            if use_rate_limit and not self._rate_limiter.wait_until_ready(stop):
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="stopped",
                        message="Stopped during rate-limit wait",
                    ),
                )

            if stop.is_stopped or stop.session_counter != initial_session:
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="stopped",
                        message="Session stopped or changed during rate-limit wait",
                    ),
                )
            with self._state_lock:
                cur_hwnd = self._target_hwnd
                cur_bind_epoch = self._bind_epoch
            if cur_hwnd != initial_hwnd or cur_bind_epoch != initial_bind_epoch:
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="target_changed",
                        message="Target window changed during rate-limit wait",
                    ),
                )
            if self._grant_id_provider() != initial_grant_id:
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="grant_changed",
                        message="Active grant changed during rate-limit wait",
                    ),
                )

            is_uac = False
            empty_rect = False
            not_foreground = False
            occluded = False
            phys_pts: list[tuple[int, int]] = []
            with self._capture_lock:
                geom = self._resolve_live_geometry(initial_hwnd)
                if DesktopSafetyGuard.is_uac_or_elevated(
                    {
                        "window_title": geom.title,
                        "class_name": geom.class_name,
                        "is_elevated": geom.is_elevated,
                        "is_secure_desktop": geom.is_secure_desktop,
                    }
                ):
                    is_uac = True
                elif validated_pts and (geom.client_width <= 0 or geom.client_height <= 0):
                    empty_rect = True
                else:
                    if is_keyboard:
                        get_fg = getattr(self._capturer.backend, "get_foreground_hwnd", None)
                        if callable(get_fg):
                            fg_hwnd = get_fg()
                            if (
                                type(fg_hwnd) is int
                                and fg_hwnd != 0
                                and fg_hwnd != initial_hwnd
                            ):
                                not_foreground = True
                    if not not_foreground:
                        phys_pts = [
                            LetterboxCanvas.norm_to_client_physical_xy(nx, ny, geom.client_rect)
                            for nx, ny in validated_pts
                        ]
                        is_occluded_fn = getattr(self._capturer, "is_occluded", None)
                        for (nx, ny), (px, py) in zip(validated_pts, phys_pts, strict=True):
                            if callable(is_occluded_fn):
                                hit_occluded = bool(
                                    is_occluded_fn(
                                        initial_hwnd,
                                        geom.client_rect,
                                        sample_points=((px, py),),
                                    )
                                )
                            else:
                                hit_occluded = self.is_norm_point_occluded(
                                    nx, ny, geom.client_rect
                                )
                            if hit_occluded:
                                occluded = True
                                break

            if is_uac:
                self._core.trigger_emergency_stop("uac_or_elevated_window")
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="uac_or_elevated_window",
                        message="Hard-stopped on UAC/elevated window",
                    ),
                )
            if empty_rect:
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="invalid_window_geometry",
                        message="Window client area is empty",
                    ),
                )
            if not_foreground:
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="target_not_foreground",
                        message="Target window is not foreground for keyboard input",
                    ),
                )
            if occluded:
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="target_occluded",
                        message="Aborted pointer action because target is occluded",
                    ),
                )

            lease, lease_err = self._acquire_lease(geom)
            if lease_err is not None or lease is None:
                return (
                    None,
                    [],
                    None,
                    lease_err or ToolResult(ok=False, code="lease_failed"),
                )

            if stop.is_stopped or stop.session_counter != initial_session:
                lease.release()
                return (
                    None,
                    [],
                    None,
                    ToolResult(ok=False, code="stopped", message="Stopped before dispatch"),
                )
            with self._state_lock:
                cur_hwnd = self._target_hwnd
                cur_bind_epoch = self._bind_epoch
            if cur_hwnd != initial_hwnd or cur_bind_epoch != initial_bind_epoch:
                lease.release()
                return (
                    None,
                    [],
                    None,
                    ToolResult(
                        ok=False,
                        code="target_changed",
                        message="Target window changed before dispatch",
                    ),
                )

            if use_rate_limit and not self._rate_limiter.try_commit_slot(stop):
                lease.release()
                if stop.is_stopped or stop.session_counter != initial_session:
                    return (
                        None,
                        [],
                        None,
                        ToolResult(
                            ok=False,
                            code="stopped",
                            message="Stopped during rate-limit commit",
                        ),
                    )
                continue

            return geom, phys_pts, lease, None

    def _acquire_lease(self, geom: FrameGeometry) -> tuple[Any | None, ToolResult | None]:
        grant_id = self._grant_id_provider()
        if not grant_id:
            return None, ToolResult(
                ok=False, code="missing_grant", message="No active grant for physical input"
            )
        try:
            lease = self._core.physical_input(
                grant_id,
                geom.title or None,
                hwnd=geom.hwnd if geom.hwnd > 0 else None,
                pid=geom.pid if geom.pid > 0 else None,
            )
        except PermissionError as exc:
            return None, ToolResult(ok=False, code="grant_denied", message=str(exc))
        except InterruptedError as exc:
            return None, ToolResult(ok=False, code="stopped", message=str(exc))
        return lease, None

    def click(
        self,
        nx: int,
        ny: int,
        *,
        button: Literal["left", "right"] = "left",
        clicks: int = 1,
        hold_ms: int = 70,
    ) -> ToolResult:
        if button not in ("left", "right"):
            return ToolResult(ok=False, code="invalid_button", message=f"Invalid button {button!r}")
        if type(clicks) is not int or clicks < 1 or clicks > 2:
            return ToolResult(ok=False, code="invalid_clicks", message="clicks must be 1 or 2")
        geom, phys_pts, lease, err = self._prepare_dispatch(norm_points=((nx, ny),))
        if err is not None or geom is None or lease is None:
            return err or ToolResult(ok=False, code="prepare_failed")
        px, py = phys_pts[0]

        local_session = self._make_cursor_session() if self._active_cursor_session is None else None
        if local_session is not None:
            local_session.begin()
        try:
            with lease:
                self._notify_cursor_move(px, py, local_session)
                if button == "right":
                    self._driver.right_click(px, py, hold_ms=hold_ms)
                elif clicks == 2:
                    self._driver.double_click(px, py, hold_ms=hold_ms)
                else:
                    self._driver.click(px, py, hold_ms=hold_ms)
        except InterruptedError as exc:
            return ToolResult(ok=False, code="stopped", message=str(exc))
        finally:
            if local_session is not None:
                local_session.finish()

        if self._core.stop_signal.is_stopped:
            return ToolResult(ok=False, code="stopped", message="Click interrupted by stop")
        return ToolResult(
            ok=True,
            code="click_ok",
            data={"x_phys": px, "y_phys": py, "button": button, "clicks": clicks},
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
    ) -> ToolResult:
        geom, phys_pts, lease, err = self._prepare_dispatch(norm_points=((nx1, ny1), (nx2, ny2)))
        if err is not None or geom is None or lease is None:
            return err or ToolResult(ok=False, code="prepare_failed")
        (x1, y1), (x2, y2) = phys_pts[0], phys_pts[1]

        local_session = self._make_cursor_session() if self._active_cursor_session is None else None
        if local_session is not None:
            local_session.begin()
        try:
            with lease:
                self._notify_cursor_move(x1, y1, local_session)
                self._driver.drag(
                    x1,
                    y1,
                    x2,
                    y2,
                    hold_ms=hold_ms,
                    move_ms=move_ms,
                    release_ms=release_ms,
                )
                active = self._active_cursor_session or local_session
                if active is not None and not self._core.stop_signal.is_stopped:
                    active.record_synthetic_position(x2, y2)
        except InterruptedError as exc:
            return ToolResult(ok=False, code="stopped", message=str(exc))
        finally:
            if local_session is not None:
                local_session.finish()

        if self._core.stop_signal.is_stopped:
            return ToolResult(ok=False, code="stopped", message="Drag interrupted by stop")
        return ToolResult(
            ok=True,
            code="drag_ok",
            data={"from": [x1, y1], "to": [x2, y2]},
        )

    def hover(self, nx: int, ny: int, *, duration_ms: int = 400) -> ToolResult:
        geom, phys_pts, lease, err = self._prepare_dispatch(
            norm_points=((nx, ny),), use_rate_limit=True
        )
        if err is not None or geom is None or lease is None:
            return err or ToolResult(ok=False, code="prepare_failed")
        px, py = phys_pts[0]

        local_session = self._make_cursor_session() if self._active_cursor_session is None else None
        if local_session is not None:
            local_session.begin()
        try:
            with lease:
                self._notify_cursor_move(px, py, local_session)
                self._driver.hover(px, py, duration_ms=duration_ms)
        except InterruptedError as exc:
            return ToolResult(ok=False, code="stopped", message=str(exc))
        finally:
            if local_session is not None:
                local_session.finish()

        if self._core.stop_signal.is_stopped:
            return ToolResult(ok=False, code="stopped", message="Hover interrupted by stop")
        return ToolResult(
            ok=True,
            code="hover_ok",
            data={"x_phys": px, "y_phys": py, "duration_ms": int(duration_ms)},
        )

    def scroll(self, nx: int, ny: int, delta: int) -> ToolResult:
        geom, phys_pts, lease, err = self._prepare_dispatch(norm_points=((nx, ny),))
        if err is not None or geom is None or lease is None:
            return err or ToolResult(ok=False, code="prepare_failed")
        px, py = phys_pts[0]

        local_session = self._make_cursor_session() if self._active_cursor_session is None else None
        if local_session is not None:
            local_session.begin()
        try:
            with lease:
                self._notify_cursor_move(px, py, local_session)
                self._driver.scroll(px, py, int(delta))
        except InterruptedError as exc:
            return ToolResult(ok=False, code="stopped", message=str(exc))
        finally:
            if local_session is not None:
                local_session.finish()

        if self._core.stop_signal.is_stopped:
            return ToolResult(ok=False, code="stopped", message="Scroll interrupted by stop")
        return ToolResult(
            ok=True,
            code="scroll_ok",
            data={"x_phys": px, "y_phys": py, "delta": int(delta)},
        )

    def press_key(self, key: str) -> ToolResult:
        geom, _, lease, err = self._prepare_dispatch(is_keyboard=True)
        if err is not None or geom is None or lease is None:
            return err or ToolResult(ok=False, code="prepare_failed")
        try:
            with lease:
                self._driver.press_key(key)
        except ValueError as exc:
            return ToolResult(ok=False, code="invalid_key", message=str(exc))
        except InterruptedError as exc:
            return ToolResult(ok=False, code="stopped", message=str(exc))
        if self._core.stop_signal.is_stopped:
            return ToolResult(ok=False, code="stopped", message="Key press interrupted by stop")
        return ToolResult(ok=True, code="press_key_ok", data={"key": key})

    def hotkey(self, keys: Sequence[str]) -> ToolResult:
        geom, _, lease, err = self._prepare_dispatch(is_keyboard=True)
        if err is not None or geom is None or lease is None:
            return err or ToolResult(ok=False, code="prepare_failed")
        try:
            with lease:
                self._driver.hotkey(list(keys))
        except ValueError as exc:
            return ToolResult(ok=False, code="invalid_hotkey", message=str(exc))
        except InterruptedError as exc:
            return ToolResult(ok=False, code="stopped", message=str(exc))
        if self._core.stop_signal.is_stopped:
            return ToolResult(ok=False, code="stopped", message="Hotkey interrupted by stop")
        return ToolResult(ok=True, code="hotkey_ok", data={"keys": list(keys)})

    def type_text(self, text: str) -> ToolResult:
        geom, _, lease, err = self._prepare_dispatch(is_keyboard=True)
        if err is not None or geom is None or lease is None:
            return err or ToolResult(ok=False, code="prepare_failed")
        try:
            with lease:
                self._driver.type_text(text)
        except InterruptedError as exc:
            return ToolResult(ok=False, code="stopped", message=str(exc))
        if self._core.stop_signal.is_stopped:
            return ToolResult(ok=False, code="stopped", message="Text typing interrupted by stop")
        return ToolResult(ok=True, code="type_text_ok", data={"length": len(text)})

    def release_all(self) -> None:
        """Idempotently release any held mouse buttons or keyboard keys (never rate-limited)."""
        release = getattr(self._driver, "release_all", None)
        if callable(release):
            with contextlib.suppress(Exception):
                release()


__all__ = ["WindowsDesktopTransport"]
