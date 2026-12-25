"""Aspect-preserving 0..1000 canvas (unpadded default, optional square letterbox)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any, Literal

import cv2
import numpy as np
from numpy.typing import NDArray

from .capture import encode_bgr_to_jpeg

DEFAULT_CANVAS_SIZE: Literal[1000, 1280] = 1280
DEAD_ZONE_BGR: tuple[int, int, int] = (24, 24, 24)
_DEAD_ZONE_TEXT = "OUTSIDE TARGET WINDOW - DO NOT CLICK"
_DEAD_ZONE_TEXT_BGR: tuple[int, int, int] = (150, 150, 150)
_GRID_MAJOR_BGR: tuple[int, int, int] = (0, 235, 255)
_GRID_MINOR_BGR: tuple[int, int, int] = (120, 190, 190)
_LABEL_OUTLINE_BGR: tuple[int, int, int] = (16, 16, 16)
_GRID_ALPHA = 0.28


@dataclass(frozen=True, slots=True)
class LetterboxLayout:
    """Geometry mapping between source frame pixels and top-left square canvas content."""

    canvas_size: int
    frame_width: int
    frame_height: int
    content_width: int
    content_height: int
    scale: float
    padded_to_square: bool = False


class LetterboxCanvas:
    """Render frames aspect-preservingly while keeping content 0..1000 coords."""

    def __init__(
        self,
        canvas_size: Literal[1000, 1280] = DEFAULT_CANVAS_SIZE,
        *,
        pad_to_square: bool = False,
    ) -> None:
        if type(canvas_size) is not int or canvas_size not in (1000, 1280):
            raise ValueError(f"canvas_size must be 1000 or 1280, got {canvas_size!r}")
        self._canvas_size: Literal[1000, 1280] = canvas_size
        self._pad_to_square: bool = bool(pad_to_square)

    @property
    def canvas_size(self) -> Literal[1000, 1280]:
        return self._canvas_size

    @property
    def pad_to_square(self) -> bool:
        return self._pad_to_square

    def compute_layout(self, frame_width: int, frame_height: int) -> LetterboxLayout:
        """Compute rounded aspect-preserving content dimensions without float truncation."""
        if frame_width <= 0 or frame_height <= 0:
            raise ValueError(
                f"frame dimensions must be positive, got ({frame_width}, {frame_height})"
            )
        max_dim = max(frame_width, frame_height)
        content_w = min(
            self._canvas_size,
            max(1, round(frame_width * self._canvas_size / max_dim)),
        )
        content_h = min(
            self._canvas_size,
            max(1, round(frame_height * self._canvas_size / max_dim)),
        )
        scale = self._canvas_size / float(max_dim)
        return LetterboxLayout(
            canvas_size=self._canvas_size,
            frame_width=frame_width,
            frame_height=frame_height,
            content_width=content_w,
            content_height=content_h,
            scale=scale,
            padded_to_square=self._pad_to_square,
        )

    def render(
        self,
        frame_bgr: NDArray[np.uint8],
        *,
        grid: bool = True,
    ) -> tuple[NDArray[np.uint8], LetterboxLayout]:
        """Render resized frame (unpadded by default or top-left on square dead-zone canvas)."""
        frame_h, frame_w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
        layout = self.compute_layout(frame_w, frame_h)

        resized = np.asarray(
            cv2.resize(
                frame_bgr,
                (layout.content_width, layout.content_height),
                interpolation=cv2.INTER_AREA,
            ),
            dtype=np.uint8,
        )
        if self._pad_to_square:
            canvas: NDArray[np.uint8] = np.full(
                (self._canvas_size, self._canvas_size, 3),
                DEAD_ZONE_BGR,
                dtype=np.uint8,
            )
            content = canvas[0 : layout.content_height, 0 : layout.content_width]
            content[:, :] = resized
            if grid:
                self._draw_content_grid(content, layout)
                self._draw_dead_zone_hint(canvas, layout)
            return canvas, layout

        canvas_unpadded: NDArray[np.uint8] = resized.copy()
        if grid:
            self._draw_content_grid(canvas_unpadded, layout)
        return canvas_unpadded, layout

    def _draw_content_grid(self, content: NDArray[np.uint8], layout: LetterboxLayout) -> None:
        cw = layout.content_width
        ch = layout.content_height
        overlay = content.copy()
        max_x = max(0, cw - 1)
        max_y = max(0, ch - 1)

        for step in range(50, 1000, 50):
            gx = round(step * max_x / 1000)
            gy = round(step * max_y / 1000)
            color = _GRID_MAJOR_BGR if step % 100 == 0 else _GRID_MINOR_BGR
            cv2.line(overlay, (gx, 0), (gx, max_y), color, 1)
            cv2.line(overlay, (0, gy), (max_x, gy), color, 1)

        blended = np.asarray(
            cv2.addWeighted(overlay, _GRID_ALPHA, content, 1.0 - _GRID_ALPHA, 0.0),
            dtype=np.uint8,
        )
        content[:, :] = blended

        font = cv2.FONT_HERSHEY_SIMPLEX
        font_scale = 0.36
        top_y = min(14, max(10, ch - 2))
        bottom_y = max(14, ch - 6)

        for step in range(100, 1000, 100):
            gx = round(step * max_x / 1000)
            gy = round(step * max_y / 1000)
            label = str(step)
            tx = max(2, min(max(2, cw - 26), gx - 10))
            _put_outlined_text(content, label, (tx, top_y), font, font_scale)
            if ch >= 40:
                _put_outlined_text(content, label, (tx, bottom_y), font, font_scale)
            left_y = max(14, min(ch - 4, gy + 4))
            _put_outlined_text(content, label, (4, left_y), font, font_scale)

    def _draw_dead_zone_hint(self, canvas: NDArray[np.uint8], layout: LetterboxLayout) -> None:
        bottom_dead_h = self._canvas_size - layout.content_height
        right_dead_w = self._canvas_size - layout.content_width
        font = cv2.FONT_HERSHEY_SIMPLEX

        if bottom_dead_h >= 40:
            dead_view = canvas[layout.content_height : self._canvas_size, 0 : self._canvas_size]
            _put_centered_text(dead_view, _DEAD_ZONE_TEXT, font, 0.55, _DEAD_ZONE_TEXT_BGR)
        elif right_dead_w >= 240:
            dead_view = canvas[0 : self._canvas_size, layout.content_width : self._canvas_size]
            _put_centered_text(dead_view, _DEAD_ZONE_TEXT, font, 0.5, _DEAD_ZONE_TEXT_BGR)

    def encode_actor_jpeg(
        self,
        frame_bgr: NDArray[np.uint8],
        *,
        grid: bool = True,
        quality: int = 82,
    ) -> tuple[str, LetterboxLayout]:
        """Render letterbox canvas and return base64 ASCII JPEG alongside its layout."""
        canvas, layout = self.render(frame_bgr, grid=grid)
        raw = encode_bgr_to_jpeg(canvas, quality=quality)
        b64 = base64.b64encode(raw).decode("ascii") if raw else ""
        return b64, layout

    @staticmethod
    def validate_norm_xy(nx: Any, ny: Any) -> tuple[int, int] | None:
        """Accept strictly plain ints within [0, 1000] without clamping or bool coercion."""
        if type(nx) is not int or type(ny) is not int:
            return None
        if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
            return None
        return (nx, ny)

    @staticmethod
    def norm_to_frame_px(nx: int, ny: int, frame_w: int, frame_h: int) -> tuple[int, int]:
        """Map 0..1000 content coords to frame pixels matching compute_roi_mae rounding."""
        return (
            max(0, min(frame_w - 1, round(nx * max(0, frame_w - 1) / 1000))),
            max(0, min(frame_h - 1, round(ny * max(0, frame_h - 1) / 1000))),
        )

    @staticmethod
    def norm_to_client_physical_xy(
        nx: int,
        ny: int,
        client_rect: tuple[int, int, int, int],
    ) -> tuple[int, int]:
        """Map 0..1000 content coords strictly inside [left, right - 1] x [top, bottom - 1]."""
        left, top, right, bottom = client_rect
        width = max(1, right - left)
        height = max(1, bottom - top)
        return (
            left + round(nx * (width - 1) / 1000),
            top + round(ny * (height - 1) / 1000),
        )


def _put_outlined_text(
    img: NDArray[np.uint8],
    text: str,
    origin: tuple[int, int],
    font: int,
    font_scale: float,
) -> None:
    cv2.putText(img, text, origin, font, font_scale, _LABEL_OUTLINE_BGR, 2, cv2.LINE_AA)
    cv2.putText(img, text, origin, font, font_scale, _GRID_MAJOR_BGR, 1, cv2.LINE_AA)


def _put_centered_text(
    region: NDArray[np.uint8],
    text: str,
    font: int,
    base_scale: float,
    color_bgr: tuple[int, int, int],
) -> None:
    region_h, region_w = int(region.shape[0]), int(region.shape[1])
    (tw, th), _ = cv2.getTextSize(text, font, base_scale, 1)
    max_tw = max(1, region_w - 16)
    scale = base_scale if tw <= max_tw else max(0.25, base_scale * max_tw / max(1, tw))
    (tw, th), _ = cv2.getTextSize(text, font, scale, 1)
    tx = max(4, (region_w - tw) // 2)
    ty = max(th + 2, (region_h + th) // 2)
    cv2.putText(region, text, (tx, ty), font, scale, color_bgr, 1, cv2.LINE_AA)


def encode_clean_highres_jpeg(
    frame_bgr: NDArray[np.uint8],
    *,
    max_width: int = 1408,
    quality: int = 85,
) -> str:
    """Encode a clean aspect-preserved high-res frame (no padding or grid) to base64 JPEG."""
    if frame_bgr.size == 0:
        return ""
    height, width = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
    if max_width > 0 and width > max_width:
        target_h = max(1, round(height * max_width / width))
        resized = np.asarray(
            cv2.resize(frame_bgr, (max_width, target_h), interpolation=cv2.INTER_AREA),
            dtype=np.uint8,
        )
    else:
        resized = frame_bgr
    raw = encode_bgr_to_jpeg(resized, quality=quality)
    return base64.b64encode(raw).decode("ascii") if raw else ""


__all__ = [
    "DEAD_ZONE_BGR",
    "DEFAULT_CANVAS_SIZE",
    "LetterboxCanvas",
    "LetterboxLayout",
    "encode_clean_highres_jpeg",
]
