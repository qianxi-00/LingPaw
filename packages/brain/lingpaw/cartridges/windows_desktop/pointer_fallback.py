"""Two-tier effect verification, leased pointer fallback, and smart cursor politeness."""

from __future__ import annotations

import contextlib
import ctypes
import math
import struct
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from ctypes import wintypes
from typing import Any, Final, Protocol, TypeVar, runtime_checkable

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
DEFAULT_CURSOR_DRIFT_THRESHOLD_PX = 8.0

_T = TypeVar("_T")

_INPUT_MOUSE: Final[int] = 0
_INPUT_KEYBOARD: Final[int] = 1
_KEYEVENTF_KEYUP: Final[int] = 0x0002
_KEYEVENTF_UNICODE: Final[int] = 0x0004

_NAMED_VK_CODES: Final[dict[str, int]] = {
    "backspace": 0x08,
    "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUT_UNION),
    ]


def encode_utf16_code_units(text: str) -> tuple[int, ...]:
    """Encode arbitrary Unicode text into UTF-16LE code units (including surrogate pairs)."""
    if not text:
        return ()
    raw = text.encode("utf-16-le")
    count = len(raw) // 2
    return tuple(int(u) for u in struct.unpack(f"<{count}H", raw))


class SmartCursorSession:
    """Polite cursor restoration for a batch of synthetic moves (v4.0 P1-11).

    Checks human cursor drift (> ``drift_threshold_px``) against ``expected_pos`` BEFORE
    the very first synthetic move, before each subsequent synthetic move, and before final
    restoration. Restores ``saved_pos`` at batch end ONLY if ``not user_moved`` and
    ``not stop_signal.is_stopped``.
    """

    def __init__(
        self,
        *,
        get_cursor_pos: Callable[[], tuple[int, int] | None],
        set_cursor_pos: Callable[[int, int], None],
        stop_signal: StopSignal,
        drift_threshold_px: float = DEFAULT_CURSOR_DRIFT_THRESHOLD_PX,
    ) -> None:
        if drift_threshold_px <= 0.0:
            raise ValueError(f"drift_threshold_px must be > 0, got {drift_threshold_px}")
        self._get_cursor_pos = get_cursor_pos
        self._set_cursor_pos = set_cursor_pos
        self._stop_signal = stop_signal
        self._drift_threshold_px = float(drift_threshold_px)
        self._saved_pos: tuple[int, int] | None = None
        self._expected_pos: tuple[int, int] | None = None
        self._user_moved = False
        self._synthetic_moved = False
        self._restored = False
        self._active = False

    @property
    def saved_pos(self) -> tuple[int, int] | None:
        return self._saved_pos

    @property
    def user_moved(self) -> bool:
        return self._user_moved

    @property
    def restored(self) -> bool:
        return self._restored

    def begin(self) -> None:
        self._saved_pos = self._get_cursor_pos()
        self._expected_pos = self._saved_pos
        self._user_moved = False
        self._synthetic_moved = False
        self._restored = False
        self._active = True

    def check_user_drift(self) -> bool:
        if self._user_moved:
            return True
        if self._expected_pos is None:
            return False
        cur = self._get_cursor_pos()
        if cur is None:
            return False
        if (
            math.hypot(cur[0] - self._expected_pos[0], cur[1] - self._expected_pos[1])
            > self._drift_threshold_px
        ):
            self._user_moved = True
        return self._user_moved

    def before_synthetic_move(self, target_x: int, target_y: int) -> None:
        if not self._active:
            return
        self.check_user_drift()
        self._expected_pos = (int(target_x), int(target_y))
        self._synthetic_moved = True

    def record_synthetic_position(self, x: int, y: int) -> None:
        """Update expected cursor position after a multi-point synthetic motion finishes."""
        if not self._active:
            return
        self._expected_pos = (int(x), int(y))
        self._synthetic_moved = True

    def finish(self) -> bool:
        if not self._active:
            return False
        self._active = False
        self.check_user_drift()
        if (
            self._saved_pos is not None
            and self._synthetic_moved
            and not self._user_moved
            and not self._stop_signal.is_stopped
        ):
            self._set_cursor_pos(self._saved_pos[0], self._saved_pos[1])
            self._restored = True
            return True
        return False

    def __enter__(self) -> SmartCursorSession:
        self.begin()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.finish()


@runtime_checkable
class PhysicalInputDriver(Protocol):
    """Injectable physical pointer/keyboard driver. Always invoked inside PhysicalInputLease."""

    def click(self, x_phys: int, y_phys: int) -> None: ...
    def drag(self, x1_phys: int, y1_phys: int, x2_phys: int, y2_phys: int) -> None: ...
    def scroll(self, x_phys: int, y_phys: int, delta: int) -> None: ...
    def send_keys(self, keys: str) -> None: ...


class Win32SendInputDriver:
    """User-mode Win32 pointer/keyboard driver with safe emergency release and Unicode input."""

    _INPUT_MOUSE = _INPUT_MOUSE
    _INPUT_KEYBOARD = _INPUT_KEYBOARD
    _MOUSEEVENTF_MOVE = 0x0001
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_RIGHTDOWN = 0x0008
    _MOUSEEVENTF_RIGHTUP = 0x0010
    _MOUSEEVENTF_WHEEL = 0x0800
    _MOUSEEVENTF_ABSOLUTE = 0x8000
    _MOUSEEVENTF_VIRTUALDESK = 0x4000
    _KEYEVENTF_KEYUP = _KEYEVENTF_KEYUP
    _KEYEVENTF_UNICODE = _KEYEVENTF_UNICODE

    def __init__(
        self,
        *,
        hold_ms: int = 50,
        move_settle_ms: int = 25,
        on_synthetic_cursor_move: Callable[[int, int], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32SendInputDriver requires Windows")
        self._user32: Any = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self._user32.SetCursorPos.restype = ctypes.c_int
        self._user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        self._user32.GetCursorPos.restype = wintypes.BOOL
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
        self._user32.SendInput.argtypes = [
            wintypes.UINT,
            ctypes.POINTER(_INPUT),
            ctypes.c_int,
        ]
        self._user32.SendInput.restype = wintypes.UINT
        self._hold_s = max(0.0, float(hold_ms) / 1000.0)
        self._move_settle_s = max(0.0, float(move_settle_ms) / 1000.0)
        self._on_synthetic_cursor_move = on_synthetic_cursor_move
        self._stop_event = stop_event
        self._held_lock = threading.Lock()
        self._held_mouse_up_flags: set[int] = set()
        self._held_vks: list[int] = []

    def _is_stopped(self) -> bool:
        return self._stop_event is not None and self._stop_event.is_set()

    def _interruptible_sleep(self, seconds: float) -> bool:
        if seconds <= 0.0:
            return self._is_stopped()
        if self._stop_event is not None:
            return bool(self._stop_event.wait(seconds))
        time.sleep(seconds)
        return False

    def _track_mouse_down(self, up_flag: int) -> None:
        lock = getattr(self, "_held_lock", None)
        held = getattr(self, "_held_mouse_up_flags", None)
        if lock is not None and held is not None:
            with lock:
                held.add(up_flag)

    def _untrack_mouse_up(self, up_flag: int) -> None:
        lock = getattr(self, "_held_lock", None)
        held = getattr(self, "_held_mouse_up_flags", None)
        if lock is not None and held is not None:
            with lock:
                held.discard(up_flag)

    def _track_vk_down(self, vk: int) -> None:
        lock = getattr(self, "_held_lock", None)
        held = getattr(self, "_held_vks", None)
        if lock is not None and held is not None:
            with lock:
                held.append(vk)

    def _untrack_vk_up(self, vk: int) -> None:
        lock = getattr(self, "_held_lock", None)
        held = getattr(self, "_held_vks", None)
        if lock is not None and held is not None:
            with lock:
                for idx in range(len(held) - 1, -1, -1):
                    if held[idx] == vk:
                        held.pop(idx)
                        break

    def get_cursor_pos(self) -> tuple[int, int] | None:
        get_pos = getattr(self._user32, "GetCursorPos", None)
        if get_pos is None:
            return None
        pt = wintypes.POINT()
        if not get_pos(ctypes.byref(pt)):
            return None
        return (int(pt.x), int(pt.y))

    def set_cursor_pos(self, x_phys: int, y_phys: int) -> None:
        self._user32.SetCursorPos(int(x_phys), int(y_phys))

    def _move_cursor_immediate(self, x_phys: int, y_phys: int) -> None:
        ix, iy = int(x_phys), int(y_phys)
        if self._on_synthetic_cursor_move is not None:
            self._on_synthetic_cursor_move(ix, iy)
        self._user32.SetCursorPos(ix, iy)

    def _move_cursor(self, x_phys: int, y_phys: int) -> None:
        self._move_cursor_immediate(x_phys, y_phys)
        self._interruptible_sleep(self._move_settle_s)

    def click(self, x_phys: int, y_phys: int, *, hold_ms: int | None = None) -> None:
        if self._is_stopped():
            return
        self._move_cursor(x_phys, y_phys)
        if self._is_stopped():
            return
        hold_s = self._hold_s if hold_ms is None else max(0.0, float(hold_ms) / 1000.0)
        self._track_mouse_down(self._MOUSEEVENTF_LEFTUP)
        self._user32.mouse_event(self._MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        try:
            self._interruptible_sleep(hold_s)
        finally:
            self._user32.mouse_event(self._MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            self._untrack_mouse_up(self._MOUSEEVENTF_LEFTUP)

    def right_click(self, x_phys: int, y_phys: int, *, hold_ms: int | None = None) -> None:
        if self._is_stopped():
            return
        self._move_cursor(x_phys, y_phys)
        if self._is_stopped():
            return
        hold_s = self._hold_s if hold_ms is None else max(0.0, float(hold_ms) / 1000.0)
        self._track_mouse_down(self._MOUSEEVENTF_RIGHTUP)
        self._user32.mouse_event(self._MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
        try:
            self._interruptible_sleep(hold_s)
        finally:
            self._user32.mouse_event(self._MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
            self._untrack_mouse_up(self._MOUSEEVENTF_RIGHTUP)

    def double_click(
        self,
        x_phys: int,
        y_phys: int,
        *,
        interval_ms: int = 60,
        hold_ms: int | None = None,
    ) -> None:
        self.click(x_phys, y_phys, hold_ms=hold_ms)
        if self._interruptible_sleep(max(0.0, float(interval_ms) / 1000.0)):
            return
        self.click(x_phys, y_phys, hold_ms=hold_ms)

    def hover(self, x_phys: int, y_phys: int, *, duration_ms: int = 400) -> None:
        if self._is_stopped():
            return
        self._move_cursor(x_phys, y_phys)
        if self._is_stopped():
            return
        self._interruptible_sleep(max(0.0, float(duration_ms) / 1000.0))

    def drag(
        self,
        x1_phys: int,
        y1_phys: int,
        x2_phys: int,
        y2_phys: int,
        *,
        hold_ms: int = 130,
        move_ms: int = 380,
        release_ms: int = 100,
        steps: int = 12,
    ) -> None:
        """Three-stage interpolated drag. On stop, snaps directly back to start before LEFTUP."""
        if self._is_stopped():
            return
        sx, sy = int(x1_phys), int(y1_phys)
        ex, ey = int(x2_phys), int(y2_phys)
        self._move_cursor(sx, sy)
        if self._is_stopped():
            return

        aborted = False
        self._track_mouse_down(self._MOUSEEVENTF_LEFTUP)
        self._user32.mouse_event(self._MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        try:
            if hold_ms > 0 and self._interruptible_sleep(float(hold_ms) / 1000.0):
                aborted = True
            if not aborted:
                n_steps = max(1, int(steps))
                step_sleep_s = max(0.0, float(move_ms) / 1000.0) / float(n_steps)
                for idx in range(1, n_steps + 1):
                    if self._is_stopped():
                        aborted = True
                        break
                    ix = round(sx + (ex - sx) * idx / n_steps)
                    iy = round(sy + (ey - sy) * idx / n_steps)
                    self._move_cursor_immediate(ix, iy)
                    if step_sleep_s > 0.0 and self._interruptible_sleep(step_sleep_s):
                        aborted = True
                        break
            if (
                not aborted
                and release_ms > 0
                and self._interruptible_sleep(float(release_ms) / 1000.0)
            ):
                aborted = True
        finally:
            if aborted or self._is_stopped():
                # P1-11: bypass _interruptible_sleep and directly restore start before LEFTUP.
                self._user32.SetCursorPos(sx, sy)
            self._user32.mouse_event(self._MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            self._untrack_mouse_up(self._MOUSEEVENTF_LEFTUP)

    def scroll(self, x_phys: int, y_phys: int, delta: int) -> None:
        if self._is_stopped():
            return
        self._move_cursor(x_phys, y_phys)
        if self._is_stopped():
            return
        self._user32.mouse_event(self._MOUSEEVENTF_WHEEL, 0, 0, int(delta) & 0xFFFFFFFF, 0)

    def _resolve_vk(self, key: str) -> int:
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"Unsupported key: {key!r}")
        normalized = key.strip().lower()
        if normalized in _NAMED_VK_CODES:
            return _NAMED_VK_CODES[normalized]
        if len(key) == 1:
            vk = int(self._user32.VkKeyScanW(ord(key))) & 0xFF
            if vk != 0xFF:
                return vk
        raise ValueError(f"Unsupported key: {key!r}")

    def press_key(self, key: str, *, hold_ms: int = 20) -> None:
        vk = self._resolve_vk(key)
        if self._is_stopped():
            return
        self._track_vk_down(vk)
        self._user32.keybd_event(vk, 0, 0, 0)
        try:
            self._interruptible_sleep(max(0.0, float(hold_ms) / 1000.0))
        finally:
            self._user32.keybd_event(vk, 0, self._KEYEVENTF_KEYUP, 0)
            self._untrack_vk_up(vk)

    def hotkey(self, keys: Sequence[str], *, hold_ms: int = 30) -> None:
        if not keys:
            raise ValueError("hotkey requires at least one key")
        vks = [self._resolve_vk(k) for k in keys]
        if self._is_stopped():
            return
        held: list[int] = []
        try:
            for vk in vks:
                if self._is_stopped():
                    break
                self._track_vk_down(vk)
                self._user32.keybd_event(vk, 0, 0, 0)
                held.append(vk)
            if len(held) == len(vks):
                self._interruptible_sleep(max(0.0, float(hold_ms) / 1000.0))
        finally:
            for vk in reversed(held):
                with contextlib.suppress(Exception):
                    self._user32.keybd_event(vk, 0, self._KEYEVENTF_KEYUP, 0)
                self._untrack_vk_up(vk)

    def type_text(self, text: str) -> None:
        """Inject arbitrary Unicode text (BMP + surrogate pairs) via SendInput KEYEVENTF_UNICODE."""
        if not text or self._is_stopped():
            return
        code_units = encode_utf16_code_units(text)
        input_size = ctypes.sizeof(_INPUT)
        for unit in code_units:
            if self._is_stopped():
                break
            pair = (_INPUT * 2)()
            pair[0].type = self._INPUT_KEYBOARD
            pair[0].ki.wVk = 0
            pair[0].ki.wScan = unit
            pair[0].ki.dwFlags = self._KEYEVENTF_UNICODE
            pair[1].type = self._INPUT_KEYBOARD
            pair[1].ki.wVk = 0
            pair[1].ki.wScan = unit
            pair[1].ki.dwFlags = self._KEYEVENTF_UNICODE | self._KEYEVENTF_KEYUP
            self._user32.SendInput(2, pair, input_size)

    def send_keys(self, keys: str) -> None:
        for ch in keys:
            if self._is_stopped():
                break
            vk = int(self._user32.VkKeyScanW(ord(ch))) & 0xFF
            if vk == 0xFF:
                continue
            self._user32.keybd_event(vk, 0, 0, 0)
            self._user32.keybd_event(vk, 0, self._KEYEVENTF_KEYUP, 0)

    def release_all(self) -> None:
        """Idempotently release any held mouse buttons and virtual keys in reverse order."""
        lock = getattr(self, "_held_lock", None)
        if lock is None:
            return
        with lock:
            mouse_flags = list(getattr(self, "_held_mouse_up_flags", ()))
            getattr(self, "_held_mouse_up_flags", set()).clear()
            vks = list(getattr(self, "_held_vks", ()))
            getattr(self, "_held_vks", []).clear()

        for flag in mouse_flags:
            with contextlib.suppress(Exception):
                self._user32.mouse_event(flag, 0, 0, 0, 0)
        for vk in reversed(vks):
            with contextlib.suppress(Exception):
                self._user32.keybd_event(vk, 0, self._KEYEVENTF_KEYUP, 0)


def run_with_physical_lease(
    lease_manager: PhysicalInputLeaseManager,
    stop_signal: StopSignal,
    fn: Callable[[], _T],
) -> _T:
    """Acquire PhysicalInputLease around physical input (strict check only when escalating)."""
    if stop_signal.is_stopped:
        raise InterruptedError("Cannot execute physical input after stop")
    with lease_manager.acquire() as lease:
        if not lease.active or stop_signal.is_stopped:
            raise InterruptedError("PhysicalInputLease is no longer active")
        if lease_manager.escalates_to_strict and lease_manager.effective_mode != "strict":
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
    "DEFAULT_CURSOR_DRIFT_THRESHOLD_PX",
    "DEFAULT_ROI_HALF_PX",
    "DEFAULT_ROI_MAE_THRESHOLD",
    "DEFAULT_SETTLE_MS",
    "DualTierEffectExecutor",
    "PhysicalInputDriver",
    "SmartCursorSession",
    "Win32SendInputDriver",
    "encode_utf16_code_units",
    "run_with_physical_lease",
]
