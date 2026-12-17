"""Offline unit tests for M0-A strictly read-only MuMu 12 IPC probe."""

from __future__ import annotations

import ctypes
import json
import struct
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from lingpaw.config import LingPawSettings
from lingpaw.drivers.mumu_probe import (
    READONLY_SYMBOLS,
    RECOMMENDED_SCENES,
    MuMuReadOnlyClient,
    capture_scene_sample,
    compute_orientation_maes,
    compute_timing_stats,
    discover_mumu_ipc_dll,
    inspect_pe_exports,
    is_blank_frame,
    rgba_to_bgr_flipped,
    sanitize_slug,
    verify_orientation_with_adb,
)

FORBIDDEN_WRITE_SYMBOLS = (
    "nemu_input_event_finger_touch_down",
    "nemu_input_event_finger_touch_up",
    "nemu_input_event_touch_down",
    "nemu_input_event_touch_up",
    "nemu_input_event_key_down",
    "nemu_input_event_key_up",
    "nemu_input_text",
    "touch_down",
    "touch_up",
    "key_down",
    "key_up",
    "input_text",
    "SendInput",
    "mouse_event",
)


def _build_synthetic_pe_dll(exports: list[str], *, pe64: bool = True) -> bytes:
    """Construct a minimal valid PE32/PE32+ image with an `.edata` export directory."""
    pe_offset = 0x80
    opt_header_size = 0xF0 if pe64 else 0xE0
    machine = 0x8664 if pe64 else 0x014C
    magic = 0x20B if pe64 else 0x10B

    section_rva = 0x2000
    section_raw_ptr = 0x200

    # Build export section bytes:
    # [0..39] IMAGE_EXPORT_DIRECTORY (40 bytes)
    # [40..]  AddressOfNames uint32 array (4 * N bytes)
    # [...]   Null-terminated ASCII export names
    names_array_rel = 40
    names_strings_rel = names_array_rel + 4 * len(exports)

    name_rvas: list[int] = []
    strings_blob = bytearray()
    for name in exports:
        name_rvas.append(section_rva + names_strings_rel + len(strings_blob))
        strings_blob.extend(name.encode("ascii") + b"\x00")

    export_dir = bytearray(40)
    struct.pack_into("<I", export_dir, 24, len(exports))  # NumberOfNames
    struct.pack_into("<I", export_dir, 32, section_rva + names_array_rel)  # AddressOfNames

    names_table = b"".join(struct.pack("<I", rva) for rva in name_rvas)
    section_data = bytes(export_dir) + names_table + bytes(strings_blob)
    section_raw_size = ((len(section_data) + 0x1FF) // 0x200) * 0x200
    section_padded = section_data.ljust(section_raw_size, b"\x00")

    image = bytearray(section_raw_ptr + section_raw_size)
    # DOS header
    image[0:2] = b"MZ"
    struct.pack_into("<I", image, 0x3C, pe_offset)

    # PE signature + COFF header
    image[pe_offset : pe_offset + 4] = b"PE\x00\x00"
    struct.pack_into("<HHIIIHH", image, pe_offset + 4, machine, 1, 0, 0, 0, opt_header_size, 0x2002)

    # Optional header
    opt_off = pe_offset + 24
    struct.pack_into("<H", image, opt_off, magic)
    num_rva_off = opt_off + (108 if pe64 else 92)
    dd_off = opt_off + (112 if pe64 else 96)
    struct.pack_into("<I", image, num_rva_off, 16)
    struct.pack_into("<II", image, dd_off, section_rva, len(section_data))

    # Single section header (.edata)
    sec_off = opt_off + opt_header_size
    image[sec_off : sec_off + 8] = b".edata\x00\x00"
    struct.pack_into(
        "<IIII",
        image,
        sec_off + 8,
        len(section_data),
        section_rva,
        section_raw_size,
        section_raw_ptr,
    )

    image[section_raw_ptr : section_raw_ptr + section_raw_size] = section_padded
    return bytes(image)


class _FakeFunc:
    def __init__(self, impl: Any) -> None:
        self._impl = impl
        self.argtypes: list[Any] | None = None
        self.restype: Any = None

    def __call__(self, *args: Any) -> Any:
        return self._impl(*args)


class _RecordingFakeDll:
    """Fake ctypes DLL recording every attribute accessed to prove zero write bindings."""

    def __init__(self, frame_rgba: np.ndarray[Any, np.dtype[np.uint8]]) -> None:
        self.frame_rgba = np.ascontiguousarray(frame_rgba, dtype=np.uint8)
        self.accessed_symbols: list[str] = []
        self.disconnected_handles: list[int] = []
        self._funcs = {
            "nemu_connect": _FakeFunc(self._connect),
            "nemu_disconnect": _FakeFunc(self._disconnect),
            "nemu_get_display_id": _FakeFunc(self._get_display_id),
            "nemu_capture_display": _FakeFunc(self._capture_display),
        }

    def __getattr__(self, name: str) -> Any:
        self.accessed_symbols.append(name)
        if name in self._funcs:
            return self._funcs[name]
        raise AttributeError(f"Unexpected symbol access: {name}")

    def _connect(self, install_path: str, instance_index: int) -> int:
        assert install_path
        assert instance_index >= 0
        return 42

    def _disconnect(self, handle: int) -> None:
        self.disconnected_handles.append(handle)

    def _get_display_id(self, handle: int, pkg: bytes, app_index: int) -> int:
        assert handle == 42
        assert pkg == b"default"
        assert app_index == 0
        return 0

    def _capture_display(
        self,
        handle: int,
        display_id: int,
        buffer_size: int,
        width_ptr: Any,
        height_ptr: Any,
        pixels_ptr: Any,
    ) -> int:
        assert handle == 42
        assert display_id == 0
        h, w, _ = self.frame_rgba.shape
        width_ptr._obj.value = w
        height_ptr._obj.value = h
        if buffer_size == 0 or pixels_ptr is None:
            return 0
        assert buffer_size == self.frame_rgba.nbytes
        ctypes.memmove(pixels_ptr.value, self.frame_rgba.ctypes.data, buffer_size)
        return 0


def test_dll_discovery_priority_order(tmp_path: Path) -> None:
    install_dir = tmp_path / "MuMu"
    nx_dll = install_dir / "nx_main" / "sdk" / "external_renderer_ipc.dll"
    shell_dll = install_dir / "shell" / "sdk" / "external_renderer_ipc.dll"
    custom_dll = tmp_path / "custom" / "external_renderer_ipc.dll"

    # 3rd priority: shell/sdk
    shell_dll.parent.mkdir(parents=True)
    shell_dll.write_bytes(b"shell")
    s_shell = LingPawSettings(_env_file=None, mumu_install_dir=install_dir, mumu_ipc_dll_path=None)
    assert discover_mumu_ipc_dll(s_shell) == shell_dll

    # 2nd priority: nx_main/sdk overrides shell/sdk
    nx_dll.parent.mkdir(parents=True)
    nx_dll.write_bytes(b"nx_main")
    s_nx = LingPawSettings(_env_file=None, mumu_install_dir=install_dir, mumu_ipc_dll_path=None)
    assert discover_mumu_ipc_dll(s_nx) == nx_dll

    # 1st priority: explicit settings.mumu_ipc_dll_path overrides nx_main/sdk
    custom_dll.parent.mkdir(parents=True)
    custom_dll.write_bytes(b"custom")
    s_custom = LingPawSettings(
        _env_file=None,
        mumu_install_dir=install_dir,
        mumu_ipc_dll_path=custom_dll,
    )
    assert discover_mumu_ipc_dll(s_custom) == custom_dll


def test_dll_discovery_missing_raises(tmp_path: Path) -> None:
    settings = LingPawSettings(
        _env_file=None,
        mumu_install_dir=tmp_path / "missing_mumu",
        mumu_ipc_dll_path=None,
    )
    with pytest.raises(FileNotFoundError, match="external_renderer_ipc.dll"):
        discover_mumu_ipc_dll(settings)


def test_inspect_pe_exports_synthetic_pe64_and_pe32(tmp_path: Path) -> None:
    exports_64 = [
        "nemu_connect",
        "nemu_disconnect",
        "nemu_get_display_id",
        "nemu_capture_display",
        "nemu_input_event_finger_touch_down",
        "nemu_input_event_finger_touch_up",
    ]
    dll64 = tmp_path / "fake64.dll"
    dll64.write_bytes(_build_synthetic_pe_dll(exports_64, pe64=True))

    rep64 = inspect_pe_exports(dll64)
    assert rep64.architecture == "x64"
    assert rep64.exports == exports_64
    assert rep64.all_readonly_present is True
    assert rep64.missing_readonly_symbols == []
    assert rep64.has_standalone_touch_move is False

    exports_32 = ["nemu_connect", "nemu_input_event_touch_move"]
    dll32 = tmp_path / "fake32.dll"
    dll32.write_bytes(_build_synthetic_pe_dll(exports_32, pe64=False))

    rep32 = inspect_pe_exports(dll32)
    assert rep32.architecture == "x86"
    assert rep32.all_readonly_present is False
    assert "nemu_capture_display" in rep32.missing_readonly_symbols
    assert rep32.has_standalone_touch_move is True

    bad_dll = tmp_path / "not_a_pe.dll"
    bad_dll.write_bytes(b"not-a-pe-file")
    with pytest.raises(ValueError, match="Not a valid PE"):
        inspect_pe_exports(bad_dll)


def test_rgba_to_bgr_flipped_and_orientation_maes() -> None:
    # Build an asymmetric upright BGR image where top/bottom and R/B channels differ strongly.
    upright_bgr = np.zeros((4, 6, 3), dtype=np.uint8)
    upright_bgr[0, :, :] = [10, 40, 220]  # top row: strong red (in BGR -> B=10, G=40, R=220)
    upright_bgr[1, :, :] = [20, 180, 50]
    upright_bgr[2, :, :] = [200, 30, 15]  # lower row: strong blue
    upright_bgr[3, :, :] = [240, 210, 20]

    # MuMu IPC returns upside-down RGBA.
    upright_rgba = cv2.cvtColor(upright_bgr, cv2.COLOR_BGR2RGBA)
    raw_ipc_rgba = np.ascontiguousarray(cv2.flip(upright_rgba, 0), dtype=np.uint8)

    converted = rgba_to_bgr_flipped(raw_ipc_rgba)
    assert np.array_equal(converted, upright_bgr)
    assert is_blank_frame(converted) is False
    assert is_blank_frame(np.zeros_like(converted)) is True

    maes = compute_orientation_maes(raw_ipc_rgba, upright_bgr)
    assert maes["flipped_rgb"] == 0.0
    assert maes["raw_rgb"] > 20.0
    assert maes["raw_bgr"] > 20.0
    assert maes["flipped_bgr"] > 20.0

    ok, png = cv2.imencode(".png", upright_bgr)
    assert ok
    settings = LingPawSettings(_env_file=None)
    report = verify_orientation_with_adb(raw_ipc_rgba, settings, adb_png_bytes=png.tobytes())
    assert report.shape_matched is True
    assert report.best_match == "flipped_rgb"
    assert report.verified_rgba_vertical_flip is True


def test_compute_timing_stats() -> None:
    stats = compute_timing_stats([1.0, 2.0, 3.0, 4.0, 5.0])
    assert stats.count == 5
    assert stats.min_ms == 1.0
    assert stats.p50_ms == 3.0
    assert stats.p95_ms == 4.8
    assert stats.p99_ms == 4.96
    assert stats.max_ms == 5.0
    assert stats.mean_ms == 3.0

    with pytest.raises(ValueError, match="must not be empty"):
        compute_timing_stats([])


def test_sanitize_slug_and_scene_sample_capture(tmp_path: Path) -> None:
    assert sanitize_slug("  Shop_Open ") == "shop_open"
    assert sanitize_slug("../../evil/Path! #1") == "evil_path_1"
    assert sanitize_slug("prep-board", field_name="scene") == "prep-board"
    with pytest.raises(ValueError, match="scene"):
        sanitize_slug("///...!!!")

    upright_bgr = np.full((8, 12, 3), 120, dtype=np.uint8)
    upright_bgr[0, 0] = [10, 200, 30]
    raw_rgba = np.ascontiguousarray(
        cv2.flip(cv2.cvtColor(upright_bgr, cv2.COLOR_BGR2RGBA), 0),
        dtype=np.uint8,
    )
    fake_dll = _RecordingFakeDll(raw_rgba)

    with MuMuReadOnlyClient(
        dll_path=tmp_path / "external_renderer_ipc.dll",
        install_dir=tmp_path,
        instance_index=0,
        dll_loader=lambda _p: fake_dll,
    ) as client:
        png_path, meta_path, meta = capture_scene_sample(
            client,
            scene="Shop Open!",
            tag="Round 2-1",
            out_dir=tmp_path / "out",
        )

    assert png_path.is_file()
    assert meta_path.is_file()
    assert meta.scene == "shop_open"
    assert meta.tag == "round_2-1"
    assert meta.is_recommended_scene is True
    assert meta.width == 12
    assert meta.height == 8
    assert meta.is_blank is False
    saved = json.loads(meta_path.read_text(encoding="utf-8"))
    assert saved["image_file"] == png_path.name
    assert saved["scene"] in RECOMMENDED_SCENES


def test_mumu_readonly_client_binds_zero_write_symbols(tmp_path: Path) -> None:
    raw_rgba = np.zeros((4, 4, 4), dtype=np.uint8)
    raw_rgba[:, :, 3] = 255
    raw_rgba[0, 0, :3] = [10, 20, 30]
    fake_dll = _RecordingFakeDll(raw_rgba)

    with MuMuReadOnlyClient(
        dll_path=tmp_path / "external_renderer_ipc.dll",
        install_dir=tmp_path,
        instance_index=0,
        dll_loader=lambda _p: fake_dll,
    ) as client:
        bgr, ipc_ms, convert_ms, total_ms = client.capture_bgr()
        assert bgr.shape == (4, 4, 3)
        assert ipc_ms >= 0.0
        assert convert_ms >= 0.0
        assert total_ms >= ipc_ms
        assert client.bound_symbols == READONLY_SYMBOLS

        # Strictly verify no write symbol exists on the client or class.
        for forbidden in FORBIDDEN_WRITE_SYMBOLS:
            assert not hasattr(client, forbidden)
            assert not hasattr(client, f"_{forbidden}")
            assert not hasattr(MuMuReadOnlyClient, forbidden)

    assert fake_dll.disconnected_handles == [42]
    assert set(fake_dll.accessed_symbols) == set(READONLY_SYMBOLS)
    assert all(sym not in fake_dll.accessed_symbols for sym in FORBIDDEN_WRITE_SYMBOLS)
