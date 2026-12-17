"""Offline unit and Win32 thread-lifecycle tests for NativeInputGuard (M0-B)."""

from __future__ import annotations

import ctypes
import sys
import threading
import time

import pytest

from lingpaw.safety.native_input_guard import (
    MOUSE_MOVE_RELATIVE,
    RAWINPUT,
    RI_MOUSE_BUTTON_4_DOWN,
    RI_MOUSE_BUTTON_5_DOWN,
    RI_MOUSE_LEFT_BUTTON_DOWN,
    RI_MOUSE_MIDDLE_BUTTON_DOWN,
    RI_MOUSE_RIGHT_BUTTON_DOWN,
    RIM_TYPEKEYBOARD,
    RIM_TYPEMOUSE,
    VK_ESCAPE,
    WM_KEYDOWN,
    WM_SYSKEYDOWN,
    NativeInputGuard,
    PhysicalInputDetector,
    verify_win32_struct_layout,
)
from lingpaw.safety.stop_signal import StopSignal

PHYSICAL_HANDLE = 0x12345


def test_win32_struct_alignment_matches_pointer_width() -> None:
    sizes = verify_win32_struct_layout()
    is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8
    assert sizes["RAWINPUTDEVICE"] == (16 if is_64bit else 12)
    assert sizes["RAWINPUTHEADER"] == (24 if is_64bit else 16)
    assert sizes["RAWKEYBOARD"] == 16
    assert sizes["RAWMOUSE"] == 24
    assert sizes["RAWINPUT"] == (48 if is_64bit else 40)
    assert sizes["WNDCLASSEXW"] == (80 if is_64bit else 48)


def test_detector_rejects_non_positive_threshold() -> None:
    with pytest.raises(ValueError, match="mouse_threshold_px"):
        PhysicalInputDetector(mouse_threshold_px=0.0)
    with pytest.raises(ValueError, match="mouse_threshold_px"):
        PhysicalInputDetector(mouse_threshold_px=-1.0)


def test_detector_disarmed_ignores_all_inputs() -> None:
    detector = PhysicalInputDetector()
    assert not detector.is_armed

    assert detector.on_key_down(VK_ESCAPE, PHYSICAL_HANDLE) is None
    assert detector.on_key_down(0x41, PHYSICAL_HANDLE) is None
    assert detector.on_mouse_relative(100, 100, PHYSICAL_HANDLE) is None
    assert detector.on_mouse_button(RI_MOUSE_LEFT_BUTTON_DOWN, PHYSICAL_HANDLE) is None
    assert detector.on_cursor_pos(0, 0) is None
    assert detector.on_cursor_pos(500, 500) is None


def test_detector_physical_keys_and_esc() -> None:
    detector = PhysicalInputDetector()
    detector.arm()

    assert detector.on_key_down(VK_ESCAPE, PHYSICAL_HANDLE) == "physical_esc"
    assert detector.on_key_down(0x41, PHYSICAL_HANDLE) == "physical_key:0x41"
    assert detector.on_key_down(0x20, PHYSICAL_HANDLE) == "physical_key:0x20"


def test_detector_ignores_injected_events_with_zero_hdevice() -> None:
    detector = PhysicalInputDetector()
    detector.arm()

    assert detector.on_key_down(VK_ESCAPE, 0) is None
    assert detector.on_key_down(0x41, 0) is None
    assert detector.on_mouse_relative(100, 100, 0) is None
    assert detector.on_mouse_button(RI_MOUSE_LEFT_BUTTON_DOWN, 0) is None


def test_detector_cumulative_sub_threshold_mouse_relative_moves() -> None:
    detector = PhysicalInputDetector(mouse_threshold_px=6.0)
    detector.arm()

    # Four (+2, 0) increments: 2 -> 4 -> 6 (boundary, no trigger) -> 8 (> 6, triggers)
    assert detector.on_mouse_relative(2, 0, PHYSICAL_HANDLE) is None
    assert detector.on_mouse_relative(2, 0, PHYSICAL_HANDLE) is None
    assert detector.on_mouse_relative(2, 0, PHYSICAL_HANDLE) is None
    assert detector.on_mouse_relative(2, 0, PHYSICAL_HANDLE) == "physical_mouse_move"


def test_detector_boundary_at_or_below_six_px_does_not_trigger() -> None:
    detector = PhysicalInputDetector(mouse_threshold_px=6.0)

    detector.arm()
    assert detector.on_mouse_relative(6, 0, PHYSICAL_HANDLE) is None
    assert detector.on_mouse_relative(1, 0, PHYSICAL_HANDLE) == "physical_mouse_move"

    # Re-arm resets cumulative drift; (3, 4) has hypot == 5.0 <= 6.0
    detector.arm()
    assert detector.on_mouse_relative(3, 4, PHYSICAL_HANDLE) is None
    assert detector.on_mouse_relative(1, 1, PHYSICAL_HANDLE) == "physical_mouse_move"


def test_detector_cursor_pos_backup_and_rearm_reset() -> None:
    detector = PhysicalInputDetector(mouse_threshold_px=6.0)
    detector.arm()

    # First sample locks anchor
    assert detector.on_cursor_pos(100, 200) is None
    # Within or equal to 6px boundary
    assert detector.on_cursor_pos(106, 200) is None
    assert detector.on_cursor_pos(103, 204) is None
    # Strictly > 6px
    assert detector.on_cursor_pos(107, 200) == "cursor_poll_move"

    # Explicit anchor on re-arm
    detector.arm(anchor_pos=(500, 500))
    assert detector.on_cursor_pos(500, 506) is None
    assert detector.on_cursor_pos(505, 505) == "cursor_poll_move"


@pytest.mark.parametrize(
    "flag",
    [
        RI_MOUSE_LEFT_BUTTON_DOWN,
        RI_MOUSE_RIGHT_BUTTON_DOWN,
        RI_MOUSE_MIDDLE_BUTTON_DOWN,
        RI_MOUSE_BUTTON_4_DOWN,
        RI_MOUSE_BUTTON_5_DOWN,
    ],
)
def test_detector_mouse_button_down_flags(flag: int) -> None:
    detector = PhysicalInputDetector()
    detector.arm()
    assert detector.on_mouse_button(flag, PHYSICAL_HANDLE) == "physical_mouse_button"
    assert detector.on_mouse_button(flag, 0) is None


def test_detector_ignores_non_down_mouse_flags() -> None:
    detector = PhysicalInputDetector()
    detector.arm()
    # Left button UP (0x0002) and wheel (0x0400) should not trigger button-down
    assert detector.on_mouse_button(0x0002, PHYSICAL_HANDLE) is None
    assert detector.on_mouse_button(0x0400, PHYSICAL_HANDLE) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Raw Input thread requires Windows")
def test_native_input_guard_thread_lifecycle_and_low_latency_dispatch() -> None:
    stop_signal = StopSignal()
    guard = NativeInputGuard(
        stop_signal,
        mouse_threshold_px=6.0,
        poll_interval_ms=20,
        cursor_pos_getter=lambda: (300, 300),
    )

    guard.start()
    try:
        assert guard.is_running
        assert guard.thread_ident is not None
        assert guard.thread_ident != threading.get_ident()
        assert not guard.is_armed

        guard.arm()
        assert guard.is_armed

        # Injected RAWINPUT (hDevice == 0) must NOT trigger stop
        injected_raw = RAWINPUT()
        injected_raw.header.dwType = RIM_TYPEKEYBOARD
        injected_raw.header.hDevice = 0
        injected_raw.data.keyboard.Message = WM_KEYDOWN
        injected_raw.data.keyboard.VKey = VK_ESCAPE
        assert guard.dispatch_raw_input(injected_raw) is None
        assert not stop_signal.is_stopped

        # Real physical Esc RAWINPUT must trigger StopSignal immediately (< 5ms)
        physical_esc = RAWINPUT()
        physical_esc.header.dwType = RIM_TYPEKEYBOARD
        physical_esc.header.hDevice = PHYSICAL_HANDLE
        physical_esc.data.keyboard.Message = WM_KEYDOWN
        physical_esc.data.keyboard.VKey = VK_ESCAPE

        t0 = time.perf_counter()
        reason = guard.dispatch_raw_input(physical_esc)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert reason == "physical_esc"
        assert stop_signal.is_stopped
        assert stop_signal.last_reason == "physical_esc"
        assert stop_signal.session_counter == 1
        assert elapsed_ms < 5.0

        # Reset and test WM_SYSKEYDOWN + RAWMOUSE relative accumulation
        stop_signal.reset_for_new_session()
        guard.arm()

        mouse_raw = RAWINPUT()
        mouse_raw.header.dwType = RIM_TYPEMOUSE
        mouse_raw.header.hDevice = PHYSICAL_HANDLE
        mouse_raw.data.mouse.usFlags = MOUSE_MOVE_RELATIVE
        mouse_raw.data.mouse.lLastX = 3
        mouse_raw.data.mouse.lLastY = 0
        assert guard.dispatch_raw_input(mouse_raw) is None
        assert guard.dispatch_raw_input(mouse_raw) is None
        assert not stop_signal.is_stopped

        t1 = time.perf_counter()
        assert guard.dispatch_raw_input(mouse_raw) == "physical_mouse_move"
        mouse_elapsed_ms = (time.perf_counter() - t1) * 1000.0
        assert stop_signal.is_stopped
        assert stop_signal.last_reason == "physical_mouse_move"
        assert mouse_elapsed_ms < 5.0

        # Reset and test WM_SYSKEYDOWN
        stop_signal.reset_for_new_session()
        guard.arm()
        syskey_raw = RAWINPUT()
        syskey_raw.header.dwType = RIM_TYPEKEYBOARD
        syskey_raw.header.hDevice = PHYSICAL_HANDLE
        syskey_raw.data.keyboard.Message = WM_SYSKEYDOWN
        syskey_raw.data.keyboard.VKey = 0x73  # F4
        assert guard.dispatch_raw_input(syskey_raw) == "physical_key:0x73"
        assert stop_signal.is_stopped

        guard.disarm()
        assert not guard.is_armed
    finally:
        t_stop = time.perf_counter()
        stopped = guard.stop(timeout=1.0)
        stop_elapsed = time.perf_counter() - t_stop

    assert stopped
    assert stop_elapsed < 1.0
    assert not guard.is_running
    assert guard.thread_ident is None
    # Idempotent second stop
    assert guard.stop(timeout=0.5)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 WM_TIMER backup requires Windows")
def test_native_input_guard_wm_timer_cursor_backup_triggers_stop() -> None:
    stop_signal = StopSignal()
    cursor_pos = [(100, 100)]

    def get_pos() -> tuple[int, int]:
        return cursor_pos[0]

    with NativeInputGuard(
        stop_signal,
        mouse_threshold_px=6.0,
        poll_interval_ms=15,
        cursor_pos_getter=get_pos,
    ) as guard:
        guard.arm()
        # Move simulated cursor > 6px; the live WM_TIMER on the guard thread must catch it
        cursor_pos[0] = (112, 100)
        assert stop_signal.event.wait(timeout=0.5)
        assert stop_signal.last_reason == "cursor_poll_move"


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 message pump requires Windows")
def test_native_input_guard_repeated_start_stop_cycles_do_not_hang() -> None:
    stop_signal = StopSignal()
    for _ in range(3):
        guard = NativeInputGuard(
            stop_signal,
            poll_interval_ms=15,
            cursor_pos_getter=lambda: (0, 0),
        )
        guard.start()
        assert guard.is_running
        assert guard.stop(timeout=1.0)
        assert not guard.is_running


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 GetCursorPos requires Windows")
def test_native_input_guard_default_win32_cursor_pos_and_mouse_button_raw_input() -> None:
    stop_signal = StopSignal()
    with NativeInputGuard(stop_signal, poll_interval_ms=20) as guard:
        guard.arm()
        btn_raw = RAWINPUT()
        btn_raw.header.dwType = RIM_TYPEMOUSE
        btn_raw.header.hDevice = PHYSICAL_HANDLE
        btn_raw.data.mouse.usFlags = MOUSE_MOVE_RELATIVE
        btn_raw.data.mouse.usButtonFlags = RI_MOUSE_RIGHT_BUTTON_DOWN
        assert guard.dispatch_raw_input(btn_raw) == "physical_mouse_button"
        assert stop_signal.is_stopped
        assert stop_signal.last_reason == "physical_mouse_button"
        guard.disarm()
