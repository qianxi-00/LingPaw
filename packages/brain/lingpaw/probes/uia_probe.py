"""Isolated Windows UIA subprocess probe (plan §4.3, §5 Wave 0.5A, R-V3-03, R-V3-10).

The probe keeps every COM/UIA call inside a disposable helper subprocess
(:mod:`lingpaw.probes.uia_worker_proc`) bound to a Win32 Job Object with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` so a stuck provider or a crashed host
can never leave orphan workers behind.

Timeout policy (R-V3-03):

* soft timeout ``0.25 s``: return immediately with ``degraded_visual_only=True``
  and cache the ``hwnd`` in ``_degraded_hwnds`` for ``30.0 s``;
* hard kill ``0.60 s`` (or two consecutive soft timeouts): ``TerminateProcess``
  the hung worker, respawn a fresh one and record kill/respawn latency.

The module also owns the Win32 helpers required by R-V3-10: Per-Monitor DPI
Awareness V2, physical ``ClientRect`` capture, ``PrintWindow`` capture with
black-frame detection falling back to a screen crop, ``WindowFromPoint``
occlusion checks and window-move epoch tracking.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from ctypes import wintypes
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, Final, Literal

import numpy as np

from lingpaw.probes.uia_worker_proc import (
    clamp_limits,
    enable_dpi_awareness,
    get_effective_dpi_awareness,
)

SOFT_TIMEOUT_S: Final[float] = 0.25
HARD_KILL_TIMEOUT_S: Final[float] = 0.60
DEGRADATION_TTL_S: Final[float] = 30.0
DEFAULT_MAX_DEPTH: Final[int] = 4
DEFAULT_MAX_CONTROLS: Final[int] = 40
DEFAULT_STARTUP_TIMEOUT_S: Final[float] = 10.0
DEFAULT_ITERATIONS: Final[int] = 15
DEFAULT_MAX_TARGETS: Final[int] = 6
DEFAULT_MAX_IN_FLIGHT: Final[int] = 8

WORKER_MODULE: Final[str] = "lingpaw.probes.uia_worker_proc"

# Win32 constants
CREATE_NO_WINDOW: Final[int] = 0x08000000
WM_CLOSE: Final[int] = 0x0010
GA_ROOT: Final[int] = 2
PW_RENDERFULLCONTENT: Final[int] = 0x00000002
SRCCOPY: Final[int] = 0x00CC0020
WDA_EXCLUDEFROMCAPTURE: Final[int] = 0x00000011
DIB_RGB_COLORS: Final[int] = 0
BI_RGB: Final[int] = 0

# Job Object constants
JobObjectExtendedLimitInformation: Final[int] = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: Final[int] = 0x00002000
PROCESS_TERMINATE: Final[int] = 0x0001
PROCESS_SET_QUOTA: Final[int] = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION: Final[int] = 0x1000
SYNCHRONIZE: Final[int] = 0x00100000
WAIT_TIMEOUT: Final[int] = 0x102
TH32CS_SNAPPROCESS: Final[int] = 0x00000002
ERROR_NO_MORE_FILES: Final[int] = 18

CaptureMethod = Literal["print_window", "screen_crop", "none"]

if sys.platform == "win32":
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )
else:  # pragma: no cover - Windows-only probe, keeps imports importable elsewhere
    WNDENUMPROC = ctypes.CFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_ssize_t)
    MONITORENUMPROC = ctypes.CFUNCTYPE(
        wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )


class UiaWorkerError(RuntimeError):
    """Raised when the isolated UIA worker cannot be created or supervised."""


class _DpiAwarenessError(UiaWorkerError):
    pass


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class _Win32Api:
    """Isolated user32/gdi32/kernel32 bindings with explicit 64-bit safe prototypes."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("uia_probe requires Windows (win32)")
        self.user32: Any = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32: Any = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_prototypes()

    def _configure_prototypes(self) -> None:
        u32 = self.user32
        u32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetClientRect.restype = wintypes.BOOL
        u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u32.ClientToScreen.restype = wintypes.BOOL
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetWindowRect.restype = wintypes.BOOL
        u32.IsWindow.argtypes = [wintypes.HWND]
        u32.IsWindow.restype = wintypes.BOOL
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wintypes.HWND
        u32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        u32.EnumWindows.restype = wintypes.BOOL
        u32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
        u32.EnumChildWindows.restype = wintypes.BOOL
        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.GetSystemMetrics.restype = ctypes.c_int
        u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowDisplayAffinity.restype = wintypes.BOOL
        u32.EnumDisplayMonitors.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            MONITORENUMPROC,
            wintypes.LPARAM,
        ]
        u32.EnumDisplayMonitors.restype = wintypes.BOOL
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
            ctypes.c_void_p,
        ]
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.DestroyWindow.argtypes = [wintypes.HWND]
        u32.DestroyWindow.restype = wintypes.BOOL
        u32.GetDpiForWindow.argtypes = [wintypes.HWND]
        u32.GetDpiForWindow.restype = wintypes.UINT
        u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u32.MonitorFromWindow.restype = wintypes.HANDLE
        u32.WindowFromPoint.argtypes = [wintypes.POINT]
        u32.WindowFromPoint.restype = wintypes.HWND
        u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u32.GetAncestor.restype = wintypes.HWND
        u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u32.PostMessageW.restype = wintypes.BOOL
        u32.GetWindowDC.argtypes = [wintypes.HWND]
        u32.GetWindowDC.restype = wintypes.HDC
        u32.GetDC.argtypes = [wintypes.HWND]
        u32.GetDC.restype = wintypes.HDC
        u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u32.ReleaseDC.restype = ctypes.c_int
        u32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        u32.PrintWindow.restype = wintypes.BOOL

        g32 = self.gdi32
        g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g32.CreateCompatibleDC.restype = wintypes.HDC
        g32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        g32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g32.SelectObject.restype = wintypes.HGDIOBJ
        g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g32.DeleteObject.restype = wintypes.BOOL
        g32.DeleteDC.argtypes = [wintypes.HDC]
        g32.DeleteDC.restype = wintypes.BOOL
        g32.BitBlt.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        g32.BitBlt.restype = wintypes.BOOL
        g32.GetDIBits.argtypes = [
            wintypes.HDC,
            wintypes.HBITMAP,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.POINTER(BITMAPINFO),
            wintypes.UINT,
        ]
        g32.GetDIBits.restype = ctypes.c_int

        k32 = self.kernel32
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        for get_entry in (k32.Process32FirstW, k32.Process32NextW):
            get_entry.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
            get_entry.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess.restype = wintypes.BOOL

    # ------------------------------------------------------------------ DPI
    def enable_per_monitor_dpi_awareness(self) -> dict[str, Any]:
        return enable_dpi_awareness(self.user32)

    def get_dpi_awareness(self) -> dict[str, Any]:
        return get_effective_dpi_awareness(self.user32)

    # -------------------------------------------------------------- geometry
    def get_client_rect_screen(self, hwnd: int) -> tuple[int, int, int, int] | None:
        if hwnd <= 0:
            return None
        rect = wintypes.RECT()
        if not self.user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return None
        origin = wintypes.POINT(0, 0)
        if not self.user32.ClientToScreen(hwnd, ctypes.byref(origin)):
            return None
        left = int(origin.x)
        top = int(origin.y)
        return (left, top, left + int(rect.right), top + int(rect.bottom))

    def get_window_rect(self, hwnd: int) -> tuple[int, int, int, int] | None:
        if hwnd <= 0:
            return None
        rect = wintypes.RECT()
        if not self.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    def is_window(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindow(hwnd))

    def is_window_visible(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindowVisible(hwnd))

    def is_iconic(self, hwnd: int) -> bool:
        return bool(self.user32.IsIconic(hwnd))

    def get_window_text(self, hwnd: int) -> str:
        length = int(self.user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        self.user32.GetWindowTextW(hwnd, buffer, length + 1)
        return str(buffer.value)

    def get_class_name(self, hwnd: int) -> str:
        buffer = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, buffer, 256)
        return str(buffer.value)

    def get_window_pid(self, hwnd: int) -> int:
        pid = wintypes.DWORD(0)
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def get_foreground_window(self) -> int:
        return int(self.user32.GetForegroundWindow() or 0)

    def enum_visible_windows(self) -> list[int]:
        return [hwnd for hwnd in self.enum_windows() if self.is_window_visible(hwnd)]

    def enum_windows(self) -> list[int]:
        handles: list[int] = []

        def _callback(hwnd: int, _lparam: int) -> bool:
            handles.append(int(hwnd))
            return True

        callback = WNDENUMPROC(_callback)
        self.user32.EnumWindows(callback, 0)
        return handles

    def process_parents(self) -> dict[int, int]:
        snapshot = self.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            if not self.kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                raise ctypes.WinError(ctypes.get_last_error())
            parents = {int(entry.th32ProcessID): int(entry.th32ParentProcessID)}
            while self.kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            error = ctypes.get_last_error()
            if error != ERROR_NO_MORE_FILES:
                raise ctypes.WinError(error)
            return parents
        finally:
            self.kernel32.CloseHandle(snapshot)

    def get_process_name(self, pid: int) -> str:
        handle = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(32768)
            path = ctypes.create_unicode_buffer(size.value)
            if not self.kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                return ""
            return os.path.basename(path.value).casefold()
        finally:
            self.kernel32.CloseHandle(handle)

    def get_calculator_pid(self, hwnd: int) -> int | None:
        pid = self.get_window_pid(hwnd)
        name = self.get_process_name(pid)
        if name in {"calculator.exe", "calculatorapp.exe", "calc.exe"}:
            return pid
        if name != "applicationframehost.exe":
            return None
        app_pid = None

        def find_calculator(child: int, _lparam: int) -> bool:
            nonlocal app_pid
            child_pid = self.get_window_pid(child)
            if self.get_process_name(child_pid) in {"calculator.exe", "calculatorapp.exe"}:
                app_pid = child_pid
            return True

        self.user32.EnumChildWindows(hwnd, WNDENUMPROC(find_calculator), 0)
        return app_pid

    def get_process_creation_time(self, pid: int) -> int | None:
        handle = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not self.kernel32.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                return None
            return int(created.dwHighDateTime) << 32 | int(created.dwLowDateTime)
        finally:
            self.kernel32.CloseHandle(handle)

    def monitor_count(self) -> int:
        return int(self.user32.GetSystemMetrics(80))

    def get_window_display_affinity(self, hwnd: int) -> int | None:
        affinity = wintypes.DWORD()
        if not self.user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity)):
            return None
        return int(affinity.value)

    def enum_monitors(self) -> list[dict[str, Any]]:
        shcore: Any = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.GetDpiForMonitor.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.UINT),
        ]
        shcore.GetDpiForMonitor.restype = ctypes.c_long
        monitors: list[dict[str, Any]] = []

        def visit(handle: int, _dc: int, rect_ptr: Any, _data: int) -> bool:
            rect = rect_ptr.contents
            dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
            result = int(
                shcore.GetDpiForMonitor(handle, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
            )
            monitors.append(
                {
                    "handle": int(handle),
                    "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                    "dpi": [int(dpi_x.value), int(dpi_y.value)],
                    "dpi_hresult": result,
                }
            )
            return True

        if not self.user32.EnumDisplayMonitors(0, None, MONITORENUMPROC(visit), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return monitors

    def measure_monitor_mapping(self, monitor: dict[str, Any]) -> dict[str, Any]:
        left, top, right, bottom = monitor["rect"]
        width, height = min(160, right - left), min(100, bottom - top)
        origin_x, origin_y = (left + right - width) // 2, (top + bottom - height) // 2
        expected = (origin_x, origin_y, origin_x + width, origin_y + height)
        hwnd = self.user32.CreateWindowExW(
            0,
            "STATIC",
            "LingPaw DPI probe",
            0x80000000,
            origin_x,
            origin_y,
            width,
            height,
            0,
            0,
            0,
            None,
        )
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            observed = self.get_client_rect_screen(int(hwnd))
            dpi = int(self.user32.GetDpiForWindow(hwnd))
            handle = int(self.user32.MonitorFromWindow(hwnd, 0) or 0)
            return {
                "expected_client_rect": list(expected),
                "observed_client_rect": list(observed) if observed else None,
                "max_error_px": max(
                    abs(actual - intended)
                    for actual, intended in zip(observed, expected, strict=True)
                )
                if observed
                else None,
                "window_dpi": dpi,
                "observed_monitor": handle,
                "mapping_matches": observed == expected
                and handle == monitor["handle"]
                and dpi == monitor["dpi"][0],
            }
        finally:
            if not self.user32.DestroyWindow(hwnd):
                raise ctypes.WinError(ctypes.get_last_error())

    def window_from_point(self, x: int, y: int) -> int:
        point = wintypes.POINT(int(x), int(y))
        return int(self.user32.WindowFromPoint(point) or 0)

    def get_root_window(self, hwnd: int) -> int:
        if hwnd <= 0:
            return 0
        return int(self.user32.GetAncestor(hwnd, GA_ROOT) or hwnd)

    def post_close(self, hwnd: int) -> bool:
        return bool(self.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))

    # ---------------------------------------------------------------- capture
    def _read_bitmap(self, hdc: Any, hbitmap: Any, width: int, height: int) -> np.ndarray | None:
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # negative => top-down rows
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        buffer = (ctypes.c_ubyte * (width * height * 4))()
        scanned = int(
            self.gdi32.GetDIBits(
                hdc,
                hbitmap,
                0,
                height,
                ctypes.cast(buffer, ctypes.c_void_p),
                ctypes.byref(bmi),
                DIB_RGB_COLORS,
            )
        )
        if scanned != height:
            return None
        raw = ctypes.string_at(ctypes.addressof(buffer), width * height * 4)
        return np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 4)).copy()

    def capture_print_window(self, hwnd: int) -> np.ndarray | None:
        """Capture the client area via ``PrintWindow(hwnd, dc, PW_RENDERFULLCONTENT)``."""
        if hwnd <= 0:
            return None
        window_rect = self.get_window_rect(hwnd)
        client_rect = self.get_client_rect_screen(hwnd)
        if window_rect is None or client_rect is None:
            return None
        width = window_rect[2] - window_rect[0]
        height = window_rect[3] - window_rect[1]
        if width <= 0 or height <= 0:
            return None
        frame = self._capture_bitmap(hwnd, window_rect)
        if frame is None:
            return None
        offset_x = client_rect[0] - window_rect[0]
        offset_y = client_rect[1] - window_rect[1]
        client_width = client_rect[2] - client_rect[0]
        client_height = client_rect[3] - client_rect[1]
        x0 = max(0, min(offset_x, width))
        y0 = max(0, min(offset_y, height))
        x1 = max(x0, min(x0 + client_width, width))
        y1 = max(y0, min(y0 + client_height, height))
        if x1 <= x0 or y1 <= y0:
            return None
        return frame[y0:y1, x0:x1].copy()

    def capture_screen_crop(self, client_rect: tuple[int, int, int, int]) -> np.ndarray | None:
        """Capture the client area straight from the screen DC (fallback path)."""
        return self._capture_bitmap(0, client_rect)

    def _capture_bitmap(self, hwnd: int, rect: tuple[int, int, int, int]) -> np.ndarray | None:
        left, top, right, bottom = rect
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            return None
        with contextlib.ExitStack() as cleanup:
            source = self.user32.GetWindowDC(hwnd) if hwnd else self.user32.GetDC(0)
            if not source:
                return None
            cleanup.callback(self.user32.ReleaseDC, hwnd, source)
            bitmap = self.gdi32.CreateCompatibleBitmap(source, width, height)
            if not bitmap:
                return None
            cleanup.callback(self.gdi32.DeleteObject, bitmap)
            memory = self.gdi32.CreateCompatibleDC(source)
            if not memory:
                return None
            cleanup.callback(self.gdi32.DeleteDC, memory)
            previous = self.gdi32.SelectObject(memory, bitmap)
            if not previous or previous == ctypes.c_void_p(-1).value:
                return None
            try:
                if hwnd:
                    drawn = self.user32.PrintWindow(hwnd, memory, PW_RENDERFULLCONTENT)
                else:
                    drawn = self.gdi32.BitBlt(
                        memory, 0, 0, width, height, source, left, top, SRCCOPY
                    )
            finally:
                restored = self.gdi32.SelectObject(memory, previous)
            if not drawn or restored != bitmap:
                return None
            return self._read_bitmap(memory, bitmap, width, height)

    # ------------------------------------------------------------- job object
    def create_job_object(self) -> int:
        handle = self.kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = self.kernel32.SetInformationJobObject(
            handle,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            error = ctypes.get_last_error()
            self.kernel32.CloseHandle(handle)
            raise ctypes.WinError(error)
        return int(handle)

    def assign_process_to_job(self, job_handle: int, pid: int) -> None:
        hproc = self.kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        if not hproc:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.kernel32.AssignProcessToJobObject(job_handle, hproc):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.kernel32.CloseHandle(hproc)

    def close_handle(self, handle: int) -> None:
        self.kernel32.CloseHandle(handle)

    def is_pid_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        hproc = self.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid
        )
        if not hproc:
            return False
        try:
            result = int(self.kernel32.WaitForSingleObject(hproc, 0))
            return result == WAIT_TIMEOUT
        finally:
            self.kernel32.CloseHandle(hproc)

    def terminate_pid(self, pid: int, timeout_ms: int = 1000) -> bool:
        """TerminateProcess a specific PID and wait for it to exit (trampoline-safe)."""
        if pid <= 0:
            return True
        hproc = self.kernel32.OpenProcess(
            PROCESS_TERMINATE | SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not hproc:
            return False
        try:
            self.kernel32.TerminateProcess(hproc, 1)
            result = int(self.kernel32.WaitForSingleObject(hproc, timeout_ms))
            return result == 0  # WAIT_OBJECT_0
        finally:
            self.kernel32.CloseHandle(hproc)


@lru_cache(maxsize=1)
def _get_win32() -> _Win32Api:
    return _Win32Api()


def enable_per_monitor_dpi_awareness() -> dict[str, Any]:
    """Enable Per-Monitor DPI Awareness V2 and report the resulting awareness state."""
    return _get_win32().enable_per_monitor_dpi_awareness()


def get_dpi_awareness() -> dict[str, Any]:
    return _get_win32().get_dpi_awareness()


def get_client_rect_screen(hwnd: int) -> tuple[int, int, int, int] | None:
    if hwnd <= 0:
        return None
    return _get_win32().get_client_rect_screen(hwnd)


def get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    return _get_win32().get_window_rect(hwnd)


def window_from_point(x: int, y: int) -> int:
    return _get_win32().window_from_point(x, y)


def get_root_window(hwnd: int) -> int:
    return _get_win32().get_root_window(hwnd)


def is_pid_alive(pid: int) -> bool:
    return _get_win32().is_pid_alive(pid)


def capture_print_window(hwnd: int) -> np.ndarray | None:
    return _get_win32().capture_print_window(hwnd)


def capture_screen_crop(client_rect: tuple[int, int, int, int]) -> np.ndarray | None:
    return _get_win32().capture_screen_crop(client_rect)


# --------------------------------------------------------------------- capture


def is_black_frame(
    frame: np.ndarray,
    *,
    max_channel_threshold: int = 8,
    mean_threshold: float = 1.0,
) -> bool:
    """Detect GPU/DRM/PrintWindow all-black frames."""
    if frame.size == 0:
        return True
    if frame.ndim == 2:
        pixels = frame
    elif frame.shape[2] >= 3:
        pixels = frame[..., :3]
    else:
        pixels = frame
    if int(pixels.max()) <= max_channel_threshold:
        return True
    return bool(float(pixels.mean()) <= mean_threshold)


@dataclass(frozen=True)
class CaptureResult:
    hwnd: int
    client_rect: tuple[int, int, int, int] | None
    method: CaptureMethod
    width: int
    height: int
    print_window_black: bool
    fallback_used: bool
    frame_black: bool
    frame: np.ndarray | None = field(default=None, repr=False, compare=False)
    error: str | None = None
    occlusion: OcclusionResult | None = None

    @property
    def occluded(self) -> bool | None:
        if self.error == "invalid_client_rect":
            return True
        return self.occlusion.occluded if self.occlusion else None

    def summary(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "client_rect": list(self.client_rect) if self.client_rect else None,
            "method": self.method,
            "width": self.width,
            "height": self.height,
            "print_window_black": self.print_window_black,
            "fallback_used": self.fallback_used,
            "frame_black": self.frame_black,
            "occluded": self.occluded,
            "error": self.error,
        }


def capture_client_frame(
    hwnd: int,
    *,
    client_rect: tuple[int, int, int, int] | None = None,
    client_rect_fn: Callable[[int], tuple[int, int, int, int] | None] = get_client_rect_screen,
    print_window_fn: Callable[[int], np.ndarray | None] = capture_print_window,
    screen_crop_fn: Callable[[tuple[int, int, int, int]], np.ndarray | None] = capture_screen_crop,
) -> CaptureResult:
    """Capture the client area, falling back to a screen crop on all-black frames."""
    rect = client_rect if client_rect is not None else client_rect_fn(hwnd)
    method: CaptureMethod = "none"
    visibility = None

    def failure(error: str) -> CaptureResult:
        return CaptureResult(
            hwnd=hwnd,
            client_rect=rect,
            method=method,
            width=0,
            height=0,
            print_window_black=visibility is not None,
            fallback_used=method == "screen_crop",
            frame_black=False,
            error=error,
            occlusion=visibility,
        )

    if rect is None or rect[2] <= rect[0] or rect[3] <= rect[1]:
        return failure("invalid_client_rect")
    try:
        method = "print_window"
        frame = print_window_fn(hwnd)
        if frame is None or not frame.size:
            return failure("capture_error")
        if is_black_frame(frame):
            visibility = check_occlusion(hwnd, client_rect=rect)
            if visibility.occluded or not visibility.samples:
                method = "none"
                return failure(visibility.error or "occluded")
            method = "screen_crop"
            frame = screen_crop_fn(rect)
            if frame is None or not frame.size:
                return failure("capture_error")
    except OSError:
        return failure("capture_error")
    black = method == "screen_crop" and is_black_frame(frame)
    return CaptureResult(
        hwnd=hwnd,
        client_rect=rect,
        method=method,
        width=frame.shape[1],
        height=frame.shape[0],
        print_window_black=method == "screen_crop",
        fallback_used=method == "screen_crop",
        frame_black=black,
        frame=frame,
        error="both_capture_paths_black" if black else None,
        occlusion=visibility,
    )


# -------------------------------------------------------------------- occlusion


@dataclass(frozen=True)
class OcclusionSample:
    x: int
    y: int
    hit_hwnd: int
    occluded: bool


@dataclass(frozen=True)
class OcclusionResult:
    hwnd: int
    occluded: bool
    samples: tuple[OcclusionSample, ...]
    occluder_hwnds: tuple[int, ...]
    error: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "occluded": self.occluded,
            "sample_count": len(self.samples),
            "occluded_samples": sum(1 for sample in self.samples if sample.occluded),
            "occluder_hwnds": list(self.occluder_hwnds),
            "error": self.error,
        }


def occlusion_sample_points(client_rect: tuple[int, int, int, int]) -> list[tuple[int, int]]:
    left, top, right, bottom = client_rect
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return []
    candidates = [
        (left + width // 2, top + height // 2),
        (left + width // 4, top + height // 4),
        (left + (3 * width) // 4, top + height // 4),
        (left + width // 4, top + (3 * height) // 4),
        (left + (3 * width) // 4, top + (3 * height) // 4),
    ]
    return list(dict.fromkeys(candidates))


def check_occlusion(
    hwnd: int,
    *,
    client_rect: tuple[int, int, int, int] | None = None,
    points: Sequence[tuple[int, int]] | None = None,
    client_rect_fn: Callable[[int], tuple[int, int, int, int] | None] = get_client_rect_screen,
    window_from_point_fn: Callable[[int, int], int] = window_from_point,
    get_root_fn: Callable[[int], int] = get_root_window,
) -> OcclusionResult:
    """Z-order occlusion check via ``WindowFromPoint`` at center + 4 quadrant samples."""
    rect = client_rect if client_rect is not None else client_rect_fn(hwnd)
    if rect is None:
        return OcclusionResult(hwnd, True, (), (), "invalid_client_rect")
    sample_points = (
        occlusion_sample_points(rect)
        if points is None
        else [
            (left, top)
            for left, top in points
            if rect[0] <= left < rect[2] and rect[1] <= top < rect[3]
        ]
    )
    if not sample_points:
        return OcclusionResult(hwnd, True, (), (), "invalid_client_rect")
    target_root = int(get_root_fn(hwnd)) or hwnd
    samples: list[OcclusionSample] = []
    occluders: list[int] = []
    for x, y in sample_points:
        hit = int(window_from_point_fn(x, y))
        if hit == 0:
            is_occluded = True
        else:
            hit_root = int(get_root_fn(hit)) or hit
            is_occluded = hit_root != target_root
        samples.append(OcclusionSample(x=x, y=y, hit_hwnd=hit, occluded=is_occluded))
        if is_occluded and hit not in occluders:
            occluders.append(hit)
    return OcclusionResult(
        hwnd=hwnd,
        occluded=any(sample.occluded for sample in samples),
        samples=tuple(samples),
        occluder_hwnds=tuple(occluders),
    )


# --------------------------------------------------------------- geometry epoch


@dataclass(frozen=True)
class GeometryState:
    hwnd: int
    client_rect: tuple[int, int, int, int] | None
    epoch: int
    changed: bool


class WindowGeometryTracker:
    """Tracks physical client rects; any move/resize bumps the hot-frame epoch."""

    def __init__(self) -> None:
        self._rects: dict[int, tuple[int, int, int, int]] = {}
        self._epochs: dict[int, int] = {}

    def update(self, hwnd: int, client_rect: tuple[int, int, int, int] | None) -> GeometryState:
        if client_rect is None:
            changed = hwnd in self._rects
            if changed:
                self._rects.pop(hwnd)
                self._epochs[hwnd] += 1
            return GeometryState(
                hwnd=hwnd,
                client_rect=None,
                epoch=self._epochs.get(hwnd, 0),
                changed=changed,
            )
        previous = self._rects.get(hwnd)
        if previous == client_rect:
            return GeometryState(
                hwnd=hwnd,
                client_rect=client_rect,
                epoch=self._epochs[hwnd],
                changed=False,
            )
        epoch = self._epochs.get(hwnd, 0) + 1
        self._epochs[hwnd] = epoch
        self._rects[hwnd] = client_rect
        return GeometryState(hwnd=hwnd, client_rect=client_rect, epoch=epoch, changed=True)

    def epoch(self, hwnd: int) -> int:
        return self._epochs.get(hwnd, 0)


# ---------------------------------------------------------------- query result


@dataclass(frozen=True)
class UiaQueryResult:
    hwnd: int
    ok: bool
    degraded_visual_only: bool
    from_degraded_cache: bool
    controls: tuple[dict[str, Any], ...]
    client_rect: tuple[int, int, int, int] | None
    epoch: int
    geometry_changed: bool
    latency_ms: float
    error: str | None
    max_depth: int
    max_controls: int
    worker_pid: int | None
    scan_attempted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "ok": self.ok,
            "degraded_visual_only": self.degraded_visual_only,
            "from_degraded_cache": self.from_degraded_cache,
            "controls": [dict(control) for control in self.controls],
            "client_rect": list(self.client_rect) if self.client_rect else None,
            "epoch": self.epoch,
            "geometry_changed": self.geometry_changed,
            "latency_ms": round(self.latency_ms, 3),
            "error": self.error,
            "max_depth": self.max_depth,
            "max_controls": self.max_controls,
            "worker_pid": self.worker_pid,
            "scan_attempted": self.scan_attempted,
        }


@dataclass
class _PendingRequest:
    hwnd: int
    started: float = field(default_factory=time.perf_counter)
    event: threading.Event = field(default_factory=threading.Event)
    reply: dict[str, Any] | None = None
    timed_out: bool = False
    timer: threading.Timer | None = None


class _WorkerProcess:
    def __init__(self, generation: int, proc: subprocess.Popen[bytes], max_in_flight: int) -> None:
        self.generation = generation
        self.proc = proc
        # On Windows a venv python.exe can be a launcher trampoline that spawns
        # the real interpreter as a child; ``pid`` is replaced by the PID the
        # worker reports in its ready line once it is known.
        self.launcher_pid = int(proc.pid)
        self.pid = int(proc.pid)
        self.ready: dict[str, Any] = {}
        self.startup_ms: float = 0.0
        self.ready_event = threading.Event()
        self.reader: threading.Thread | None = None
        self.stderr_reader: threading.Thread | None = None
        self.writer: threading.Thread | None = None
        self.outgoing: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=max_in_flight)
        self.stopping = threading.Event()
        self.stderr_lines: deque[str] = deque(maxlen=20)


def _parse_rect(value: Any) -> tuple[int, int, int, int] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        left, top, right, bottom = (int(item) for item in value)
    except (TypeError, ValueError):
        return None
    return (left, top, right, bottom)


class UiaWorkerManager:
    """Supervises the isolated UIA worker with dual-threshold timeouts and a Job Object."""

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        soft_timeout_s: float = SOFT_TIMEOUT_S,
        hard_kill_timeout_s: float = HARD_KILL_TIMEOUT_S,
        degradation_ttl_s: float = DEGRADATION_TTL_S,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_controls: int = DEFAULT_MAX_CONTROLS,
        max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
        startup_timeout_s: float = DEFAULT_STARTUP_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
        client_rect_fn: Callable[[int], tuple[int, int, int, int] | None] | None = None,
    ) -> None:
        self.python_executable = python_executable or sys.executable
        self.soft_timeout_s = soft_timeout_s
        self.hard_kill_timeout_s = hard_kill_timeout_s
        self.degradation_ttl_s = degradation_ttl_s
        self.max_depth, self.max_controls = clamp_limits(max_depth, max_controls)
        if type(max_in_flight) is not int or max_in_flight < 1:
            raise ValueError("max_in_flight must be a positive integer")
        self.max_in_flight = max_in_flight
        enable_per_monitor_dpi_awareness()
        self.startup_timeout_s = startup_timeout_s
        self._clock = clock
        self._client_rect_fn = client_rect_fn or get_client_rect_screen
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._worker: _WorkerProcess | None = None
        self._generation = 0
        self._request_seq = 0
        self._pending: dict[int, _PendingRequest] = {}
        self._spawned_pids: set[int] = set()
        self._worker_dpi: dict[int, dict[str, Any]] = {}
        self._degraded_hwnds: dict[int, float] = {}
        self._consecutive_soft_timeouts = 0
        self._restart_thread: threading.Thread | None = None
        self._closing = False
        self._geometry = WindowGeometryTracker()
        self._job_handle: int | None = None
        self._job_error: str | None = None
        self._job_assigned = False
        self._last_kill_ms: float | None = None
        self._last_respawn_ms: float | None = None
        self._last_respawn_reason: str | None = None
        self._last_respawn_error: str | None = None
        self._respawn_count = 0
        self._worker_startup_ms: float | None = None
        try:
            self._job_handle = _get_win32().create_job_object()
        except (OSError, RuntimeError) as exc:
            self._job_error = str(exc)
            raise UiaWorkerError(f"failed to create Job Object: {exc}") from exc

    # ----------------------------------------------------------- public state
    @property
    def respawn_count(self) -> int:
        return self._respawn_count

    @property
    def last_respawn_ms(self) -> float | None:
        return self._last_respawn_ms

    @property
    def last_kill_ms(self) -> float | None:
        return self._last_kill_ms

    @property
    def last_respawn_reason(self) -> str | None:
        return self._last_respawn_reason

    @property
    def last_respawn_error(self) -> str | None:
        return self._last_respawn_error

    @property
    def worker_pid(self) -> int | None:
        with self._lock:
            return self._worker.pid if self._worker is not None else None

    @property
    def spawned_pids(self) -> tuple[int, ...]:
        with self._lock:
            return tuple(sorted(self._spawned_pids))

    @property
    def worker_dpi(self) -> dict[int, dict[str, Any]]:
        with self._lock:
            return self._worker_dpi.copy()

    @property
    def worker_startup_ms(self) -> float | None:
        return self._worker_startup_ms

    @property
    def job_handle(self) -> int | None:
        return self._job_handle

    @property
    def job_assigned(self) -> bool:
        return self._job_assigned

    @property
    def job_error(self) -> str | None:
        return self._job_error

    def is_degraded(self, hwnd: int) -> bool:
        with self._lock:
            self._prune_degraded_locked(self._clock())
            return hwnd in self._degraded_hwnds

    def degraded_hwnds(self) -> dict[int, float]:
        with self._lock:
            self._prune_degraded_locked(self._clock())
            return dict(self._degraded_hwnds)

    def clear_degradation(self, hwnd: int | None = None) -> None:
        """Drop one (or all) 30 s degradation cache entries (used by the probe warm-up)."""
        with self._lock:
            if hwnd is None:
                self._degraded_hwnds.clear()
            else:
                self._degraded_hwnds.pop(hwnd, None)

    def wait_for_respawn(self, previous_count: int, timeout: float = 3.0) -> bool:
        with self._condition:
            self._condition.wait_for(
                lambda: self._respawn_count > previous_count or self._closing,
                timeout=timeout,
            )
            return self._respawn_count > previous_count

    def start(self) -> int:
        """Ensure the worker subprocess is running and return its PID."""
        with self._condition:
            self._condition.wait_for(lambda: self._restart_thread is None or self._closing)
            if self._closing:
                raise UiaWorkerError("manager is closed")
            worker = self._ensure_worker_locked()
            return worker.pid

    def close(self) -> None:
        with self._condition:
            if self._closing:
                self._condition.wait_for(lambda: self._job_handle is None)
                return
            self._closing = True
            self._cancel_requests_locked()
            self._condition.wait_for(lambda: self._restart_thread is None)
            worker = self._worker
            self._worker = None
        try:
            if worker is not None:
                self._terminate_worker(worker)
        finally:
            with self._condition:
                if self._job_handle is not None:
                    _get_win32().close_handle(self._job_handle)
                    self._job_handle = None
                self._condition.notify_all()

    def __enter__(self) -> UiaWorkerManager:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    # ------------------------------------------------------------- public query
    def query_controls(
        self,
        hwnd: int,
        *,
        max_depth: int | None = None,
        max_controls: int | None = None,
        simulate_hang_ms: int = 0,
    ) -> UiaQueryResult:
        """Scan a window's ControlView tree through the isolated worker."""
        started = time.perf_counter()
        sent = False
        depth_limit, controls_limit = clamp_limits(
            self.max_depth if max_depth is None else max_depth,
            self.max_controls if max_controls is None else max_controls,
        )

        def degraded(error: str, *, cached: bool = False, pid: int | None = None) -> UiaQueryResult:
            return self._degraded_result(
                hwnd,
                geometry,
                depth_limit,
                controls_limit,
                error,
                from_cache=cached,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                worker_pid=pid,
                scan_attempted=sent,
            )

        geometry = GeometryState(hwnd, None, 0, False)
        with self._lock:
            if get_dpi_awareness().get("per_monitor_v2") is not True:
                geometry = self._geometry.update(hwnd, None)
                return degraded("dpi_awareness_not_pmv2")
            if self._closing:
                return degraded("manager_closed")
            if len(self._pending) >= self.max_in_flight:
                return degraded("worker_overloaded")
            parent_rect = self._client_rect_fn(hwnd) if hwnd > 0 else None
            geometry = self._geometry.update(hwnd, parent_rect)
            self._prune_degraded_locked(self._clock())
            if hwnd in self._degraded_hwnds:
                return degraded("degraded_visual_only_cached", cached=True)
            if self._restart_thread is not None:
                return degraded("worker_restarting")
            try:
                worker = self._ensure_worker_locked()
            except (OSError, UiaWorkerError) as exc:
                return degraded(f"worker_start_failed: {exc}")
            if worker.ready.get("dpi", {}).get("per_monitor_v2") is not True:
                geometry = self._geometry.update(hwnd, None)
                return degraded("dpi_awareness_not_pmv2", pid=worker.pid)
            self._request_seq += 1
            req_id = self._request_seq
            payload = {
                "req_id": req_id,
                "hwnd": int(hwnd),
                "max_depth": depth_limit,
                "max_controls": controls_limit,
                "simulate_hang_ms": int(simulate_hang_ms),
            }
            request = _PendingRequest(hwnd)
            self._pending[req_id] = request
            try:
                self._send_request_locked(worker, payload)
                sent = True
            except (OSError, UiaWorkerError) as exc:
                self._schedule_restart_locked("send_failed")
                return degraded(f"send_failed: {exc}", pid=worker.pid)

        request.event.wait(max(0.0, request.started + self.soft_timeout_s - time.perf_counter()))
        with self._lock:
            if not request.event.is_set():
                self._timeout_locked(req_id, request)
            message = request.reply
            if (message and message.get("error") == "dpi_awareness_not_pmv2") or (
                get_dpi_awareness().get("per_monitor_v2") is not True
            ):
                geometry = self._geometry.update(hwnd, None)
                return degraded("dpi_awareness_not_pmv2", pid=worker.pid)
            worker_rect = _parse_rect(message.get("client_rect")) if message else None
            if worker_rect is not None and worker_rect != parent_rect:
                self._geometry.update(hwnd, worker_rect)
            final_rect = self._client_rect_fn(hwnd) if hwnd > 0 else None
            current = self._geometry.update(hwnd, final_rect)
            geometry = GeometryState(
                hwnd, final_rect, current.epoch, geometry.changed or current.epoch != geometry.epoch
            )
            if request.timed_out:
                return degraded("soft_timeout", pid=worker.pid)
            if message is None:
                return degraded("worker_eof", pid=worker.pid)
            if message.get("ok") and worker_rect != final_rect:
                return degraded("geometry_changed", pid=worker.pid)

        ok = bool(message.get("ok"))
        controls: tuple[dict[str, Any], ...] = ()
        raw_controls = message.get("controls")
        if ok and isinstance(raw_controls, list):
            controls = tuple(item for item in raw_controls if isinstance(item, dict))
        return UiaQueryResult(
            hwnd=hwnd,
            ok=ok,
            degraded_visual_only=False,
            from_degraded_cache=False,
            controls=controls,
            client_rect=geometry.client_rect,
            epoch=geometry.epoch,
            geometry_changed=geometry.changed,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            error=None if ok else str(message.get("error", "uia_error")),
            max_depth=depth_limit,
            max_controls=controls_limit,
            worker_pid=worker.pid,
            scan_attempted=True,
        )

    # ------------------------------------------------------------ worker mgmt
    def _prune_degraded_locked(self, now: float) -> None:
        expired = [hwnd for hwnd, expiry in self._degraded_hwnds.items() if expiry <= now]
        for hwnd in expired:
            del self._degraded_hwnds[hwnd]

    def _degraded_result(
        self,
        hwnd: int,
        geometry: GeometryState,
        max_depth: int,
        max_controls: int,
        error: str,
        *,
        from_cache: bool,
        latency_ms: float = 0.0,
        worker_pid: int | None = None,
        scan_attempted: bool = False,
    ) -> UiaQueryResult:
        pid = self.worker_pid if worker_pid is None else worker_pid
        return UiaQueryResult(
            hwnd=hwnd,
            ok=False,
            degraded_visual_only=True,
            from_degraded_cache=from_cache,
            controls=(),
            client_rect=geometry.client_rect,
            epoch=geometry.epoch,
            geometry_changed=geometry.changed,
            latency_ms=latency_ms,
            error=error,
            max_depth=max_depth,
            max_controls=max_controls,
            worker_pid=pid,
            scan_attempted=scan_attempted,
        )

    def _ensure_worker_locked(self) -> _WorkerProcess:
        if self._worker is None:
            self._worker = self._spawn_worker()
        return self._worker

    def _spawn_worker(self) -> _WorkerProcess:
        if self._job_handle is None:
            raise UiaWorkerError("job object unavailable")
        t0 = time.perf_counter()
        creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            [self.python_executable, "-m", WORKER_MODULE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )
        with self._lock:
            self._spawned_pids.add(proc.pid)
        try:
            _get_win32().assign_process_to_job(self._job_handle, proc.pid)
            self._job_assigned = True
        except OSError as exc:
            self._terminate_proc(proc)
            raise UiaWorkerError(f"AssignProcessToJobObject failed: {exc}") from exc
        self._generation += 1
        worker = _WorkerProcess(self._generation, proc, self.max_in_flight)
        worker.reader = threading.Thread(
            target=self._reader_loop,
            args=(worker,),
            name=f"uia-worker-reader-{worker.pid}",
            daemon=True,
        )
        worker.stderr_reader = threading.Thread(
            target=self._stderr_loop,
            args=(worker,),
            name=f"uia-worker-stderr-{worker.pid}",
            daemon=True,
        )
        worker.reader.start()
        worker.stderr_reader.start()
        if not worker.ready_event.wait(self.startup_timeout_s) or not worker.ready:
            tail = " | ".join(worker.stderr_lines)
            self._terminate_worker(worker)
            raise UiaWorkerError(f"worker did not become ready in time: {tail}")
        reported_pid = worker.ready.get("pid")
        if isinstance(reported_pid, int) and reported_pid > 0 and reported_pid != proc.pid:
            with self._lock:
                self._spawned_pids.add(reported_pid)
            try:
                _get_win32().assign_process_to_job(self._job_handle, reported_pid)
            except OSError as exc:
                self._terminate_proc(proc)
                _get_win32().terminate_pid(reported_pid)
                raise UiaWorkerError(f"AssignProcessToJobObject(worker) failed: {exc}") from exc
            worker.pid = reported_pid
        worker.startup_ms = (time.perf_counter() - t0) * 1000.0
        with self._lock:
            self._worker_startup_ms = worker.startup_ms
            self._worker_dpi[worker.pid] = worker.ready.get("dpi", {})
        worker.writer = threading.Thread(
            target=self._writer_loop,
            args=(worker,),
            name=f"uia-worker-writer-{worker.pid}",
            daemon=True,
        )
        worker.writer.start()
        return worker

    def _send_request_locked(self, worker: _WorkerProcess, payload: dict[str, Any]) -> None:
        try:
            worker.outgoing.put_nowait(payload)
        except queue.Full as exc:
            raise UiaWorkerError("worker writer queue full") from exc

    def _writer_loop(self, worker: _WorkerProcess) -> None:
        stdin = worker.proc.stdin
        if stdin is None:
            return
        try:
            while not worker.stopping.is_set():
                payload = worker.outgoing.get()
                if payload is None:
                    return
                with self._lock:
                    request = self._pending.get(payload["req_id"])
                    if worker is not self._worker or request is None or request.timed_out:
                        continue
                line = json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n"
                stdin.write(line.encode("ascii"))
                stdin.flush()
        except (OSError, ValueError):
            with self._lock:
                if worker is self._worker and not self._closing:
                    self._schedule_restart_locked("send_failed")

    def _dispatch_reply(self, worker: _WorkerProcess, message: dict[str, Any]) -> None:
        req_id = message.get("req_id")
        if not isinstance(req_id, int):
            return
        with self._condition:
            request = self._pending.get(req_id)
            if worker is not self._worker or request is None:
                return
            elapsed = time.perf_counter() - request.started
            if not request.timed_out and elapsed >= self.soft_timeout_s:
                self._timeout_locked(req_id, request)
            if elapsed >= self.hard_kill_timeout_s and self._worker is worker:
                self._schedule_restart_locked("hard_kill_timeout")
            if not request.timed_out and self._worker is worker:
                request.reply = message
                self._consecutive_soft_timeouts = 0
            self._pending.pop(req_id, None)
            if request.timer is not None:
                request.timer.cancel()
            request.event.set()
            self._condition.notify_all()

    def _reader_loop(self, worker: _WorkerProcess) -> None:
        stdout = worker.proc.stdout
        try:
            if stdout is not None:
                while True:
                    raw = stdout.readline()
                    if not raw:
                        break
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        message = json.loads(line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(message, dict):
                        continue
                    if message.get("ready") is True:
                        worker.ready = message
                        worker.ready_event.set()
                    else:
                        self._dispatch_reply(worker, message)
        except (OSError, ValueError):
            pass
        finally:
            worker.ready_event.set()
            if self._worker is worker:
                with self._lock:
                    if self._worker is worker and not self._closing:
                        self._schedule_restart_locked("worker_eof")

    def _stderr_loop(self, worker: _WorkerProcess) -> None:
        stderr = worker.proc.stderr
        if stderr is None:
            return
        try:
            while True:
                raw = stderr.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip()
                if text:
                    worker.stderr_lines.append(text)
        except (OSError, ValueError):
            pass

    def _cancel_requests_locked(self) -> None:
        for request in self._pending.values():
            if request.timer is not None:
                request.timer.cancel()
            request.event.set()
        self._pending.clear()

    def _timeout_locked(self, req_id: int, request: _PendingRequest) -> None:
        request.timed_out = True
        self._consecutive_soft_timeouts += 1
        self._degraded_hwnds[request.hwnd] = self._clock() + self.degradation_ttl_s
        request.event.set()
        if self._consecutive_soft_timeouts >= 2:
            self._schedule_restart_locked("consecutive_soft_timeouts")
            return
        delay = max(0.0, request.started + self.hard_kill_timeout_s - time.perf_counter())
        timer = threading.Timer(delay, self._on_hard_timer, args=(req_id,))
        timer.daemon = True
        request.timer = timer
        timer.start()

    def _on_hard_timer(self, req_id: int) -> None:
        with self._lock:
            if req_id in self._pending and not self._closing:
                self._schedule_restart_locked("hard_kill_timeout")

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.poll() is None:
                proc.kill()  # TerminateProcess on Windows
            proc.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _terminate_worker(self, worker: _WorkerProcess) -> float:
        proc = worker.proc
        worker.stopping.set()
        with contextlib.suppress(queue.Full):
            worker.outgoing.put_nowait(None)
        t0 = time.perf_counter()
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()  # TerminateProcess on the launcher/worker process
        if worker.pid != worker.launcher_pid:
            # Venv trampoline: also TerminateProcess the real interpreter child.
            _get_win32().terminate_pid(worker.pid)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)
        if worker.pid != worker.launcher_pid:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and _get_win32().is_pid_alive(worker.pid):
                time.sleep(0.005)
        kill_ms = (time.perf_counter() - t0) * 1000.0
        if worker.writer is not None:
            worker.writer.join(timeout=0.5)
        if worker.reader is not None:
            worker.reader.join(timeout=0.5)
        if worker.stderr_reader is not None:
            worker.stderr_reader.join(timeout=0.2)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        return kill_ms

    def _schedule_restart_locked(self, reason: str) -> None:
        worker = self._worker
        if worker is None or self._closing:
            return
        self._worker = None
        self._cancel_requests_locked()
        self._consecutive_soft_timeouts = 0
        self._restart_thread = threading.Thread(
            target=self._restart_worker, args=(worker, reason), name="uia-restart", daemon=True
        )
        self._restart_thread.start()

    def _restart_worker(self, worker: _WorkerProcess, reason: str) -> None:
        started = time.perf_counter()
        replacement = None
        error = None
        kill_ms = None
        try:
            kill_ms = self._terminate_worker(worker)
            if not self._closing:
                replacement = self._spawn_worker()
        except (OSError, UiaWorkerError) as exc:
            error = str(exc)
        finally:
            with self._condition:
                self._worker = replacement
                self._last_kill_ms = kill_ms
                self._last_respawn_reason = reason
                self._last_respawn_error = error
                self._last_respawn_ms = (
                    (time.perf_counter() - started) * 1000.0 if replacement else None
                )
                self._respawn_count += 1
                self._restart_thread = None
                self._condition.notify_all()


# ---------------------------------------------------------------- live probing


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (pct in 0..100)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * weight


@dataclass(frozen=True)
class _WindowTarget:
    hwnd: int
    title: str
    class_name: str
    pid: int
    role: str


@dataclass(frozen=True)
class _CalculatorWindow:
    hwnd: int
    window_pid: int
    pid: int
    owned: bool = False
    process_creation_time: int | None = None
    window_process_creation_time: int | None = None


def _calculator_windows() -> list[_CalculatorWindow]:
    win = _get_win32()
    windows = []
    for hwnd in win.enum_windows():
        pid = win.get_calculator_pid(hwnd)
        if pid is not None:
            window_pid = win.get_window_pid(hwnd)
            windows.append(
                _CalculatorWindow(
                    hwnd,
                    window_pid,
                    pid,
                    process_creation_time=win.get_process_creation_time(pid),
                    window_process_creation_time=win.get_process_creation_time(window_pid),
                )
            )
    return sorted(windows, key=lambda window: not win.is_window_visible(window.hwnd))


def _launch_calculator(timeout_s: float = 6.0) -> tuple[_CalculatorWindow | None, bool]:
    win = _get_win32()
    existing = _calculator_windows()
    if existing:
        return existing[0], False
    existing_hwnds = set(win.enum_windows())
    try:
        existing_pids = win.process_parents()
        proc = subprocess.Popen(["calc.exe"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None, False
    launcher_creation_time = win.get_process_creation_time(proc.pid)
    try:
        returncode = proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        returncode = None
    if returncode not in (0, None):
        return None, False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for window in _calculator_windows():
            if win.get_class_name(window.hwnd) == "Windows.UI.Core.CoreWindow":
                continue
            if not win.is_window_visible(window.hwnd) or win.is_iconic(window.hwnd):
                continue
            rect = win.get_window_rect(window.hwnd)
            if rect is None or rect[2] - rect[0] < 120 or rect[3] - rect[1] < 120:
                continue
            try:
                owned = (
                    returncode == 0
                    and window.hwnd not in existing_hwnds
                    and window.pid not in existing_pids
                    and launcher_creation_time is not None
                    and window.process_creation_time is not None
                    and window.window_process_creation_time is not None
                    and window.process_creation_time >= launcher_creation_time > 0
                    and win.process_parents().get(window.pid) == proc.pid
                    and win.get_process_creation_time(window.pid) == window.process_creation_time
                )
            except OSError:
                owned = False
            if owned:
                return replace(window, owned=True), True
            return replace(window, owned=False), False
        time.sleep(0.1)
    return None, False


def _close_window(window: _CalculatorWindow, timeout_s: float = 3.0) -> bool:
    win = _get_win32()
    if not win.is_window(window.hwnd):
        return True
    if (
        not window.owned
        or win.get_window_pid(window.hwnd) != window.window_pid
        or win.get_calculator_pid(window.hwnd) != window.pid
        or window.process_creation_time is None
        or window.window_process_creation_time is None
        or win.get_process_creation_time(window.pid) != window.process_creation_time
        or win.get_process_creation_time(window.window_pid) != window.window_process_creation_time
    ):
        return False
    if not win.post_close(window.hwnd):
        return False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not win.is_window(window.hwnd):
            return True
        if win.get_window_pid(window.hwnd) != window.window_pid:
            return True
        time.sleep(0.1)
    return not win.is_window(window.hwnd)


def _window_info(hwnd: int) -> dict[str, Any]:
    win = _get_win32()
    window_rect = win.get_window_rect(hwnd)
    client_rect = win.get_client_rect_screen(hwnd)
    return {
        "hwnd": hwnd,
        "title": win.get_window_text(hwnd),
        "class_name": win.get_class_name(hwnd),
        "pid": win.get_window_pid(hwnd),
        "window_rect": list(window_rect) if window_rect else None,
        "client_rect": list(client_rect) if client_rect else None,
    }


def _probe_target(
    manager: UiaWorkerManager,
    target: _WindowTarget,
    iterations: int,
) -> dict[str, Any]:
    info = _window_info(target.hwnd)

    # Warm-up absorbs cold provider initialization (e.g. freshly launched UWP)
    # without letting a single 250 ms soft timeout poison the 30 s hwnd cache.
    def scan() -> UiaQueryResult:
        result = manager.query_controls(target.hwnd)
        if result.error == "dpi_awareness_not_pmv2":
            raise _DpiAwarenessError(result.error)
        return result

    warmup = scan()
    if warmup.degraded_visual_only and warmup.error == "soft_timeout":
        time.sleep(0.8)
        manager.clear_degradation(target.hwnd)
        warmup = scan()
    latencies: list[float] = []
    cache_hits = 0
    live_scans = 0
    unavailable_requests = 0
    ok_count = 0
    degraded_count = 0
    errors: list[str] = []
    controls_count = 0
    sample_controls: list[dict[str, Any]] = []
    last_epoch = 0
    for _ in range(max(1, iterations)):
        result = scan()
        if result.from_degraded_cache:
            cache_hits += 1
        elif result.scan_attempted:
            live_scans += 1
            latencies.append(result.latency_ms)
        else:
            unavailable_requests += 1
        last_epoch = result.epoch
        if result.ok:
            ok_count += 1
            controls_count = len(result.controls)
            if not sample_controls:
                sample_controls = [dict(control) for control in result.controls[:3]]
        else:
            if result.degraded_visual_only:
                degraded_count += 1
            errors.append(result.error or "error")
    capture = capture_client_frame(target.hwnd)
    occlusion = capture.occlusion or check_occlusion(target.hwnd, client_rect=capture.client_rect)
    rect = _parse_rect(info.get("client_rect"))
    if rect is None or rect[2] <= rect[0] or rect[3] <= rect[1]:
        errors.append("invalid_client_rect")
    passed = (
        warmup.ok
        and not errors
        and ok_count == live_scans == max(1, iterations)
        and capture.error is None
    )
    return {
        "role": target.role,
        "status": "tested" if passed else "failed",
        **info,
        "uia": {
            "iterations": max(1, iterations),
            "warmup": {
                "ok": warmup.ok,
                "degraded_visual_only": warmup.degraded_visual_only,
                "latency_ms": round(warmup.latency_ms, 3),
                "error": warmup.error,
            },
            "ok_count": ok_count,
            "degraded_count": degraded_count,
            "cache_hits": cache_hits,
            "live_scans": live_scans,
            "unavailable_requests": unavailable_requests,
            "controls_count": controls_count,
            "latency_ms": {
                "p50": round(percentile(latencies, 50), 3) if latencies else None,
                "p95": round(percentile(latencies, 95), 3) if latencies else None,
                "max": round(max(latencies), 3) if latencies else None,
                "min": round(min(latencies), 3) if latencies else None,
            },
            "epoch": last_epoch,
            "sample_controls": sample_controls,
            "errors": sorted(set(errors))[:5],
        },
        "capture": capture.summary(),
        "occlusion": occlusion.summary(),
    }


def _measure_hard_kill(
    manager: UiaWorkerManager,
    *,
    sanity_hwnd: int,
    wait_timeout_s: float = 5.0,
) -> dict[str, Any]:
    pid_before = manager.worker_pid
    count_before = manager.respawn_count
    t0 = time.perf_counter()
    result = manager.query_controls(0, simulate_hang_ms=2000)
    soft_elapsed_ms = (time.perf_counter() - t0) * 1000.0
    respawned = manager.wait_for_respawn(count_before, timeout=wait_timeout_s)
    total_elapsed_ms = (time.perf_counter() - t0) * 1000.0
    pid_after = manager.worker_pid
    old_pid_alive = _get_win32().is_pid_alive(pid_before) if pid_before is not None else None
    sanity = manager.query_controls(sanity_hwnd)
    return {
        "soft_timeout": {
            "degraded_visual_only": result.degraded_visual_only,
            "elapsed_ms": round(soft_elapsed_ms, 3),
            "reported_latency_ms": round(result.latency_ms, 3),
            "error": result.error,
        },
        "hard_kill": {
            "respawned": respawned,
            "reason": manager.last_respawn_reason,
            "kill_ms": round(manager.last_kill_ms, 3) if manager.last_kill_ms is not None else None,
            "respawn_ms": round(manager.last_respawn_ms, 3)
            if manager.last_respawn_ms is not None
            else None,
            "total_elapsed_ms": round(total_elapsed_ms, 3),
            "old_pid": pid_before,
            "new_pid": pid_after,
            "old_pid_alive": old_pid_alive,
            "respawn_error": manager.last_respawn_error,
        },
        "post_respawn_query": {
            "hwnd": sanity_hwnd,
            "ok": sanity.ok,
            "degraded_visual_only": sanity.degraded_visual_only,
            "controls_count": len(sanity.controls),
            "latency_ms": round(sanity.latency_ms, 3),
            "error": sanity.error,
        },
    }


def _frame_measurement(frame: np.ndarray) -> dict[str, Any]:
    return {
        "width": int(frame.shape[1]),
        "height": int(frame.shape[0]),
        "black": is_black_frame(frame),
        "mean_rgb": [round(float(value), 3) for value in frame[:, :, 2::-1].mean(axis=(0, 1))],
    }


def _measure_protected_overlay(protected_hwnd: int | None = None) -> dict[str, Any]:
    win = _get_win32()
    try:
        if protected_hwnd is None:
            protected_hwnd = next(
                (
                    hwnd
                    for hwnd in win.enum_visible_windows()
                    if win.get_window_display_affinity(hwnd) == WDA_EXCLUDEFROMCAPTURE
                ),
                None,
            )
        if protected_hwnd is None:
            return {"status": "skipped_not_present", "note": "No visible protected HWND"}
        result: dict[str, Any] = {"status": "failed", "hwnd": protected_hwnd}
        if not get_dpi_awareness().get("per_monitor_v2"):
            return {**result, "error": "dpi_awareness_not_pmv2"}
        affinity = win.get_window_display_affinity(protected_hwnd)
        result["display_affinity"] = affinity
        if affinity != WDA_EXCLUDEFROMCAPTURE:
            return {**result, "error": "window_not_excluded_from_capture"}
        rect = win.get_client_rect_screen(protected_hwnd)
        if rect is None or rect[2] <= rect[0] or rect[3] <= rect[1]:
            return {**result, "error": "invalid_client_rect"}
        result["client_rect"] = list(rect)
        visibility = check_occlusion(protected_hwnd, client_rect=rect)
        result["occlusion"] = visibility.summary()
        if (
            visibility.occluded
            or not visibility.samples
            or not win.is_window_visible(protected_hwnd)
            or win.is_iconic(protected_hwnd)
        ):
            return {**result, "error": "occluded"}
        printed = win.capture_print_window(protected_hwnd)
        if win.get_client_rect_screen(protected_hwnd) != rect:
            return {**result, "error": "geometry_changed"}
        cropped = win.capture_screen_crop(rect)
        expected_shape = (rect[3] - rect[1], rect[2] - rect[0])
        if (
            printed is None
            or cropped is None
            or not printed.size
            or not cropped.size
            or printed.shape[:2] != expected_shape
            or cropped.shape[:2] != expected_shape
        ):
            return {**result, "error": "capture_error"}
        if win.get_client_rect_screen(protected_hwnd) != rect:
            return {**result, "error": "geometry_changed"}
        difference = float(
            np.abs(
                printed[:, :, :3].astype(np.float32) - cropped[:, :, :3].astype(np.float32)
            ).mean()
        )
        return {
            **result,
            "status": "tested",
            "print_window": _frame_measurement(printed),
            "screen_crop": _frame_measurement(cropped),
            "mean_abs_difference": round(difference, 3),
            "paths_differ": difference > 0,
            "note": "Black frames and differences alone do not prove overlay visibility.",
        }
    except (OSError, ValueError, AttributeError) as exc:
        return {"status": "failed", "hwnd": protected_hwnd, "error": str(exc)}


def _measure_multi_monitor_dpi(monitor_count: int) -> dict[str, Any]:
    if monitor_count < 1:
        return {"status": "failed", "error": "invalid_monitor_count"}
    if monitor_count == 1:
        return {"status": "skipped_single_monitor", "monitor_count": monitor_count}
    if not get_dpi_awareness().get("per_monitor_v2"):
        return {"status": "failed", "error": "dpi_awareness_not_pmv2"}
    try:
        win = _get_win32()
        monitors = win.enum_monitors()
        if len(monitors) != monitor_count:
            return {
                "status": "failed",
                "error": "monitor_enumeration_mismatch",
                "monitors": monitors,
            }
        measurements = []
        for monitor in monitors:
            left, top, right, bottom = monitor["rect"]
            dpi_x, dpi_y = monitor["dpi"]
            if (
                monitor["dpi_hresult"] != 0
                or min(dpi_x, dpi_y) <= 0
                or (right <= left or bottom <= top)
            ):
                return {"status": "failed", "error": "invalid_monitor_dpi", "monitors": monitors}
            measurements.append(
                {
                    **monitor,
                    "scale": [dpi_x / 96.0, dpi_y / 96.0],
                    "logical_size": [(right - left) * 96.0 / dpi_x, (bottom - top) * 96.0 / dpi_y],
                    **win.measure_monitor_mapping(monitor),
                }
            )
        matched = all(item["mapping_matches"] for item in measurements)
        return {
            "status": "tested" if matched else "failed",
            "monitor_count": monitor_count,
            "heterogeneous_dpi": len({tuple(item["dpi"]) for item in measurements}) > 1,
            "monitors": measurements,
        }
    except (OSError, ValueError, AttributeError) as exc:
        return {"status": "failed", "error": str(exc)}


def _dpi_failure(dpi_info: dict[str, Any], worker_dpi: dict[int, dict[str, Any]]) -> dict[str, Any]:
    return {
        "probe": "wave-0.5a-uia_probe",
        "ok": False,
        "gate_passed": False,
        "degraded_visual_only": True,
        "error": "dpi_awareness_not_pmv2",
        "controls": [],
        "targets": [],
        "dpi_awareness": dpi_info,
        "worker_dpi_awareness": worker_dpi,
    }


def run_live_probe(
    *,
    iterations: int = DEFAULT_ITERATIONS,
    max_targets: int = DEFAULT_MAX_TARGETS,
    protected_hwnd: int | None = None,
) -> dict[str, Any]:
    """Read-only desktop scans; only a newly owned Calculator may receive WM_CLOSE."""
    win = _get_win32()
    dpi_info = enable_per_monitor_dpi_awareness()
    if dpi_info.get("per_monitor_v2") is not True:
        return _dpi_failure(dpi_info, {})
    existing = _calculator_windows()
    calculator = existing[0] if existing else None
    calc_launched = False
    calculator_info: dict[str, Any] = {"present_before": bool(existing), "closed": None}
    manager = None
    targets: list[_WindowTarget] = []
    target_results: list[dict[str, Any]] = []
    seen_pids: set[int] = set()
    seen_hwnds: set[int] = set()
    present_roles: set[str] = set()
    roles = {"msedge.exe": "edge", "code.exe": "vscode", "code - insiders.exe": "vscode"}

    def add_target(hwnd: int, role: str) -> None:
        if role in {"calculator", "edge", "vscode"}:
            present_roles.add(role)
        if hwnd <= 0 or hwnd in seen_hwnds or len(targets) >= max(1, max_targets):
            return
        if not win.is_window_visible(hwnd) or win.is_iconic(hwnd):
            return
        class_name = win.get_class_name(hwnd)
        if class_name == "Windows.UI.Core.CoreWindow":
            return
        rect = win.get_window_rect(hwnd)
        if rect is None or rect[2] - rect[0] < 120 or rect[3] - rect[1] < 120:
            return
        title = win.get_window_text(hwnd)
        pid = win.get_window_pid(hwnd)
        if not title or pid in seen_pids or pid == os.getpid():
            return
        seen_hwnds.add(hwnd)
        seen_pids.add(pid)
        targets.append(
            _WindowTarget(
                hwnd,
                title,
                class_name,
                pid,
                roles.get(win.get_process_name(pid), role),
            )
        )

    try:
        if calculator is None:
            calculator, calc_launched = _launch_calculator()
        if calc_launched:
            time.sleep(1.0)
        if calculator is not None:
            add_target(calculator.hwnd, "calculator")
        windows = win.enum_visible_windows()
        for hwnd in windows:
            role = roles.get(win.get_process_name(win.get_window_pid(hwnd)))
            if role is not None:
                add_target(hwnd, role)
        add_target(win.get_foreground_window(), "foreground")
        for hwnd in windows:
            add_target(hwnd, "desktop")

        manager = UiaWorkerManager()
        startup_pid = manager.start()
        if not manager.worker_dpi or not all(
            info.get("per_monitor_v2") is True for info in manager.worker_dpi.values()
        ):
            return _dpi_failure(dpi_info, manager.worker_dpi)
        job_info: dict[str, Any] = {
            "created": manager.job_handle is not None,
            "assigned": manager.job_assigned,
            "kill_on_job_close": True,
            "worker_startup_ms": round(manager.worker_startup_ms or 0.0, 3),
            "worker_pid_before_shutdown": startup_pid,
        }
        for target in targets:
            target_results.append(_probe_target(manager, target, iterations))
        protected_overlay = _measure_protected_overlay(protected_hwnd)
        monitor_count = win.monitor_count()
        multi_monitor = _measure_multi_monitor_dpi(monitor_count)
        sanity_hwnd = targets[0].hwnd if targets else 1
        kill_respawn = _measure_hard_kill(manager, sanity_hwnd=sanity_hwnd)
        job_info["worker_pid_before_shutdown"] = manager.worker_pid
    except _DpiAwarenessError:
        return _dpi_failure(dpi_info, manager.worker_dpi if manager is not None else {})
    finally:
        try:
            if manager is not None:
                manager.close()
        finally:
            if calculator is not None and calculator.owned:
                calculator_info["closed"] = _close_window(calculator)

    if not all(info.get("per_monitor_v2") is True for info in manager.worker_dpi.values()) or (
        any(
            item.get("error") == "dpi_awareness_not_pmv2"
            for item in (
                protected_overlay,
                multi_monitor,
                kill_respawn.get("soft_timeout", {}),
                kill_respawn.get("post_respawn_query", {}),
            )
        )
    ):
        return _dpi_failure(dpi_info, manager.worker_dpi)
    spawned_pids = manager.spawned_pids
    orphan_pids = [pid for pid in spawned_pids if win.is_pid_alive(pid)]
    tested_roles = {result["role"] for result in target_results if result["status"] == "tested"}
    failed_roles = {result["role"] for result in target_results if result["status"] == "failed"}
    matrix_coverage = {}
    for role in ("calculator", "edge", "vscode"):
        if role in failed_roles or (role in present_roles and role not in tested_roles):
            matrix_coverage[role] = "failed"
        else:
            matrix_coverage[role] = "tested" if role in tested_roles else "skipped_not_present"
    matrix_coverage["protected_overlay_dual_path"] = protected_overlay["status"]
    matrix_coverage["multi_monitor_dpi"] = multi_monitor["status"]
    soft = kill_respawn.get("soft_timeout", {})
    hard = kill_respawn.get("hard_kill", {})
    kill_ms = hard.get("kill_ms")
    elapsed_ms = soft.get("elapsed_ms")
    reported_ms = soft.get("reported_latency_ms")
    checks = {
        "target_scans": bool(target_results) and not failed_roles,
        "matrix_measurements": "failed" not in matrix_coverage.values(),
        "job_object": bool(job_info["created"] and job_info["assigned"]),
        "effective_per_monitor_v2": bool(dpi_info.get("per_monitor_v2"))
        and bool(manager.worker_dpi)
        and all(info.get("per_monitor_v2") for info in manager.worker_dpi.values()),
        "soft_timeout_budget": isinstance(elapsed_ms, (float, int)) and 240 <= elapsed_ms < 350,
        "honest_soft_latency": isinstance(elapsed_ms, (float, int))
        and isinstance(reported_ms, (float, int))
        and abs(elapsed_ms - reported_ms) < 10,
        "hard_kill_under_100ms": isinstance(kill_ms, (float, int)) and kill_ms < 100,
        "worker_respawn": bool(hard.get("respawned"))
        and not hard.get("old_pid_alive", True)
        and hard.get("new_pid") is not None
        and hard.get("new_pid") != hard.get("old_pid")
        and not hard.get("respawn_error"),
        "zero_orphans": not orphan_pids,
        "owned_calculator_cleanup": not calculator.owned or bool(calculator_info["closed"])
        if calculator
        else True,
    }
    ok = all(checks.values())
    calculator_info.update(
        {
            "launched": calc_launched,
            "hwnd": calculator.hwnd if calculator else None,
            "pid": calculator.pid if calculator else None,
            "owned": calculator.owned if calculator else False,
        }
    )
    return {
        "probe": "wave-0.5a-uia_probe",
        "ok": ok,
        "gate_passed": ok and all(status == "tested" for status in matrix_coverage.values()),
        "runtime_checks": checks,
        "matrix_coverage": matrix_coverage,
        "matrix_measurements": {
            "protected_overlay_dual_path": protected_overlay,
            "multi_monitor_dpi": multi_monitor,
        },
        "monitor_count": monitor_count,
        "platform": sys.platform,
        "dpi_awareness": dpi_info,
        "worker_dpi_awareness": manager.worker_dpi,
        "job_object": job_info,
        "worker_alive_after_close": bool(orphan_pids),
        "shutdown": {
            "spawned_pids": list(spawned_pids),
            "orphan_pids": orphan_pids,
            "orphan_workers": len(orphan_pids),
        },
        "calculator": calculator_info,
        "targets": target_results,
        "hard_kill_respawn": kill_respawn,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lingpaw.probes.uia_probe",
        description="Isolated Windows UIA subprocess probe (Wave 0.5A).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="run safe live scans and report runtime checks plus explicit matrix coverage",
    )
    parser.add_argument("--iterations", type=int, default=DEFAULT_ITERATIONS)
    parser.add_argument("--max-targets", type=int, default=DEFAULT_MAX_TARGETS)
    parser.add_argument(
        "--protected-hwnd",
        type=lambda value: int(value, 0),
        help="measure PrintWindow and screen_crop of a visible WDA_EXCLUDEFROMCAPTURE HWND",
    )
    args = parser.parse_args(argv)
    if not args.live:
        parser.print_help()
        return 2
    try:
        summary = run_live_probe(
            iterations=args.iterations,
            max_targets=args.max_targets,
            protected_hwnd=args.protected_hwnd,
        )
    except Exception as exc:  # pragma: no cover - live host failure path
        error_payload = {"probe": "wave-0.5a-uia_probe", "ok": False, "error": str(exc)}
        print(json.dumps(error_payload, indent=2))
        return 1
    print(json.dumps(summary, indent=2, ensure_ascii=True))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
