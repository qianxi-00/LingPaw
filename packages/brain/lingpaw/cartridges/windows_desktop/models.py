"""Shared data models for the Windows Desktop cartridge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field

from lingpaw.cartridges.base import EffectClass
from lingpaw.safety.models import VerifyStatus

ClientRect = tuple[int, int, int, int]
NormPoint = tuple[int, int]
NormBox = tuple[int, int, int, int]
CapturePath = Literal["print_window", "screen_crop", "failed"]


class WindowGeometry(BaseModel):
    """Physical screen geometry and privilege state for a target Win32 window."""

    model_config = ConfigDict(frozen=True)

    hwnd: int
    title: str = ""
    class_name: str = ""
    client_rect: ClientRect = (0, 0, 0, 0)
    window_rect: ClientRect = (0, 0, 0, 0)
    is_elevated: bool = False
    is_secure_desktop: bool = False
    dpi: int = 96
    per_monitor_v2: bool = True

    @property
    def client_width(self) -> int:
        return max(0, self.client_rect[2] - self.client_rect[0])

    @property
    def client_height(self) -> int:
        return max(0, self.client_rect[3] - self.client_rect[1])


class UiaControl(BaseModel):
    """Sanitized interactive UIA ControlView snapshot normalized 0..1000 against ClientRect."""

    model_config = ConfigDict(frozen=True)

    aid: str
    name: str
    role: str
    norm_xy: NormPoint
    norm_box: NormBox
    patterns: tuple[str, ...] = ()
    is_password: bool = False
    value: str = ""

    def to_primitive_dict(self) -> dict[str, Any]:
        """Serialize strictly to bounded JSON primitives for PTC/LLM boundaries."""
        return {
            "aid": self.aid,
            "name": self.name,
            "role": self.role,
            "norm_xy": [self.norm_xy[0], self.norm_xy[1]],
            "norm_box": [
                self.norm_box[0],
                self.norm_box[1],
                self.norm_box[2],
                self.norm_box[3],
            ],
            "patterns": list(self.patterns),
            "is_password": self.is_password,
        }


class UiaQueryResult(BaseModel):
    """Result of a UIA tree scan from the killable worker subprocess."""

    model_config = ConfigDict(frozen=True)

    hwnd: int
    controls: tuple[UiaControl, ...] = ()
    degraded_visual_only: bool = False
    error: str = ""
    elapsed_ms: float = Field(default=0.0, ge=0.0)
    per_monitor_v2: bool = True
    from_degraded_cache: bool = False
    worker_restarted: bool = False


class UiaActionResult(BaseModel):
    """Result of a single UIA invoke/set_value/get_text command."""

    model_config = ConfigDict(frozen=True)

    ok: bool
    action: str
    aid: str = ""
    error: str = ""
    degraded_visual_only: bool = False
    value: str = ""
    elapsed_ms: float = Field(default=0.0, ge=0.0)


@dataclass(frozen=True, slots=True)
class CaptureFrame:
    """Single window capture output with geometry epoch and occlusion status."""

    hwnd: int
    frame_bgr: NDArray[np.uint8] | None
    jpeg_bytes: bytes
    geometry: WindowGeometry
    capture_path: CapturePath
    epoch_id: int
    captured_at_mono: float
    occluded: bool = False
    epoch_invalidated: bool = False
    error: str = ""


@dataclass(frozen=True, slots=True)
class DesktopActionOutcome:
    """Verified outcome of a Windows Desktop cartridge action."""

    status: VerifyStatus
    tool_name: str
    effect_class: EffectClass
    used_pointer_fallback: bool = False
    fallback_attempts: int = 0
    prefer_pointer_cached: bool = False
    roi_mae: float | None = None
    uia_changed: bool = False
    code: str = ""
    message: str = ""
    data: Any = None

    def to_log_dict(self) -> dict[str, Any]:
        """Serialize to a pure-primitive action log entry for verify_and_summarize."""
        return {
            "status": self.status.value,
            "tool_name": self.tool_name,
            "effect_class": self.effect_class,
            "used_pointer_fallback": self.used_pointer_fallback,
            "fallback_attempts": self.fallback_attempts,
            "prefer_pointer_cached": self.prefer_pointer_cached,
            "roi_mae": round(self.roi_mae, 2) if self.roi_mae is not None else None,
            "uia_changed": self.uia_changed,
            "code": self.code,
            "message": self.message,
        }


__all__ = [
    "CaptureFrame",
    "CapturePath",
    "ClientRect",
    "DesktopActionOutcome",
    "NormBox",
    "NormPoint",
    "UiaActionResult",
    "UiaControl",
    "UiaQueryResult",
    "WindowGeometry",
]
