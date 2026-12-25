"""Per-Monitor DPI V2 window capture, occlusion check, and epoch invalidation (R-V3-10)."""

from __future__ import annotations

import contextlib
import ctypes
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import cv2
import numpy as np
from numpy.typing import NDArray

from .models import CaptureFrame, ClientRect, NormPoint, WindowGeometry
from .uia_worker_proc import ensure_per_monitor_v2

_PW_CLIENTONLY = 0x00000001
_PW_RENDERFULLCONTENT = 0x00000002
_BI_RGB = 0
_DIB_RGB_COLORS = 0
_SRCCOPY = 0x00CC0020
_GA_ROOT = 2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_ELEVATION_CLASS = 20


@dataclass(frozen=True, slots=True)
class PrintWindowOutcome:
    """Explicitly separates PrintWindow API errors from genuine all-black GPU frames."""

    frame_bgr: NDArray[np.uint8] | None
    api_ok: bool
    is_all_black: bool = False
    error: str = ""


@runtime_checkable
class GdiSurfaceOps(Protocol):
    """Low-level Win32 GDI operations wrapped for strict SelectObject-before-GetDIBits ordering."""

    def get_dc(self, hwnd: int) -> int: ...
    def create_compatible_dc(self, hdc: int) -> int: ...
    def create_compatible_bitmap(self, hdc: int, width: int, height: int) -> int: ...
    def select_object(self, hdc: int, obj: int) -> int: ...
    def print_window(self, hwnd: int, hdc: int, flags: int) -> bool: ...
    def get_dibits_bgr(
        self, hdc: int, hbmp: int, width: int, height: int
    ) -> NDArray[np.uint8] | None: ...
    def delete_object(self, obj: int) -> None: ...
    def delete_dc(self, hdc: int) -> None: ...
    def release_dc(self, hwnd: int, hdc: int) -> None: ...


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint32 * 3),
    ]


class Win32GdiSurfaceOps:
    """Real Win32 GDI backend for PrintWindow capture."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32GdiSurfaceOps requires Windows")
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

        self._user32.GetDC.argtypes = [ctypes.c_void_p]
        self._user32.GetDC.restype = ctypes.c_void_p
        self._user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._user32.ReleaseDC.restype = ctypes.c_int
        self._user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        self._user32.PrintWindow.restype = ctypes.c_int

        self._gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        self._gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        self._gdi32.CreateCompatibleBitmap.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
        ]
        self._gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
        self._gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._gdi32.SelectObject.restype = ctypes.c_void_p
        self._gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        self._gdi32.DeleteObject.restype = ctypes.c_int
        self._gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        self._gdi32.DeleteDC.restype = ctypes.c_int
        self._gdi32.GetDIBits.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.POINTER(_BITMAPINFO),
            ctypes.c_uint,
        ]
        self._gdi32.GetDIBits.restype = ctypes.c_int

    def get_dc(self, hwnd: int) -> int:
        return int(self._user32.GetDC(ctypes.c_void_p(hwnd)) or 0)

    def create_compatible_dc(self, hdc: int) -> int:
        return int(self._gdi32.CreateCompatibleDC(ctypes.c_void_p(hdc)) or 0)

    def create_compatible_bitmap(self, hdc: int, width: int, height: int) -> int:
        return int(self._gdi32.CreateCompatibleBitmap(ctypes.c_void_p(hdc), width, height) or 0)

    def select_object(self, hdc: int, obj: int) -> int:
        return int(self._gdi32.SelectObject(ctypes.c_void_p(hdc), ctypes.c_void_p(obj)) or 0)

    def print_window(self, hwnd: int, hdc: int, flags: int) -> bool:
        return bool(self._user32.PrintWindow(ctypes.c_void_p(hwnd), ctypes.c_void_p(hdc), flags))

    def get_dibits_bgr(
        self, hdc: int, hbmp: int, width: int, height: int
    ) -> NDArray[np.uint8] | None:
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        buf = np.empty((height, width, 4), dtype=np.uint8)
        rows = int(
            self._gdi32.GetDIBits(
                ctypes.c_void_p(hdc),
                ctypes.c_void_p(hbmp),
                0,
                height,
                buf.ctypes.data_as(ctypes.c_void_p),
                ctypes.byref(bmi),
                _DIB_RGB_COLORS,
            )
        )
        if rows == 0:
            return None
        return np.ascontiguousarray(buf[:, :, :3])

    def delete_object(self, obj: int) -> None:
        self._gdi32.DeleteObject(ctypes.c_void_p(obj))

    def delete_dc(self, hdc: int) -> None:
        self._gdi32.DeleteDC(ctypes.c_void_p(hdc))

    def release_dc(self, hwnd: int, hdc: int) -> None:
        self._user32.ReleaseDC(ctypes.c_void_p(hwnd), ctypes.c_void_p(hdc))


def capture_print_window_gdi(
    hwnd: int,
    width: int,
    height: int,
    ops: GdiSurfaceOps,
) -> PrintWindowOutcome:
    """Capture via PrintWindow, deselecting bitmap before GetDIBits and freeing GDI handles."""
    if width <= 0 or height <= 0:
        return PrintWindowOutcome(frame_bgr=None, api_ok=False, error="invalid_dimensions")

    hwnd_dc = 0
    mem_dc = 0
    bmp = 0
    old_bmp = 0
    bmp_selected = False
    try:
        hwnd_dc = ops.get_dc(hwnd)
        if not hwnd_dc:
            return PrintWindowOutcome(frame_bgr=None, api_ok=False, error="get_dc_failed")
        mem_dc = ops.create_compatible_dc(hwnd_dc)
        if not mem_dc:
            return PrintWindowOutcome(
                frame_bgr=None, api_ok=False, error="create_compatible_dc_failed"
            )
        bmp = ops.create_compatible_bitmap(hwnd_dc, width, height)
        if not bmp:
            return PrintWindowOutcome(
                frame_bgr=None, api_ok=False, error="create_compatible_bitmap_failed"
            )
        old_bmp = ops.select_object(mem_dc, bmp)
        if not old_bmp:
            return PrintWindowOutcome(frame_bgr=None, api_ok=False, error="select_object_failed")
        bmp_selected = True

        if not ops.print_window(hwnd, mem_dc, _PW_CLIENTONLY | _PW_RENDERFULLCONTENT):
            return PrintWindowOutcome(frame_bgr=None, api_ok=False, error="print_window_api_error")

        # Win32 GDI contract: bitmap MUST be deselected from mem_dc BEFORE calling GetDIBits.
        ops.select_object(mem_dc, old_bmp)
        bmp_selected = False

        frame = ops.get_dibits_bgr(mem_dc, bmp, width, height)
        if frame is None:
            return PrintWindowOutcome(frame_bgr=None, api_ok=False, error="get_dibits_failed")
        all_black = bool(frame.size > 0 and int(np.max(frame)) == 0)
        return PrintWindowOutcome(frame_bgr=frame, api_ok=True, is_all_black=all_black, error="")
    finally:
        if bmp_selected and mem_dc and old_bmp:
            with contextlib.suppress(Exception):
                ops.select_object(mem_dc, old_bmp)
        if bmp:
            with contextlib.suppress(Exception):
                ops.delete_object(bmp)
        if mem_dc:
            with contextlib.suppress(Exception):
                ops.delete_dc(mem_dc)
        if hwnd_dc:
            with contextlib.suppress(Exception):
                ops.release_dc(hwnd, hwnd_dc)


@runtime_checkable
class CaptureBackend(Protocol):
    """Platform backend for geometry, occlusion checks, PrintWindow, and screen-crop."""

    def ensure_pmv2(self) -> bool: ...
    def get_window_geometry(self, hwnd: int) -> WindowGeometry: ...
    def get_active_window(self) -> WindowGeometry: ...
    def window_from_point(self, x_phys: int, y_phys: int) -> int: ...
    def root_window(self, hwnd: int) -> int: ...
    def print_window(self, hwnd: int, width: int, height: int) -> PrintWindowOutcome: ...
    def screen_crop(self, rect: ClientRect) -> NDArray[np.uint8] | None: ...


def capture_screen_crop_gdi(
    rect: ClientRect,
    ops: GdiSurfaceOps,
    bitblt: Callable[[int, int, int, int, int, int, int, int, int], bool],
) -> NDArray[np.uint8] | None:
    """Capture screen region via BitBlt, validating SelectObject/BitBlt and freeing GDI handles."""
    left, top, right, bottom = rect
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return None
    screen_dc = 0
    mem_dc = 0
    bmp = 0
    old_bmp = 0
    bmp_selected = False
    try:
        screen_dc = ops.get_dc(0)
        if not screen_dc:
            return None
        mem_dc = ops.create_compatible_dc(screen_dc)
        bmp = ops.create_compatible_bitmap(screen_dc, width, height)
        if not mem_dc or not bmp:
            return None
        old_bmp = ops.select_object(mem_dc, bmp)
        if not old_bmp:
            return None
        bmp_selected = True
        if not bitblt(mem_dc, 0, 0, width, height, screen_dc, left, top, _SRCCOPY):
            return None
        ops.select_object(mem_dc, old_bmp)
        bmp_selected = False
        return ops.get_dibits_bgr(mem_dc, bmp, width, height)
    finally:
        if bmp_selected and mem_dc and old_bmp:
            with contextlib.suppress(Exception):
                ops.select_object(mem_dc, old_bmp)
        if bmp:
            with contextlib.suppress(Exception):
                ops.delete_object(bmp)
        if mem_dc:
            with contextlib.suppress(Exception):
                ops.delete_dc(mem_dc)
        if screen_dc:
            with contextlib.suppress(Exception):
                ops.release_dc(0, screen_dc)


class Win32CaptureBackend:
    """Live Windows 10/11 capture backend (Per-Monitor DPI V2)."""

    def __init__(self, gdi_ops: GdiSurfaceOps | None = None) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32CaptureBackend requires Windows")
        from ctypes import wintypes

        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        # Explicit 64-bit Win32 signatures (HANDLE/HWND/HDC as c_void_p).
        self._user32.GetWindowThreadProcessId.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self._user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
        self._user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        self._user32.GetWindowTextW.restype = ctypes.c_int
        self._user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        self._user32.GetClassNameW.restype = ctypes.c_int
        self._user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
        self._user32.GetWindowRect.restype = ctypes.c_int
        self._user32.GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
        self._user32.GetClientRect.restype = ctypes.c_int
        self._user32.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]
        self._user32.ClientToScreen.restype = ctypes.c_int
        with contextlib.suppress(AttributeError):
            self._user32.GetDpiForWindow.argtypes = [ctypes.c_void_p]
            self._user32.GetDpiForWindow.restype = ctypes.c_uint32
        self._user32.GetForegroundWindow.argtypes = []
        self._user32.GetForegroundWindow.restype = ctypes.c_void_p
        self._user32.WindowFromPoint.argtypes = [wintypes.POINT]
        self._user32.WindowFromPoint.restype = ctypes.c_void_p
        self._user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self._user32.GetAncestor.restype = ctypes.c_void_p

        self._gdi32.BitBlt.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint32,
        ]
        self._gdi32.BitBlt.restype = ctypes.c_int

        self._kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        self._kernel32.OpenProcess.restype = ctypes.c_void_p
        self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self._kernel32.CloseHandle.restype = ctypes.c_int

        self._advapi32.OpenProcessToken.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self._advapi32.OpenProcessToken.restype = ctypes.c_int
        self._advapi32.GetTokenInformation.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self._advapi32.GetTokenInformation.restype = ctypes.c_int

        self._gdi_ops = gdi_ops if gdi_ops is not None else Win32GdiSurfaceOps()

    def ensure_pmv2(self) -> bool:
        return ensure_per_monitor_v2()

    def _is_hwnd_elevated(self, hwnd: int) -> bool:
        pid = ctypes.c_uint32(0)
        self._user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        if not pid.value:
            return False
        proc = self._kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid.value)
        if not proc:
            # Access denied opening target process token usually indicates an elevated process.
            return ctypes.get_last_error() == 5
        proc_ptr = ctypes.c_void_p(proc)
        token = ctypes.c_void_p()
        try:
            if not self._advapi32.OpenProcessToken(proc_ptr, _TOKEN_QUERY, ctypes.byref(token)):
                return ctypes.get_last_error() == 5
            elevation = ctypes.c_uint32(0)
            ret_len = ctypes.c_uint32(0)
            ok = self._advapi32.GetTokenInformation(
                token,
                _TOKEN_ELEVATION_CLASS,
                ctypes.byref(elevation),
                ctypes.sizeof(elevation),
                ctypes.byref(ret_len),
            )
            return bool(ok and elevation.value != 0)
        finally:
            if token.value:
                self._kernel32.CloseHandle(token)
            self._kernel32.CloseHandle(proc_ptr)

    def get_window_geometry(self, hwnd: int) -> WindowGeometry:
        from ctypes import wintypes

        pmv2 = self.ensure_pmv2()
        title_buf = ctypes.create_unicode_buffer(512)
        self._user32.GetWindowTextW(ctypes.c_void_p(hwnd), title_buf, 512)
        cls_buf = ctypes.create_unicode_buffer(256)
        self._user32.GetClassNameW(ctypes.c_void_p(hwnd), cls_buf, 256)

        wrect = wintypes.RECT()
        self._user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(wrect))
        crect = wintypes.RECT()
        client_rect: ClientRect = (0, 0, 0, 0)
        if self._user32.GetClientRect(ctypes.c_void_p(hwnd), ctypes.byref(crect)):
            tl = wintypes.POINT(crect.left, crect.top)
            br = wintypes.POINT(crect.right, crect.bottom)
            if self._user32.ClientToScreen(
                ctypes.c_void_p(hwnd), ctypes.byref(tl)
            ) and self._user32.ClientToScreen(ctypes.c_void_p(hwnd), ctypes.byref(br)):
                client_rect = (int(tl.x), int(tl.y), int(br.x), int(br.y))

        dpi = 96
        with contextlib.suppress(Exception):
            dpi = int(self._user32.GetDpiForWindow(ctypes.c_void_p(hwnd)) or 96)

        return WindowGeometry(
            hwnd=int(hwnd),
            title=title_buf.value,
            class_name=cls_buf.value,
            client_rect=client_rect,
            window_rect=(int(wrect.left), int(wrect.top), int(wrect.right), int(wrect.bottom)),
            is_elevated=self._is_hwnd_elevated(hwnd),
            is_secure_desktop=False,
            dpi=dpi,
            per_monitor_v2=pmv2,
        )

    def get_active_window(self) -> WindowGeometry:
        hwnd = int(self._user32.GetForegroundWindow() or 0)
        if not hwnd:
            return WindowGeometry(
                hwnd=0,
                is_secure_desktop=True,
                per_monitor_v2=self.ensure_pmv2(),
            )
        return self.get_window_geometry(hwnd)

    def window_from_point(self, x_phys: int, y_phys: int) -> int:
        from ctypes import wintypes

        pt = wintypes.POINT(int(x_phys), int(y_phys))
        return int(self._user32.WindowFromPoint(pt) or 0)

    def root_window(self, hwnd: int) -> int:
        root = int(self._user32.GetAncestor(ctypes.c_void_p(hwnd), _GA_ROOT) or 0)
        return root or int(hwnd)

    def print_window(self, hwnd: int, width: int, height: int) -> PrintWindowOutcome:
        return capture_print_window_gdi(hwnd, width, height, self._gdi_ops)

    def screen_crop(self, rect: ClientRect) -> NDArray[np.uint8] | None:
        return capture_screen_crop_gdi(
            rect,
            self._gdi_ops,
            lambda dst_dc, dx, dy, w, h, src_dc, sx, sy, rop: bool(
                self._gdi32.BitBlt(
                    ctypes.c_void_p(dst_dc),
                    dx,
                    dy,
                    w,
                    h,
                    ctypes.c_void_p(src_dc),
                    sx,
                    sy,
                    rop,
                )
            ),
        )


def default_occlusion_sample_points(client_rect: ClientRect) -> tuple[tuple[int, int], ...]:
    """Generate 5 interior sample points (center + 4 inset quadrants) inside ClientRect."""
    left, top, right, bottom = client_rect
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return ()
    cx = left + width // 2
    cy = top + height // 2
    dx = max(1, width // 4)
    dy = max(1, height // 4)
    return (
        (cx, cy),
        (left + dx, top + dy),
        (right - dx, top + dy),
        (left + dx, bottom - dy),
        (right - dx, bottom - dy),
    )


def norm_to_physical_xy(norm_xy: NormPoint, client_rect: ClientRect) -> tuple[int, int]:
    """Map 0..1000 normalized ClientRect coordinates to physical screen pixels."""
    left, top, right, bottom = client_rect
    width = max(0, right - left)
    height = max(0, bottom - top)
    nx = max(0, min(1000, int(norm_xy[0])))
    ny = max(0, min(1000, int(norm_xy[1])))
    return (left + round(nx * width / 1000), top + round(ny * height / 1000))


def compute_roi_mae(
    before_bgr: NDArray[np.uint8] | None,
    after_bgr: NDArray[np.uint8] | None,
    norm_xy: NormPoint,
    *,
    half_size_px: int = 24,
) -> float | None:
    """Compute Mean Absolute Error within +-24px of `norm_xy` across two BGR frames."""
    if before_bgr is None or after_bgr is None:
        return None
    if before_bgr.shape != after_bgr.shape or before_bgr.size == 0:
        return None
    height, width = before_bgr.shape[:2]
    cx = max(0, min(width - 1, round(max(0, min(1000, norm_xy[0])) * (width - 1) / 1000)))
    cy = max(0, min(height - 1, round(max(0, min(1000, norm_xy[1])) * (height - 1) / 1000)))
    x1 = max(0, cx - half_size_px)
    y1 = max(0, cy - half_size_px)
    x2 = min(width, cx + half_size_px + 1)
    y2 = min(height, cy + half_size_px + 1)
    if x2 <= x1 or y2 <= y1:
        return None
    diff = np.abs(
        before_bgr[y1:y2, x1:x2].astype(np.float32) - after_bgr[y1:y2, x1:x2].astype(np.float32)
    )
    return float(np.mean(diff))


def compute_vertical_strip_roi_mae(
    before_bgr: NDArray[np.uint8] | None,
    after_bgr: NDArray[np.uint8] | None,
    norm_xy: NormPoint,
    *,
    half_width_px: int | None = None,
    half_height_px: int = 24,
    vertical_offsets_norm: Sequence[int] = (0, -55, -110),
) -> float | None:
    """Compute max MAE across narrow vertically stacked ROI strips at `norm_xy`.

    Detects vertical shift/highlight of tall selectable items even when the click
    point itself lands on a uniform lower interior region.
    """
    if before_bgr is None or after_bgr is None:
        return None
    if before_bgr.shape != after_bgr.shape or before_bgr.size == 0:
        return None
    height, width = before_bgr.shape[:2]
    cx = max(0, min(width - 1, round(max(0, min(1000, norm_xy[0])) * (width - 1) / 1000)))
    cy = max(0, min(height - 1, round(max(0, min(1000, norm_xy[1])) * (height - 1) / 1000)))
    hw = (
        half_width_px
        if half_width_px is not None
        else max(6, min(14, round(width * 0.010)))
    )
    hh = max(4, min(half_height_px, max(4, round(height * 0.030))))
    x1 = max(0, cx - hw)
    x2 = min(width, cx + hw + 1)
    if x2 <= x1:
        return None
    best: float | None = None
    for dy_norm in vertical_offsets_norm:
        py = cy + round(dy_norm * (height - 1) / 1000)
        if py < 0 or py >= height:
            continue
        y1 = max(0, py - hh)
        y2 = min(height, py + hh + 1)
        if y2 <= y1:
            continue
        diff = np.abs(
            before_bgr[y1:y2, x1:x2].astype(np.float32)
            - after_bgr[y1:y2, x1:x2].astype(np.float32)
        )
        mae = float(np.mean(diff))
        if best is None or mae > best:
            best = mae
    return best


def encode_bgr_to_jpeg(frame_bgr: NDArray[np.uint8] | None, *, quality: int = 80) -> bytes:
    """Encode BGR frame to JPEG bytes (empty bytes if frame is None)."""
    if frame_bgr is None or frame_bgr.size == 0:
        return b""
    ok, encoded = cv2.imencode(".jpg", frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    return bytes(encoded.tobytes()) if ok else b""


class DesktopWindowCapturer:
    """DPI V2 capturer with PrintWindow->occlusion-checked screen-crop and geometry epochs."""

    def __init__(
        self,
        backend: CaptureBackend,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._backend = backend
        self._clock = clock
        self._epoch_id = 0
        self._last_geometry: dict[int, WindowGeometry] = {}

    @property
    def epoch_id(self) -> int:
        return self._epoch_id

    @property
    def backend(self) -> CaptureBackend:
        return self._backend

    def is_occluded(
        self,
        hwnd: int,
        client_rect: ClientRect,
        sample_points: Sequence[tuple[int, int]] | None = None,
    ) -> bool:
        """Return True if any sample point hits another root window or points are empty."""
        points = (
            tuple(sample_points)
            if sample_points is not None
            else default_occlusion_sample_points(client_rect)
        )
        # Fail-closed: empty sample points MUST be treated as occluded.
        if not points:
            return True
        target_root = self._backend.root_window(hwnd)
        for px, py in points:
            hit = self._backend.window_from_point(px, py)
            if not hit or self._backend.root_window(hit) != target_root:
                return True
        return False

    def is_norm_point_occluded(
        self, hwnd: int, norm_xy: NormPoint, client_rect: ClientRect
    ) -> bool:
        px, py = norm_to_physical_xy(norm_xy, client_rect)
        return self.is_occluded(hwnd, client_rect, sample_points=((px, py),))

    def validate_geometry_epoch(self, hwnd: int, expected: WindowGeometry) -> bool:
        """Check whether window geometry is unchanged since `expected`; bump epoch on drift."""
        current = self._backend.get_window_geometry(hwnd)
        if (
            current.client_rect != expected.client_rect
            or current.window_rect != expected.window_rect
        ):
            self._epoch_id += 1
            self._last_geometry[hwnd] = current
            return False
        return True

    def capture(
        self,
        hwnd: int,
        *,
        sample_points: Sequence[tuple[int, int]] | None = None,
        encode_jpeg: bool = True,
    ) -> CaptureFrame:
        """Capture target window ClientRect with before/after geometry epoch verification."""
        now = self._clock()
        pmv2 = self._backend.ensure_pmv2()
        before = self._backend.get_window_geometry(hwnd)
        if not pmv2 or not before.per_monitor_v2:
            return CaptureFrame(
                hwnd=hwnd,
                frame_bgr=None,
                jpeg_bytes=b"",
                geometry=before,
                capture_path="failed",
                epoch_id=self._epoch_id,
                captured_at_mono=now,
                error="dpi_awareness_not_pmv2",
            )

        prev = self._last_geometry.get(hwnd)
        if prev is None or (
            prev.client_rect != before.client_rect or prev.window_rect != before.window_rect
        ):
            self._epoch_id += 1
            self._last_geometry[hwnd] = before

        pw = self._backend.print_window(hwnd, before.client_width, before.client_height)
        frame: NDArray[np.uint8] | None = None
        capture_path: str = "failed"
        occluded = False
        error = ""

        if not pw.api_ok:
            # Explicitly distinguish PrintWindow API failure from a genuine all-black GPU frame.
            error = pw.error or "print_window_api_error"
        elif not pw.is_all_black and pw.frame_bgr is not None:
            frame = pw.frame_bgr
            capture_path = "print_window"
        else:
            # Genuine all-black GPU/DX frame: check occlusion BEFORE taking screen-crop fallback!
            if self.is_occluded(hwnd, before.client_rect, sample_points=sample_points):
                occluded = True
                error = "window_occluded"
            else:
                cropped = self._backend.screen_crop(before.client_rect)
                if cropped is None:
                    error = "screen_crop_failed"
                else:
                    frame = cropped
                    capture_path = "screen_crop"

        after = self._backend.get_window_geometry(hwnd)
        if after.client_rect != before.client_rect or after.window_rect != before.window_rect:
            self._epoch_id += 1
            self._last_geometry[hwnd] = after
            return CaptureFrame(
                hwnd=hwnd,
                frame_bgr=None,
                jpeg_bytes=b"",
                geometry=after,
                capture_path="failed",
                epoch_id=self._epoch_id,
                captured_at_mono=self._clock(),
                occluded=occluded,
                epoch_invalidated=True,
                error="window_moved_or_resized",
            )

        jpeg = encode_bgr_to_jpeg(frame) if encode_jpeg else b""
        return CaptureFrame(
            hwnd=hwnd,
            frame_bgr=frame,
            jpeg_bytes=jpeg,
            geometry=after,
            capture_path="print_window"
            if capture_path == "print_window"
            else ("screen_crop" if capture_path == "screen_crop" else "failed"),
            epoch_id=self._epoch_id,
            captured_at_mono=self._clock(),
            occluded=occluded,
            epoch_invalidated=False,
            error=error,
        )


__all__ = [
    "CaptureBackend",
    "DesktopWindowCapturer",
    "GdiSurfaceOps",
    "PrintWindowOutcome",
    "Win32CaptureBackend",
    "Win32GdiSurfaceOps",
    "capture_print_window_gdi",
    "capture_screen_crop_gdi",
    "compute_roi_mae",
    "compute_vertical_strip_roi_mae",
    "default_occlusion_sample_points",
    "encode_bgr_to_jpeg",
    "norm_to_physical_xy",
]
