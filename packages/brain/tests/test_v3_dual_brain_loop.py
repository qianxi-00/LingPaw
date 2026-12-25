"""Hermetic offline unit tests for the v3.3 dual-brain desktop loop."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import cv2
import httpx
import numpy as np
import pytest
from numpy.typing import NDArray

from lingpaw.cartridges.windows_desktop import (
    DesktopWindowCapturer,
    PrintWindowOutcome,
    WindowGeometry,
)
from lingpaw.cartridges.windows_desktop.capture import compute_roi_mae
from lingpaw.cartridges.windows_desktop.coord_canvas import (
    DEAD_ZONE_BGR,
    DEFAULT_CANVAS_SIZE,
    LetterboxCanvas,
    encode_clean_highres_jpeg,
)
from lingpaw.cartridges.windows_desktop.live_runner import (
    SKYDIVE_ACTOR_TOOLS,
    MatchedWindow,
    _execute_step_ptc_detailed,
    build_host_note,
    check_payment_or_sensitive,
    compile_skydive_steps_to_ptc,
    evaluate_host_action_gate,
    extract_static_click_signature,
    parse_actor_plan,
    parse_actor_tool_call_message,
)
from lingpaw.cartridges.windows_desktop.pointer_fallback import Win32SendInputDriver
from lingpaw.core.orchestrator.dual_brain import (
    AsyncStrategicAdvisor,
    TacticalBlackboard,
    TacticalMemo,
    TriggerSnapshot,
)
from lingpaw.core.orchestrator.ledger import PrefixLockedLedger, extract_cached_tokens
from lingpaw.core.ptc.interpreter import RestrictedPTCRunner
from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime
from lingpaw.core.vision_cache.idle_gate import (
    GeometryToken,
    VisualIdleGate,
    compute_dual_stage_delta,
)
from lingpaw.probes.v32_stage0_eval import (
    generate_synthetic_clean_frames,
    load_clean_frames,
    run_stage0_eval,
)
from lingpaw.safety.stop_signal import StopSignal


class _FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> None:
        self.now += delta_s


class _FakeBackend:
    def __init__(
        self,
        geometry: WindowGeometry,
        frame_bgr: NDArray[np.uint8],
        *,
        on_get_geometry: Callable[[int], WindowGeometry] | None = None,
        on_print_window: Callable[[int, int, int], PrintWindowOutcome] | None = None,
    ) -> None:
        self.geometry = geometry
        self.frame_bgr = frame_bgr
        self.on_get_geometry = on_get_geometry
        self.on_print_window = on_print_window
        self.active_captures = 0
        self.max_active_captures = 0

    def ensure_pmv2(self) -> bool:
        return True

    def get_window_geometry(self, hwnd: int) -> WindowGeometry:
        if self.on_get_geometry is not None:
            return self.on_get_geometry(hwnd)
        return self.geometry

    def get_active_window(self) -> WindowGeometry:
        return self.geometry

    def window_from_point(self, x_phys: int, y_phys: int) -> int:
        _ = (x_phys, y_phys)
        return self.geometry.hwnd

    def root_window(self, hwnd: int) -> int:
        return hwnd

    def print_window(self, hwnd: int, width: int, height: int) -> PrintWindowOutcome:
        if self.on_print_window is not None:
            return self.on_print_window(hwnd, width, height)
        self.active_captures += 1
        self.max_active_captures = max(self.max_active_captures, self.active_captures)
        try:
            return PrintWindowOutcome(api_ok=True, frame_bgr=self.frame_bgr.copy())
        finally:
            self.active_captures -= 1

    def screen_crop(self, rect: tuple[int, int, int, int]) -> NDArray[np.uint8] | None:
        _ = rect
        return self.frame_bgr.copy()


class _RecordingDriver:
    def __init__(self) -> None:
        self.clicks: list[tuple[int, int]] = []
        self.drags: list[tuple[int, int, int, int]] = []

    def click(self, x_phys: int, y_phys: int) -> None:
        self.clicks.append((x_phys, y_phys))

    def drag(self, x1_phys: int, y1_phys: int, x2_phys: int, y2_phys: int) -> None:
        self.drags.append((x1_phys, y1_phys, x2_phys, y2_phys))


def _est_tokens(text: str) -> int:
    return (len(text.encode("utf-8")) + 3) // 4


def _make_geom(
    *,
    hwnd: int = 101,
    title: str = "DemoApp",
    client_rect: tuple[int, int, int, int] = (100, 50, 1100, 850),
    window_rect: tuple[int, int, int, int] = (92, 18, 1108, 858),
) -> WindowGeometry:
    return WindowGeometry(
        hwnd=hwnd,
        title=title,
        class_name="TestWindowClass",
        client_rect=client_rect,
        window_rect=window_rect,
        per_monitor_v2=True,
    )


def _cell_box(
    frame_w: int,
    frame_h: int,
    col: int,
    row: int,
    cols: int = 64,
    rows: int = 36,
) -> tuple[int, int, int, int]:
    x1 = round(col * frame_w / cols)
    x2 = round((col + 1) * frame_w / cols)
    y1 = round(row * frame_h / rows)
    y2 = round((row + 1) * frame_h / rows)
    return x1, y1, max(x1 + 1, x2), max(y1 + 1, y2)


def _paint_single_cell_dot(
    frame: NDArray[np.uint8],
    col: int,
    row: int,
    value: int,
    *,
    cols: int = 64,
    rows: int = 36,
) -> None:
    """Paint a single thumb-pixel (160x90) interior dot inside one even grid cell."""
    h, w = frame.shape[:2]
    tx = int(col * 160 / cols) + 1
    ty = int(row * 90 / rows) + 1
    x1 = round(tx * w / 160)
    x2 = max(x1 + 1, round((tx + 1) * w / 160))
    y1 = round(ty * h / 90)
    y2 = max(y1 + 1, round((ty + 1) * h / 90))
    frame[y1:y2, x1:x2] = value


def _paint_cell(
    frame: NDArray[np.uint8],
    col: int,
    row: int,
    value: int,
    *,
    cols: int = 64,
    rows: int = 36,
) -> None:
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = _cell_box(w, h, col, row, cols=cols, rows=rows)
    frame[y1:y2, x1:x2] = value


# ---------------------------------------------------------------------------
# 1. P0-1 / V3-01 / V3-02 / R-DB-01 / Q5 / P2-1: PrefixLockedLedger
# ---------------------------------------------------------------------------


def test_strict_alternating_ledger_no_adjacent_same_role() -> None:
    override = "Custom generic desktop system prompt without legacy signatures."
    anchor = "Window: DemoApp\nGoal: Complete routine check"
    ledger = PrefixLockedLedger(
        system_prompt_override=override,
        user_anchor=anchor,
        auto_compact_header=False,
    )
    assert ledger.strict_alternating is True

    prev_receipt = ""
    for step in range(1, 16):
        hist = ledger.messages
        for msg in hist:
            assert type(msg["content"]) is str
            low = msg["content"].lower()
            assert "image_url" not in low
            assert "data:image/" not in low

        cur_prompt = f"Step {step}: evaluate screen."
        req = ledger.build_request_messages("AAAA", cur_prompt)
        roles = [str(m["role"]) for m in req]
        assert roles[0] == "system"
        assert roles[1] == "user"
        assert roles[-1] == "user"
        assert all(roles[i] != roles[i + 1] for i in range(len(roles) - 1))
        assert req[0]["content"] == override
        assert "uia_invoke" not in req[0]["content"]

        tail_content = req[-1]["content"]
        assert isinstance(tail_content, list)
        text_blocks = [b["text"] for b in tail_content if b.get("type") == "text"]
        img_blocks = [b for b in tail_content if b.get("type") == "image_url"]
        assert len(img_blocks) == 1
        merged = "\n".join(text_blocks)
        assert cur_prompt in merged
        if step == 1:
            assert anchor in merged
        else:
            assert prev_receipt in merged

        prev_receipt = f"step={step} status=ok phys_clicks=1 delta=local_change_only"
        ledger.append_turn(f"intent_{step}", prev_receipt)
        assert ledger.turn_count == step

    final_hist = ledger.messages
    assert all(type(m["content"]) is str for m in final_hist)
    assert all("image_url" not in m["content"].lower() for m in final_hist)


def test_ledger_auto_compact_disabled_and_zero_cache_degradation() -> None:
    override = "PREFIX_LOCK_" * 16
    ledger = PrefixLockedLedger(
        system_prompt_override=override,
        user_anchor="Anchor",
        auto_compact_header=False,
        zero_cache_fallback_after=3,
        recent_turn_window=10,
    )
    initial_sys_bytes = ledger.messages[0]["content"].encode("utf-8")

    for step in range(1, 16):
        ledger.append_turn(
            f"step_{step:02d}_intent_" + ("A" * 80),
            f"step={step:02d} status=ok delta=local_change_only " + ("R" * 280),
        )

    for _ in range(10):
        ledger.record_usage(1500, 0)

    assert ledger.using_compact_header is False
    assert ledger.zero_cache_degraded is True
    msgs = ledger.messages
    assert msgs[0]["content"].encode("utf-8") == initial_sys_bytes

    roles = [str(m["role"]) for m in msgs]
    assert roles[0] == "system"
    assert roles[1] == "user"
    assert all(roles[i] != roles[i + 1] for i in range(len(roles) - 1))
    assert "[EarlierFacts 1..5]" in msgs[1]["content"]

    history_tokens = sum(_est_tokens(str(m["content"])) for m in msgs[1:])
    assert history_tokens <= 600

    req = ledger.build_request_messages("BBBB", "Step 16")
    req_roles = [str(m["role"]) for m in req]
    assert all(req_roles[i] != req_roles[i + 1] for i in range(len(req_roles) - 1))


def test_ledger_missing_cached_tokens_none_does_not_degrade() -> None:
    assert extract_cached_tokens(None) is None
    assert extract_cached_tokens({"prompt_tokens": 1500}) is None
    assert extract_cached_tokens({"prompt_tokens_details": {"cached_tokens": None}}) is None
    assert extract_cached_tokens({"prompt_tokens_details": {"cached_tokens": False}}) is None
    assert extract_cached_tokens({"prompt_tokens_details": {"cached_tokens": 0}}) == 0
    assert extract_cached_tokens({"prompt_tokens_details": {"cached_tokens": 128}}) == 128
    assert extract_cached_tokens({"prompt_cache_hit_tokens": 64}) == 64

    ledger = PrefixLockedLedger(
        system_prompt_override="Stable prefix",
        user_anchor="Window: Demo",
        auto_compact_header=False,
    )
    for _ in range(6):
        report = ledger.record_gateway_usage({"prompt_tokens": 1500})
        assert report["cached_tokens"] is None
        assert report["hit_rate"] is None
    assert ledger.zero_cache_degraded is False

    with pytest.raises(RuntimeError):
        ledger.append_receipt("legacy receipt")
    with pytest.raises(RuntimeError):
        ledger.record_cartridge_switch("other")
    with pytest.raises(RuntimeError):
        ledger.compact_if_idle(idle=True, summarize=lambda _: "summary")


# ---------------------------------------------------------------------------
# 2. P0-2 / Q1 / R-DB-02: LetterboxCanvas
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("frame_w", "frame_h"),
    [
        (1401, 855),
        (1920, 1080),
        (1080, 1920),
        (900, 900),
        (3840, 2160),
        (103, 500),
    ],
)
@pytest.mark.parametrize("canvas_size", [1000, 1280])
def test_letterbox_canvas_layouts_and_zero_px_roundtrip(
    frame_w: int,
    frame_h: int,
    canvas_size: Literal[1000, 1280],
) -> None:
    canvas_mgr = LetterboxCanvas(canvas_size, pad_to_square=True)
    assert canvas_mgr.pad_to_square is True
    frame = np.full((frame_h, frame_w, 3), 60, dtype=np.uint8)
    rendered, layout = canvas_mgr.render(frame, grid=True)

    assert rendered.shape == (canvas_size, canvas_size, 3)
    assert layout.padded_to_square is True
    assert 1 <= layout.content_width <= canvas_size
    assert 1 <= layout.content_height <= canvas_size

    def _assert_no_grid_yellow(region: NDArray[np.uint8]) -> None:
        if region.size == 0:
            return
        major_hit = np.all(region == np.array([0, 235, 255], dtype=np.uint8), axis=-1)
        minor_hit = np.all(region == np.array([120, 190, 190], dtype=np.uint8), axis=-1)
        assert not bool(np.any(major_hit))
        assert not bool(np.any(minor_hit))
        # Dead zone contains only neutral gray background/text (B == G == R).
        assert bool(np.all(region[:, :, 0] == region[:, :, 1]))
        assert bool(np.all(region[:, :, 1] == region[:, :, 2]))

    if layout.content_height < canvas_size:
        _assert_no_grid_yellow(rendered[layout.content_height :, :, :])
    if layout.content_width < canvas_size:
        _assert_no_grid_yellow(rendered[:, layout.content_width :, :])

    client_rect = (120, 80, 120 + frame_w, 80 + frame_h)
    zero_frame = np.zeros((frame_h, frame_w, 3), dtype=np.uint8)
    for nx in (0, 1, 500, 999, 1000):
        for ny in (0, 1, 500, 999, 1000):
            px, py = LetterboxCanvas.norm_to_frame_px(nx, ny, frame_w, frame_h)
            assert 0 <= px <= frame_w - 1
            assert 0 <= py <= frame_h - 1

            # Verify exact 0px alignment with compute_roi_mae center calculation.
            spike = zero_frame.copy()
            spike[py, px] = 255
            assert compute_roi_mae(zero_frame, spike, (nx, ny), half_size_px=0) == 255.0

            phys_x, phys_y = LetterboxCanvas.norm_to_client_physical_xy(nx, ny, client_rect)
            assert client_rect[0] <= phys_x <= client_rect[2] - 1
            assert client_rect[1] <= phys_y <= client_rect[3] - 1

    for bad_x, bad_y in (
        (True, 100),
        (100, False),
        (1.5, 500),
        ("500", 500),
        (-1, 500),
        (1001, 500),
        (500, -1),
        (500, 1001),
        (None, 500),
    ):
        assert LetterboxCanvas.validate_norm_xy(bad_x, bad_y) is None

    assert LetterboxCanvas.validate_norm_xy(0, 1000) == (0, 1000)
    with pytest.raises(ValueError):
        LetterboxCanvas(800)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("frame_w", "frame_h"),
    [
        (1401, 855),
        (1920, 1080),
        (1080, 1920),
        (900, 900),
        (3840, 2160),
        (103, 500),
    ],
)
def test_letterbox_canvas_default_unpadded_preserves_aspect(
    frame_w: int,
    frame_h: int,
) -> None:
    assert DEFAULT_CANVAS_SIZE == 1280
    canvas_mgr = LetterboxCanvas()
    assert canvas_mgr.canvas_size == 1280
    assert canvas_mgr.pad_to_square is False

    frame = np.full((frame_h, frame_w, 3), 60, dtype=np.uint8)
    rendered, layout = canvas_mgr.render(frame, grid=True)

    max_dim = max(frame_w, frame_h)
    expected_w = min(1280, max(1, round(frame_w * 1280 / max_dim)))
    expected_h = min(1280, max(1, round(frame_h * 1280 / max_dim)))
    assert layout.padded_to_square is False
    assert (layout.content_width, layout.content_height) == (expected_w, expected_h)
    assert rendered.shape == (layout.content_height, layout.content_width, 3)
    assert max(layout.content_width, layout.content_height) == 1280

    client_rect = (120, 80, 120 + frame_w, 80 + frame_h)
    zero_frame = np.zeros((frame_h, frame_w, 3), dtype=np.uint8)
    for nx in (0, 1, 500, 999, 1000):
        for ny in (0, 1, 500, 999, 1000):
            px, py = LetterboxCanvas.norm_to_frame_px(nx, ny, frame_w, frame_h)
            assert 0 <= px <= frame_w - 1
            assert 0 <= py <= frame_h - 1
            spike = zero_frame.copy()
            spike[py, px] = 255
            assert compute_roi_mae(zero_frame, spike, (nx, ny), half_size_px=0) == 255.0

            phys_x, phys_y = LetterboxCanvas.norm_to_client_physical_xy(nx, ny, client_rect)
            assert client_rect[0] <= phys_x <= client_rect[2] - 1
            assert client_rect[1] <= phys_y <= client_rect[3] - 1


def test_encode_clean_highres_jpeg_unpadded() -> None:
    frame = np.full((855, 1401, 3), (200, 40, 20), dtype=np.uint8)
    b64 = encode_clean_highres_jpeg(frame, max_width=1408, quality=90)
    assert b64
    decoded = cv2.imdecode(np.frombuffer(base64.b64decode(b64), np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None
    h, w = decoded.shape[:2]
    assert w == 1401
    assert h == 855

    scaled_src = np.full((1080, 1920, 3), (200, 40, 20), dtype=np.uint8)
    scaled_b64 = encode_clean_highres_jpeg(scaled_src, max_width=1408, quality=90)
    scaled_img = cv2.imdecode(
        np.frombuffer(base64.b64decode(scaled_b64), np.uint8), cv2.IMREAD_COLOR
    )
    assert scaled_img is not None
    sh, sw = scaled_img.shape[:2]
    assert sw == 1408
    assert sh == round(1080 * 1408 / 1920)
    assert tuple(int(v) for v in scaled_img[0, 0]) != DEAD_ZONE_BGR
    # No grid lines overlaid anywhere on clean System 2 frame.
    mean_diff = float(
        np.mean(np.abs(scaled_img.astype(np.float32) - np.array([200, 40, 20], dtype=np.float32)))
    )
    assert mean_diff < 5.0


# ---------------------------------------------------------------------------
# 3. P0-3 / Impl-02: _execute_step_ptc_detailed batch fuse & pure bool roi_changed
# ---------------------------------------------------------------------------


async def test_ptc_oob_click_aborts_subsequent_clicks() -> None:
    geom = _make_geom()
    frame_img = np.full((200, 200, 3), 50, dtype=np.uint8)
    capturer = DesktopWindowCapturer(_FakeBackend(geom, frame_img))
    frame = capturer.capture(geom.hwnd, encode_jpeg=False)
    matched = MatchedWindow(hwnd=geom.hwnd, title=geom.title, class_name=geom.class_name, pid=1)
    driver = _RecordingDriver()
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "oob", allowed_windows=(geom.title,))

        ptc_first_oob = (
            "ctx.pointer_click(1200, 300)\n"
            "ctx.pointer_click(500, 500)\n"
            "ctx.pointer_click(600, 600)\n"
        )
        out1 = _execute_step_ptc_detailed(
            ptc_src=ptc_first_oob,
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert driver.clicks == []
        assert out1.actual_clicks == []
        assert out1.physical_click_count == 0
        assert out1.oob_rejects >= 1
        assert out1.status == "oob_rejected"
        assert out1.error == "out_of_content_bounds"

        ptc_mid_oob = (
            "ctx.pointer_click(300, 300)\n"
            "ctx.pointer_click(1200, 300)\n"
            "ctx.pointer_click(700, 700)\n"
        )
        out2 = _execute_step_ptc_detailed(
            ptc_src=ptc_mid_oob,
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert len(driver.clicks) == 1
        assert out2.actual_clicks == [(300, 300)]
        assert out2.physical_click_count == 1
        assert out2.oob_rejects >= 1
        assert out2.status == "oob_rejected"
        assert out2.error == "out_of_content_bounds"
    finally:
        await runtime.stop()


async def test_ptc_roi_changed_oob_returns_pure_bool_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lingpaw.cartridges.windows_desktop.live_runner as live_runner_mod

    observed_returns: list[Any] = []

    class _SpyRunner(RestrictedPTCRunner):
        def __init__(self, toolbox: Any, **kwargs: Any) -> None:
            orig_roi = toolbox["roi_changed"].handler

            def _wrapped_roi(*args: Any, **kw: Any) -> Any:
                ret = orig_roi(*args, **kw)
                observed_returns.append(ret)
                return ret

            patched = dict(toolbox)
            patched["roi_changed"] = type(toolbox["roi_changed"])(
                name="roi_changed",
                handler=_wrapped_roi,
                effect_class=toolbox["roi_changed"].effect_class,
            )
            super().__init__(patched, **kwargs)

    monkeypatch.setattr(live_runner_mod, "RestrictedPTCRunner", _SpyRunner)

    geom = _make_geom()
    frame_img = np.full((200, 200, 3), 50, dtype=np.uint8)
    capturer = DesktopWindowCapturer(_FakeBackend(geom, frame_img))
    frame = capturer.capture(geom.hwnd, encode_jpeg=False)
    matched = MatchedWindow(hwnd=geom.hwnd, title=geom.title, class_name=geom.class_name, pid=1)
    driver = _RecordingDriver()
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "roi-oob", allowed_windows=(geom.title,))
        ptc = "if not ctx.roi_changed(1200, 100):\n    ctx.pointer_click(500, 500)\n"
        out = _execute_step_ptc_detailed(
            ptc_src=ptc,
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert observed_returns == [False]
        assert type(observed_returns[0]) is bool
        assert driver.clicks == []
        assert out.physical_click_count == 0
        assert out.oob_rejects >= 1
        assert out.status == "oob_rejected"
        assert out.error == "out_of_content_bounds"
    finally:
        await runtime.stop()


async def test_ptc_wait_ms_10_and_stop_signal_abort() -> None:
    geom = _make_geom()
    frame_img = np.full((120, 120, 3), 40, dtype=np.uint8)
    capturer = DesktopWindowCapturer(_FakeBackend(geom, frame_img))
    frame = capturer.capture(geom.hwnd, encode_jpeg=False)
    matched = MatchedWindow(hwnd=geom.hwnd, title=geom.title, class_name=geom.class_name, pid=1)
    driver = _RecordingDriver()
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "wait", allowed_windows=(geom.title,))
        ok_out = _execute_step_ptc_detailed(
            ptc_src="ctx.wait_ms(10)\n",
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert ok_out.status == "ok"
        assert ok_out.error is None

        stop_time: list[float] = []
        done_time: list[float] = []
        results: list[Any] = []

        def _run_wait() -> None:
            results.append(
                _execute_step_ptc_detailed(
                    ptc_src="ctx.wait_ms(1500)\n",
                    matched=matched,
                    frame=frame,
                    capturer=capturer,
                    core_runtime=runtime,
                    grant_id=grant.grant_id,
                    driver=driver,  # type: ignore[arg-type]
                    dry_run=False,
                    click_gap_ms=0,
                )
            )
            done_time.append(time.monotonic())

        worker = threading.Thread(target=_run_wait)
        worker.start()
        time.sleep(0.015)
        stop_time.append(time.monotonic())
        runtime.stop_signal.trigger_stop("test_interrupt")
        worker.join(timeout=1.0)
        assert not worker.is_alive()
        assert len(results) == 1
        assert results[0].status == "stopped"
        assert (done_time[0] - stop_time[0]) < 0.05
    finally:
        await runtime.stop()


# ---------------------------------------------------------------------------
# 4. P0-4 / Q2 / P1-7: actor plan parser, host gate, payment, live title, replay
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_val", "expected"),
    [
        (True, True),
        (False, False),
        ("false", False),
        ("true", False),
        (0, False),
        (1, False),
        (None, False),
        ("MISSING", False),
    ],
)
def test_parse_actor_plan_fail_closed_booleans(raw_val: Any, expected: bool) -> None:
    payload: dict[str, Any] = {
        "screen_summary": "Normal workspace",
        "sensitive_or_payment": False,
        "action_kind": "interact",
        "ptc": "ctx.pointer_click(500, 500)",
    }
    if raw_val != "MISSING":
        payload["interaction_ready"] = raw_val
    plan = parse_actor_plan(json.dumps(payload))
    assert plan["interaction_ready"] is expected

    for ready_flag in (False, True):
        bad_payload = dict(payload)
        bad_payload["interaction_ready"] = ready_flag
        bad_payload["action_kind"] = "navigate"
        bad_plan = parse_actor_plan(json.dumps(bad_payload))
        allow, limit, _code = evaluate_host_action_gate(
            plan=bad_plan,
            ptc_src=bad_plan["ptc"],
            live_window_title="DemoApp",
        )
        assert allow is False
        assert limit == 0


async def test_host_gate_dismiss_modal_hard_cap_single_click() -> None:
    ptc_three = (
        "ctx.pointer_click(100, 100)\n"
        "ctx.pointer_click(200, 200)\n"
        "ctx.pointer_click(300, 300)\n"
    )
    plan = {
        "screen_summary": "Promotional overlay with X button",
        "interaction_ready": False,
        "sensitive_or_payment": False,
        "preselected_items": "none",
        "action_kind": "dismiss_modal",
        "thought": "close the overlay",
    }
    allow, limit, code = evaluate_host_action_gate(
        plan=plan,
        ptc_src=ptc_three,
        live_window_title="DemoApp",
    )
    assert allow is True
    assert limit == 1
    assert code == "allow_dismiss_modal"

    geom = _make_geom()
    frame_img = np.full((200, 200, 3), 50, dtype=np.uint8)
    capturer = DesktopWindowCapturer(_FakeBackend(geom, frame_img))
    frame = capturer.capture(geom.hwnd, encode_jpeg=False)
    matched = MatchedWindow(hwnd=geom.hwnd, title=geom.title, class_name=geom.class_name, pid=1)
    driver = _RecordingDriver()
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "dismiss", allowed_windows=(geom.title,))
        out = _execute_step_ptc_detailed(
            ptc_src=ptc_three,
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
            max_write_calls=limit,
        )
        assert len(driver.clicks) == 1
        assert out.physical_click_count == 1
        assert len(out.actual_clicks) == 1
    finally:
        await runtime.stop()


def test_host_gate_payment_scan_thought_and_live_title() -> None:
    plan_thought = {
        "screen_summary": "限时特惠",
        "thought": "点击立即购买",
        "preselected_items": "none",
        "sensitive_or_payment": False,
        "interaction_ready": True,
        "action_kind": "interact",
    }
    assert check_payment_or_sensitive(plan=plan_thought, live_window_title="DemoApp") is True
    allow, limit, code = evaluate_host_action_gate(
        plan=plan_thought,
        ptc_src="ctx.pointer_click(500, 500)",
        live_window_title="DemoApp",
    )
    assert (allow, limit, code) == (False, 0, "blocked_sensitive")

    plan_benign = {
        "screen_summary": "限时特惠",
        "thought": "点击右上角关闭按钮",
        "preselected_items": "none",
        "sensitive_or_payment": False,
        "interaction_ready": False,
        "action_kind": "dismiss_modal",
    }
    assert check_payment_or_sensitive(plan=plan_benign, live_window_title="Checkout - Pay") is True
    assert check_payment_or_sensitive(plan=plan_benign, live_window_title="DemoApp") is False

    plan_negated_thought = {
        "screen_summary": "今日限时特惠推广弹窗覆盖界面，右上角有关闭 X",
        "thought": "关闭推广弹窗后继续操作，不点击购买按钮",
        "preselected_items": "none",
        "sensitive_or_payment": False,
        "interaction_ready": False,
        "action_kind": "dismiss_modal",
    }
    assert (
        check_payment_or_sensitive(plan=plan_negated_thought, live_window_title="DemoApp")
        is False
    )
    allow_n, limit_n, code_n = evaluate_host_action_gate(
        plan=plan_negated_thought,
        ptc_src="ctx.pointer_click(895, 225)",
        live_window_title="DemoApp",
    )
    assert (allow_n, limit_n, code_n) == (True, 1, "allow_dismiss_modal")

    # v4.0 P0-6: bare virtual "购买" button passes; real-money CTAs hard-stop; negated passes.
    plan_virtual_currency = {
        "screen_summary": "底部控制栏显示 购买经验 按钮与刷新按钮",
        "thought": "点击购买经验按钮升级",
        "preselected_items": "none",
        "sensitive_or_payment": False,
        "interaction_ready": True,
        "action_kind": "interact",
    }
    assert (
        check_payment_or_sensitive(plan=plan_virtual_currency, live_window_title="DemoApp")
        is False
    )

    for real_money_phrase in ("收银台", "立即购买", "确认付款", "6元", "￥18.00", "扫码支付"):
        plan_rm = {
            "screen_summary": f"弹窗显示 {real_money_phrase}",
            "thought": "等待确认",
            "preselected_items": "none",
            "sensitive_or_payment": False,
            "interaction_ready": True,
            "action_kind": "interact",
        }
        assert check_payment_or_sensitive(plan=plan_rm, live_window_title="DemoApp") is True

    plan_negated_confirm_pay = {
        "screen_summary": "活动说明弹窗，右上角有关闭按钮",
        "thought": "不点击确认付款和立即购买，只点击右上角关闭",
        "preselected_items": "none",
        "sensitive_or_payment": False,
        "interaction_ready": False,
        "action_kind": "dismiss_modal",
    }
    assert (
        check_payment_or_sensitive(plan=plan_negated_confirm_pay, live_window_title="DemoApp")
        is False
    )


async def test_ptc_live_window_title_drift_blocks_click() -> None:
    initial_geom = _make_geom(title="AllowedApp")
    drifted_geom = _make_geom(title="Unlisted Page")
    frame_img = np.full((200, 200, 3), 50, dtype=np.uint8)
    backend = _FakeBackend(initial_geom, frame_img)
    capturer = DesktopWindowCapturer(backend)
    frame = capturer.capture(initial_geom.hwnd, encode_jpeg=False)
    matched = MatchedWindow(
        hwnd=initial_geom.hwnd,
        title=initial_geom.title,
        class_name=initial_geom.class_name,
        pid=1,
    )
    driver = _RecordingDriver()
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "title", allowed_windows=("AllowedApp",))
        # Drift title while keeping hwnd/client_rect/window_rect identical.
        backend.geometry = drifted_geom
        out = _execute_step_ptc_detailed(
            ptc_src="ctx.pointer_click(500, 500)\n",
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert driver.clicks == []
        assert out.physical_click_count == 0
        assert out.status in ("rejected_or_error", "error")
        assert out.error is not None
        assert out.error in ("window_title_not_allowed", "dispatch_denied")
    finally:
        await runtime.stop()


def test_host_gate_duplicate_noop_batch_and_host_note() -> None:
    ptc = "ctx.pointer_click(120, 240)\nctx.pointer_click(360, 480)\n"
    sig = extract_static_click_signature(ptc)
    assert sig == ((120, 240), (360, 480))

    plan = {
        "screen_summary": "Ready",
        "thought": "try again",
        "preselected_items": "none",
        "sensitive_or_payment": False,
        "interaction_ready": True,
        "action_kind": "interact",
    }
    assert evaluate_host_action_gate(
        plan=plan,
        ptc_src=ptc,
        live_window_title="DemoApp",
        last_noop_click_signature=sig,
        frame_unchanged_since_last_noop=True,
    ) == (False, 0, "blocked_duplicate_noop_batch")

    assert evaluate_host_action_gate(
        plan=plan,
        ptc_src=ptc,
        live_window_title="DemoApp",
        last_noop_click_signature=sig,
        frame_unchanged_since_last_noop=False,
    ) == (True, 6, "allow_interact")

    note = build_host_note(consecutive_blocked_not_ready=2, duplicate_noop_blocked=True)
    assert note.count("[HostNote]") == 2
    assert "interaction_ready" in note
    assert "完全相同" in note
    assert build_host_note(consecutive_blocked_not_ready=1, duplicate_noop_blocked=False) == ""


# ---------------------------------------------------------------------------
# 5. P1-1 / Impl-03: VisualIdleGate virtual-clock state machine
# ---------------------------------------------------------------------------


def test_idle_gate_1hz_timer_cold_start_zero_false_wakeups() -> None:
    tok: GeometryToken = (1, (0, 0, 320, 180), (0, 0, 320, 180))
    base = np.full((180, 320, 3), 40, dtype=np.uint8)
    alt = base.copy()
    # Keep the simulated 1 Hz timer confined inside 1 grid cell (even cell 10, 6).
    _paint_single_cell_dot(alt, 10, 6, 135)

    gate = VisualIdleGate(max_idle_wait_s=12.0)
    t = 0.0
    gate.begin_wait(base, now_mono=t, geometry_token=tok)
    current = base
    for poll in range(1, 24):  # 4.6s at 200ms step
        t += 0.2
        if poll % 5 == 0:
            current = alt if current is base else base
        obs = gate.observe(current, now_mono=t, geometry_token=tok)
        assert obs.decision != "ui_changed_stable"

    masked_after_wait1 = gate.oscillating_cell_count
    assert masked_after_wait1 > 0

    # Cross-step persistence: oscillating mask survives begin_wait with unchanged geometry.
    gate.begin_wait(current, now_mono=t, geometry_token=tok)
    assert gate.oscillating_cell_count == masked_after_wait1

    for poll in range(1, 19):  # total 8.2s
        t += 0.2
        if poll % 5 == 0:
            current = alt if current is base else base
        obs = gate.observe(current, now_mono=t, geometry_token=tok)
        assert obs.decision != "ui_changed_stable"


def test_idle_gate_multi_cell_fast_wakeup_and_pre_gate_instant() -> None:
    tok: GeometryToken = (1, (0, 0, 320, 180), (0, 0, 320, 180))
    base = np.full((180, 320, 3), 40, dtype=np.uint8)

    # (1) Pre-gate instant wakeup on >=3 cell change at 0ms.
    gate_pre = VisualIdleGate()
    big_change = base.copy()
    for c in range(20, 26):
        _paint_cell(big_change, c, 15, 220)
    gate_pre.begin_wait(base, now_mono=1.0, geometry_token=tok)
    obs0 = gate_pre.observe(big_change, now_mono=1.0, geometry_token=tok)
    assert obs0.decision == "ui_changed_stable"
    assert obs0.elapsed_ms == 0.0

    # (2) Multi-cell wakeup while 1 Hz timer keeps ticking elsewhere.
    timer_alt = base.copy()
    _paint_single_cell_dot(timer_alt, 10, 6, 135)
    gate_multi = VisualIdleGate(max_idle_wait_s=10.0)
    t = 0.0
    gate_multi.begin_wait(base, now_mono=t, geometry_token=tok)
    cur = base
    for poll in range(1, 17):
        t += 0.2
        if poll % 5 == 0:
            cur = timer_alt if cur is base else base
        obs = gate_multi.observe(cur, now_mono=t, geometry_token=tok)
        assert obs.decision != "ui_changed_stable"
    assert gate_multi.oscillating_cell_count > 0

    with_button = cur.copy()
    for c in range(30, 35):
        _paint_cell(with_button, c, 20, 230)
    # Transition frame resets settle streak; 2 subsequent static observations wake up.
    obs_trans = gate_multi.observe(with_button, now_mono=t + 0.2, geometry_token=tok)
    obs_s1 = gate_multi.observe(with_button, now_mono=t + 0.4, geometry_token=tok)
    obs_s2 = gate_multi.observe(with_button, now_mono=t + 0.6, geometry_token=tok)
    assert obs_trans.decision == "continue"
    assert obs_s1.decision == "continue"
    assert obs_s2.decision == "ui_changed_stable"

    # (3) Isolated 1-cell static new button wakes reliably after >=6 settled polls (~1.2s).
    single = base.copy()
    _paint_single_cell_dot(single, 40, 24, 135)
    gate_single = VisualIdleGate(max_idle_wait_s=6.0)
    t = 0.0
    gate_single.begin_wait(base, now_mono=t, geometry_token=tok)
    # First poll is pre-check (does not increment settle_streak).
    pre_obs = gate_single.observe(single, now_mono=0.2, geometry_token=tok)
    assert pre_obs.decision == "continue"
    assert pre_obs.changed_non_osc_cells == 1
    woke_at: int | None = None
    for streak_poll in range(1, 10):
        obs = gate_single.observe(
            single, now_mono=0.2 + streak_poll * 0.2, geometry_token=tok
        )
        if obs.decision == "ui_changed_stable":
            woke_at = streak_poll
            break
    assert woke_at == 6


def test_idle_gate_oscillating_mask_recovery_and_geometry_change() -> None:
    tok: GeometryToken = (1, (0, 0, 320, 180), (0, 0, 320, 180))
    tok_moved: GeometryToken = (2, (10, 0, 330, 180), (10, 0, 330, 180))
    base = np.full((180, 320, 3), 40, dtype=np.uint8)
    blink = base.copy()
    _paint_single_cell_dot(blink, 12, 8, 135)

    gate = VisualIdleGate(max_idle_wait_s=20.0)
    t = 0.0
    gate.begin_wait(base, now_mono=t, geometry_token=tok)
    # Trigger >=3 jumps so cell (12, 8) enters oscillation mask.
    for i in range(1, 8):
        t += 0.2
        obs = gate.observe(blink if i % 2 == 1 else base, now_mono=t, geometry_token=tok)
        assert obs.decision == "continue"
    assert gate.oscillating_cell_count > 0

    # Hold completely static for 12 quiet polls (2.4s >= 2.0s recovery window).
    for _ in range(12):
        t += 0.2
        obs = gate.observe(base, now_mono=t, geometry_token=tok)
        assert obs.decision == "continue"
    assert gate.oscillating_cell_count == 0

    # Lighting a button at that exact recovered location must now wake up normally.
    gate.begin_wait(base, now_mono=t, geometry_token=tok)
    woke = False
    for _ in range(10):
        t += 0.2
        obs = gate.observe(blink, now_mono=t, geometry_token=tok)
        if obs.decision == "ui_changed_stable":
            woke = True
            break
    assert woke is True

    geo_obs = gate.observe(blink, now_mono=t + 0.2, geometry_token=tok_moved)
    assert geo_obs.decision == "geometry_changed"


# ---------------------------------------------------------------------------
# 6. P1-3 / R-DB-03: compute_dual_stage_delta 5-class truth table & masking
# ---------------------------------------------------------------------------


def test_dual_stage_delta_five_classes_and_cursor_mask() -> None:
    base = np.full((180, 320, 3), 40, dtype=np.uint8)

    # 1. no_click_executed
    r0 = compute_dual_stage_delta(
        step_baseline_bgr=base,
        pre_last_click_bgr=None,
        post_batch_bgr=base,
        click_count=0,
    )
    assert r0.delta_class == "no_click_executed"
    assert r0.recovery_needed is False

    # 2. unchanged
    r1 = compute_dual_stage_delta(
        step_baseline_bgr=base,
        pre_last_click_bgr=None,
        post_batch_bgr=base,
        click_count=1,
        last_click_norm=(500, 500),
    )
    assert r1.delta_class == "unchanged"
    assert r1.recovery_needed is True

    # 3. change_only_before_last_click
    after_first = base.copy()
    for c in range(5, 11):
        _paint_cell(after_first, c, 5, 220)
    r2 = compute_dual_stage_delta(
        step_baseline_bgr=base,
        pre_last_click_bgr=after_first,
        post_batch_bgr=after_first,
        click_count=2,
        prev_click_norm=(100, 150),
        last_click_norm=(800, 800),
    )
    assert r2.delta_class == "change_only_before_last_click"
    assert r2.recovery_needed is True

    # 4. major_change_after_last_click
    after_second = after_first.copy()
    for c in range(25, 35):
        _paint_cell(after_second, c, 25, 235)
    r3 = compute_dual_stage_delta(
        step_baseline_bgr=base,
        pre_last_click_bgr=after_first,
        post_batch_bgr=after_second,
        click_count=2,
        prev_click_norm=(100, 150),
        last_click_norm=(800, 800),
    )
    assert r3.delta_class == "major_change_after_last_click"
    assert r3.recovery_needed is False

    # 5. local_change_only (1-cell highlight at last click on 640x360, must NOT trigger recovery)
    hd_base = np.full((360, 640, 3), 40, dtype=np.uint8)
    local_only = hd_base.copy()
    col = round(500 * 63 / 1000)
    row = round(500 * 35 / 1000)
    _paint_cell(local_only, col, row, 220)
    r4 = compute_dual_stage_delta(
        step_baseline_bgr=hd_base,
        pre_last_click_bgr=None,
        post_batch_bgr=local_only,
        click_count=1,
        last_click_norm=(500, 500),
    )
    assert r4.delta_class == "local_change_only"
    assert r4.recovery_needed is False
    assert r4.last_click_roi_mae is not None and r4.last_click_roi_mae >= 6.0

    # Cursor movement pseudo-diff between prev_click_norm and last_click_norm is masked.
    pre_cursor = base.copy()
    post_cursor = base.copy()
    prev_xy = (200, 200)
    last_xy = (800, 800)
    _paint_cell(pre_cursor, round(prev_xy[0] * 63 / 1000), round(prev_xy[1] * 35 / 1000), 255)
    _paint_cell(post_cursor, round(last_xy[0] * 63 / 1000), round(last_xy[1] * 35 / 1000), 255)
    r_mask = compute_dual_stage_delta(
        step_baseline_bgr=pre_cursor,
        pre_last_click_bgr=pre_cursor,
        post_batch_bgr=post_cursor,
        click_count=2,
        prev_click_norm=prev_xy,
        last_click_norm=last_xy,
        cursor_before_batch_norm=prev_xy,
    )
    assert r_mask.final_click_changed_cells == 0
    assert r_mask.has_major_final_change is False


# ---------------------------------------------------------------------------
# 7. P1-2 / R-DB-04 / Q4: AsyncStrategicAdvisor & TacticalBlackboard
# ---------------------------------------------------------------------------


def _make_snapshot(
    reason: Literal[
        "recovery_needed",
        "idle_window_entered",
        "session_start",
        "continuous_app_cadence",
    ],
    *,
    step: int = 1,
    captured_at_mono: float = 0.0,
    geometry_token: GeometryToken = (1, (0, 0, 1000, 800), (0, 0, 1000, 800)),
) -> TriggerSnapshot:
    return TriggerSnapshot(
        reason=reason,
        based_on_step=step,
        source_captured_at_mono=captured_at_mono,
        geometry_token=geometry_token,
        image_jpeg_b64="",
        goal="Complete task",
        window_title="DemoApp",
        objective_history_text="total_steps=0 (none)",
    )


async def test_advisor_priority_coalescing_and_adaptive_effort() -> None:
    clock = _FakeClock(10.0)
    bb = TacticalBlackboard()
    stop = StopSignal()
    started_events: list[tuple[str, str]] = []
    gates: dict[int, asyncio.Event] = {}
    entered: dict[int, asyncio.Event] = {}

    async def _infer(snap: TriggerSnapshot, effort: str) -> dict[str, Any]:
        idx = len(started_events) + 1
        started_events.append((snap.reason, effort))
        gate = asyncio.Event()
        ent = asyncio.Event()
        gates[idx] = gate
        entered[idx] = ent
        ent.set()
        await gate.wait()
        return {
            "global_assessment": f"ok:{snap.reason}",
            "primary_plan": "proceed carefully",
            "contingencies": ["wait"],
            "avoid_traps": ["none"],
            "confidence": 0.9,
        }

    advisor = AsyncStrategicAdvisor(
        blackboard=bb,
        stop_signal=stop,
        effort_mode="adaptive",
        min_interval_s=6.0,
        recovery_min_interval_s=2.5,
        default_ttl_s=20.0,
        idle_high_ttl_s=12.0,
        infer_fn=_infer,
        clock_fn=clock,
    )
    advisor.start()
    try:
        assert advisor.notify_trigger(_make_snapshot("session_start", captured_at_mono=clock.now))
        await asyncio.sleep(0)
        await entered[1].wait()
        assert started_events == [("session_start", "medium")]

        # Coalesce 4 triggers while call #1 is in flight: recovery(3) wins over cadence(1)/idle(2).
        assert advisor.notify_trigger(_make_snapshot("continuous_app_cadence", step=2)) is True
        assert advisor.notify_trigger(_make_snapshot("recovery_needed", step=3)) is True
        assert advisor.notify_trigger(_make_snapshot("continuous_app_cadence", step=4)) is False
        assert advisor.notify_trigger(_make_snapshot("idle_window_entered", step=5)) is False

        # Recovery min interval (2.5s) overrides regular interval (6.0s).
        clock.advance(3.0)
        gates[1].set()
        for _ in range(10):
            if 2 in entered:
                break
            await asyncio.sleep(0)
        await entered[2].wait()
        assert started_events[1] == ("recovery_needed", "medium")
        memo1 = bb.read()
        assert memo1 is not None and memo1.ttl_s == 20.0
        gates[2].set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        memo2 = bb.read()
        assert memo2 is not None and memo2.trigger_reason == "recovery_needed"
        assert memo2.effort_used == "medium" and memo2.ttl_s == 20.0

        clock.advance(6.1)
        idle_snap = _make_snapshot("idle_window_entered", captured_at_mono=clock.now)
        assert advisor.notify_trigger(idle_snap) is True
        for _ in range(10):
            if 3 in entered:
                break
            await asyncio.sleep(0)
        await entered[3].wait()
        assert started_events[2] == ("idle_window_entered", "high")
        gates[3].set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        memo3 = bb.read()
        assert memo3 is not None and memo3.effort_used == "high" and memo3.ttl_s == 12.0
    finally:
        await advisor.aclose()

    # Fixed effort_mode="high" overrides adaptive medium selection.
    high_efforts: list[str] = []

    async def _infer_high(snap: TriggerSnapshot, effort: str) -> dict[str, Any]:
        _ = snap
        high_efforts.append(effort)
        return {"global_assessment": "ok", "primary_plan": "plan", "confidence": 0.8}

    adv_high = AsyncStrategicAdvisor(
        blackboard=TacticalBlackboard(),
        stop_signal=StopSignal(),
        effort_mode="high",
        min_interval_s=0.0,
        recovery_min_interval_s=0.0,
        infer_fn=_infer_high,
        clock_fn=_FakeClock(0.0),
    )
    adv_high.start()
    try:
        adv_high.notify_trigger(_make_snapshot("session_start"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        adv_high.notify_trigger(_make_snapshot("recovery_needed"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert high_efforts == ["high", "high"]
    finally:
        await adv_high.aclose()


async def test_memo_ttl_uses_source_captured_at_mono() -> None:
    clock = _FakeClock(10.0)
    bb = TacticalBlackboard()
    tok: GeometryToken = (1, (0, 0, 1000, 800), (0, 0, 1000, 800))
    tok_other: GeometryToken = (2, (0, 0, 1000, 800), (0, 0, 1000, 800))

    async def _slow_high(snap: TriggerSnapshot, effort: str) -> dict[str, Any]:
        _ = (snap, effort)
        clock.advance(14.0)  # source=10.0 -> returns at 24.0 (> 12.0s high TTL)
        return {"global_assessment": "stale", "primary_plan": "skip", "confidence": 0.7}

    advisor = AsyncStrategicAdvisor(
        blackboard=bb,
        stop_signal=StopSignal(),
        effort_mode="adaptive",
        idle_high_ttl_s=12.0,
        infer_fn=_slow_high,
        clock_fn=clock,
    )
    advisor.start()
    try:
        assert advisor.notify_trigger(
            _make_snapshot("idle_window_entered", step=1, captured_at_mono=10.0, geometry_token=tok)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        memo = bb.read()
        assert memo is not None and memo.source_captured_at_mono == 10.0 and memo.ttl_s == 12.0
        assert bb.read_fresh(current_step=1, now_mono=24.1, current_geometry_token=tok) == (
            None,
            "ttl_expired",
        )
    finally:
        await advisor.aclose()

    fresh_memo = TacticalMemo(
        memo_id=9,
        based_on_step=5,
        source_captured_at_mono=20.0,
        geometry_token=tok,
        created_at_mono=21.0,
        trigger_reason="session_start",
        effort_used="medium",
        elapsed_ms=1000.0,
        ttl_s=20.0,
        max_step_lag=4,
    )
    bb.publish(fresh_memo)
    got, status = bb.read_fresh(current_step=9, now_mono=25.0, current_geometry_token=tok)
    assert got is fresh_memo and status == "fresh"
    assert bb.read_fresh(current_step=10, now_mono=25.0, current_geometry_token=tok) == (
        None,
        "step_lag_exceeded",
    )
    assert bb.read_fresh(current_step=6, now_mono=25.0, current_geometry_token=tok_other) == (
        None,
        "geometry_changed",
    )


async def test_advisor_stop_signal_cross_thread_cancel_and_client_ownership() -> None:
    def _mock_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "global_assessment": "ok",
                                    "primary_plan": "continue",
                                    "contingencies": [],
                                    "avoid_traps": [],
                                    "confidence": 0.75,
                                }
                            )
                        }
                    }
                ]
            },
        )

    ext_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler))
    try:
        stop = StopSignal()
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def _slow_task(_snap: TriggerSnapshot, _effort: str) -> dict[str, Any]:
            entered.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return {}

        advisor = AsyncStrategicAdvisor(
            blackboard=TacticalBlackboard(),
            stop_signal=stop,
            client=ext_client,
            infer_fn=_slow_task,
        )
        advisor.start()
        assert advisor.notify_trigger(_make_snapshot("session_start")) is True
        await entered.wait()

        def _trigger_from_thread() -> None:
            time.sleep(0.02)
            stop.trigger_stop("cross_thread_stop")

        t = threading.Thread(target=_trigger_from_thread)
        t.start()
        await asyncio.wait_for(cancelled.wait(), timeout=1.0)
        t.join(timeout=1.0)
        await advisor.aclose()

        assert advisor._in_flight is None
        assert ext_client.is_closed is False
    finally:
        await ext_client.aclose()

    owned_advisor = AsyncStrategicAdvisor(
        blackboard=TacticalBlackboard(),
        stop_signal=StopSignal(),
        endpoint_url="https://example.invalid/v1",
        api_key="sk-test-secret",
        model="mock-model",
    )
    owned_advisor.start()
    owned_client = owned_advisor._get_client()
    assert owned_client.is_closed is False
    await owned_advisor.aclose()
    assert owned_client.is_closed is True
    assert owned_advisor._owned_client is None


# ---------------------------------------------------------------------------
# 8. P1-4 / R-DB-05: ctx.wait_until_change
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call_src",
    [
        "ctx.wait_until_change(50)\n",
        "ctx.wait_until_change(2500)\n",
        "ctx.wait_until_change(True)\n",
        'ctx.wait_until_change("500")\n',
        "ctx.wait_until_change(500, extra=1)\n",
    ],
)
async def test_wait_until_change_invalid_args(
    monkeypatch: pytest.MonkeyPatch,
    call_src: str,
) -> None:
    import lingpaw.cartridges.windows_desktop.live_runner as live_runner_mod

    recorded: list[Any] = []

    class _SpyRunner(RestrictedPTCRunner):
        def __init__(self, toolbox: Any, **kwargs: Any) -> None:
            orig_fn = toolbox["wait_until_change"].handler

            def _wrapped(*args: Any, **kw: Any) -> Any:
                ret = orig_fn(*args, **kw)
                recorded.append(ret)
                return ret

            patched = dict(toolbox)
            patched["wait_until_change"] = type(toolbox["wait_until_change"])(
                name="wait_until_change",
                handler=_wrapped,
                effect_class=toolbox["wait_until_change"].effect_class,
            )
            super().__init__(patched, **kwargs)

    monkeypatch.setattr(live_runner_mod, "RestrictedPTCRunner", _SpyRunner)

    geom = _make_geom()
    frame_img = np.full((180, 320, 3), 40, dtype=np.uint8)
    capturer = DesktopWindowCapturer(_FakeBackend(geom, frame_img))
    frame = capturer.capture(geom.hwnd, encode_jpeg=False)
    matched = MatchedWindow(hwnd=geom.hwnd, title=geom.title, class_name=geom.class_name, pid=1)
    driver = _RecordingDriver()
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "wuc-arg", allowed_windows=(geom.title,))
        out = _execute_step_ptc_detailed(
            ptc_src=call_src,
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert runtime.stop_signal.is_stopped is False
        assert out.status == "ok"
        assert len(recorded) == 1
        assert recorded[0].ok is False
        assert recorded[0].code == "invalid_arguments"
    finally:
        await runtime.stop()


async def test_wait_until_change_timeout_does_not_trigger_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lingpaw.cartridges.windows_desktop.live_runner as live_runner_mod

    recorded: list[Any] = []

    class _SpyRunner(RestrictedPTCRunner):
        def __init__(self, toolbox: Any, **kwargs: Any) -> None:
            orig_fn = toolbox["wait_until_change"].handler

            def _wrapped(*args: Any, **kw: Any) -> Any:
                ret = orig_fn(*args, **kw)
                recorded.append(ret)
                return ret

            patched = dict(toolbox)
            patched["wait_until_change"] = type(toolbox["wait_until_change"])(
                name="wait_until_change",
                handler=_wrapped,
                effect_class=toolbox["wait_until_change"].effect_class,
            )
            super().__init__(patched, **kwargs)

    monkeypatch.setattr(live_runner_mod, "RestrictedPTCRunner", _SpyRunner)

    geom = _make_geom()
    frame_img = np.full((180, 320, 3), 40, dtype=np.uint8)
    capturer = DesktopWindowCapturer(_FakeBackend(geom, frame_img))
    frame = capturer.capture(geom.hwnd, encode_jpeg=False)
    matched = MatchedWindow(hwnd=geom.hwnd, title=geom.title, class_name=geom.class_name, pid=1)
    driver = _RecordingDriver()
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "wuc-to", allowed_windows=(geom.title,))
        t0 = time.monotonic()
        out = _execute_step_ptc_detailed(
            ptc_src="ctx.wait_until_change(1500)\n",
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
            max_wall_time_s=0.6,
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.75
        assert out.status == "ok"
        assert runtime.stop_signal.is_stopped is False
        assert len(recorded) == 1
        assert recorded[0].ok is False
        assert recorded[0].code == "timeout"
    finally:
        await runtime.stop()


async def test_wait_until_change_window_moved_aborts_subsequent_clicks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lingpaw.cartridges.windows_desktop.live_runner as live_runner_mod

    recorded: list[Any] = []

    class _SpyRunner(RestrictedPTCRunner):
        def __init__(self, toolbox: Any, **kwargs: Any) -> None:
            orig_fn = toolbox["wait_until_change"].handler

            def _wrapped(*args: Any, **kw: Any) -> Any:
                ret = orig_fn(*args, **kw)
                recorded.append(ret)
                return ret

            patched = dict(toolbox)
            patched["wait_until_change"] = type(toolbox["wait_until_change"])(
                name="wait_until_change",
                handler=_wrapped,
                effect_class=toolbox["wait_until_change"].effect_class,
            )
            super().__init__(patched, **kwargs)

    monkeypatch.setattr(live_runner_mod, "RestrictedPTCRunner", _SpyRunner)

    geom1 = _make_geom(client_rect=(100, 50, 1100, 850), window_rect=(92, 18, 1108, 858))
    geom2 = _make_geom(client_rect=(140, 50, 1140, 850), window_rect=(132, 18, 1148, 858))
    frame_img = np.full((180, 320, 3), 40, dtype=np.uint8)
    calls = 0

    def _moving_geom(_hwnd: int) -> WindowGeometry:
        nonlocal calls
        calls += 1
        return geom1 if calls <= 2 else geom2

    backend = _FakeBackend(geom1, frame_img, on_get_geometry=_moving_geom)
    capturer = DesktopWindowCapturer(backend)
    frame = capturer.capture(geom1.hwnd, encode_jpeg=False)
    matched = MatchedWindow(hwnd=geom1.hwnd, title=geom1.title, class_name=geom1.class_name, pid=1)
    driver = _RecordingDriver()
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "wuc-move", allowed_windows=(geom1.title,))
        out = _execute_step_ptc_detailed(
            ptc_src="ctx.wait_until_change(1000)\nctx.pointer_click(500, 500)\n",
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert len(recorded) == 1
        assert recorded[0].ok is False
        assert recorded[0].code == "window_moved"
        assert driver.clicks == []
        assert out.physical_click_count == 0
        assert out.status == "rejected_or_error"
        assert out.error == "window_moved"
    finally:
        await runtime.stop()


# ---------------------------------------------------------------------------
# 9. P1-5 / P1-6 / P2-4: capture, Win32 driver interrupt, Stage 0 offline
# ---------------------------------------------------------------------------


def test_capture_encode_jpeg_false_and_lock_thread_safety() -> None:
    geom = _make_geom(hwnd=42)
    frame_img = np.full((180, 320, 3), 90, dtype=np.uint8)
    backend = _FakeBackend(geom, frame_img)
    capturer = DesktopWindowCapturer(backend)

    single = capturer.capture(42, encode_jpeg=False)
    assert single.frame_bgr is not None
    assert single.jpeg_bytes == b""
    assert single.epoch_invalidated is False

    lock = threading.Lock()
    errors: list[BaseException] = []
    invalidations = 0
    invalid_lock = threading.Lock()

    def _worker() -> None:
        nonlocal invalidations
        for _ in range(50):
            try:
                with lock:
                    snap = capturer.capture(42, encode_jpeg=False)
                if snap.epoch_invalidated:
                    with invalid_lock:
                        invalidations += 1
            except BaseException as exc:  # pragma: no cover - defensive test collector
                errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert not errors
    assert invalidations == 0
    assert backend.max_active_captures == 1


def test_win32_driver_stop_event_interrupts_hold_and_releases_leftup() -> None:
    events: list[int] = []
    down_fired = threading.Event()

    class _FakeUser32:
        def SetCursorPos(self, x: int, y: int) -> int:
            _ = (x, y)
            return 1

        def mouse_event(
            self, flags: int, dx: int, dy: int, data: int, extra: int
        ) -> None:
            _ = (dx, dy, data, extra)
            events.append(flags)
            if flags == Win32SendInputDriver._MOUSEEVENTF_LEFTDOWN:
                down_fired.set()

    stop_event = threading.Event()
    driver = object.__new__(Win32SendInputDriver)
    driver._user32 = _FakeUser32()
    driver._hold_s = 0.300
    driver._move_settle_s = 0.0
    driver._on_synthetic_cursor_move = None
    driver._stop_event = stop_event

    worker = threading.Thread(target=lambda: driver.click(100, 200))
    worker.start()
    assert down_fired.wait(timeout=1.0)
    time.sleep(0.010)
    t_stop = time.monotonic()
    stop_event.set()
    worker.join(timeout=1.0)
    elapsed = time.monotonic() - t_stop

    assert not worker.is_alive()
    assert elapsed < 0.050
    assert events == [
        Win32SendInputDriver._MOUSEEVENTF_LEFTDOWN,
        Win32SendInputDriver._MOUSEEVENTF_LEFTUP,
    ]

    # Pre-set stop_event must suppress LEFTDOWN/LEFTUP completely.
    events.clear()
    driver.click(100, 200)
    assert events == []


async def test_stage0_eval_offline_synthetic_and_annotated_jpeg_guard(
    tmp_path: Path,
) -> None:
    clean_dir = tmp_path / "clean"
    report_path = tmp_path / "report.json"
    gen = generate_synthetic_clean_frames(count=8, out_dir=clean_dir)
    assert gen["frame_count"] == 8

    report = await run_stage0_eval(
        clean_dir=clean_dir,
        report_path=report_path,
        offline_only=True,
    )
    assert report["offline_only"] is True
    assert report["vlm_calls_used"] == 0
    assert report["part_a_offline"]["all_passed"] is True
    by_profile = report["part_a_offline"]["by_profile"]
    for profile_key in ("1000_letterbox", "1280_letterbox", "1280_unpadded"):
        assert profile_key in by_profile
        assert by_profile[profile_key]["all_passed"] is True
        assert by_profile[profile_key]["max_roundtrip_error_px"] == 0
    for size_key in ("1000", "1280"):
        assert report["part_a_offline"]["by_canvas"][size_key]["max_roundtrip_error_px"] <= 1

    old_jpeg_dir = tmp_path / "old_jpegs"
    old_jpeg_dir.mkdir()
    sample = np.full((64, 64, 3), 80, dtype=np.uint8)
    assert cv2.imwrite(str(old_jpeg_dir / "step_01.jpg"), sample)
    records, warning, flagged = load_clean_frames(old_jpeg_dir)
    assert records == []
    assert warning == "annotated_jpeg_excluded_or_flagged"
    assert "step_01.jpg" in flagged


# ---------------------------------------------------------------------------
# 10. Rolling working memory, zombie-pending fix, & peer auto-deselect guard
# ---------------------------------------------------------------------------


async def test_advisor_zombie_pending_cleared_on_fresh_dispatch_and_age_expiry() -> None:
    clock = _FakeClock(100.0)
    bb = TacticalBlackboard()
    stop = StopSignal()
    dispatched_steps: list[int] = []
    gates: dict[int, asyncio.Event] = {}
    entered: dict[int, asyncio.Event] = {}

    async def _infer(snap: TriggerSnapshot, _effort: str) -> dict[str, Any]:
        dispatched_steps.append(snap.based_on_step)
        idx = len(dispatched_steps)
        g = asyncio.Event()
        e = asyncio.Event()
        gates[idx] = g
        entered[idx] = e
        e.set()
        await g.wait()
        return {"global_assessment": f"s{snap.based_on_step}", "primary_plan": "ok"}

    advisor = AsyncStrategicAdvisor(
        blackboard=bb,
        stop_signal=stop,
        effort_mode="adaptive",
        min_interval_s=6.0,
        recovery_min_interval_s=2.5,
        max_pending_age_s=10.0,
        infer_fn=_infer,
        clock_fn=clock,
    )
    advisor.start()
    try:
        # Call #1 starts at t=100, pending S07 queued at t=101 while in flight.
        assert advisor.notify_trigger(
            _make_snapshot("idle_window_entered", step=6, captured_at_mono=100.0)
        )
        await asyncio.sleep(0)
        await entered[1].wait()

        clock.advance(1.0)
        assert advisor.notify_trigger(
            _make_snapshot("idle_window_entered", step=7, captured_at_mono=101.0)
        )

        # Call #1 finishes at t=105 (< 6.0s min interval), so S07 remains pending.
        clock.advance(4.0)
        gates[1].set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert dispatched_steps == [6]

        # At t=120, fresh S10 dispatches directly -> MUST clear stale S07 pending!
        clock.advance(15.0)
        assert advisor.notify_trigger(
            _make_snapshot("idle_window_entered", step=10, captured_at_mono=120.0)
        )
        await asyncio.sleep(0)
        await entered[2].wait()

        # Call #2 finishes at t=127 (>= 6.0s interval): S07 MUST NOT resurrect!
        clock.advance(7.0)
        gates[2].set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert dispatched_steps == [6, 10]

        # Also verify pending queued during a slow call (> max_pending_age_s) is dropped on finish.
        clock.advance(7.0)
        assert advisor.notify_trigger(
            _make_snapshot("idle_window_entered", step=20, captured_at_mono=134.0)
        )
        await asyncio.sleep(0)
        await entered[3].wait()
        assert advisor.notify_trigger(
            _make_snapshot("idle_window_entered", step=21, captured_at_mono=134.0)
        )
        clock.advance(15.0)  # exceeds max_pending_age_s=10.0
        gates[3].set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert dispatched_steps == [6, 10, 20]
    finally:
        await advisor.aclose()


async def test_advisor_rolling_working_memory_and_persistent_fallback() -> None:
    clock = _FakeClock(50.0)
    bb = TacticalBlackboard()
    tok: GeometryToken = (1, (0, 0, 1280, 720), (0, 0, 1280, 720))
    tok_other: GeometryToken = (2, (10, 0, 1290, 720), (10, 0, 1290, 720))
    seen_prev_memories: list[str] = []

    async def _infer(snap: TriggerSnapshot, _effort: str) -> dict[str, Any]:
        seen_prev_memories.append(snap.previous_working_memory)
        if snap.based_on_step == 1:
            return {
                "working_memory": "Roles: Right=Adversary, Left=Ally; Protected: 4-item set Q",
                "global_assessment": "Holding intact set",
                "primary_plan": "Wait for adversary move",
                "avoid_traps": ["Do not split intact 4-item set"],
                "confidence": 0.9,
            }
        # Second call omits working_memory -> must preserve prior memory on same geometry.
        return {
            "global_assessment": "Updated frame",
            "primary_plan": "Proceed carefully",
            "avoid_traps": ["Do not split intact 4-item set"],
            "confidence": 0.85,
        }

    advisor = AsyncStrategicAdvisor(
        blackboard=bb,
        stop_signal=StopSignal(),
        effort_mode="adaptive",
        min_interval_s=0.0,
        default_ttl_s=30.0,
        idle_high_ttl_s=25.0,
        infer_fn=_infer,
        clock_fn=clock,
    )
    advisor.start()
    try:
        advisor.notify_trigger(
            _make_snapshot("session_start", step=1, captured_at_mono=50.0, geometry_token=tok)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        fresh, status = bb.read_fresh(current_step=2, now_mono=55.0, current_geometry_token=tok)
        assert status == "fresh" and fresh is not None
        assert "4-item set Q" in fresh.working_memory
        rendered_fresh = fresh.format_for_actor(current_step=2, now_mono=55.0)
        assert "WorkingMemory:" in rendered_fresh
        assert "LongTermStrategy:" in rendered_fresh

        # After TTL expires (t=90 > 50+30), read_fresh fails, but persistent memory survives
        # WITHOUT leaking the expired single-step strategy.
        assert bb.read_fresh(current_step=4, now_mono=90.0, current_geometry_token=tok) == (
            None,
            "ttl_expired",
        )
        pers, pstatus = bb.read_persistent_memory(
            current_step=4, current_geometry_token=tok, max_memory_step_lag=12
        )
        assert pstatus == "persistent_memory" and pers is not None
        rendered_pers = pers.format_persistent_memory(current_step=4)
        assert "PersistentStrategicMemory" in rendered_pers
        assert "4-item set Q" in rendered_pers
        assert "LongTermStrategy:" not in rendered_pers

        # Geometry change or step lag > 12 invalidates persistent memory too.
        assert bb.read_persistent_memory(
            current_step=4, current_geometry_token=tok_other, max_memory_step_lag=12
        ) == (None, "geometry_changed")
        assert bb.read_persistent_memory(
            current_step=14, current_geometry_token=tok, max_memory_step_lag=12
        ) == (None, "memory_lag_exceeded")

        # Next advisor call receives prior memory and retains it even if reply omits field.
        advisor.notify_trigger(
            TriggerSnapshot(
                reason="idle_window_entered",
                based_on_step=5,
                source_captured_at_mono=90.0,
                geometry_token=tok,
                image_jpeg_b64="",
                goal="Complete task",
                window_title="DemoApp",
                objective_history_text="total_steps=4",
                previous_working_memory=fresh.working_memory,
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert seen_prev_memories == ["", fresh.working_memory]
        memo2 = bb.read()
        assert memo2 is not None and memo2.working_memory == fresh.working_memory
        assert memo2.ttl_s == 25.0
    finally:
        await advisor.aclose()


async def test_ptc_peer_row_auto_deselect_guard_and_click_if_unchanged() -> None:
    geom = _make_geom(client_rect=(0, 0, 1400, 855), window_rect=(0, 0, 1400, 855))
    baseline = np.full((855, 1400, 3), 245, dtype=np.uint8)
    after_click1 = baseline.copy()
    # Simulate smart auto-lift of peer item #2 at nx=240: lower click zone (ny=840 -> y=718)
    # remains uniform white, while its top header (-55/-110 norm -> y=624..671) shifts darkly.
    px2 = round(240 * 1399 / 1000)
    after_click1[610:665, px2 - 12 : px2 + 13] = 40

    driver = _RecordingDriver()
    auto_lift_enabled = True

    def _dynamic_pw(_hwnd: int, _w: int, _h: int) -> PrintWindowOutcome:
        img = after_click1 if (auto_lift_enabled and driver.clicks) else baseline
        return PrintWindowOutcome(api_ok=True, frame_bgr=img.copy())

    capturer = DesktopWindowCapturer(_FakeBackend(geom, baseline, on_print_window=_dynamic_pw))
    frame = capturer.capture(geom.hwnd, encode_jpeg=False)
    matched = MatchedWindow(hwnd=geom.hwnd, title=geom.title, class_name=geom.class_name, pid=1)
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "peer-guard", allowed_windows=(geom.title,))

        # 1. Even if model writes raw pointer_click (ignoring roi_changed), host auto-skips
        # peer item #2 at (240, 840) whose upper strip shifted, then clicks submit (690, 560).
        raw_ptc = (
            "ctx.pointer_click(190, 840)\n"
            "ctx.pointer_click(240, 840)\n"
            "ctx.pointer_click(690, 560)\n"
        )
        out_guarded = _execute_step_ptc_detailed(
            ptc_src=raw_ptc,
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert out_guarded.status == "ok"
        assert out_guarded.physical_click_count == 2
        assert out_guarded.actual_clicks == [(190, 840), (690, 560)]
        assert out_guarded.auto_skipped_clicks == ((240, 840),)

        # 2. When peer does NOT auto-lift, all 3 clicks execute normally.
        driver.clicks.clear()
        auto_lift_enabled = False
        out_normal = _execute_step_ptc_detailed(
            ptc_src=raw_ptc,
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert out_normal.status == "ok"
        assert out_normal.physical_click_count == 3
        assert out_normal.actual_clicks == [(190, 840), (240, 840), (690, 560)]
        assert out_normal.auto_skipped_clicks == ()

        # 3. Double-clicking the SAME button (e.g. typing '11') is never falsely skipped.
        driver.clicks.clear()
        auto_lift_enabled = True
        px1 = round(190 * 1399 / 1000)
        after_click1[700:735, px1 - 12 : px1 + 13] = 50
        out_double = _execute_step_ptc_detailed(
            ptc_src="ctx.pointer_click(190, 840)\nctx.pointer_click(190, 840)\n",
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert out_double.status == "ok"
        assert out_double.physical_click_count == 2
        assert out_double.auto_skipped_clicks == ()

        # 4. Explicit ctx.click_if_unchanged skips shifted item and respects OOB abort.
        driver.clicks.clear()
        out_explicit = _execute_step_ptc_detailed(
            ptc_src=(
                "ctx.pointer_click(190, 840)\n"
                "ctx.click_if_unchanged(240, 840)\n"
                "ctx.pointer_click(690, 560)\n"
            ),
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert out_explicit.status == "ok"
        assert out_explicit.physical_click_count == 2
        assert out_explicit.auto_skipped_clicks == ((240, 840),)

        driver.clicks.clear()
        out_oob = _execute_step_ptc_detailed(
            ptc_src="ctx.click_if_unchanged(1200, 500)\nctx.pointer_click(500, 500)\n",
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert out_oob.status == "oob_rejected"
        assert out_oob.physical_click_count == 0
    finally:
        await runtime.stop()


# ---------------------------------------------------------------------------
# 11. Skydive native tool_calls, pointer_drag & dual-frame temporal ledger
# ---------------------------------------------------------------------------


async def test_skydive_tool_calls_compilation_parsing_and_drag() -> None:
    tool_names = {t["function"]["name"] for t in SKYDIVE_ACTOR_TOOLS}
    assert tool_names == {"act", "dismiss_modal", "wait_screen", "finish"}

    ptc = compile_skydive_steps_to_ptc(
        [
            {"op": "click", "x": 190, "y": 750},
            {"op": "wait_ms", "ms": 120},
            {"op": "click_if_unchanged", "x": 240, "y": 750},
            {"op": "drag", "x": 300, "y": 700, "x2": 500, "y2": 400},
        ]
    )
    assert ptc == (
        "ctx.pointer_click(190, 750)\n"
        "ctx.wait_ms(120)\n"
        "ctx.click_if_unchanged(240, 750)\n"
        "ctx.pointer_drag(300, 700, 500, 400)"
    )

    with pytest.raises(ValueError):
        compile_skydive_steps_to_ptc([{"op": "click", "x": True, "y": 500}])

    act_msg = {
        "tool_calls": [
            {
                "function": {
                    "name": "act",
                    "arguments": json.dumps(
                        {
                            "summary": "Frame 1->2 adversary moved; primary control active",
                            "thought": "Counter minimally and keep intact set",
                            "interaction_ready": True,
                            "sensitive_or_payment": False,
                            "steps": [
                                {"op": "click", "x": 500, "y": 740},
                                {"op": "click", "x": 690, "y": 558},
                            ],
                        }
                    ),
                }
            }
        ]
    }
    act_plan = parse_actor_tool_call_message(act_msg)
    assert act_plan["tool_name"] == "act"
    assert act_plan["action_kind"] == "interact"
    assert act_plan["interaction_ready"] is True
    assert "ctx.pointer_click(500, 740)" in act_plan["ptc"]

    modal_plan = parse_actor_tool_call_message(
        {
            "tool_calls": [
                {
                    "function": {
                        "name": "dismiss_modal",
                        "arguments": json.dumps(
                            {"summary": "Popup", "thought": "Close X", "x": 910, "y": 120}
                        ),
                    }
                }
            ]
        }
    )
    assert modal_plan["action_kind"] == "dismiss_modal"
    assert modal_plan["interaction_ready"] is False
    assert modal_plan["ptc"] == "ctx.pointer_click(910, 120)"

    wait_plan = parse_actor_tool_call_message(
        {
            "tool_calls": [
                {
                    "function": {
                        "name": "wait_screen",
                        "arguments": json.dumps(
                            {
                                "summary": "Checkout QR",
                                "thought": "Stop on payment",
                                "ms": 1500,
                                "sensitive_or_payment": True,
                            }
                        ),
                    }
                }
            ]
        }
    )
    assert wait_plan["action_kind"] == "wait"
    assert wait_plan["sensitive_or_payment"] is True

    fin_plan = parse_actor_tool_call_message(
        {
            "tool_calls": [
                {
                    "function": {
                        "name": "finish",
                        "arguments": json.dumps({"summary": "Done", "thought": "Complete"}),
                    }
                }
            ]
        }
    )
    assert fin_plan["goal_completed"] is True

    # Execute compiled drag step through hardened PTC runner and verify physical drag + OOB abort.
    geom = _make_geom(client_rect=(0, 0, 1000, 1000), window_rect=(0, 0, 1000, 1000))
    frame_img = np.full((200, 200, 3), 50, dtype=np.uint8)
    capturer = DesktopWindowCapturer(_FakeBackend(geom, frame_img))
    frame = capturer.capture(geom.hwnd, encode_jpeg=False)
    matched = MatchedWindow(hwnd=geom.hwnd, title=geom.title, class_name=geom.class_name, pid=1)
    driver = _RecordingDriver()
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "drag", allowed_windows=(geom.title,))
        drag_out = _execute_step_ptc_detailed(
            ptc_src="ctx.pointer_drag(200, 300, 600, 700)\n",
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert drag_out.status == "ok"
        assert drag_out.physical_click_count == 1
        assert len(driver.drags) == 1

        driver.drags.clear()
        oob_drag = _execute_step_ptc_detailed(
            ptc_src="ctx.pointer_drag(200, 300, 1200, 700)\nctx.pointer_click(500, 500)\n",
            matched=matched,
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=driver,  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
        )
        assert oob_drag.status == "oob_rejected"
        assert driver.drags == []
        assert driver.clicks == []
    finally:
        await runtime.stop()


def test_ledger_dual_frame_interleaved_and_image_free_history() -> None:
    ledger = PrefixLockedLedger(
        system_prompt_override="Skydive system prompt",
        user_anchor="Window: DemoApp\nGoal: Finish workflow",
        auto_compact_header=False,
    )
    ledger.append_turn(
        "act[(500,740),(690,558)]: Countered adversary move while keeping intact high-value set",
        "step=1 obs=Primary controls visible | status=ok clicks=2 delta=major effect=succeeded",
    )
    req = ledger.build_request_messages(
        "CURR_B64",
        "Frame 2 (NOW): decide next step.",
        prev_frame_b64="PREV_B64",
    )
    roles = [str(m["role"]) for m in req]
    assert roles == ["system", "user", "assistant", "user"]
    tail = req[-1]["content"]
    assert isinstance(tail, list)
    assert [b["type"] for b in tail] == ["text", "image_url", "text", "image_url"]
    assert tail[1]["image_url"]["url"] == "data:image/jpeg;base64,PREV_B64"
    assert tail[3]["image_url"]["url"] == "data:image/jpeg;base64,CURR_B64"
    assert "Frame 1" in tail[0]["text"]
    assert "Frame 2" in tail[2]["text"]
    # Stored history remains 100% text-only and retains rich assistant reasoning (>90 chars).
    assert all(type(m["content"]) is str for m in ledger.messages)
    assert "keeping intact high-value set" in ledger.messages[2]["content"]
