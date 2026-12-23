"""Two-tier effect verification and leased pointer fallback (R-V3-02, R-V3-04)."""

from __future__ import annotations

import ctypes
import sys
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol, TypeVar, runtime_checkable

import numpy as np
from numpy.typing import NDArray

from lingpaw.cartridges.base import EffectClass
from lingpaw.core.safety.physical_lease import PhysicalInputLeaseManager
from lingpaw.safety.models import VerifyStatus
from lingpaw.safety.stop_signal import StopSignal

from .capture import compute_roi_mae, norm_to_physical_xy
from .models import DesktopActionOutcome, NormPoint, UiaActionResult, WindowGeometry

DEFAULT_SETTLE_MS = 180
ASYNC_BUTTON_SETTLE_MS = 350
DEFAULT_ROI_HALF_PX = 24
DEFAULT_ROI_MAE_THRESHOLD = 2.0

_T = TypeVar("_T")


@runtime_checkable
class PhysicalInputDriver(Protocol):
    """Injectable physical pointer/keyboard driver. Always invoked inside PhysicalInputLease."""

    def click(self, x_phys: int, y_phys: int) -> None: ...
    def drag(self, x1_phys: int, y1_phys: int, x2_phys: int, y2_phys: int) -> None: ...
    def scroll(self, x_phys: int, y_phys: int, delta: int) -> None: ...
    def send_keys(self, keys: str) -> None: ...


class Win32SendInputDriver:
    """Minimal user-mode Win32 SendInput driver for live Windows execution only."""

    _INPUT_MOUSE = 0
    _MOUSEEVENTF_MOVE = 0x0001
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_WHEEL = 0x0800
    _MOUSEEVENTF_ABSOLUTE = 0x8000
    _MOUSEEVENTF_VIRTUALDESK = 0x4000

    def __init__(
        self,
        *,
        hold_ms: int = 50,
        move_settle_ms: int = 25,
        on_synthetic_cursor_move: Callable[[int, int], None] | None = None,
    ) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32SendInputDriver requires Windows")
        self._user32: Any = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self._user32.SetCursorPos.restype = ctypes.c_int
        self._user32.mouse_event.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_size_t,
        ]
        self._user32.mouse_event.restype = None
        self._user32.keybd_event.argtypes = [
            ctypes.c_ubyte,
            ctypes.c_ubyte,
            ctypes.c_uint32,
            ctypes.c_size_t,
        ]
        self._user32.keybd_event.restype = None
        self._user32.VkKeyScanW.argtypes = [ctypes.c_wchar]
        self._user32.VkKeyScanW.restype = ctypes.c_short
        self._hold_s = max(0.0, float(hold_ms) / 1000.0)
        self._move_settle_s = max(0.0, float(move_settle_ms) / 1000.0)
        self._on_synthetic_cursor_move = on_synthetic_cursor_move

    def _move_cursor(self, x_phys: int, y_phys: int) -> None:
        ix, iy = int(x_phys), int(y_phys)
        if self._on_synthetic_cursor_move is not None:
            self._on_synthetic_cursor_move(ix, iy)
        self._user32.SetCursorPos(ix, iy)
        if self._move_settle_s > 0.0:
            time.sleep(self._move_settle_s)

    def click(self, x_phys: int, y_phys: int) -> None:
        self._move_cursor(x_phys, y_phys)
        self._user32.mouse_event(self._MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        try:
            if self._hold_s > 0.0:
                time.sleep(self._hold_s)
        finally:
            self._user32.mouse_event(self._MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

    def drag(self, x1_phys: int, y1_phys: int, x2_phys: int, y2_phys: int) -> None:
        self._move_cursor(x1_phys, y1_phys)
        self._user32.mouse_event(self._MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        try:
            self._move_cursor(x2_phys, y2_phys)
        finally:
            self._user32.mouse_event(self._MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

    def scroll(self, x_phys: int, y_phys: int, delta: int) -> None:
        self._move_cursor(x_phys, y_phys)
        self._user32.mouse_event(self._MOUSEEVENTF_WHEEL, 0, 0, int(delta), 0)

    def send_keys(self, keys: str) -> None:
        for ch in keys:
            vk = int(self._user32.VkKeyScanW(ord(ch))) & 0xFF
            if vk == 0xFF:
                continue
            self._user32.keybd_event(vk, 0, 0, 0)
            self._user32.keybd_event(vk, 0, 0x0002, 0)


def run_with_physical_lease(
    lease_manager: PhysicalInputLeaseManager,
    stop_signal: StopSignal,
    fn: Callable[[], _T],
) -> _T:
    """Acquire PhysicalInputLease (strict takeover + 300ms tail) around any physical input."""
    if stop_signal.is_stopped:
        raise InterruptedError("Cannot execute physical input after stop")
    with lease_manager.acquire() as lease:
        if not lease.active or lease_manager.effective_mode != "strict":
            raise InterruptedError("PhysicalInputLease did not arm strict takeover mode")
        return fn()


class DualTierEffectExecutor:
    """Enforces two-tier effect verification and single-shot leased pointer fallback.

    Rules (R-V3-02, R-V3-04):
    - `idempotent_nav`: after settle window (default 180ms), checks +-24px ROI MAE (>= 2.0)
      or UIA property/child-count delta; on `uia_no_effect`, executes AT MOST 1 automatic
      pointer fallback click while holding `PhysicalInputLease`, and caches `prefer_pointer=True`
      for `geometry.class_name`.
    - `side_effect_mutating`: NEVER auto-retried and NEVER auto-fallen back to pointer click.
      If `async_button_settle_ms` (default 350ms) shows no deterministic confirmation, returns
      `VerifyStatus.UNCERTAIN` for human intervention.
    """

    def __init__(
        self,
        *,
        driver: PhysicalInputDriver,
        lease_manager: PhysicalInputLeaseManager,
        stop_signal: StopSignal,
        default_settle_ms: int = DEFAULT_SETTLE_MS,
        async_button_settle_ms: int = ASYNC_BUTTON_SETTLE_MS,
        roi_half_px: int = DEFAULT_ROI_HALF_PX,
        roi_mae_threshold: float = DEFAULT_ROI_MAE_THRESHOLD,
        wait_fn: Callable[[float], bool] | None = None,
    ) -> None:
        self._driver = driver
        self._lease_manager = lease_manager
        self._stop = stop_signal
        self._default_settle_ms = default_settle_ms
        self._async_button_settle_ms = async_button_settle_ms
        self._roi_half_px = roi_half_px
        self._roi_mae_threshold = roi_mae_threshold
        self._wait_fn = wait_fn
        self._prefer_pointer_by_class: dict[str, bool] = {}

    def prefers_pointer(self, class_name: str) -> bool:
        return bool(class_name and self._prefer_pointer_by_class.get(class_name, False))

    def mark_prefer_pointer(self, class_name: str, value: bool = True) -> None:
        if class_name:
            self._prefer_pointer_by_class[class_name] = value

    def _interruptible_wait_ms(self, ms: int) -> bool:
        """Wait `ms` milliseconds; return True if interrupted by stop_signal."""
        if self._stop.is_stopped:
            return True
        if ms <= 0:
            return False
        seconds = ms / 1000.0
        if self._wait_fn is not None:
            interrupted = bool(self._wait_fn(seconds))
            return interrupted or self._stop.is_stopped
        return self._stop.event.wait(seconds)

    def _has_deterministic_change(
        self,
        before_frame: NDArray[np.uint8] | None,
        after_frame: NDArray[np.uint8] | None,
        before_state: Mapping[str, Any],
        after_state: Mapping[str, Any],
        target_norm_xy: NormPoint,
    ) -> tuple[bool, float | None, bool]:
        roi_mae = compute_roi_mae(
            before_frame, after_frame, target_norm_xy, half_size_px=self._roi_half_px
        )
        uia_changed = dict(after_state) != dict(before_state)
        visual_changed = roi_mae is not None and roi_mae >= self._roi_mae_threshold
        return (visual_changed or uia_changed), roi_mae, uia_changed

    def execute_uia_action(
        self,
        *,
        tool_name: str,
        effect_class: EffectClass,
        geometry: WindowGeometry,
        target_norm_xy: NormPoint,
        uia_action: Callable[[], UiaActionResult],
        capture_frame: Callable[[], NDArray[np.uint8] | None],
        read_uia_state: Callable[[], Mapping[str, Any]],
        check_occluded: Callable[[NormPoint], bool] | None = None,
        settle_ms: int | None = None,
    ) -> DesktopActionOutcome:
        """Execute a UIA action and apply the strict two-tier verification / fallback policy."""
        if self._stop.is_stopped:
            return DesktopActionOutcome(
                status=VerifyStatus.CANCELLED,
                tool_name=tool_name,
                effect_class=effect_class,
                code="stopped_before_dispatch",
            )

        wait_ms = (
            settle_ms
            if settle_ms is not None
            else (
                self._async_button_settle_ms
                if effect_class == "side_effect_mutating"
                else self._default_settle_ms
            )
        )
        before_frame = capture_frame()
        before_state = dict(read_uia_state())

        # Fast-path cached prefer_pointer ONLY for idempotent_nav (NEVER for side_effect_mutating).
        if effect_class == "idempotent_nav" and self.prefers_pointer(geometry.class_name):
            return self._single_pointer_fallback(
                tool_name=tool_name,
                geometry=geometry,
                target_norm_xy=target_norm_xy,
                before_frame=before_frame,
                before_state=before_state,
                capture_frame=capture_frame,
                read_uia_state=read_uia_state,
                check_occluded=check_occluded,
                settle_ms=wait_ms,
                already_cached=True,
            )

        res = uia_action()
        if self._stop.is_stopped:
            return DesktopActionOutcome(
                status=VerifyStatus.CANCELLED,
                tool_name=tool_name,
                effect_class=effect_class,
                code="stopped_during_uia",
            )

        if self._interruptible_wait_ms(wait_ms):
            return DesktopActionOutcome(
                status=VerifyStatus.CANCELLED,
                tool_name=tool_name,
                effect_class=effect_class,
                code="stopped_during_settle",
            )

        after_frame = capture_frame()
        after_state = dict(read_uia_state())
        changed, roi_mae, uia_changed = self._has_deterministic_change(
            before_frame, after_frame, before_state, after_state, target_norm_xy
        )
        if res.ok and changed:
            return DesktopActionOutcome(
                status=VerifyStatus.VERIFIED,
                tool_name=tool_name,
                effect_class=effect_class,
                roi_mae=roi_mae,
                uia_changed=uia_changed,
                code="uia_verified",
            )

        # Unchanged (uia_no_effect) or unconfirmed outcome:
        # Fail-closed: ONLY idempotent_nav may ever fall back to pointer click!
        if effect_class != "idempotent_nav":
            return DesktopActionOutcome(
                status=VerifyStatus.UNCERTAIN,
                tool_name=tool_name,
                effect_class=effect_class,
                used_pointer_fallback=False,
                fallback_attempts=0,
                prefer_pointer_cached=False,
                roi_mae=roi_mae,
                uia_changed=uia_changed,
                code="mutating_uncertain_no_fallback",
                message=(
                    res.error
                    or "No deterministic confirmation after mutating action; manual check required"
                ),
            )

        # Tier 1: idempotent_nav -> AT MOST 1 leased pointer fallback + cache prefer_pointer=True.
        return self._single_pointer_fallback(
            tool_name=tool_name,
            geometry=geometry,
            target_norm_xy=target_norm_xy,
            before_frame=before_frame,
            before_state=before_state,
            capture_frame=capture_frame,
            read_uia_state=read_uia_state,
            check_occluded=check_occluded,
            settle_ms=wait_ms,
            already_cached=False,
        )

    def _single_pointer_fallback(
        self,
        *,
        tool_name: str,
        geometry: WindowGeometry,
        target_norm_xy: NormPoint,
        before_frame: NDArray[np.uint8] | None,
        before_state: Mapping[str, Any],
        capture_frame: Callable[[], NDArray[np.uint8] | None],
        read_uia_state: Callable[[], Mapping[str, Any]],
        check_occluded: Callable[[NormPoint], bool] | None,
        settle_ms: int,
        already_cached: bool,
    ) -> DesktopActionOutcome:
        if check_occluded is not None and check_occluded(target_norm_xy):
            return DesktopActionOutcome(
                status=VerifyStatus.REJECTED,
                tool_name=tool_name,
                effect_class="idempotent_nav",
                used_pointer_fallback=False,
                fallback_attempts=0,
                prefer_pointer_cached=already_cached,
                code="target_occluded",
                message="Aborted pointer fallback because target is occluded",
            )

        px, py = norm_to_physical_xy(target_norm_xy, geometry.client_rect)
        try:
            run_with_physical_lease(
                self._lease_manager,
                self._stop,
                lambda: self._driver.click(px, py),
            )
        except InterruptedError:
            return DesktopActionOutcome(
                status=VerifyStatus.CANCELLED,
                tool_name=tool_name,
                effect_class="idempotent_nav",
                used_pointer_fallback=True,
                fallback_attempts=1,
                prefer_pointer_cached=already_cached,
                code="lease_interrupted",
            )

        if geometry.class_name:
            self.mark_prefer_pointer(geometry.class_name, True)

        if self._interruptible_wait_ms(settle_ms):
            return DesktopActionOutcome(
                status=VerifyStatus.CANCELLED,
                tool_name=tool_name,
                effect_class="idempotent_nav",
                used_pointer_fallback=True,
                fallback_attempts=1,
                prefer_pointer_cached=bool(geometry.class_name),
                code="stopped_during_fallback_settle",
            )

        after_frame = capture_frame()
        after_state = dict(read_uia_state())
        changed, roi_mae, uia_changed = self._has_deterministic_change(
            before_frame, after_frame, before_state, after_state, target_norm_xy
        )
        return DesktopActionOutcome(
            status=VerifyStatus.VERIFIED if changed else VerifyStatus.UNCERTAIN,
            tool_name=tool_name,
            effect_class="idempotent_nav",
            used_pointer_fallback=True,
            fallback_attempts=1,
            prefer_pointer_cached=bool(geometry.class_name),
            roi_mae=roi_mae,
            uia_changed=uia_changed,
            code="pointer_fallback_verified" if changed else "pointer_fallback_no_effect",
        )

    def pointer_click(
        self,
        geometry: WindowGeometry,
        norm_xy: NormPoint,
        *,
        check_occluded: Callable[[NormPoint], bool] | None = None,
    ) -> DesktopActionOutcome:
        if check_occluded is not None and check_occluded(norm_xy):
            return DesktopActionOutcome(
                status=VerifyStatus.REJECTED,
                tool_name="pointer_click",
                effect_class="idempotent_nav",
                code="target_occluded",
            )
        px, py = norm_to_physical_xy(norm_xy, geometry.client_rect)
        try:
            run_with_physical_lease(
                self._lease_manager, self._stop, lambda: self._driver.click(px, py)
            )
        except InterruptedError:
            return DesktopActionOutcome(
                status=VerifyStatus.CANCELLED,
                tool_name="pointer_click",
                effect_class="idempotent_nav",
                code="lease_interrupted",
            )
        return DesktopActionOutcome(
            status=VerifyStatus.VERIFIED,
            tool_name="pointer_click",
            effect_class="idempotent_nav",
            code="pointer_click_ok",
            data={"x_phys": px, "y_phys": py},
        )

    def pointer_drag(
        self,
        geometry: WindowGeometry,
        start_xy: NormPoint,
        end_xy: NormPoint,
        *,
        check_occluded: Callable[[NormPoint], bool] | None = None,
    ) -> DesktopActionOutcome:
        if check_occluded is not None and (check_occluded(start_xy) or check_occluded(end_xy)):
            return DesktopActionOutcome(
                status=VerifyStatus.REJECTED,
                tool_name="pointer_drag",
                effect_class="side_effect_mutating",
                code="target_occluded",
            )
        x1, y1 = norm_to_physical_xy(start_xy, geometry.client_rect)
        x2, y2 = norm_to_physical_xy(end_xy, geometry.client_rect)
        try:
            run_with_physical_lease(
                self._lease_manager, self._stop, lambda: self._driver.drag(x1, y1, x2, y2)
            )
        except InterruptedError:
            return DesktopActionOutcome(
                status=VerifyStatus.CANCELLED,
                tool_name="pointer_drag",
                effect_class="side_effect_mutating",
                code="lease_interrupted",
            )
        return DesktopActionOutcome(
            status=VerifyStatus.VERIFIED,
            tool_name="pointer_drag",
            effect_class="side_effect_mutating",
            code="pointer_drag_ok",
            data={"from": [x1, y1], "to": [x2, y2]},
        )

    def scroll(
        self,
        geometry: WindowGeometry,
        norm_xy: NormPoint,
        delta: int,
        *,
        check_occluded: Callable[[NormPoint], bool] | None = None,
    ) -> DesktopActionOutcome:
        if check_occluded is not None and check_occluded(norm_xy):
            return DesktopActionOutcome(
                status=VerifyStatus.REJECTED,
                tool_name="scroll",
                effect_class="idempotent_nav",
                code="target_occluded",
            )
        px, py = norm_to_physical_xy(norm_xy, geometry.client_rect)
        try:
            run_with_physical_lease(
                self._lease_manager,
                self._stop,
                lambda: self._driver.scroll(px, py, int(delta)),
            )
        except InterruptedError:
            return DesktopActionOutcome(
                status=VerifyStatus.CANCELLED,
                tool_name="scroll",
                effect_class="idempotent_nav",
                code="lease_interrupted",
            )
        return DesktopActionOutcome(
            status=VerifyStatus.VERIFIED,
            tool_name="scroll",
            effect_class="idempotent_nav",
            code="scroll_ok",
            data={"x_phys": px, "y_phys": py, "delta": int(delta)},
        )

    def send_keys_leased(self, keys: str, *, tool_name: str = "uia_key") -> DesktopActionOutcome:
        """Execute synthetic keyboard input ONLY under PhysicalInputLease (no auto-retry)."""
        try:
            run_with_physical_lease(
                self._lease_manager,
                self._stop,
                lambda: self._driver.send_keys(keys),
            )
        except InterruptedError:
            return DesktopActionOutcome(
                status=VerifyStatus.CANCELLED,
                tool_name=tool_name,
                effect_class="side_effect_mutating",
                code="lease_interrupted",
            )
        return DesktopActionOutcome(
            status=VerifyStatus.VERIFIED,
            tool_name=tool_name,
            effect_class="side_effect_mutating",
            code="send_keys_ok",
        )


__all__ = [
    "ASYNC_BUTTON_SETTLE_MS",
    "DEFAULT_ROI_HALF_PX",
    "DEFAULT_ROI_MAE_THRESHOLD",
    "DEFAULT_SETTLE_MS",
    "DualTierEffectExecutor",
    "PhysicalInputDriver",
    "Win32SendInputDriver",
    "run_with_physical_lease",
]
