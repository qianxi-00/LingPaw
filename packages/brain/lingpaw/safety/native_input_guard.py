"""Dedicated Win32 WM_INPUT Raw Input + GetCursorPos native input guard (plan §2, §4.3, R05)."""

from __future__ import annotations

import ctypes
import logging
import math
import sys
import threading
from collections.abc import Callable
from ctypes import wintypes
from typing import Any, Final, Literal

from lingpaw.safety.stop_signal import StopSignal

logger = logging.getLogger(__name__)

TakeoverMode = Literal["manual", "strict"]

# Win32 window & message constants
HWND_MESSAGE: Final[int] = -3
WM_DESTROY: Final[int] = 0x0002
WM_CLOSE: Final[int] = 0x0010
WM_QUIT: Final[int] = 0x0012
WM_INPUT: Final[int] = 0x00FF
WM_KEYDOWN: Final[int] = 0x0100
WM_SYSKEYDOWN: Final[int] = 0x0104
WM_TIMER: Final[int] = 0x0113
WM_HOTKEY: Final[int] = 0x0312

# Global escape hotkey constants (ADR-007, ADR-013, R-V2-11)
MOD_ALT: Final[int] = 0x0001
MOD_CONTROL: Final[int] = 0x0002
MOD_SHIFT: Final[int] = 0x0004
MOD_WIN: Final[int] = 0x0008
MOD_NOREPEAT: Final[int] = 0x4000
VK_PAUSE: Final[int] = 0x13
VK_F12: Final[int] = 0x7B
ESCAPE_HOTKEY_ID: Final[int] = 1
DEFAULT_ESCAPE_HOTKEY: Final[str] = "Ctrl+F12"
FALLBACK_ESCAPE_HOTKEY: Final[str] = "Ctrl+Alt+Pause"

_MODIFIER_MAP: Final[dict[str, tuple[int, str]]] = {
    "ctrl": (MOD_CONTROL, "Ctrl"),
    "control": (MOD_CONTROL, "Ctrl"),
    "shift": (MOD_SHIFT, "Shift"),
    "alt": (MOD_ALT, "Alt"),
    "win": (MOD_WIN, "Win"),
    "super": (MOD_WIN, "Win"),
}

_MODIFIER_ORDER: Final[tuple[str, ...]] = ("Ctrl", "Shift", "Alt", "Win")

_SPECIAL_VK_MAP: Final[dict[str, tuple[int, str]]] = {
    "pause": (VK_PAUSE, "Pause"),
    "esc": (0x1B, "Esc"),
    "escape": (0x1B, "Esc"),
    "space": (0x20, "Space"),
    "end": (0x23, "End"),
    "home": (0x24, "Home"),
    "insert": (0x2D, "Insert"),
    "delete": (0x2E, "Delete"),
    **{f"f{i}": (0x6F + i, f"F{i}") for i in range(1, 25)},
}


def parse_hotkey_spec(spec: str) -> tuple[int, int, str]:
    """Parse a global hotkey string like ``Ctrl+F12`` into ``(modifiers, vk, canonical_label)``."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError(f"escape_hotkey must be a non-empty string, got {spec!r}")
    parts = [part.strip() for part in spec.split("+")]
    if len(parts) < 2 or any(not part for part in parts):
        raise ValueError(f"Invalid escape_hotkey specification: {spec!r}")

    mod_flags = MOD_NOREPEAT
    seen_mods: set[str] = set()
    key_vk: int | None = None
    key_label: str | None = None

    for raw_token in parts:
        token = raw_token.lower()
        if token in _MODIFIER_MAP:
            flag, canon = _MODIFIER_MAP[token]
            if canon in seen_mods:
                raise ValueError(f"Duplicate modifier {raw_token!r} in escape_hotkey {spec!r}")
            seen_mods.add(canon)
            mod_flags |= flag
            continue

        if key_vk is not None:
            raise ValueError(f"Multiple non-modifier keys in escape_hotkey {spec!r}")
        if token in _SPECIAL_VK_MAP:
            key_vk, key_label = _SPECIAL_VK_MAP[token]
        elif len(token) == 1 and token.isascii() and token.isalnum():
            key_label = token.upper()
            key_vk = ord(key_label)
        else:
            raise ValueError(f"Unsupported key {raw_token!r} in escape_hotkey {spec!r}")

    if not seen_mods or key_vk is None or key_label is None:
        raise ValueError(f"escape_hotkey requires at least one modifier and one key: {spec!r}")

    ordered_mods = [m for m in _MODIFIER_ORDER if m in seen_mods]
    canonical = "+".join((*ordered_mods, key_label))
    return (mod_flags, key_vk, canonical)

# Raw Input constants
RID_INPUT: Final[int] = 0x10000003
RIDEV_INPUTSINK: Final[int] = 0x00000100
RIM_TYPEMOUSE: Final[int] = 0
RIM_TYPEKEYBOARD: Final[int] = 1
HID_USAGE_PAGE_GENERIC: Final[int] = 0x01
HID_USAGE_GENERIC_MOUSE: Final[int] = 0x02
HID_USAGE_GENERIC_KEYBOARD: Final[int] = 0x06

# Virtual-Key & Mouse constants
VK_ESCAPE: Final[int] = 0x1B
MOUSE_MOVE_RELATIVE: Final[int] = 0x00
MOUSE_MOVE_ABSOLUTE: Final[int] = 0x01

RI_MOUSE_LEFT_BUTTON_DOWN: Final[int] = 0x0001
RI_MOUSE_RIGHT_BUTTON_DOWN: Final[int] = 0x0004
RI_MOUSE_MIDDLE_BUTTON_DOWN: Final[int] = 0x0010
RI_MOUSE_BUTTON_4_DOWN: Final[int] = 0x0040
RI_MOUSE_BUTTON_5_DOWN: Final[int] = 0x0100
RI_MOUSE_ANY_BUTTON_DOWN: Final[int] = (
    RI_MOUSE_LEFT_BUTTON_DOWN
    | RI_MOUSE_RIGHT_BUTTON_DOWN
    | RI_MOUSE_MIDDLE_BUTTON_DOWN
    | RI_MOUSE_BUTTON_4_DOWN
    | RI_MOUSE_BUTTON_5_DOWN
)

_CURSOR_TIMER_ID: Final[int] = 1
_RAW_BUFFER_BYTES: Final[int] = 256
_PTR_SIZE: Final[int] = ctypes.sizeof(ctypes.c_void_p)
_PTR_MASK: Final[int] = (1 << (_PTR_SIZE * 8)) - 1

# Pointer-sized Win32 scalar aliases (safe on x64 and x86)
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t
UINT_PTR = ctypes.c_size_t

if sys.platform == "win32":
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)
else:
    WNDPROC = ctypes.CFUNCTYPE(LRESULT, ctypes.c_void_p, ctypes.c_uint, WPARAM, LPARAM)


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", wintypes.DWORD),
        ("dwSize", wintypes.DWORD),
        ("hDevice", wintypes.HANDLE),
        ("wParam", WPARAM),
    ]


class RAWKEYBOARD(ctypes.Structure):
    _fields_ = [
        ("MakeCode", wintypes.USHORT),
        ("Flags", wintypes.USHORT),
        ("Reserved", wintypes.USHORT),
        ("VKey", wintypes.USHORT),
        ("Message", wintypes.UINT),
        ("ExtraInformation", wintypes.ULONG),
    ]


class _RAWMOUSE_BUTTONS(ctypes.Structure):
    _fields_ = [
        ("usButtonFlags", wintypes.USHORT),
        ("usButtonData", wintypes.USHORT),
    ]


class _RAWMOUSE_BUTTONS_UNION(ctypes.Union):
    _anonymous_ = ("buttons",)
    _fields_ = [
        ("ulButtons", wintypes.ULONG),
        ("buttons", _RAWMOUSE_BUTTONS),
    ]


class RAWMOUSE(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("usFlags", wintypes.USHORT),
        ("u", _RAWMOUSE_BUTTONS_UNION),
        ("ulRawButtons", wintypes.ULONG),
        ("lLastX", wintypes.LONG),
        ("lLastY", wintypes.LONG),
        ("ulExtraInformation", wintypes.ULONG),
    ]


class _RAWINPUT_DATA(ctypes.Union):
    _fields_ = [
        ("mouse", RAWMOUSE),
        ("keyboard", RAWKEYBOARD),
    ]


class RAWINPUT(ctypes.Structure):
    _fields_ = [
        ("header", RAWINPUTHEADER),
        ("data", _RAWINPUT_DATA),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


def verify_win32_struct_layout() -> dict[str, int]:
    """Assert ABI sizes for Win32 Raw Input structs on the active pointer width."""
    is_64bit = _PTR_SIZE == 8
    expected = {
        "RAWINPUTDEVICE": 16 if is_64bit else 12,
        "RAWINPUTHEADER": 24 if is_64bit else 16,
        "RAWKEYBOARD": 16,
        "RAWMOUSE": 24,
        "RAWINPUT": 48 if is_64bit else 40,
        "WNDCLASSEXW": 80 if is_64bit else 48,
    }
    actual = {
        "RAWINPUTDEVICE": ctypes.sizeof(RAWINPUTDEVICE),
        "RAWINPUTHEADER": ctypes.sizeof(RAWINPUTHEADER),
        "RAWKEYBOARD": ctypes.sizeof(RAWKEYBOARD),
        "RAWMOUSE": ctypes.sizeof(RAWMOUSE),
        "RAWINPUT": ctypes.sizeof(RAWINPUT),
        "WNDCLASSEXW": ctypes.sizeof(WNDCLASSEXW),
    }
    for name, expected_size in expected.items():
        if actual[name] != expected_size:
            raise AssertionError(
                f"Win32 struct ABI mismatch for {name}: "
                f"got {actual[name]}, expected {expected_size}"
            )
    if RAWMOUSE.lLastX.offset != 12 or RAWMOUSE.lLastY.offset != 16:
        raise AssertionError(
            f"RAWMOUSE field offset mismatch: lLastX={RAWMOUSE.lLastX.offset}, "
            f"lLastY={RAWMOUSE.lLastY.offset}"
        )
    return actual


# Enforce ABI alignment invariants at import time.
verify_win32_struct_layout()


class PhysicalInputDetector:
    """Pure deterministic detector for physical keyboard/mouse takeover (M0-M4 strict rules).

    Strict M0-M4 rules (plan §2, §4.3):
    - Events with `h_device == 0` (synthetic injected input such as `SendInput`) are ignored.
    - Single physical `Esc` (`0x1B`) returns `"physical_esc"`.
    - Any other physical key returns `"physical_key:0xXX"`.
    - Cumulative relative mouse vector triggers `"physical_mouse_move"` when `hypot > threshold`.
    - Absolute `GetCursorPos` backup triggers `"cursor_poll_move"` when `hypot > threshold`.
    - Any physical mouse button down triggers `"physical_mouse_button"`.
    """

    def __init__(self, mouse_threshold_px: float = 6.0) -> None:
        if mouse_threshold_px <= 0:
            raise ValueError(f"mouse_threshold_px must be > 0, got {mouse_threshold_px}")
        self._mouse_threshold_px = float(mouse_threshold_px)
        self._state_lock = threading.Lock()
        self._armed = False
        self._cum_dx = 0.0
        self._cum_dy = 0.0
        self._anchor_pos: tuple[int, int] | None = None

    @property
    def mouse_threshold_px(self) -> float:
        return self._mouse_threshold_px

    @property
    def is_armed(self) -> bool:
        with self._state_lock:
            return self._armed

    def arm(self, anchor_pos: tuple[int, int] | None = None) -> None:
        """Arm detection and reset cumulative relative drift and cursor anchor."""
        with self._state_lock:
            self._cum_dx = 0.0
            self._cum_dy = 0.0
            self._anchor_pos = anchor_pos
            self._armed = True

    def update_cursor_anchor(self, anchor_pos: tuple[int, int]) -> None:
        """Sync polling anchor for an authorized cursor move without disarming WM_INPUT."""
        with self._state_lock:
            if self._armed and self._anchor_pos is not None:
                self._anchor_pos = (int(anchor_pos[0]), int(anchor_pos[1]))

    def disarm(self) -> None:
        """Disarm detection and clear tracked mouse state."""
        with self._state_lock:
            self._armed = False
            self._cum_dx = 0.0
            self._cum_dy = 0.0
            self._anchor_pos = None

    def on_key_down(self, vk_code: int, h_device: int) -> str | None:
        """Handle a raw keyboard key-down event."""
        if h_device == 0:
            return None
        with self._state_lock:
            if not self._armed:
                return None
        if vk_code == VK_ESCAPE:
            return "physical_esc"
        return f"physical_key:0x{vk_code & 0xFF:02X}"

    def on_mouse_relative(self, dx: int, dy: int, h_device: int) -> str | None:
        """Handle a relative `RAWMOUSE` delta (`MOUSE_MOVE_RELATIVE`)."""
        if h_device == 0:
            return None
        with self._state_lock:
            if not self._armed:
                return None
            self._cum_dx += dx
            self._cum_dy += dy
            distance = math.hypot(self._cum_dx, self._cum_dy)
        if distance > self._mouse_threshold_px:
            return "physical_mouse_move"
        return None

    def on_cursor_pos(self, x: int, y: int) -> str | None:
        """Handle a `GetCursorPos` absolute screen coordinate sample."""
        with self._state_lock:
            if not self._armed:
                return None
            if self._anchor_pos is None:
                self._anchor_pos = (x, y)
                return None
            anchor_x, anchor_y = self._anchor_pos
        if math.hypot(x - anchor_x, y - anchor_y) > self._mouse_threshold_px:
            return "cursor_poll_move"
        return None

    def on_mouse_button(self, button_flags: int, h_device: int) -> str | None:
        """Handle `RAWMOUSE.usButtonFlags`."""
        if h_device == 0:
            return None
        with self._state_lock:
            if not self._armed:
                return None
        if button_flags & RI_MOUSE_ANY_BUTTON_DOWN:
            return "physical_mouse_button"
        return None


class _Win32Api:
    """Isolated Win32 user32/kernel32 bindings with explicit 64-bit safe prototypes."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("NativeInputGuard requires Windows (win32)")
        self.user32: Any = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_prototypes()

    def _configure_prototypes(self) -> None:
        k32 = self.kernel32
        k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k32.GetModuleHandleW.restype = wintypes.HMODULE
        k32.GetCurrentThreadId.argtypes = []
        k32.GetCurrentThreadId.restype = wintypes.DWORD

        u32 = self.user32
        u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        u32.DefWindowProcW.restype = LRESULT

        u32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        u32.RegisterClassExW.restype = wintypes.ATOM

        u32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        u32.UnregisterClassW.restype = wintypes.BOOL

        u32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        u32.CreateWindowExW.restype = wintypes.HWND

        u32.DestroyWindow.argtypes = [wintypes.HWND]
        u32.DestroyWindow.restype = wintypes.BOOL

        u32.RegisterRawInputDevices.argtypes = [
            ctypes.POINTER(RAWINPUTDEVICE),
            wintypes.UINT,
            wintypes.UINT,
        ]
        u32.RegisterRawInputDevices.restype = wintypes.BOOL

        u32.GetRawInputData.argtypes = [
            wintypes.HANDLE,
            wintypes.UINT,
            wintypes.LPVOID,
            ctypes.POINTER(wintypes.UINT),
            wintypes.UINT,
        ]
        u32.GetRawInputData.restype = wintypes.UINT

        u32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        u32.GetMessageW.restype = ctypes.c_int

        u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u32.TranslateMessage.restype = wintypes.BOOL

        u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u32.DispatchMessageW.restype = LRESULT

        u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        u32.PostMessageW.restype = wintypes.BOOL

        u32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
        u32.PostThreadMessageW.restype = wintypes.BOOL

        u32.PostQuitMessage.argtypes = [ctypes.c_int]
        u32.PostQuitMessage.restype = None

        u32.SetTimer.argtypes = [wintypes.HWND, UINT_PTR, wintypes.UINT, ctypes.c_void_p]
        u32.SetTimer.restype = UINT_PTR

        u32.KillTimer.argtypes = [wintypes.HWND, UINT_PTR]
        u32.KillTimer.restype = wintypes.BOOL

        u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        u32.GetCursorPos.restype = wintypes.BOOL

        u32.RegisterHotKey.argtypes = [
            wintypes.HWND,
            ctypes.c_int,
            wintypes.UINT,
            wintypes.UINT,
        ]
        u32.RegisterHotKey.restype = wintypes.BOOL

        u32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.UnregisterHotKey.restype = wintypes.BOOL

    def get_cursor_pos(self) -> tuple[int, int] | None:
        point = wintypes.POINT()
        if not self.user32.GetCursorPos(ctypes.byref(point)):
            return None
        return (int(point.x), int(point.y))


class NativeInputGuard:
    """Dedicated Win32 `WM_INPUT` + `GetCursorPos` daemon thread feeding `StopSignal`.

    Runs a zero-heavy-work Win32 message pump on a dedicated daemon thread
    (`lingpaw-native-input-guard`) hosting a message-only window (`HWND_MESSAGE`)
    registered with `RIDEV_INPUTSINK` for physical keyboard and mouse events, plus
    a `WM_TIMER` `GetCursorPos` backup check.
    """

    def __init__(
        self,
        stop_signal: StopSignal,
        *,
        mouse_threshold_px: float = 6.0,
        poll_interval_ms: int = 15,
        cursor_pos_getter: Callable[[], tuple[int, int] | None] | None = None,
        takeover_mode: TakeoverMode = "strict",
        escape_hotkey: str = DEFAULT_ESCAPE_HOTKEY,
    ) -> None:
        if poll_interval_ms <= 0:
            raise ValueError(f"poll_interval_ms must be > 0, got {poll_interval_ms}")
        if takeover_mode not in ("manual", "strict"):
            raise ValueError(f"takeover_mode must be 'manual' or 'strict', got {takeover_mode!r}")
        hotkey_mods, hotkey_vk, hotkey_label = parse_hotkey_spec(escape_hotkey)
        self._stop_signal = stop_signal
        self._takeover_mode: TakeoverMode = takeover_mode
        self._escape_hotkey_mods = hotkey_mods
        self._escape_hotkey_vk = hotkey_vk
        self._escape_hotkey_label = hotkey_label
        self._detector = PhysicalInputDetector(mouse_threshold_px=mouse_threshold_px)
        self._poll_interval_ms = poll_interval_ms
        self._win32 = _Win32Api()
        self._cursor_pos_getter = cursor_pos_getter or self._win32.get_cursor_pos

        self._lifecycle_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._thread_ident: int | None = None
        self._win32_tid: int | None = None
        self._hwnd: int | None = None
        self._active_escape_hotkey: str | None = None
        self._ready_event = threading.Event()
        self._startup_error: BaseException | None = None

        # Preallocated per-instance buffers and callback reference to avoid GC inside WndProc
        self._raw_buf = (ctypes.c_ubyte * _RAW_BUFFER_BYTES)()
        self._raw_view = RAWINPUT.from_buffer(self._raw_buf)
        self._raw_size = wintypes.UINT(_RAW_BUFFER_BYTES)
        self._wndproc_cb: Any = None
        self._window_destroyed = False

    @property
    def takeover_mode(self) -> TakeoverMode:
        return self._takeover_mode

    @property
    def active_escape_hotkey(self) -> str | None:
        with self._lifecycle_lock:
            return self._active_escape_hotkey

    @property
    def configured_escape_hotkey(self) -> str:
        return self._escape_hotkey_label

    @property
    def detector(self) -> PhysicalInputDetector:
        return self._detector

    @property
    def is_armed(self) -> bool:
        return self._detector.is_armed

    @property
    def is_running(self) -> bool:
        with self._lifecycle_lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def thread_ident(self) -> int | None:
        with self._lifecycle_lock:
            return self._thread_ident

    def start(self, timeout: float = 5.0) -> None:
        """Start the dedicated Win32 Raw Input message-pump thread."""
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._ready_event.clear()
            self._startup_error = None
            self._thread_ident = None
            self._win32_tid = None
            self._hwnd = None
            self._active_escape_hotkey = None
            thread = threading.Thread(
                target=self._pump_loop,
                name="lingpaw-native-input-guard",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        if not self._ready_event.wait(timeout=timeout):
            self.stop(timeout=1.0)
            raise RuntimeError("NativeInputGuard timed out waiting for Win32 message pump startup")

        if self._startup_error is not None:
            err = self._startup_error
            self.stop(timeout=1.0)
            raise RuntimeError(f"NativeInputGuard startup failed: {err}") from err

    def arm(self, anchor_pos: tuple[int, int] | None = None) -> None:
        """Arm takeover detection (`strict`: lock cursor anchor; `manual`: no cursor polling)."""
        if self._takeover_mode == "manual":
            self._detector.arm(anchor_pos=None)
            return
        if anchor_pos is None:
            anchor_pos = self._cursor_pos_getter()
        self._detector.arm(anchor_pos=anchor_pos)

    def update_cursor_anchor(self, anchor_pos: tuple[int, int]) -> None:
        """Update GetCursorPos polling anchor for authorized synthetic cursor positioning."""
        self._detector.update_cursor_anchor(anchor_pos)

    def disarm(self) -> None:
        """Disarm physical takeover detection."""
        self._detector.disarm()

    def stop(self, timeout: float = 2.0) -> bool:
        """Shut down the Win32 message pump cleanly and join the thread."""
        self._detector.disarm()
        with self._lifecycle_lock:
            thread = self._thread
            hwnd = self._hwnd
            win32_tid = self._win32_tid

        if thread is None:
            return True

        posted = False
        if hwnd:
            posted = bool(self._win32.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
        if not posted and win32_tid:
            self._win32.user32.PostThreadMessageW(win32_tid, WM_QUIT, 0, 0)

        if threading.get_ident() != thread.ident:
            thread.join(timeout=timeout)

        stopped = not thread.is_alive()
        if stopped:
            with self._lifecycle_lock:
                self._thread = None
                self._thread_ident = None
                self._win32_tid = None
                self._hwnd = None
                self._active_escape_hotkey = None
        return stopped

    def __enter__(self) -> NativeInputGuard:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _trigger_if_needed(self, reason: str | None) -> str | None:
        if reason is not None:
            # Fire StopSignal lock-free FIRST before disarming to minimize stop latency.
            self._stop_signal.trigger_stop(reason)
            self._detector.disarm()
        return reason

    def dispatch_hotkey(self, hotkey_id: int = ESCAPE_HOTKEY_ID) -> str | None:
        """Handle a Win32 `WM_HOTKEY` escape event and immediately trigger `StopSignal`."""
        if hotkey_id != ESCAPE_HOTKEY_ID:
            return None
        return self._trigger_if_needed("escape_hotkey")

    def dispatch_key_down(self, vk_code: int, h_device: int) -> str | None:
        """Evaluate a key-down event and immediately trigger `StopSignal` if matched."""
        if self._takeover_mode == "manual":
            return None
        return self._trigger_if_needed(self._detector.on_key_down(vk_code, h_device))

    def dispatch_mouse_relative(self, dx: int, dy: int, h_device: int) -> str | None:
        """Evaluate a relative mouse delta and immediately trigger `StopSignal` if matched."""
        if self._takeover_mode == "manual":
            return None
        return self._trigger_if_needed(self._detector.on_mouse_relative(dx, dy, h_device))

    def dispatch_mouse_button(self, button_flags: int, h_device: int) -> str | None:
        """Evaluate mouse button flags and immediately trigger `StopSignal` if matched."""
        if self._takeover_mode == "manual":
            return None
        return self._trigger_if_needed(self._detector.on_mouse_button(button_flags, h_device))

    def poll_cursor_once(self) -> str | None:
        """Sample cursor position once via `GetCursorPos` backup and trigger if `> threshold`."""
        if self._takeover_mode == "manual":
            return None
        pos = self._cursor_pos_getter()
        if pos is None:
            return None
        return self._trigger_if_needed(self._detector.on_cursor_pos(pos[0], pos[1]))

    def dispatch_raw_input(self, raw: RAWINPUT) -> str | None:
        """Parse a `RAWINPUT` packet and trigger `StopSignal` directly if physical takeover."""
        if self._takeover_mode == "manual":
            return None
        h_device = int(raw.header.hDevice or 0)
        if h_device == 0:
            return None

        dw_type = int(raw.header.dwType)
        if dw_type == RIM_TYPEKEYBOARD:
            kbd = raw.data.keyboard
            if kbd.Message in (WM_KEYDOWN, WM_SYSKEYDOWN):
                return self.dispatch_key_down(int(kbd.VKey), h_device)
            return None

        if dw_type == RIM_TYPEMOUSE:
            mouse = raw.data.mouse
            button_reason = self.dispatch_mouse_button(int(mouse.usButtonFlags), h_device)
            if button_reason is not None:
                return button_reason
            if (int(mouse.usFlags) & MOUSE_MOVE_ABSOLUTE) == 0:
                return self.dispatch_mouse_relative(int(mouse.lLastX), int(mouse.lLastY), h_device)
            return self.poll_cursor_once()

        return None

    def _on_wm_input(self, lparam: int) -> None:
        if not self._detector.is_armed:
            return
        self._raw_size.value = _RAW_BUFFER_BYTES
        copied = self._win32.user32.GetRawInputData(
            ctypes.c_void_p(lparam & _PTR_MASK),
            RID_INPUT,
            ctypes.byref(self._raw_buf),
            ctypes.byref(self._raw_size),
            ctypes.sizeof(RAWINPUTHEADER),
        )
        if copied == 0xFFFFFFFF or copied < ctypes.sizeof(RAWINPUTHEADER):
            return
        self.dispatch_raw_input(self._raw_view)

    def _register_escape_hotkey(self, hwnd: int) -> str | None:
        """Register global manual-mode escape hotkey (default `Ctrl+F12` -> `Ctrl+Alt+Pause`)."""
        u32 = self._win32.user32
        primary_mods = self._escape_hotkey_mods
        primary_vk = self._escape_hotkey_vk
        primary_label = self._escape_hotkey_label
        if u32.RegisterHotKey(hwnd, ESCAPE_HOTKEY_ID, primary_mods, primary_vk):
            return primary_label
        primary_err = ctypes.get_last_error()
        fallback_mods = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
        fallback_vk = VK_PAUSE
        if (primary_mods, primary_vk) != (fallback_mods, fallback_vk):
            logger.warning(
                "NativeInputGuard failed to register primary escape hotkey %s (err=%s); "
                "falling back to %s",
                primary_label,
                primary_err,
                FALLBACK_ESCAPE_HOTKEY,
            )
            if u32.RegisterHotKey(hwnd, ESCAPE_HOTKEY_ID, fallback_mods, fallback_vk):
                return FALLBACK_ESCAPE_HOTKEY
            fallback_err = ctypes.get_last_error()
            logger.warning(
                "NativeInputGuard failed to register fallback escape hotkey %s (err=%s); "
                "continuing without global hotkey "
                "(UI Stop button & heartbeat watchdog remain active)",
                FALLBACK_ESCAPE_HOTKEY,
                fallback_err,
            )
            return None
        logger.warning(
            "NativeInputGuard failed to register escape hotkey %s (err=%s); "
            "continuing without global hotkey (UI Stop button & heartbeat watchdog remain active)",
            primary_label,
            primary_err,
        )
        return None

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_HOTKEY and wparam == ESCAPE_HOTKEY_ID:
            self.dispatch_hotkey(int(wparam))
            return 0
        if msg == WM_INPUT:
            if self._takeover_mode == "strict":
                self._on_wm_input(lparam)
            return int(self._win32.user32.DefWindowProcW(hwnd, msg, wparam, lparam))
        if msg == WM_TIMER and wparam == _CURSOR_TIMER_ID:
            if self._takeover_mode == "strict" and self._detector.is_armed:
                self.poll_cursor_once()
            return 0
        if msg == WM_CLOSE:
            if self._takeover_mode == "strict":
                self._win32.user32.KillTimer(hwnd, _CURSOR_TIMER_ID)
            else:
                with self._lifecycle_lock:
                    has_hotkey = self._active_escape_hotkey is not None
                    self._active_escape_hotkey = None
                if has_hotkey:
                    self._win32.user32.UnregisterHotKey(hwnd, ESCAPE_HOTKEY_ID)
            self._win32.user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            self._window_destroyed = True
            self._win32.user32.PostQuitMessage(0)
            return 0
        return int(self._win32.user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _pump_loop(self) -> None:
        u32 = self._win32.user32
        k32 = self._win32.kernel32

        class_name = f"LingPawRawInputGuard_{id(self)}"
        hinstance = k32.GetModuleHandleW(None)
        hwnd = 0
        class_registered = False
        self._window_destroyed = False

        try:
            self._wndproc_cb = WNDPROC(self._wndproc)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_cb
            wc.hInstance = hinstance
            wc.lpszClassName = class_name

            atom = u32.RegisterClassExW(ctypes.byref(wc))
            if not atom:
                raise ctypes.WinError(ctypes.get_last_error())
            class_registered = True

            hwnd = u32.CreateWindowExW(
                0,
                class_name,
                class_name,
                0,
                0,
                0,
                0,
                0,
                ctypes.c_void_p(HWND_MESSAGE),
                None,
                hinstance,
                None,
            )
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())

            active_hotkey: str | None = None
            if self._takeover_mode == "strict":
                devices = (RAWINPUTDEVICE * 2)(
                    RAWINPUTDEVICE(
                        HID_USAGE_PAGE_GENERIC,
                        HID_USAGE_GENERIC_KEYBOARD,
                        RIDEV_INPUTSINK,
                        hwnd,
                    ),
                    RAWINPUTDEVICE(
                        HID_USAGE_PAGE_GENERIC,
                        HID_USAGE_GENERIC_MOUSE,
                        RIDEV_INPUTSINK,
                        hwnd,
                    ),
                )
                if not u32.RegisterRawInputDevices(devices, 2, ctypes.sizeof(RAWINPUTDEVICE)):
                    raise ctypes.WinError(ctypes.get_last_error())

                if not u32.SetTimer(hwnd, _CURSOR_TIMER_ID, self._poll_interval_ms, None):
                    raise ctypes.WinError(ctypes.get_last_error())
            else:
                active_hotkey = self._register_escape_hotkey(int(hwnd))

            with self._lifecycle_lock:
                self._thread_ident = threading.get_ident()
                self._win32_tid = int(k32.GetCurrentThreadId())
                self._hwnd = int(hwnd)
                self._active_escape_hotkey = active_hotkey
            self._ready_event.set()

            msg = wintypes.MSG()
            while True:
                rc = u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if rc <= 0:
                    if rc < 0:
                        logger.warning(
                            "NativeInputGuard GetMessageW returned -1 (err=%s)",
                            ctypes.get_last_error(),
                        )
                    break
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
        except BaseException as exc:
            self._startup_error = exc
            self._ready_event.set()
        finally:
            if hwnd and not self._window_destroyed:
                if self._takeover_mode == "strict":
                    u32.KillTimer(hwnd, _CURSOR_TIMER_ID)
                else:
                    with self._lifecycle_lock:
                        has_hotkey = self._active_escape_hotkey is not None
                        self._active_escape_hotkey = None
                    if has_hotkey:
                        u32.UnregisterHotKey(hwnd, ESCAPE_HOTKEY_ID)
                u32.DestroyWindow(hwnd)
            if class_registered:
                u32.UnregisterClassW(class_name, hinstance)
            with self._lifecycle_lock:
                self._hwnd = None
                self._win32_tid = None
                self._active_escape_hotkey = None


__all__ = [
    "DEFAULT_ESCAPE_HOTKEY",
    "ESCAPE_HOTKEY_ID",
    "FALLBACK_ESCAPE_HOTKEY",
    "HID_USAGE_GENERIC_KEYBOARD",
    "HID_USAGE_GENERIC_MOUSE",
    "HID_USAGE_PAGE_GENERIC",
    "HWND_MESSAGE",
    "MOD_ALT",
    "MOD_CONTROL",
    "MOD_NOREPEAT",
    "MOD_SHIFT",
    "MOD_WIN",
    "MOUSE_MOVE_ABSOLUTE",
    "MOUSE_MOVE_RELATIVE",
    "NativeInputGuard",
    "PhysicalInputDetector",
    "RAWINPUT",
    "RAWINPUTDEVICE",
    "RAWINPUTHEADER",
    "RAWKEYBOARD",
    "RAWMOUSE",
    "RIDEV_INPUTSINK",
    "RID_INPUT",
    "RIM_TYPEKEYBOARD",
    "RIM_TYPEMOUSE",
    "RI_MOUSE_ANY_BUTTON_DOWN",
    "RI_MOUSE_BUTTON_4_DOWN",
    "RI_MOUSE_BUTTON_5_DOWN",
    "RI_MOUSE_LEFT_BUTTON_DOWN",
    "RI_MOUSE_MIDDLE_BUTTON_DOWN",
    "RI_MOUSE_RIGHT_BUTTON_DOWN",
    "TakeoverMode",
    "VK_ESCAPE",
    "VK_F12",
    "VK_PAUSE",
    "WM_HOTKEY",
    "WM_INPUT",
    "WM_KEYDOWN",
    "WM_SYSKEYDOWN",
    "WNDCLASSEXW",
    "parse_hotkey_spec",
    "verify_win32_struct_layout",
]
