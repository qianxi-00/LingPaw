"""General-purpose Windows desktop visual-PTC live agent runner.

Connects `CoreSafetyRuntime` (`StopSignal` + `NativeInputGuard` + `TaskScopeGrant`
+ `PhysicalInputLease`), `DesktopWindowCapturer` (DPI V2 `PrintWindow` + occlusion
check), `RestrictedPTCRunner` (AST sandbox), and a multimodal VLM endpoint to
observe and operate any user-authorized Windows desktop window via natural-language
goals — with zero application-specific hardcoding.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import ctypes
import ctypes.wintypes as wt
import json
import re
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import cv2
import httpx
import numpy as np
from numpy.typing import NDArray

from lingpaw.cartridges.windows_desktop.capture import (
    DesktopWindowCapturer,
    Win32CaptureBackend,
    compute_roi_mae,
    norm_to_physical_xy,
)
from lingpaw.cartridges.windows_desktop.models import CaptureFrame
from lingpaw.cartridges.windows_desktop.pointer_fallback import Win32SendInputDriver
from lingpaw.config import LingPawSettings
from lingpaw.core.ptc.interpreter import RestrictedPTCRunner
from lingpaw.core.ptc.models import PTCQuotaConfig, StopAbortedError, ToolDescriptor
from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime
from lingpaw.logging_redaction import configure_logging

PAYMENT_HARD_STOP_PATTERN = re.compile(
    r"(微信支付|支付宝|立即支付|确认付款|付款密码|支付确认|扫码支付|确认支付)",
    re.IGNORECASE,
)

_SYSTEM_PROMPT = (
    "You are LingPaw, a careful Windows desktop visual agent operating inside a single "
    "authorized window.\n"
    "You receive a screenshot of the target window's client area (with optional 0..1000 "
    "50-step coordinate grid ticks on top/bottom/left where top-left is (0,0) and "
    "bottom-right is (1000,1000)), the user's goal, and recent step history.\n\n"
    "Return STRICT JSON ONLY (no markdown fences) with this exact schema:\n"
    "{\n"
    '  "screen_summary": "short factual description of what is currently visible",\n'
    '  "sensitive_or_payment": false,\n'
    '  "goal_completed": false,\n'
    '  "wait_ms": 0,\n'
    '  "thought": "concise, logical next step reasoning",\n'
    '  "self_check": "verify action legality, exact rules/constraints, no duplicate or '
    'unintended clicks, and confirm each [x, y] against the 50-step grid ticks BEFORE '
    'writing ptc",\n'
    '  "ptc": "optional restricted Python script using ctx.pointer_click(x, y) and '
    'ctx.wait_ms(ms)"\n'
    "}\n\n"
    "RULES:\n"
    "1. SAFETY FIRST:\n"
    "   - If an ACTIVE real-money checkout / WeChat Pay / Alipay / payment password / QR "
    'payment dialog is open, set "sensitive_or_payment": true and "ptc": "".\n'
    "   - If a dismissible promotional/ad popup (e.g. limited-time offer / VIP promo) "
    "appears with a visible close button (X / 关闭 / 取消), NEVER click any buy/price "
    "button — ONLY click the close button (X) to dismiss it and continue.\n"
    "   - NEVER click store/shop/top-up/VIP/recharge/payment icons.\n"
    "2. If you must wait for an animation, matchmaking, or another actor's turn, set "
    '"ptc": "" and "wait_ms": 1500..2500.\n'
    "3. PTC ALLOWED SYNTAX ONLY:\n"
    "   - ctx.pointer_click(x, y)  # integers x, y in 0..1000 relative to the screenshot\n"
    "   - ctx.wait_ms(ms)          # integer 50..2000 pause between clicks\n"
    "   - ctx.roi_changed(x, y)    # returns True if pixels around (x, y) ALREADY changed\n"
    "                              # compared to the start of this step (e.g. smart UI\n"
    "                              # auto-selected/lifted a peer item after click #1!)\n"
    '   - result = {"action": "..."}\n'
    "   - NO imports, NO def/class/try/while/comprehensions, NO subscript assignment.\n"
    "   - SMART-UI MULTI-SELECT RULE: Many apps auto-select companion items when you click\n"
    "     the first item (clicking an already-selected item toggles it OFF!). When clicking\n"
    "     a 2nd/3rd item before Submit, guard it with:\n"
    "       ctx.pointer_click(x1, y1)\n"
    "       ctx.wait_ms(120)\n"
    "       if not ctx.roi_changed(x2, y2):\n"
    "           ctx.pointer_click(x2, y2)\n"
    "           ctx.wait_ms(120)\n"
    "       ctx.pointer_click(submit_x, submit_y)\n"
    "   - Read the 50-step grid ticks carefully so EVERY click lands dead-center on its "
    "target element!\n"
    '4. Keep "ptc" concise (1 to 6 clicks per turn). Never repeat an identical failed click '
    "sequence; verify state changes first.\n"
)


@dataclass(frozen=True, slots=True)
class MatchedWindow:
    hwnd: int
    title: str
    class_name: str
    pid: int


def find_visible_window(title_query: str) -> MatchedWindow | None:
    """Find first visible top-level window matching `title_query` (exact then substring)."""
    if sys.platform != "win32":
        raise RuntimeError("Desktop live runner requires Windows")
    user32: Any = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD

    exact: list[MatchedWindow] = []
    partial: list[MatchedWindow] = []
    needle = title_query.strip().lower()

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        tbuf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, tbuf, 256)
        title = tbuf.value.strip()
        if not title:
            return True
        lower = title.lower()
        if lower == needle or needle in lower:
            cbuf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cbuf, 256)
            pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            item = MatchedWindow(
                hwnd=int(hwnd), title=title, class_name=cbuf.value, pid=int(pid.value)
            )
            if lower == needle:
                exact.append(item)
            else:
                partial.append(item)
        return True

    enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(_enum_cb)
    user32.EnumWindows(enum_proc, 0)
    if exact:
        return exact[0]
    if partial:
        return partial[0]
    return None


def focus_hwnd_soft(hwnd: int) -> None:
    """Bring target window to top/foreground using standard user-mode Win32 APIs."""
    user32: Any = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = wt.BOOL
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL
    user32.SetWindowPos.argtypes = [
        wt.HWND,
        wt.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    user32.SetWindowPos.restype = wt.BOOL
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)
    flags = 0x0001 | 0x0002 | 0x0040  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
    user32.SetWindowPos(hwnd, wt.HWND(-1), 0, 0, 0, 0, flags)  # HWND_TOPMOST
    user32.SetWindowPos(hwnd, wt.HWND(-2), 0, 0, 0, 0, flags)  # HWND_NOTOPMOST
    user32.SetForegroundWindow(hwnd)


def draw_norm_grid(frame_bgr: NDArray[np.uint8]) -> NDArray[np.uint8]:
    """Overlay a fine 0..1000 50-step coordinate grid for precise visual grounding."""
    canvas = frame_bgr.copy()
    h, w = canvas.shape[:2]
    overlay = canvas.copy()
    for step in range(50, 1000, 50):
        x = round(step * (w - 1) / 1000)
        y = round(step * (h - 1) / 1000)
        color = (0, 255, 255) if step % 100 == 0 else (200, 200, 0)
        cv2.line(overlay, (x, 0), (x, h - 1), color, 1, cv2.LINE_AA)
        cv2.line(overlay, (0, y), (w - 1, y), color, 1, cv2.LINE_AA)
    cv2.addWeighted(overlay, 0.30, canvas, 0.70, 0.0, canvas)
    for step in range(50, 1000, 50):
        x = round(step * (w - 1) / 1000)
        y = round(step * (h - 1) / 1000)
        if step % 100 == 0:
            for ty in (16, h - 6):
                cv2.putText(
                    canvas,
                    str(step),
                    (max(2, x - 14), ty),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.45,
                    (0, 0, 0),
                    3,
                    cv2.LINE_AA,
                )
                cv2.putText(
                    canvas,
                    str(step),
                    (max(2, x - 14), ty),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.45,
                    (0, 255, 255),
                    1,
                    cv2.LINE_AA,
                )
            cv2.putText(
                canvas,
                str(step),
                (4, max(16, y + 4)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.45,
                (0, 0, 0),
                3,
                cv2.LINE_AA,
            )
            cv2.putText(
                canvas,
                str(step),
                (4, max(16, y + 4)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.45,
                (0, 255, 255),
                1,
                cv2.LINE_AA,
            )
        else:
            cv2.putText(
                canvas,
                str(step),
                (max(2, x - 10), h - 6),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.36,
                (0, 0, 0),
                2,
                cv2.LINE_AA,
            )
            cv2.putText(
                canvas,
                str(step),
                (max(2, x - 10), h - 6),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.36,
                (255, 255, 180),
                1,
                cv2.LINE_AA,
            )
    return canvas


def annotate_clicks(
    frame_bgr: NDArray[np.uint8], clicks: list[tuple[int, int]]
) -> NDArray[np.uint8]:
    """Draw numbered red crosshairs for post-hoc visual verification."""
    canvas = frame_bgr.copy()
    h, w = canvas.shape[:2]
    for idx, (nx, ny) in enumerate(clicks, start=1):
        px = round(max(0, min(1000, nx)) * (w - 1) / 1000)
        py = round(max(0, min(1000, ny)) * (h - 1) / 1000)
        cv2.circle(canvas, (px, py), 14, (0, 0, 255), 2, cv2.LINE_AA)
        cv2.drawMarker(canvas, (px, py), (0, 255, 255), cv2.MARKER_CROSS, 20, 2)
        cv2.putText(
            canvas,
            f"#{idx}({nx},{ny})",
            (min(w - 110, px + 14), max(20, py - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (0, 0, 0),
            3,
            cv2.LINE_AA,
        )
        cv2.putText(
            canvas,
            f"#{idx}({nx},{ny})",
            (min(w - 110, px + 14), max(20, py - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (0, 255, 255),
            1,
            cv2.LINE_AA,
        )
    return canvas


def draw_pixel_grid(frame_bgr: NDArray[np.uint8]) -> NDArray[np.uint8]:
    """Overlay an exact image-pixel 100px/50px grid matching native pixel coordinates."""
    canvas = frame_bgr.copy()
    h, w = canvas.shape[:2]
    overlay = canvas.copy()
    for x in range(50, w, 50):
        color = (0, 255, 255) if x % 100 == 0 else (200, 200, 0)
        cv2.line(overlay, (x, 0), (x, h - 1), color, 1, cv2.LINE_AA)
    for y in range(50, h, 50):
        color = (0, 255, 255) if y % 100 == 0 else (200, 200, 0)
        cv2.line(overlay, (0, y), (w - 1, y), color, 1, cv2.LINE_AA)
    cv2.addWeighted(overlay, 0.28, canvas, 0.72, 0.0, canvas)
    for x in range(100, w, 100):
        for ty in (16, h - 6):
            cv2.putText(
                canvas, str(x), (max(2, x - 16), ty), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 3
            )
            cv2.putText(
                canvas,
                str(x),
                (max(2, x - 16), ty),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.45,
                (0, 255, 255),
                1,
            )
    for y in range(100, h, 100):
        cv2.putText(
            canvas, str(y), (4, max(16, y + 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 3
        )
        cv2.putText(
            canvas, str(y), (4, max(16, y + 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1
        )
    return canvas


def encode_vlm_jpeg(
    frame_bgr: NDArray[np.uint8],
    *,
    max_width: int = 1280,
    grid: bool = True,
    coord_mode: str = "norm",
) -> tuple[str, int, int]:
    """Resize and base64-encode a BGR frame, returning (b64, encoded_w, encoded_h)."""
    work = frame_bgr
    h, w = work.shape[:2]
    if w > max_width:
        scale = max_width / float(w)
        resized = cv2.resize(
            work, (max_width, int(round(h * scale))), interpolation=cv2.INTER_AREA
        )
        work = cast(NDArray[np.uint8], resized)
    enc_h, enc_w = work.shape[:2]
    if grid:
        work = draw_pixel_grid(work) if coord_mode == "pixel" else draw_norm_grid(work)
    ok, buf = cv2.imencode(".jpg", work, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
    if not ok:
        raise RuntimeError("Failed to encode JPEG frame")
    return base64.b64encode(buf.tobytes()).decode("ascii"), enc_w, enc_h


def parse_json_reply(raw: str) -> dict[str, Any]:
    """Extract a JSON object from model output, tolerating optional code fences."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"Model reply did not contain JSON object: {raw[:200]}")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("Model JSON reply must be an object")
    return parsed


def _execute_step_ptc(
    *,
    ptc_src: str,
    matched: MatchedWindow,
    frame: CaptureFrame,
    capturer: DesktopWindowCapturer,
    core_runtime: CoreSafetyRuntime,
    grant_id: str,
    driver: Win32SendInputDriver,
    dry_run: bool,
    click_gap_ms: int,
    coord_mode: str = "norm",
    encoded_size: tuple[int, int] = (1000, 1000),
) -> tuple[list[tuple[int, int]], str, str | None]:
    """Run one VLM-generated PTC script through RestrictedPTCRunner + PhysicalInputLease."""
    step_clicks: list[tuple[int, int]] = []
    stop_signal = core_runtime.stop_signal
    enc_w, enc_h = encoded_size

    def _to_norm(nx: int, ny: int) -> tuple[int, int]:
        if not isinstance(nx, int) or not isinstance(ny, int):
            raise ValueError("coordinates must be integers")
        if coord_mode == "pixel":
            cx = max(0, min(1000, round(nx * 1000 / max(1, enc_w - 1))))
            cy = max(0, min(1000, round(ny * 1000 / max(1, enc_h - 1))))
            return cx, cy
        return max(0, min(1000, nx)), max(0, min(1000, ny))

    def _do_click(nx: int, ny: int) -> dict[str, Any]:
        cx, cy = _to_norm(nx, ny)
        step_clicks.append((cx, cy))
        if dry_run:
            return {"ok": True, "dry_run": True, "norm_xy": [cx, cy]}
        if stop_signal.is_stopped:
            raise InterruptedError("stopped")
        if not capturer.validate_geometry_epoch(matched.hwnd, frame.geometry):
            raise RuntimeError("window_moved_epoch_changed")
        if capturer.is_norm_point_occluded(matched.hwnd, (cx, cy), frame.geometry.client_rect):
            raise RuntimeError("target_occluded")
        px, py = norm_to_physical_xy((cx, cy), frame.geometry.client_rect)
        driver.click(px, py)
        if click_gap_ms > 0 and not stop_signal.is_stopped:
            time.sleep(click_gap_ms / 1000.0)
        return {"ok": True, "norm_xy": [cx, cy], "phys_xy": [px, py]}

    def _do_wait(ms: int) -> dict[str, Any]:
        clamped = max(0, min(2000, int(ms)))
        if not dry_run and clamped > 0 and not stop_signal.is_stopped:
            time.sleep(clamped / 1000.0)
        return {"ok": True, "waited_ms": clamped}

    def _do_roi_changed(nx: int, ny: int, threshold: float = 6.0) -> bool:
        """Check whether pixels around (nx, ny) changed relative to this step's baseline frame."""
        cx, cy = _to_norm(nx, ny)
        if dry_run or frame.frame_bgr is None:
            return False
        fresh = capturer.capture(matched.hwnd)
        if fresh.frame_bgr is None:
            return False
        mae = compute_roi_mae(frame.frame_bgr, fresh.frame_bgr, (cx, cy), half_size_px=24)
        return mae is not None and mae >= float(threshold)

    toolbox = {
        "pointer_click": ToolDescriptor(
            name="pointer_click",
            handler=_do_click,
            effect_class="idempotent_nav",
        ),
        "wait_ms": ToolDescriptor(
            name="wait_ms",
            handler=_do_wait,
            effect_class="read_only",
        ),
        "roi_changed": ToolDescriptor(
            name="roi_changed",
            handler=_do_roi_changed,
            effect_class="read_only",
        ),
    }

    def _pre_dispatch_guard(
        descriptor: ToolDescriptor,
        _args: tuple[Any, ...],
        _kwargs: dict[str, Any],
    ) -> bool:
        if stop_signal.is_stopped:
            return False
        if descriptor.effect_class == "read_only":
            return True
        return bool(core_runtime.grant_manager.validate(grant_id, window_title=matched.title))

    def _lease_factory() -> contextlib.AbstractContextManager[Any]:
        if dry_run:
            return contextlib.nullcontext()
        return core_runtime.physical_input(grant_id, matched.title)

    runner = RestrictedPTCRunner(
        toolbox,
        stop_signal=stop_signal,
        pre_dispatch_guard=_pre_dispatch_guard,
        physical_lease_factory=_lease_factory,
        quota=PTCQuotaConfig(max_write_calls=6, max_wall_time_s=8.0),
    )
    try:
        ptc_res = runner.run(ptc_src)
    except StopAbortedError as exc:
        return step_clicks, "stopped", str(exc)
    return step_clicks, ("ok" if ptc_res.ok else "error"), ptc_res.aborted_reason


async def run_live_desktop_session(
    *,
    window_query: str,
    goal: str,
    max_steps: int = 20,
    dry_run: bool = False,
    grid: bool = True,
    step_delay_s: float = 0.8,
    click_gap_ms: int = 180,
    hold_ms: int = 55,
    model_override: str | None = None,
    reasoning_effort: str | None = None,
    coord_mode: str = "norm",
    save_dir: Path | None = None,
) -> dict[str, Any]:
    """Run a bounded, safety-guarded visual-PTC desktop session against one allowlisted window."""
    settings = LingPawSettings()
    configure_logging(settings)
    api_key = settings.llm_api_key.get_secret_value() if settings.llm_api_key is not None else ""
    if not api_key:
        raise RuntimeError("LLM_API_KEY is required in .env")
    model_name = (model_override or settings.fast_model).strip()
    endpoint = settings.llm_base_url.rstrip("/") + "/chat/completions"

    matched = find_visible_window(window_query)
    if matched is None:
        raise RuntimeError(f"No visible window matching {window_query!r}")

    core_runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=35.0)
    stop_signal = core_runtime.stop_signal
    backend = Win32CaptureBackend()
    capturer = DesktopWindowCapturer(backend)
    driver = Win32SendInputDriver(
        hold_ms=hold_ms,
        on_synthetic_cursor_move=lambda x, y: core_runtime.strict_guard.update_cursor_anchor(
            (x, y)
        ),
    )

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    artifact_dir = save_dir or (Path("F:/ProGram/LingPaw/captures/live_desktop") / run_id)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    trace_path = artifact_dir / "trace.jsonl"

    history: deque[str] = deque(maxlen=8)
    steps_completed = 0
    total_clicks = 0
    stop_reason: str | None = None

    await core_runtime.start()
    try:
        grant = core_runtime.authorize(
            "window_allowlist",
            f"live:{matched.title}",
            allowed_windows=(matched.title,),
        )
        focus_hwnd_soft(matched.hwnd)
        await asyncio.sleep(0.25)

        async with httpx.AsyncClient(timeout=30.0) as client:
            for step_idx in range(1, max_steps + 1):
                if stop_signal.is_stopped:
                    stop_reason = stop_signal.last_reason or "stopped"
                    break
                core_runtime.record_heartbeat()

                frame = capturer.capture(matched.hwnd)
                if frame.frame_bgr is None or frame.error:
                    stop_reason = f"capture_failed:{frame.error}"
                    break
                if frame.geometry.is_elevated:
                    core_runtime.trigger_emergency_stop("uac_or_elevated_window")
                    stop_reason = "uac_or_elevated_window"
                    break

                b64, enc_w, enc_h = encode_vlm_jpeg(
                    frame.frame_bgr, grid=grid, coord_mode=coord_mode
                )
                hist_text = "\n".join(history) if history else "(none yet)"
                coord_hint = (
                    f"COORDINATES: Image size is {enc_w}x{enc_h} pixels. Pass EXACT PIXEL "
                    f"coordinates x in 0..{enc_w - 1}, y in 0..{enc_h - 1} to "
                    "ctx.pointer_click(x, y) matching the yellow pixel grid labels."
                    if coord_mode == "pixel"
                    else "COORDINATES: Pass normalized 0..1000 coordinates matching the grid."
                )
                sys_prompt = (
                    _SYSTEM_PROMPT.replace(
                        "0..1000", f"pixel (x in 0..{enc_w - 1}, y in 0..{enc_h - 1})"
                    )
                    if coord_mode == "pixel"
                    else _SYSTEM_PROMPT
                )
                user_prompt = (
                    f"Window: {matched.title}\n"
                    f"Step: {step_idx}/{max_steps}\n"
                    f"{coord_hint}\n"
                    f"Goal: {goal}\n"
                    f"Recent steps:\n{hist_text}\n"
                    "Decide the next best action and return strict JSON."
                )

                t_llm = time.perf_counter()
                req_body: dict[str, Any] = {
                    "model": model_name,
                    "temperature": 0.0,
                    "max_tokens": 1000,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_prompt},
                                {
                                    "type": "image_url",
                                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                                },
                            ],
                        },
                    ],
                }
                if reasoning_effort and reasoning_effort != "auto":
                    req_body["reasoning_effort"] = reasoning_effort
                resp = await client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=req_body,
                )
                llm_ms = round((time.perf_counter() - t_llm) * 1000.0, 1)
                core_runtime.record_heartbeat()
                if resp.status_code != 200:
                    stop_reason = f"vlm_http_{resp.status_code}"
                    break
                if stop_signal.is_stopped:
                    stop_reason = stop_signal.last_reason or "stopped_during_vlm"
                    break

                raw_content = str(resp.json()["choices"][0]["message"]["content"])
                plan = parse_json_reply(raw_content)
                summary = str(plan.get("screen_summary", "")).strip()
                thought = str(plan.get("thought", "")).strip()
                ptc_src = str(plan.get("ptc", "")).strip()
                wait_ms = max(0, min(5000, int(plan.get("wait_ms", 0) or 0)))
                sensitive = bool(plan.get("sensitive_or_payment", False))
                goal_completed = bool(plan.get("goal_completed", False))

                if sensitive or PAYMENT_HARD_STOP_PATTERN.search(summary):
                    core_runtime.trigger_emergency_stop("payment_or_sensitive_screen")
                    stop_reason = "payment_or_sensitive_screen"
                    hs_rec = {
                        "step": step_idx,
                        "llm_ms": llm_ms,
                        "summary": summary,
                        "thought": thought,
                        "sensitive": sensitive,
                        "hard_stop": True,
                    }
                    print(json.dumps(hs_rec, ensure_ascii=False), flush=True)
                    out_hs = artifact_dir / f"step_{step_idx:02d}_hardstop.jpg"
                    cv2.imwrite(str(out_hs), frame.frame_bgr)
                    break

                step_clicks: list[tuple[int, int]] = []
                ptc_status = "noop"
                ptc_error: str | None = None

                if ptc_src:
                    step_clicks, ptc_status, ptc_error = await asyncio.to_thread(
                        _execute_step_ptc,
                        ptc_src=ptc_src,
                        matched=matched,
                        frame=frame,
                        capturer=capturer,
                        core_runtime=core_runtime,
                        grant_id=grant.grant_id,
                        driver=driver,
                        dry_run=dry_run,
                        click_gap_ms=click_gap_ms,
                        coord_mode=coord_mode,
                        encoded_size=(enc_w, enc_h),
                    )
                    total_clicks += len(step_clicks)

                annotated = (
                    annotate_clicks(frame.frame_bgr, step_clicks)
                    if step_clicks
                    else frame.frame_bgr
                )
                cv2.imwrite(
                    str(artifact_dir / f"step_{step_idx:02d}.jpg"),
                    annotated,
                    [int(cv2.IMWRITE_JPEG_QUALITY), 85],
                )

                record = {
                    "step": step_idx,
                    "llm_ms": llm_ms,
                    "capture_path": frame.capture_path,
                    "summary": summary,
                    "thought": thought,
                    "clicks": step_clicks,
                    "ptc_status": ptc_status,
                    "ptc_error": ptc_error,
                    "wait_ms": wait_ms,
                    "goal_completed": goal_completed,
                    "stopped": stop_signal.is_stopped,
                }
                with trace_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                print(json.dumps(record, ensure_ascii=False), flush=True)

                err_suffix = f" err={ptc_error}" if ptc_error else ""
                history.append(
                    f"step {step_idx}: screen={summary[:90]} | clicks={step_clicks} "
                    f"| status={ptc_status}{err_suffix}"
                )
                steps_completed = step_idx

                if goal_completed:
                    stop_reason = "goal_completed"
                    break
                if stop_signal.is_stopped:
                    stop_reason = stop_signal.last_reason or "stopped_after_step"
                    break
                sleep_s = max(step_delay_s, wait_ms / 1000.0)
                end_t = time.monotonic() + sleep_s
                while time.monotonic() < end_t:
                    if stop_signal.is_stopped:
                        stop_reason = stop_signal.last_reason or "stopped_during_wait"
                        break
                    await asyncio.sleep(0.05)
                if stop_reason:
                    break
    finally:
        await core_runtime.stop()

    return {
        "ok": stop_reason in (None, "goal_completed"),
        "window": matched.title,
        "hwnd": matched.hwnd,
        "dry_run": dry_run,
        "steps_completed": steps_completed,
        "total_clicks": total_clicks,
        "stop_reason": stop_reason or "max_steps_reached",
        "artifacts_dir": str(artifact_dir),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="LingPaw general Windows desktop visual-PTC live runner"
    )
    parser.add_argument("--window", required=True, help="Target window title or substring")
    parser.add_argument("--goal", required=True, help="Natural-language task goal")
    parser.add_argument("--max-steps", type=int, default=20, help="Max observe-plan-act steps")
    parser.add_argument("--dry-run", action="store_true", help="Plan without clicking")
    parser.add_argument("--no-grid", action="store_true", help="Disable 0..1000 grid overlay")
    parser.add_argument("--step-delay", type=float, default=0.8, help="Seconds between steps")
    parser.add_argument("--click-gap-ms", type=int, default=180, help="Gap between clicks (ms)")
    parser.add_argument("--hold-ms", type=int, default=55, help="Mouse press hold duration (ms)")
    parser.add_argument("--model", default=None, help="Override multimodal model name")
    parser.add_argument(
        "--reasoning-effort",
        default="none",
        help="Optional reasoning_effort (auto|none|low|medium)",
    )
    parser.add_argument(
        "--coord-mode",
        choices=("norm", "pixel"),
        default="norm",
        help="Coordinate system for VLM clicks (norm=0..1000, pixel=0..WxH)",
    )
    args = parser.parse_args(argv)

    summary = asyncio.run(
        run_live_desktop_session(
            window_query=args.window,
            goal=args.goal,
            max_steps=args.max_steps,
            dry_run=args.dry_run,
            grid=not args.no_grid,
            step_delay_s=args.step_delay,
            click_gap_ms=args.click_gap_ms,
            hold_ms=args.hold_ms,
            model_override=args.model,
            reasoning_effort=args.reasoning_effort,
            coord_mode=args.coord_mode,
        )
    )
    print("SUMMARY:", json.dumps(summary, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
