"""MuMu Emulator 12 IPC driver (capture + 1-based multi-touch via external_renderer_ipc.dll).

Matches MaaFramework ``MuMuPlayerExtras`` calling conventions and implements the
``EmulatorDriver`` protocol so all touch operations in runtime/probe code flow through
``IdempotentTouchGuard`` and ``SingleConsumerActionExecutor``.
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any, ClassVar, Final

import numpy as np
from numpy.typing import NDArray

from lingpaw.config import LingPawSettings
from lingpaw.drivers.mumu_probe import discover_mumu_ipc_dll, rgba_to_bgr_flipped
from lingpaw.safety.models import DriverIoError, EmulatorDriver

logger = logging.getLogger(__name__)

IPC_BOUND_SYMBOLS: Final[tuple[str, ...]] = (
    "nemu_connect",
    "nemu_disconnect",
    "nemu_get_display_id",
    "nemu_capture_display",
    "nemu_input_event_finger_touch_down",
    "nemu_input_event_finger_touch_up",
)


class MuMuIpcDriver(EmulatorDriver):
    """Dynamic ctypes driver for MuMu 12 ``external_renderer_ipc.dll``."""

    BOUND_SYMBOLS: ClassVar[tuple[str, ...]] = IPC_BOUND_SYMBOLS

    def __init__(
        self,
        dll_path: Path,
        install_dir: Path,
        instance_index: int = 0,
        *,
        post_drag_cooldown_s: float = 0.0,
        dll_loader: Callable[[str], Any] | None = None,
    ) -> None:
        if instance_index < 0:
            raise ValueError(f"instance_index must be >= 0, got {instance_index}")
        if post_drag_cooldown_s < 0.0:
            raise ValueError(f"post_drag_cooldown_s must be >= 0.0, got {post_drag_cooldown_s}")

        self.dll_path = dll_path
        self.install_dir = install_dir
        self.instance_index = instance_index
        self._post_drag_cooldown_s = float(post_drag_cooldown_s)

        self._handle: int = 0
        self._display_id: int = 0
        self._connect_path_used: str = ""
        self._width: int = 0
        self._height: int = 0
        self._rgba_buffer: NDArray[np.uint8] | None = None
        self._capture_lock = threading.Lock()
        self._contact_down_counts: dict[int, int] = {}
        self._last_drag_up_monotonic: float | None = None

        loader = dll_loader if dll_loader is not None else ctypes.CDLL
        try:
            lib = loader(str(dll_path))
        except OSError as exc:
            raise DriverIoError(f"Failed to load MuMu IPC DLL at {dll_path}: {exc}") from exc
        self._lib = lib

        try:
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

            self._nemu_finger_touch_down = lib.nemu_input_event_finger_touch_down
            self._nemu_finger_touch_down.argtypes = [
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
            ]
            self._nemu_finger_touch_down.restype = ctypes.c_int

            self._nemu_finger_touch_up = lib.nemu_input_event_finger_touch_up
            self._nemu_finger_touch_up.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
            self._nemu_finger_touch_up.restype = ctypes.c_int
        except AttributeError as exc:
            raise DriverIoError(f"MuMu IPC DLL missing required export: {exc}") from exc

        self.bound_symbols: tuple[str, ...] = self.BOUND_SYMBOLS

    @classmethod
    def from_settings(
        cls,
        settings: LingPawSettings,
        *,
        post_drag_cooldown_s: float = 0.0,
        dll_loader: Callable[[str], Any] | None = None,
    ) -> MuMuIpcDriver:
        """Build a ``MuMuIpcDriver`` by auto-discovering the IPC DLL from settings."""
        dll_path = discover_mumu_ipc_dll(settings)
        return cls(
            dll_path=dll_path,
            install_dir=settings.mumu_install_dir,
            instance_index=settings.mumu_instance_index,
            post_drag_cooldown_s=post_drag_cooldown_s,
            dll_loader=dll_loader,
        )

    @property
    def handle(self) -> int:
        return self._handle

    @property
    def display_id(self) -> int:
        return self._display_id

    @property
    def connect_path_used(self) -> str:
        return self._connect_path_used

    @property
    def is_connected(self) -> bool:
        return self._handle > 0

    @property
    def post_drag_cooldown_s(self) -> float:
        return self._post_drag_cooldown_s

    @post_drag_cooldown_s.setter
    def post_drag_cooldown_s(self, value: float) -> None:
        if value < 0.0:
            raise ValueError(f"post_drag_cooldown_s must be >= 0.0, got {value}")
        self._post_drag_cooldown_s = float(value)

    def _connect_candidates(self) -> list[Path]:
        candidates: list[Path] = [self.install_dir]
        sdk_parent = self.dll_path.parent.parent
        if sdk_parent not in candidates and sdk_parent.is_dir():
            candidates.append(sdk_parent)
        return candidates

    def connect(self, pkg: bytes = b"default", app_index: int = 0) -> int:
        """Connect to the MuMu 12 IPC endpoint and resolve display ID."""
        if self._handle > 0:
            return self._handle

        last_rc = 0
        candidates = self._connect_candidates()
        for candidate in candidates:
            try:
                rc = int(self._nemu_connect(str(candidate), int(self.instance_index)))
            except OSError as exc:
                raise DriverIoError(f"nemu_connect OS error for {candidate}: {exc}") from exc
            last_rc = rc
            if rc > 0:
                self._handle = rc
                self._connect_path_used = str(candidate)
                break

        if self._handle <= 0:
            tried = ", ".join(str(p) for p in candidates)
            raise DriverIoError(
                f"nemu_connect failed (rc={last_rc}) for instance={self.instance_index}. "
                f"Tried paths: {tried}"
            )

        try:
            raw_display_id = int(self._nemu_get_display_id(self._handle, pkg, int(app_index)))
        except OSError as exc:
            self.disconnect()
            raise DriverIoError(f"nemu_get_display_id OS error: {exc}") from exc

        self._display_id = raw_display_id if raw_display_id >= 0 else 0
        logger.info(
            "Connected MuMuIpcDriver (handle=%d, display_id=%d, raw_display_id=%d, path=%s)",
            self._handle,
            self._display_id,
            raw_display_id,
            self._connect_path_used,
        )
        return self._handle

    def disconnect(self) -> None:
        """Disconnect the MuMu IPC handle cleanly (idempotent)."""
        if self._handle > 0:
            handle = self._handle
            self._handle = 0
            with self._capture_lock:
                self._rgba_buffer = None
                self._width = 0
                self._height = 0
            self._contact_down_counts.clear()
            self._last_drag_up_monotonic = None
            try:
                self._nemu_disconnect(handle)
            except OSError as exc:
                logger.warning("nemu_disconnect raised OSError for handle=%d: %s", handle, exc)

    def __enter__(self) -> MuMuIpcDriver:
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.disconnect()

    def _ensure_connected(self) -> int:
        handle = self._handle
        if handle <= 0:
            raise DriverIoError("MuMuIpcDriver is not connected")
        return handle

    def _query_dimensions(self, handle: int) -> tuple[int, int]:
        width = ctypes.c_int(0)
        height = ctypes.c_int(0)
        try:
            rc = int(
                self._nemu_capture_display(
                    handle,
                    self._display_id,
                    0,
                    ctypes.byref(width),
                    ctypes.byref(height),
                    None,
                )
            )
        except OSError as exc:
            raise DriverIoError(f"nemu_capture_display dimension query OS error: {exc}") from exc

        if rc != 0 or width.value <= 0 or height.value <= 0:
            raise DriverIoError(
                f"nemu_capture_display dimension query failed: "
                f"rc={rc}, width={width.value}, height={height.value}"
            )
        return width.value, height.value

    def capture_bgr(self) -> tuple[NDArray[np.uint8], int, int]:
        """Capture one upright BGR frame and return ``(bgr, width, height)``."""
        handle = self._ensure_connected()
        with self._capture_lock:
            if self._rgba_buffer is None or self._width <= 0 or self._height <= 0:
                self._width, self._height = self._query_dimensions(handle)
                self._rgba_buffer = np.empty((self._height, self._width, 4), dtype=np.uint8)

            width = ctypes.c_int(self._width)
            height = ctypes.c_int(self._height)
            buf = self._rgba_buffer

            try:
                rc = int(
                    self._nemu_capture_display(
                        handle,
                        self._display_id,
                        int(buf.nbytes),
                        ctypes.byref(width),
                        ctypes.byref(height),
                        ctypes.c_void_p(int(buf.ctypes.data)),
                    )
                )
            except OSError as exc:
                raise DriverIoError(f"nemu_capture_display OS error: {exc}") from exc

            if rc != 0 or width.value != self._width or height.value != self._height:
                new_w, new_h = self._query_dimensions(handle)
                self._width, self._height = new_w, new_h
                self._rgba_buffer = np.empty((new_h, new_w, 4), dtype=np.uint8)
                buf = self._rgba_buffer
                width = ctypes.c_int(new_w)
                height = ctypes.c_int(new_h)
                try:
                    rc = int(
                        self._nemu_capture_display(
                            handle,
                            self._display_id,
                            int(buf.nbytes),
                            ctypes.byref(width),
                            ctypes.byref(height),
                            ctypes.c_void_p(int(buf.ctypes.data)),
                        )
                    )
                except OSError as exc:
                    raise DriverIoError(f"nemu_capture_display retry OS error: {exc}") from exc

            if rc != 0:
                raise DriverIoError(
                    f"nemu_capture_display failed: rc={rc}, "
                    f"width={width.value}, height={height.value}"
                )

            bgr = rgba_to_bgr_flipped(buf)
            return bgr, self._width, self._height

    def raw_touch_down(self, contact: int, x: int, y: int) -> int:
        """Send 1-based finger touch-down (or trajectory move point) and return DLL rc."""
        if contact < 1:
            raise ValueError(f"contact must be >= 1 (1-based), got {contact}")
        handle = self._ensure_connected()

        is_new_contact = contact not in self._contact_down_counts
        if (
            is_new_contact
            and self._post_drag_cooldown_s > 0.0
            and self._last_drag_up_monotonic is not None
        ):
            remaining = self._post_drag_cooldown_s - (
                time.monotonic() - self._last_drag_up_monotonic
            )
            if remaining > 0.0:
                time.sleep(remaining)

        try:
            rc = int(
                self._nemu_finger_touch_down(
                    handle,
                    self._display_id,
                    int(contact),
                    int(x),
                    int(y),
                )
            )
        except OSError as exc:
            raise DriverIoError(
                f"nemu_input_event_finger_touch_down OS error (contact={contact}): {exc}"
            ) from exc

        if rc == 0:
            self._contact_down_counts[contact] = self._contact_down_counts.get(contact, 0) + 1
        return rc

    def raw_touch_up(self, contact: int) -> int:
        """Release 1-based finger contact immediately (never delayed by cooldown) and return rc."""
        if contact < 1:
            raise ValueError(f"contact must be >= 1 (1-based), got {contact}")
        handle = self._ensure_connected()

        try:
            rc = int(self._nemu_finger_touch_up(handle, self._display_id, int(contact)))
        except OSError as exc:
            raise DriverIoError(
                f"nemu_input_event_finger_touch_up OS error (contact={contact}): {exc}"
            ) from exc

        down_count = self._contact_down_counts.pop(contact, 0)
        if down_count > 1:
            self._last_drag_up_monotonic = time.monotonic()
        return rc


__all__ = ["IPC_BOUND_SYMBOLS", "MuMuIpcDriver"]
