"""Offline unit tests for MuMuIpcDriver and M0-C foreground safety guard."""

from __future__ import annotations

import ctypes
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from lingpaw.config import LingPawSettings
from lingpaw.drivers.m0c_touch_probe import (
    UnsafeForegroundError,
    assert_safe_foreground,
    check_crosshair_cleared,
    detect_pointer_crosshair,
    is_safe_foreground_package,
    parse_foreground_package,
    select_safe_surface_geometry,
)
from lingpaw.drivers.mumu_ipc import IPC_BOUND_SYMBOLS, MuMuIpcDriver
from lingpaw.safety.models import DriverIoError, EmulatorDriver
from lingpaw.safety.touch_guard import IdempotentTouchGuard


class _FakeFunc:
    def __init__(self, impl: Any) -> None:
        self._impl = impl
        self.argtypes: list[Any] | None = None
        self.restype: Any = None

    def __call__(self, *args: Any) -> Any:
        return self._impl(*args)


class _FakeIpcDll:
    """Fake MuMu 12 IPC ctypes DLL recording all calls for offline verification."""

    def __init__(
        self,
        frame_rgba: np.ndarray[Any, np.dtype[np.uint8]],
        *,
        connect_rc: int = 77,
        display_id: int = 0,
        capture_rc: int = 0,
        touch_down_rc: int = 0,
        touch_up_rc: int = 0,
        reject_paths: set[str] | None = None,
    ) -> None:
        self.frame_rgba = np.ascontiguousarray(frame_rgba, dtype=np.uint8)
        self.connect_rc = connect_rc
        self.display_id = display_id
        self.capture_rc = capture_rc
        self.touch_down_rc = touch_down_rc
        self.touch_up_rc = touch_up_rc
        self.reject_paths = reject_paths or set()

        self.accessed_symbols: list[str] = []
        self.connect_calls: list[tuple[str, int]] = []
        self.disconnect_calls: list[int] = []
        self.touch_down_calls: list[tuple[int, int, int, int, int]] = []
        self.touch_up_calls: list[tuple[int, int, int]] = []

        self._funcs = {
            "nemu_connect": _FakeFunc(self._connect),
            "nemu_disconnect": _FakeFunc(self._disconnect),
            "nemu_get_display_id": _FakeFunc(self._get_display_id),
            "nemu_capture_display": _FakeFunc(self._capture_display),
            "nemu_input_event_finger_touch_down": _FakeFunc(self._finger_touch_down),
            "nemu_input_event_finger_touch_up": _FakeFunc(self._finger_touch_up),
        }

    def __getattr__(self, name: str) -> Any:
        self.accessed_symbols.append(name)
        if name in self._funcs:
            return self._funcs[name]
        raise AttributeError(f"Missing symbol: {name}")

    def _connect(self, install_path: str, instance_index: int) -> int:
        self.connect_calls.append((install_path, instance_index))
        if install_path in self.reject_paths:
            return 0
        return self.connect_rc

    def _disconnect(self, handle: int) -> None:
        self.disconnect_calls.append(handle)

    def _get_display_id(self, handle: int, pkg: bytes, app_index: int) -> int:
        assert handle == self.connect_rc
        assert pkg == b"default"
        assert app_index == 0
        return self.display_id

    def _capture_display(
        self,
        handle: int,
        display_id: int,
        buffer_size: int,
        width_ptr: Any,
        height_ptr: Any,
        pixels_ptr: Any,
    ) -> int:
        assert handle == self.connect_rc
        assert display_id == self.display_id
        if self.capture_rc != 0:
            return self.capture_rc
        h, w, _ = self.frame_rgba.shape
        width_ptr._obj.value = w
        height_ptr._obj.value = h
        if buffer_size == 0 or pixels_ptr is None:
            return 0
        assert buffer_size == self.frame_rgba.nbytes
        ctypes.memmove(pixels_ptr.value, self.frame_rgba.ctypes.data, buffer_size)
        return 0

    def _finger_touch_down(
        self, handle: int, display_id: int, contact_id: int, x: int, y: int
    ) -> int:
        self.touch_down_calls.append((handle, display_id, contact_id, x, y))
        return self.touch_down_rc

    def _finger_touch_up(self, handle: int, display_id: int, contact_id: int) -> int:
        self.touch_up_calls.append((handle, display_id, contact_id))
        return self.touch_up_rc


def _make_asymmetric_rgba(width: int = 8, height: int = 6) -> tuple[
    np.ndarray[Any, np.dtype[np.uint8]], np.ndarray[Any, np.dtype[np.uint8]]
]:
    upright_bgr = np.zeros((height, width, 3), dtype=np.uint8)
    upright_bgr[0, :, :] = [15, 30, 230]
    upright_bgr[-1, :, :] = [210, 40, 20]
    upright_rgba = cv2.cvtColor(upright_bgr, cv2.COLOR_BGR2RGBA)
    upside_down_rgba = np.ascontiguousarray(cv2.flip(upright_rgba, 0), dtype=np.uint8)
    return upright_bgr, upside_down_rgba


def test_mumu_ipc_driver_connect_capture_touch_and_disconnect(tmp_path: Path) -> None:
    upright_bgr, raw_rgba = _make_asymmetric_rgba(12, 8)
    dll_path = tmp_path / "MuMu" / "nx_main" / "sdk" / "external_renderer_ipc.dll"
    dll_path.parent.mkdir(parents=True)
    dll_path.write_bytes(b"fake")

    fake_dll = _FakeIpcDll(raw_rgba, connect_rc=77, display_id=2)
    driver = MuMuIpcDriver(
        dll_path=dll_path,
        install_dir=tmp_path / "MuMu",
        instance_index=0,
        dll_loader=lambda _p: fake_dll,
    )

    assert isinstance(driver, EmulatorDriver)
    assert set(fake_dll.accessed_symbols) == set(IPC_BOUND_SYMBOLS)
    assert driver.is_connected is False

    with driver:
        assert driver.is_connected is True
        assert driver.handle == 77
        assert driver.display_id == 2

        bgr, w, h = driver.capture_bgr()
        assert (w, h) == (12, 8)
        assert np.array_equal(bgr, upright_bgr)

        # Verify IdempotentTouchGuard integration & 1-based contact IDs.
        guard = IdempotentTouchGuard(driver)
        guard.touch_down_or_move(1, 320, 240)
        guard.touch_down_or_move(1, 500, 240)
        assert guard.active_contacts == frozenset({1})
        guard.touch_up(1)
        assert guard.active_contacts == frozenset()

        assert fake_dll.touch_down_calls == [
            (77, 2, 1, 320, 240),
            (77, 2, 1, 500, 240),
        ]
        assert fake_dll.touch_up_calls == [(77, 2, 1)]

    assert driver.is_connected is False
    assert fake_dll.disconnect_calls == [77]
    # Idempotent disconnect.
    driver.disconnect()
    assert fake_dll.disconnect_calls == [77]


def test_mumu_ipc_driver_from_settings_and_fallback_connect_path(tmp_path: Path) -> None:
    _, raw_rgba = _make_asymmetric_rgba(8, 6)
    install_dir = tmp_path / "MuMu"
    nx_dll = install_dir / "nx_main" / "sdk" / "external_renderer_ipc.dll"
    nx_dll.parent.mkdir(parents=True)
    nx_dll.write_bytes(b"fake")

    # Reject root install_dir so driver must fall back to <install_dir>/nx_main.
    fake_dll = _FakeIpcDll(raw_rgba, reject_paths={str(install_dir)})
    settings = LingPawSettings(_env_file=None, mumu_install_dir=install_dir, mumu_ipc_dll_path=None)

    driver = MuMuIpcDriver.from_settings(settings, dll_loader=lambda _p: fake_dll)
    with driver:
        assert driver.connect_path_used == str(install_dir / "nx_main")


def test_mumu_ipc_driver_error_paths_and_contact_validation(tmp_path: Path) -> None:
    _, raw_rgba = _make_asymmetric_rgba(6, 4)
    dll_path = tmp_path / "external_renderer_ipc.dll"
    dll_path.write_bytes(b"fake")

    # DLL load failure -> DriverIoError
    def _raise_os(_p: str) -> Any:
        raise OSError("cannot load dll")

    with pytest.raises(DriverIoError, match="Failed to load MuMu IPC DLL"):
        MuMuIpcDriver(dll_path, tmp_path, dll_loader=_raise_os)

    # Missing export -> DriverIoError
    class _MissingExportDll:
        nemu_connect = _FakeFunc(lambda _a, _b: 1)

    with pytest.raises(DriverIoError, match="missing required export"):
        MuMuIpcDriver(dll_path, tmp_path, dll_loader=lambda _p: _MissingExportDll())

    # Connect failure -> DriverIoError
    failing_connect = _FakeIpcDll(raw_rgba, connect_rc=0)
    driver_fail = MuMuIpcDriver(dll_path, tmp_path, dll_loader=lambda _p: failing_connect)
    with pytest.raises(DriverIoError, match="nemu_connect failed"):
        driver_fail.connect()

    # Disconnected calls -> DriverIoError; 0-based contact -> ValueError
    ok_dll = _FakeIpcDll(raw_rgba, capture_rc=-5)
    driver = MuMuIpcDriver(dll_path, tmp_path, dll_loader=lambda _p: ok_dll)
    with pytest.raises(DriverIoError, match="not connected"):
        driver.capture_bgr()
    with pytest.raises(DriverIoError, match="not connected"):
        driver.raw_touch_down(1, 10, 20)
    with pytest.raises(DriverIoError, match="not connected"):
        driver.raw_touch_up(1)

    with driver:
        with pytest.raises(ValueError, match="1-based"):
            driver.raw_touch_down(0, 10, 20)
        with pytest.raises(ValueError, match="1-based"):
            driver.raw_touch_up(0)
        with pytest.raises(DriverIoError, match="dimension query failed"):
            driver.capture_bgr()


def test_mumu_ipc_driver_post_drag_cooldown_knob(tmp_path: Path) -> None:
    _, raw_rgba = _make_asymmetric_rgba(6, 4)
    dll_path = tmp_path / "external_renderer_ipc.dll"
    dll_path.write_bytes(b"fake")
    fake_dll = _FakeIpcDll(raw_rgba)

    with pytest.raises(ValueError, match="post_drag_cooldown_s"):
        MuMuIpcDriver(
            dll_path, tmp_path, post_drag_cooldown_s=-0.1, dll_loader=lambda _p: fake_dll
        )

    driver = MuMuIpcDriver(
        dll_path, tmp_path, post_drag_cooldown_s=0.06, dll_loader=lambda _p: fake_dll
    )
    with driver:
        # Execute a multi-point drag (2 downs + 1 up).
        assert driver.raw_touch_down(1, 100, 100) == 0
        assert driver.raw_touch_down(1, 200, 100) == 0
        t_up = time.monotonic()
        assert driver.raw_touch_up(1) == 0

        # Subsequent fresh touch_down must wait at least ~post_drag_cooldown_s.
        assert driver.raw_touch_down(1, 300, 300) == 0
        elapsed = time.monotonic() - t_up
        assert elapsed >= 0.045

        # Changing knob to 0.0 disables cooldown.
        driver.post_drag_cooldown_s = 0.0
        assert driver.post_drag_cooldown_s == 0.0
        assert driver.raw_touch_up(1) == 0


def test_foreground_guard_rejects_game_store_payment_and_unknown() -> None:
    dumpsys_jkchess = (
        "    topResumedActivity=ActivityRecord{199924589 u0 com.tencent.jkchess/.ApolloZGame t13}\n"
        "  ResumedActivity: ActivityRecord{199924589 u0 com.tencent.jkchess/.ApolloZGame t13}\n"
    )
    pkg = parse_foreground_package(dumpsys_jkchess)
    assert pkg == "com.tencent.jkchess"
    with pytest.raises(UnsafeForegroundError, match="com.tencent.jkchess"):
        assert_safe_foreground(pkg)

    for unsafe in (
        None,
        "",
        "com.tencent.jkchess",
        "com.mumu.store",
        "com.android.vending",
        "com.tencent.mm",
        "com.eg.android.AlipayGphone",
        "com.example.mygame",
        "com.example.walletapp",
        "com.unknown.thirdparty",
    ):
        safe, _reason = is_safe_foreground_package(unsafe)
        assert safe is False, f"Expected {unsafe!r} to be rejected"
        with pytest.raises(UnsafeForegroundError):
            assert_safe_foreground(unsafe)


def test_foreground_guard_allows_safe_launcher_and_settings() -> None:
    dumpsys_lawnchair = (
        "  topResumedActivity=ActivityRecord{abc123 u0 app.lawnchair/.LawnchairLauncher t1}\n"
    )
    assert parse_foreground_package(dumpsys_lawnchair) == "app.lawnchair"

    dumpsys_window_settings = (
        "  mCurrentFocus=Window{deadbeef u0 com.android.settings/com.android.settings.Settings}\n"
    )
    assert parse_foreground_package(dumpsys_window_settings) == "com.android.settings"

    for safe_pkg in (
        "app.lawnchair",
        "com.android.launcher3",
        "com.android.settings",
        "com.android.htmlviewer",
    ):
        ok, _ = is_safe_foreground_package(safe_pkg)
        assert ok is True
        assert assert_safe_foreground(safe_pkg) == safe_pkg


def test_pointer_crosshair_detection_and_safe_geometry() -> None:
    h, w = 540, 960
    before = np.full((h, w, 3), 40, dtype=np.uint8)
    # Place a noisy fake icon block in upper-left to confirm geometry picks quiet wallpaper.
    rng = np.random.default_rng(7)
    before[120:200, 220:320] = rng.integers(0, 255, (80, 100, 3), dtype=np.uint8)

    geom = select_safe_surface_geometry(before)
    assert (geom.width, geom.height) == (w, h)
    assert len(geom.tap_points) == 3
    assert geom.drag_start[0] < geom.drag_end[0]
    assert geom.drag_start[1] == geom.drag_end[1]

    # Draw a synthetic pointer_location crosshair at (412, 295) + top status bar update.
    during = before.copy()
    during[:45, :, :] = 220
    during[65:, 412, :] = [255, 80, 40]
    during[295, :, :] = [255, 80, 40]

    det = detect_pointer_crosshair(before, during)
    assert det.detected is True
    assert det.detected_x == 412
    assert det.detected_y == 295
    assert det.top_bar_diff_mean > 50.0

    cleared, res_col, res_row = check_crosshair_cleared(before, before.copy(), 412, 295)
    assert cleared is True
    assert res_col == 0.0 and res_row == 0.0
