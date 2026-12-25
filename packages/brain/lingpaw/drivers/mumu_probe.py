"""M0-A strictly read-only MuMu 12 IPC probe, benchmark, and scene sampler.

HARD SAFETY BOUNDARY:
This module binds and invokes ONLY the four read-only MuMu IPC functions
(``nemu_connect``, ``nemu_disconnect``, ``nemu_get_display_id``,
``nemu_capture_display``) plus read-only ``adb exec-out screencap -p``.
Zero touch, keyboard, or mouse write symbols are bound or executed.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import logging
import re
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, ClassVar, Final, cast

import cv2
import numpy as np
from numpy.typing import NDArray

from lingpaw.config import REPO_ROOT, LingPawSettings, get_settings
from lingpaw.logging_redaction import configure_logging

logger = logging.getLogger(__name__)

READONLY_SYMBOLS: Final[tuple[str, ...]] = (
    "nemu_connect",
    "nemu_disconnect",
    "nemu_get_display_id",
    "nemu_capture_display",
)

RECOMMENDED_SCENES: Final[tuple[str, ...]] = (
    "lobby",
    "shop_open",
    "shop_closed",
    "augment_choice",
    "anvil_choice",
    "item_bench_components",
    "item_bench_consumables",
    "prep_board",
    "combat",
    "end_screen",
)

_MACHINE_NAMES: Final[dict[int, str]] = {
    0x014C: "x86",
    0x8664: "x64",
    0xAA64: "arm64",
}

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")


@dataclass(frozen=True)
class PeExportReport:
    """Result of pure-Python PE export table inspection (without OS DLL loading)."""

    dll_path: str
    architecture: str
    exports: list[str]
    readonly_symbols_present: list[str]
    missing_readonly_symbols: list[str]
    all_readonly_present: bool
    has_standalone_touch_move: bool


@dataclass(frozen=True)
class TimingStats:
    """Latency distribution summary in milliseconds."""

    count: int
    min_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float


@dataclass(frozen=True)
class AdbOrientationReport:
    """Orientation and channel-order cross-verification against ``adb screencap``."""

    adb_path: str
    adb_addr: str
    ipc_shape: list[int]
    adb_shape: list[int]
    shape_matched: bool
    mae_by_transform: dict[str, float]
    best_match: str | None
    verified_rgba_vertical_flip: bool
    note: str = ""


@dataclass(frozen=True)
class BenchmarkReport:
    """Read-only frame capture benchmark report."""

    dll_path: str
    install_dir: str
    connect_path_used: str
    instance_index: int
    display_id: int
    frames_requested: int
    frames_captured: int
    width: int
    height: int
    dimension_mismatches: int
    blank_frames: int
    ipc_ms: TimingStats
    convert_flip_ms: TimingStats
    total_ms: TimingStats
    pe_exports: PeExportReport
    adb_verification: AdbOrientationReport | None = None
    captured_at_utc: str = ""


@dataclass(frozen=True)
class SampleMetadata:
    """Metadata saved alongside each read-only scene screenshot."""

    scene: str
    tag: str | None
    is_recommended_scene: bool
    captured_at_utc: str
    width: int
    height: int
    channels: int
    ipc_ms: float
    convert_flip_ms: float
    total_ms: float
    is_blank: bool
    image_file: str
    sha256: str
    dll_path: str
    instance_index: int


def discover_mumu_ipc_dll(settings: LingPawSettings) -> Path:
    """Locate ``external_renderer_ipc.dll`` in the canonical priority order.

    Priority:
    1. ``settings.mumu_ipc_dll_path`` (if configured)
    2. ``<mumu_install_dir>/nx_main/sdk/external_renderer_ipc.dll``
    3. ``<mumu_install_dir>/shell/sdk/external_renderer_ipc.dll``
    """
    candidates: list[Path] = []
    if settings.mumu_ipc_dll_path is not None:
        candidates.append(settings.mumu_ipc_dll_path)
    candidates.append(settings.mumu_install_dir / "nx_main" / "sdk" / "external_renderer_ipc.dll")
    candidates.append(settings.mumu_install_dir / "shell" / "sdk" / "external_renderer_ipc.dll")

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    searched = ", ".join(str(p) for p in candidates)
    raise FileNotFoundError(f"MuMu external_renderer_ipc.dll not found. Searched: {searched}")


def discover_adb_path(settings: LingPawSettings) -> Path:
    """Locate ``adb.exe`` from settings, MuMu install tree, or system PATH."""
    candidates: list[Path] = []
    if settings.mumu_adb_path is not None:
        candidates.append(settings.mumu_adb_path)
    candidates.extend(
        [
            settings.mumu_install_dir / "nx_main" / "adb.exe",
            settings.mumu_install_dir / "shell" / "adb.exe",
        ]
    )
    nx_device_dir = settings.mumu_install_dir / "nx_device"
    if nx_device_dir.is_dir():
        for match in sorted(nx_device_dir.glob("*/shell/adb.exe")):
            candidates.append(match)

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    which_adb = shutil.which("adb")
    if which_adb:
        return Path(which_adb)

    searched = ", ".join(str(p) for p in candidates)
    raise FileNotFoundError(f"adb executable not found. Searched: {searched} and PATH")


def inspect_pe_exports(dll_path: Path) -> PeExportReport:
    """Parse a Windows PE32/PE32+ DLL export table in pure Python without loading it."""
    data = dll_path.read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError(f"Not a valid PE file (missing MZ header): {dll_path}")

    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        raise ValueError(f"Not a valid PE file (missing PE signature): {dll_path}")

    machine, num_sections, _, _, _, opt_header_size, _ = struct.unpack_from(
        "<HHIIIHH", data, pe_offset + 4
    )
    architecture = _MACHINE_NAMES.get(machine, f"0x{machine:04x}")

    opt_offset = pe_offset + 24
    if opt_offset + opt_header_size > len(data) or opt_header_size < 2:
        raise ValueError(f"Truncated PE optional header: {dll_path}")

    magic = struct.unpack_from("<H", data, opt_offset)[0]
    if magic == 0x20B:  # PE32+ (64-bit)
        num_rva_offset = opt_offset + 108
        dd_offset = opt_offset + 112
    elif magic == 0x10B:  # PE32 (32-bit)
        num_rva_offset = opt_offset + 92
        dd_offset = opt_offset + 96
    else:
        raise ValueError(f"Unsupported PE optional header magic 0x{magic:04x}: {dll_path}")

    if dd_offset + 8 > opt_offset + opt_header_size:
        raise ValueError(f"PE optional header too small for export directory: {dll_path}")

    num_rva_and_sizes = struct.unpack_from("<I", data, num_rva_offset)[0]
    export_rva, export_size = (
        struct.unpack_from("<II", data, dd_offset) if num_rva_and_sizes >= 1 else (0, 0)
    )

    sections: list[tuple[int, int, int, int]] = []
    sec_table_offset = opt_offset + opt_header_size
    for idx in range(num_sections):
        sec_off = sec_table_offset + idx * 40
        if sec_off + 40 > len(data):
            raise ValueError(f"Truncated PE section table: {dll_path}")
        virtual_size, virtual_addr, raw_size, raw_ptr = struct.unpack_from(
            "<IIII", data, sec_off + 8
        )
        sections.append((virtual_addr, max(virtual_size, raw_size), raw_ptr, raw_size))

    def rva_to_offset(rva: int) -> int | None:
        for virtual_addr, span, raw_ptr, raw_size in sections:
            if virtual_addr <= rva < virtual_addr + span:
                delta = rva - virtual_addr
                if delta < raw_size and raw_ptr + delta < len(data):
                    return raw_ptr + delta
        return None

    exports: list[str] = []
    if export_rva != 0 and export_size > 0:
        exp_off = rva_to_offset(export_rva)
        if exp_off is None or exp_off + 40 > len(data):
            raise ValueError(f"Invalid export directory RVA 0x{export_rva:x}: {dll_path}")

        num_names = struct.unpack_from("<I", data, exp_off + 24)[0]
        names_rva = struct.unpack_from("<I", data, exp_off + 32)[0]
        names_off = rva_to_offset(names_rva)
        if num_names > 0 and (names_off is None or names_off + num_names * 4 > len(data)):
            raise ValueError(f"Invalid export AddressOfNames RVA 0x{names_rva:x}: {dll_path}")

        if names_off is not None:
            for idx in range(num_names):
                name_rva = struct.unpack_from("<I", data, names_off + idx * 4)[0]
                name_off = rva_to_offset(name_rva)
                if name_off is None:
                    continue
                end = data.find(b"\x00", name_off)
                if end == -1:
                    continue
                exports.append(data[name_off:end].decode("ascii", errors="replace"))

    export_set = set(exports)
    readonly_present = [sym for sym in READONLY_SYMBOLS if sym in export_set]
    missing_readonly = [sym for sym in READONLY_SYMBOLS if sym not in export_set]
    has_standalone_touch_move = any("touch_move" in sym.lower() for sym in exports)

    return PeExportReport(
        dll_path=str(dll_path),
        architecture=architecture,
        exports=exports,
        readonly_symbols_present=readonly_present,
        missing_readonly_symbols=missing_readonly,
        all_readonly_present=len(missing_readonly) == 0,
        has_standalone_touch_move=has_standalone_touch_move,
    )


def rgba_to_bgr_flipped(rgba: NDArray[np.uint8]) -> NDArray[np.uint8]:
    """Convert upside-down RGBA buffer from MuMu IPC to upright OpenCV BGR image."""
    if rgba.ndim != 3 or rgba.shape[2] != 4:
        raise ValueError(f"Expected (H, W, 4) RGBA frame, got shape {rgba.shape}")
    bgr = cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGR)
    flipped = cv2.flip(bgr, 0)
    return cast(NDArray[np.uint8], np.ascontiguousarray(flipped, dtype=np.uint8))


def is_blank_frame(frame: NDArray[np.uint8]) -> bool:
    """Return True if a frame is empty, all-zero, or completely uniform."""
    if frame.size == 0:
        return True
    min_val = int(np.min(frame))
    max_val = int(np.max(frame))
    return max_val == 0 or min_val == max_val


def compute_timing_stats(samples_ms: Sequence[float]) -> TimingStats:
    """Compute min/P50/P95/P99/max/mean timing statistics in milliseconds."""
    if not samples_ms:
        raise ValueError("samples_ms must not be empty")
    arr = np.asarray(samples_ms, dtype=np.float64)
    p50, p95, p99 = np.percentile(arr, [50.0, 95.0, 99.0], method="linear")
    return TimingStats(
        count=int(arr.size),
        min_ms=round(float(np.min(arr)), 4),
        p50_ms=round(float(p50), 4),
        p95_ms=round(float(p95), 4),
        p99_ms=round(float(p99), 4),
        max_ms=round(float(np.max(arr)), 4),
        mean_ms=round(float(np.mean(arr)), 4),
    )


def compute_orientation_maes(
    raw_rgba: NDArray[np.uint8],
    adb_bgr: NDArray[np.uint8],
) -> dict[str, float]:
    """Compute MAE between ADB reference RGB and four candidate IPC orientations/channel orders."""
    if raw_rgba.ndim != 3 or raw_rgba.shape[2] != 4:
        raise ValueError(f"Expected raw_rgba shape (H, W, 4), got {raw_rgba.shape}")
    if adb_bgr.ndim != 3 or adb_bgr.shape[2] != 3:
        raise ValueError(f"Expected adb_bgr shape (H, W, 3), got {adb_bgr.shape}")
    if raw_rgba.shape[:2] != adb_bgr.shape[:2]:
        raise ValueError(
            f"Frame shape mismatch: IPC {raw_rgba.shape[:2]} vs ADB {adb_bgr.shape[:2]}"
        )

    adb_rgb = cv2.cvtColor(adb_bgr, cv2.COLOR_BGR2RGB).astype(np.float32)
    raw_rgb = raw_rgba[:, :, :3]
    raw_bgr = raw_rgba[:, :, 2::-1]

    candidates: dict[str, NDArray[np.uint8]] = {
        "raw_rgb": raw_rgb,
        "flipped_rgb": cast(NDArray[np.uint8], cv2.flip(raw_rgb, 0)),
        "raw_bgr": raw_bgr,
        "flipped_bgr": cast(NDArray[np.uint8], cv2.flip(raw_bgr, 0)),
    }
    return {
        name: round(float(np.mean(np.abs(img.astype(np.float32) - adb_rgb))), 4)
        for name, img in candidates.items()
    }


def sanitize_slug(value: str, *, field_name: str = "scene") -> str:
    """Sanitize scene/tag strings into filesystem-safe lowercase slugs."""
    cleaned = _SLUG_RE.sub("_", value.strip().lower())
    cleaned = _MULTI_UNDERSCORE_RE.sub("_", cleaned).strip("_-")
    if not cleaned:
        raise ValueError(f"{field_name} must contain at least one alphanumeric character")
    return cleaned[:64]


def _resolve_output_path(path: Path) -> Path:
    if path.is_absolute():
        return path
    return (REPO_ROOT / path).resolve()


class MuMuReadOnlyClient:
    """Strictly read-only ctypes wrapper over MuMu 12 ``external_renderer_ipc.dll``.

    Binds ONLY ``READONLY_SYMBOLS`` (4 functions). Never binds or invokes any
    touch, key, or input-write functions.
    """

    BOUND_SYMBOLS: ClassVar[tuple[str, ...]] = READONLY_SYMBOLS

    def __init__(
        self,
        dll_path: Path,
        install_dir: Path,
        instance_index: int = 0,
        *,
        dll_loader: Callable[[str], Any] | None = None,
    ) -> None:
        self.dll_path = dll_path
        self.install_dir = install_dir
        self.instance_index = instance_index
        self._handle: int = 0
        self._display_id: int = 0
        self._connect_path_used: str = ""
        self._width: int = 0
        self._height: int = 0
        self._rgba_buffer: NDArray[np.uint8] | None = None

        loader = dll_loader if dll_loader is not None else ctypes.CDLL
        lib = loader(str(dll_path))
        self._lib = lib

        # Bind ONLY the four read-only symbols matching MaaFramework MuMuPlayerExtras.
        self._nemu_connect = lib.nemu_connect
        self._nemu_connect.argtypes = [ctypes.c_wchar_p, ctypes.c_int]
        self._nemu_connect.restype = ctypes.c_int

        self._nemu_disconnect = lib.nemu_disconnect
        self._nemu_disconnect.argtypes = [ctypes.c_int]
        self._nemu_disconnect.restype = None

        self._nemu_get_display_id = lib.nemu_get_display_id
        self._nemu_get_display_id.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        self._nemu_get_display_id.restype = ctypes.c_int

        self._nemu_capture_display = lib.nemu_capture_display
        self._nemu_capture_display.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_void_p,
        ]
        self._nemu_capture_display.restype = ctypes.c_int

        self.bound_symbols: tuple[str, ...] = self.BOUND_SYMBOLS

    @property
    def handle(self) -> int:
        return self._handle

    @property
    def display_id(self) -> int:
        return self._display_id

    @property
    def connect_path_used(self) -> str:
        return self._connect_path_used

    def _connect_candidates(self) -> list[Path]:
        candidates: list[Path] = [self.install_dir]
        # MuMu 12 v5 (nx_main) may expect either <install_dir> or <install_dir>/nx_main.
        sdk_parent = self.dll_path.parent.parent
        if sdk_parent not in candidates and sdk_parent.is_dir():
            candidates.append(sdk_parent)
        return candidates

    def connect(self, pkg: bytes = b"default", app_index: int = 0) -> int:
        """Establish a read-only IPC connection and resolve display ID."""
        if self._handle > 0:
            return self._handle

        last_rc = 0
        for candidate in self._connect_candidates():
            rc = int(self._nemu_connect(str(candidate), int(self.instance_index)))
            last_rc = rc
            if rc > 0:
                self._handle = rc
                self._connect_path_used = str(candidate)
                break

        if self._handle <= 0:
            tried = ", ".join(str(p) for p in self._connect_candidates())
            raise RuntimeError(
                f"nemu_connect failed (rc={last_rc}) for instance={self.instance_index}. "
                f"Tried paths: {tried}"
            )

        raw_display_id = int(self._nemu_get_display_id(self._handle, pkg, int(app_index)))
        self._display_id = raw_display_id if raw_display_id >= 0 else 0
        logger.info(
            "Connected MuMu IPC (handle=%d, display_id=%d, raw_display_id=%d, path=%s)",
            self._handle,
            self._display_id,
            raw_display_id,
            self._connect_path_used,
        )
        return self._handle

    def disconnect(self) -> None:
        """Close the read-only IPC handle if currently open."""
        if self._handle > 0:
            handle = self._handle
            self._handle = 0
            self._rgba_buffer = None
            self._width = 0
            self._height = 0
            self._nemu_disconnect(handle)

    def __enter__(self) -> MuMuReadOnlyClient:
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.disconnect()

    def _query_dimensions(self) -> tuple[int, int]:
        if self._handle <= 0:
            raise RuntimeError("MuMuReadOnlyClient is not connected")
        width = ctypes.c_int(0)
        height = ctypes.c_int(0)
        rc = int(
            self._nemu_capture_display(
                self._handle,
                self._display_id,
                0,
                ctypes.byref(width),
                ctypes.byref(height),
                None,
            )
        )
        if rc != 0 or width.value <= 0 or height.value <= 0:
            raise RuntimeError(
                f"nemu_capture_display dimension query failed: "
                f"rc={rc}, width={width.value}, height={height.value}"
            )
        return width.value, height.value

    def capture_raw_rgba(self) -> tuple[NDArray[np.uint8], float]:
        """Capture one raw RGBA frame (upside-down) and return ``(frame, ipc_ms)``."""
        if self._handle <= 0:
            raise RuntimeError("MuMuReadOnlyClient is not connected")

        if self._rgba_buffer is None or self._width <= 0 or self._height <= 0:
            self._width, self._height = self._query_dimensions()
            self._rgba_buffer = np.empty((self._height, self._width, 4), dtype=np.uint8)

        width = ctypes.c_int(self._width)
        height = ctypes.c_int(self._height)
        buf = self._rgba_buffer

        t0 = time.perf_counter()
        rc = int(
            self._nemu_capture_display(
                self._handle,
                self._display_id,
                int(buf.nbytes),
                ctypes.byref(width),
                ctypes.byref(height),
                ctypes.c_void_p(int(buf.ctypes.data)),
            )
        )
        ipc_ms = (time.perf_counter() - t0) * 1000.0

        # Handle dynamic resolution change cleanly by reallocating once.
        if rc != 0 or width.value != self._width or height.value != self._height:
            new_w, new_h = self._query_dimensions()
            self._width, self._height = new_w, new_h
            self._rgba_buffer = np.empty((new_h, new_w, 4), dtype=np.uint8)
            buf = self._rgba_buffer
            width = ctypes.c_int(new_w)
            height = ctypes.c_int(new_h)
            t0 = time.perf_counter()
            rc = int(
                self._nemu_capture_display(
                    self._handle,
                    self._display_id,
                    int(buf.nbytes),
                    ctypes.byref(width),
                    ctypes.byref(height),
                    ctypes.c_void_p(int(buf.ctypes.data)),
                )
            )
            ipc_ms = (time.perf_counter() - t0) * 1000.0

        if rc != 0:
            raise RuntimeError(
                f"nemu_capture_display failed: rc={rc}, width={width.value}, height={height.value}"
            )
        return buf.copy(), ipc_ms

    def capture_bgr(self) -> tuple[NDArray[np.uint8], float, float, float]:
        """Capture one upright BGR frame and return ``(bgr, ipc_ms, convert_flip_ms, total_ms)``."""
        raw_rgba, ipc_ms = self.capture_raw_rgba()
        t0 = time.perf_counter()
        bgr = rgba_to_bgr_flipped(raw_rgba)
        convert_flip_ms = (time.perf_counter() - t0) * 1000.0
        return bgr, ipc_ms, convert_flip_ms, ipc_ms + convert_flip_ms


def _adb_screencap_png(adb_path: Path, adb_addr: str, timeout_s: float = 15.0) -> bytes:
    """Capture a PNG screenshot via strictly read-only ``adb exec-out screencap -p``."""
    cmd = [str(adb_path), "-s", adb_addr, "exec-out", "screencap", "-p"]
    proc = subprocess.run(cmd, capture_output=True, check=False, timeout=timeout_s)
    if proc.returncode != 0 or not proc.stdout.startswith(b"\x89PNG"):
        # Attach ADB transport (read-only) and retry once if device was not connected yet.
        subprocess.run(
            [str(adb_path), "connect", adb_addr],
            capture_output=True,
            check=False,
            timeout=timeout_s,
        )
        proc = subprocess.run(cmd, capture_output=True, check=False, timeout=timeout_s)

    if proc.returncode != 0 or not proc.stdout.startswith(b"\x89PNG"):
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"adb exec-out screencap -p failed (rc={proc.returncode}, bytes={len(proc.stdout)}): "
            f"{stderr}"
        )
    return proc.stdout


def verify_orientation_with_adb(
    raw_rgba: NDArray[np.uint8],
    settings: LingPawSettings,
    *,
    adb_png_bytes: bytes | None = None,
) -> AdbOrientationReport:
    """Cross-verify IPC raw buffer orientation & channel order against ``adb screencap``."""
    adb_path = discover_adb_path(settings) if adb_png_bytes is None else Path("<injected>")
    png_bytes = (
        adb_png_bytes
        if adb_png_bytes is not None
        else _adb_screencap_png(adb_path, settings.mumu_adb_addr)
    )
    decoded = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if decoded is None:
        raise RuntimeError("Failed to decode PNG returned by adb screencap")
    adb_bgr = cast(NDArray[np.uint8], decoded)

    ipc_shape = [int(raw_rgba.shape[0]), int(raw_rgba.shape[1]), int(raw_rgba.shape[2])]
    adb_shape = [int(adb_bgr.shape[0]), int(adb_bgr.shape[1]), int(adb_bgr.shape[2])]

    if raw_rgba.shape[:2] != adb_bgr.shape[:2]:
        return AdbOrientationReport(
            adb_path=str(adb_path),
            adb_addr=settings.mumu_adb_addr,
            ipc_shape=ipc_shape,
            adb_shape=adb_shape,
            shape_matched=False,
            mae_by_transform={},
            best_match=None,
            verified_rgba_vertical_flip=False,
            note="IPC and ADB shapes differ (check portrait/landscape orientation).",
        )

    maes = compute_orientation_maes(raw_rgba, adb_bgr)
    best_match = min(maes, key=lambda key: maes[key])
    verified = best_match == "flipped_rgb" and maes["flipped_rgb"] < 5.0
    return AdbOrientationReport(
        adb_path=str(adb_path),
        adb_addr=settings.mumu_adb_addr,
        ipc_shape=ipc_shape,
        adb_shape=adb_shape,
        shape_matched=True,
        mae_by_transform=maes,
        best_match=best_match,
        verified_rgba_vertical_flip=verified,
        note="MAE computed against adb screencap RGB reference.",
    )


def benchmark_capture(
    settings: LingPawSettings,
    *,
    frames: int = 200,
    verify_adb: bool = True,
    expected_width: int = 1920,
    expected_height: int = 1080,
) -> BenchmarkReport:
    """Run read-only MuMu IPC capture benchmark and optional ADB orientation verification."""
    if frames <= 0:
        raise ValueError("frames must be >= 1")

    dll_path = discover_mumu_ipc_dll(settings)
    pe_report = inspect_pe_exports(dll_path)
    if not pe_report.all_readonly_present:
        raise RuntimeError(
            f"DLL {dll_path} is missing required read-only symbols: "
            f"{pe_report.missing_readonly_symbols}"
        )

    ipc_samples: list[float] = []
    convert_samples: list[float] = []
    total_samples: list[float] = []
    blank_frames = 0
    dimension_mismatches = 0
    last_raw_rgba: NDArray[np.uint8] | None = None
    observed_width = 0
    observed_height = 0

    with MuMuReadOnlyClient(
        dll_path=dll_path,
        install_dir=settings.mumu_install_dir,
        instance_index=settings.mumu_instance_index,
    ) as client:
        for _ in range(frames):
            raw_rgba, ipc_ms = client.capture_raw_rgba()
            t0 = time.perf_counter()
            bgr = rgba_to_bgr_flipped(raw_rgba)
            convert_ms = (time.perf_counter() - t0) * 1000.0
            total_ms = ipc_ms + convert_ms

            h, w = int(bgr.shape[0]), int(bgr.shape[1])
            observed_width, observed_height = w, h
            if w != expected_width or h != expected_height:
                dimension_mismatches += 1
            if is_blank_frame(bgr):
                blank_frames += 1

            ipc_samples.append(ipc_ms)
            convert_samples.append(convert_ms)
            total_samples.append(total_ms)
            last_raw_rgba = raw_rgba

        adb_report: AdbOrientationReport | None = None
        if verify_adb:
            # Capture a fresh frame right next to adb screencap to minimize animation drift.
            fresh_raw_rgba, _ = client.capture_raw_rgba()
            adb_report = verify_orientation_with_adb(fresh_raw_rgba, settings)
        elif last_raw_rgba is None:
            raise RuntimeError("No frames captured during benchmark")

        return BenchmarkReport(
            dll_path=str(dll_path),
            install_dir=str(settings.mumu_install_dir),
            connect_path_used=client.connect_path_used,
            instance_index=settings.mumu_instance_index,
            display_id=client.display_id,
            frames_requested=frames,
            frames_captured=len(total_samples),
            width=observed_width,
            height=observed_height,
            dimension_mismatches=dimension_mismatches,
            blank_frames=blank_frames,
            ipc_ms=compute_timing_stats(ipc_samples),
            convert_flip_ms=compute_timing_stats(convert_samples),
            total_ms=compute_timing_stats(total_samples),
            pe_exports=pe_report,
            adb_verification=adb_report,
            captured_at_utc=datetime.now(UTC).isoformat(),
        )


def capture_scene_sample(
    client: MuMuReadOnlyClient,
    *,
    scene: str,
    out_dir: Path,
    tag: str | None = None,
) -> tuple[Path, Path, SampleMetadata]:
    """Capture a single read-only scene PNG + JSON metadata pair into ``out_dir``."""
    safe_scene = sanitize_slug(scene, field_name="scene")
    safe_tag = sanitize_slug(tag, field_name="tag") if tag is not None and tag.strip() else None

    bgr, ipc_ms, convert_ms, total_ms = client.capture_bgr()
    now = datetime.now(UTC)
    stamp = now.strftime("%Y%m%dT%H%M%S_%fZ")
    stem = f"{stamp}_{safe_scene}" if safe_tag is None else f"{stamp}_{safe_scene}_{safe_tag}"

    out_dir.mkdir(parents=True, exist_ok=True)
    png_path = out_dir / f"{stem}.png"
    meta_path = out_dir / f"{stem}.json"

    ok, encoded = cv2.imencode(".png", bgr)
    if not ok:
        raise RuntimeError("cv2.imencode('.png', ...) failed")
    png_bytes = encoded.tobytes()
    png_path.write_bytes(png_bytes)

    metadata = SampleMetadata(
        scene=safe_scene,
        tag=safe_tag,
        is_recommended_scene=safe_scene in RECOMMENDED_SCENES,
        captured_at_utc=now.isoformat(),
        width=int(bgr.shape[1]),
        height=int(bgr.shape[0]),
        channels=int(bgr.shape[2]),
        ipc_ms=round(ipc_ms, 4),
        convert_flip_ms=round(convert_ms, 4),
        total_ms=round(total_ms, 4),
        is_blank=is_blank_frame(bgr),
        image_file=png_path.name,
        sha256=hashlib.sha256(png_bytes).hexdigest(),
        dll_path=str(client.dll_path),
        instance_index=client.instance_index,
    )
    meta_path.write_text(
        json.dumps(asdict(metadata), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return png_path, meta_path, metadata


def run_sample_loop(settings: LingPawSettings, out_dir: Path) -> int:
    """Interactive read-only scene sampling loop for M0-A dataset collection."""
    dll_path = discover_mumu_ipc_dll(settings)
    print("Recommended scene presets:")
    for idx, preset in enumerate(RECOMMENDED_SCENES, start=1):
        print(f"  {idx:2d}. {preset}")
    print("Enter preset number or custom scene name (optional: '<scene> <tag>'), or 'q' to quit.")

    captured_count = 0
    with MuMuReadOnlyClient(
        dll_path=dll_path,
        install_dir=settings.mumu_install_dir,
        instance_index=settings.mumu_instance_index,
    ) as client:
        while True:
            try:
                raw_input = input("m0a-sample> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break

            if not raw_input:
                continue
            if raw_input.lower() in {"q", "quit", "exit"}:
                break

            parts = raw_input.split(maxsplit=1)
            scene_token = parts[0]
            tag = parts[1].strip() if len(parts) > 1 else None

            if scene_token.isdigit():
                idx = int(scene_token)
                if 1 <= idx <= len(RECOMMENDED_SCENES):
                    scene_name = RECOMMENDED_SCENES[idx - 1]
                else:
                    print(f"Invalid preset index: {idx} (valid: 1..{len(RECOMMENDED_SCENES)})")
                    continue
            else:
                scene_name = scene_token

            try:
                png_path, meta_path, meta = capture_scene_sample(
                    client,
                    scene=scene_name,
                    out_dir=out_dir,
                    tag=tag,
                )
            except Exception as exc:
                print(f"Capture failed: {exc}")
                continue

            captured_count += 1
            print(
                f"[{captured_count}] Saved {png_path.name} ({meta.width}x{meta.height}, "
                f"total={meta.total_ms:.2f}ms, blank={meta.is_blank}) -> {meta_path}"
            )
    return captured_count


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lingpaw.drivers.mumu_probe",
        description="LingPaw M0-A strictly read-only MuMu 12 IPC probe and scene sampler.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    pe_parser = subparsers.add_parser(
        "inspect-pe",
        help="Inspect external_renderer_ipc.dll PE export table without loading the DLL.",
    )
    pe_parser.add_argument("--dll", type=Path, default=None, help="Override DLL path.")

    bench_parser = subparsers.add_parser(
        "benchmark",
        help="Run read-only IPC capture benchmark and optional adb screencap orientation check.",
    )
    bench_parser.add_argument("--frames", type=int, default=200, help="Frames to capture.")
    bench_parser.add_argument(
        "--verify-adb",
        action="store_true",
        help="Cross-verify orientation & channel order against adb screencap.",
    )
    bench_parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional JSON output path (relative paths resolve under repo root).",
    )

    sample_parser = subparsers.add_parser(
        "sample",
        help="Capture one read-only scene PNG + JSON metadata into captures/m0a/.",
    )
    sample_parser.add_argument(
        "--scene",
        required=True,
        help=f"Scene name (recommended: {', '.join(RECOMMENDED_SCENES)}).",
    )
    sample_parser.add_argument("--tag", default=None, help="Optional extra tag slug.")
    sample_parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Override output directory (defaults to LINGPAW_CAPTURES_DIR).",
    )

    loop_parser = subparsers.add_parser(
        "sample-loop",
        help="Interactive read-only scene sampling loop.",
    )
    loop_parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Override output directory (defaults to LINGPAW_CAPTURES_DIR).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for M0-A read-only MuMu 12 probing."""
    settings = get_settings()
    configure_logging(settings)
    args = _build_arg_parser().parse_args(argv)

    if args.command == "inspect-pe":
        dll_path = args.dll if args.dll is not None else discover_mumu_ipc_dll(settings)
        report = inspect_pe_exports(dll_path)
        print(json.dumps(asdict(report), indent=2, ensure_ascii=False))
        return 0 if report.all_readonly_present else 1

    if args.command == "benchmark":
        bench = benchmark_capture(
            settings,
            frames=args.frames,
            verify_adb=bool(args.verify_adb),
        )
        payload = json.dumps(asdict(bench), indent=2, ensure_ascii=False)
        if args.out is not None:
            out_path = _resolve_output_path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(payload + "\n", encoding="utf-8")
            logger.info("Saved benchmark report to %s", out_path)
        print(payload)
        return 0

    if args.command == "sample":
        out_dir = (
            _resolve_output_path(args.out_dir)
            if args.out_dir is not None
            else settings.resolved_captures_dir()
        )
        dll_path = discover_mumu_ipc_dll(settings)
        with MuMuReadOnlyClient(
            dll_path=dll_path,
            install_dir=settings.mumu_install_dir,
            instance_index=settings.mumu_instance_index,
        ) as client:
            png_path, meta_path, meta = capture_scene_sample(
                client,
                scene=args.scene,
                out_dir=out_dir,
                tag=args.tag,
            )
        print(
            json.dumps(
                {
                    "png_path": str(png_path),
                    "meta_path": str(meta_path),
                    "metadata": asdict(meta),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if args.command == "sample-loop":
        out_dir = (
            _resolve_output_path(args.out_dir)
            if args.out_dir is not None
            else settings.resolved_captures_dir()
        )
        run_sample_loop(settings, out_dir)
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "AdbOrientationReport",
    "BenchmarkReport",
    "MuMuReadOnlyClient",
    "PeExportReport",
    "READONLY_SYMBOLS",
    "RECOMMENDED_SCENES",
    "SampleMetadata",
    "TimingStats",
    "benchmark_capture",
    "capture_scene_sample",
    "compute_orientation_maes",
    "compute_timing_stats",
    "discover_adb_path",
    "discover_mumu_ipc_dll",
    "inspect_pe_exports",
    "is_blank_frame",
    "main",
    "rgba_to_bgr_flipped",
    "run_sample_loop",
    "sanitize_slug",
    "verify_orientation_with_adb",
]
