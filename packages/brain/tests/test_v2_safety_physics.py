"""Offline v2 safety physics, manual-mode escape hotkey, and live-status tests (R-V2-05/06/11)."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.action_executor import SingleConsumerActionExecutor
from lingpaw.safety.models import (
    ActionEnvelope,
    ActionKind,
    MatchPhase,
    SemanticAction,
    SingleMatchGrantManager,
    StateSnapshot,
    TargetSignature,
    VerifyStatus,
)
from lingpaw.safety.native_input_guard import (
    ESCAPE_HOTKEY_ID,
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    MOUSE_MOVE_RELATIVE,
    RAWINPUT,
    RI_MOUSE_LEFT_BUTTON_DOWN,
    RIM_TYPEKEYBOARD,
    RIM_TYPEMOUSE,
    VK_ESCAPE,
    VK_F12,
    VK_PAUSE,
    WM_HOTKEY,
    WM_KEYDOWN,
    NativeInputGuard,
)
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import IdempotentTouchGuard, MockEmulatorDriver
from lingpaw.server.protocol import (
    ProtocolValidationError,
    build_hello,
    build_state_update,
    validate_message,
)
from lingpaw.server.ws_server import create_brain_app

TEST_OWNER_TOKEN = "b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90a1"
PHYSICAL_HANDLE = 0x12345


class _StubPerception:
    def __init__(self, snap: StateSnapshot) -> None:
        self._lock = threading.Lock()
        self._snap = snap

    def set_latest(self, snap: StateSnapshot) -> None:
        with self._lock:
            self._snap = snap

    def get_latest_snapshot(self) -> StateSnapshot:
        with self._lock:
            return self._snap

    def capture_fresh_snapshot(self) -> StateSnapshot:
        with self._lock:
            return self._snap


def _make_snapshot(
    frame_id: int = 1,
    state_revision: int = 1,
    *,
    phase: MatchPhase = MatchPhase.PVP_PREP,
    target: TargetSignature | None = None,
) -> StateSnapshot:
    sig = target or TargetSignature(label="shop_slot_0", slot_index=0)
    return StateSnapshot(
        frame_id=frame_id,
        state_revision=state_revision,
        phase=phase,
        captured_at_monotonic=time.monotonic(),
        target_signatures={sig.label: sig},
    )


def _make_envelope(
    action: SemanticAction,
    *,
    action_id: str,
    session: int,
    grant_id: str | None,
    phase: MatchPhase = MatchPhase.PVP_PREP,
    target: TargetSignature | None = None,
    ttl_s: float = 10.0,
) -> ActionEnvelope:
    sig = target or TargetSignature(label="shop_slot_0", slot_index=0)
    return ActionEnvelope(
        action_id=action_id,
        action=action,
        expected_session=session,
        frame_id=1,
        state_revision=1,
        expected_phase=phase,
        expires_at_monotonic=time.monotonic() + ttl_s,
        target_identity=sig,
        grant_id=grant_id,
    )


def test_three_stage_drag_timing_and_tap_hold_ms() -> None:
    """DRAG enforces pickup_hold_ms -> glide -> drop_hover_ms; TAP honors action.hold_ms."""
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant("v2_physics")
    perception = _StubPerception(_make_snapshot())

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
        tap_hold_s=0.005,
    )
    executor.start()
    try:
        session = stop_signal.session_counter

        # 1. Three-stage DRAG: 60ms pickup + 5 * 16ms glide (80ms) + 70ms drop hover (~210ms)
        drag = SemanticAction(
            kind=ActionKind.DRAG,
            name="equip_item",
            x=100,
            y=200,
            end_x=600,
            end_y=500,
            drag_steps=5,
            step_delay_s=0.016,
            pickup_hold_ms=60.0,
            drop_hover_ms=70.0,
        )
        rec_drag = executor.submit(
            _make_envelope(drag, action_id="drag-3stage", session=session, grant_id=grant.grant_id)
        ).result(timeout=2.0)

        assert rec_drag.status is VerifyStatus.VERIFIED
        assert rec_drag.cleanup_clean is True
        assert guard.active_contacts == frozenset()

        downs = [e for e in driver.events if e[1] == "touch_down"]
        ups = [e for e in driver.events if e[1] == "touch_up"]
        assert len(downs) == 6  # start + 5 interpolated steps
        assert len(ups) == 1
        assert (downs[0][3], downs[0][4]) == (100, 200)
        assert (downs[-1][3], downs[-1][4]) == (600, 500)

        # Stage 1: pickup hold between start down and first move step >= 60ms
        pickup_elapsed_s = downs[1][0] - downs[0][0]
        assert pickup_elapsed_s >= 0.055, f"pickup_hold too short: {pickup_elapsed_s * 1000:.1f}ms"

        # Stage 2: glide across remaining steps
        glide_elapsed_s = downs[-1][0] - downs[1][0]
        assert glide_elapsed_s >= 0.055, f"glide too short: {glide_elapsed_s * 1000:.1f}ms"

        # Stage 3: drop hover between final point and touch_up >= 70ms
        drop_elapsed_s = ups[0][0] - downs[-1][0]
        assert drop_elapsed_s >= 0.060, f"drop_hover too short: {drop_elapsed_s * 1000:.1f}ms"

        # 2. TAP with explicit hold_ms=70 overrides tap_hold_s=0.005
        prev_event_count = len(driver.events)
        tap = SemanticAction(kind=ActionKind.TAP, name="buy_xp", x=200, y=900, hold_ms=70.0)
        rec_tap = executor.submit(
            _make_envelope(tap, action_id="tap-70ms", session=session, grant_id=grant.grant_id)
        ).result(timeout=2.0)
        assert rec_tap.status is VerifyStatus.VERIFIED

        tap_events = driver.events[prev_event_count:]
        tap_downs = [e for e in tap_events if e[1] == "touch_down"]
        tap_ups = [e for e in tap_events if e[1] == "touch_up"]
        assert len(tap_downs) == 1
        assert len(tap_ups) == 1
        tap_hold_elapsed = tap_ups[0][0] - tap_downs[0][0]
        assert tap_hold_elapsed >= 0.060, f"tap hold_ms too short: {tap_hold_elapsed * 1000:.1f}ms"
    finally:
        executor.stop()


def test_min_post_release_gap_after_400ms_drag() -> None:
    """After a 400ms drag finishes touch_up, min_post_release_gap_s=0.13 delays the next touch."""
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant("v2_post_gap")
    perception = _StubPerception(_make_snapshot())

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
        tap_hold_s=0.005,
        min_post_release_gap_s=0.13,
    )
    executor.start()
    try:
        session = stop_signal.session_counter
        # 400ms drag: already exceeds 340ms MIN_INTERVAL_SECONDS by the time touch_up completes.
        drag_400ms = SemanticAction(
            kind=ActionKind.DRAG,
            name="move_unit",
            x=300,
            y=800,
            end_x=700,
            end_y=500,
            drag_steps=10,
            step_delay_s=0.024,
            pickup_hold_ms=80.0,
            drop_hover_ms=80.0,
        )
        follow_tap = SemanticAction(kind=ActionKind.TAP, name="buy_xp", x=180, y=920, hold_ms=15.0)

        fut1 = executor.submit(
            _make_envelope(
                drag_400ms, action_id="drag-400", session=session, grant_id=grant.grant_id
            )
        )
        fut2 = executor.submit(
            _make_envelope(
                follow_tap, action_id="tap-after", session=session, grant_id=grant.grant_id
            )
        )

        rec1 = fut1.result(timeout=3.0)
        rec2 = fut2.result(timeout=3.0)
        assert rec1.status is VerifyStatus.VERIFIED
        assert rec2.status is VerifyStatus.VERIFIED

        # Find the drag's touch_up and the subsequent tap's touch_down
        ups = [e for e in driver.events if e[1] == "touch_up"]
        assert len(ups) == 2
        drag_up_ts = ups[0][0]
        tap_down_events = [e for e in driver.events if e[1] == "touch_down" and e[0] >= drag_up_ts]
        assert len(tap_down_events) == 1
        post_release_gap_s = tap_down_events[0][0] - drag_up_ts
        assert post_release_gap_s >= 0.125, (
            f"Expected >= 130ms post-release gap, got {post_release_gap_s * 1000:.1f}ms"
        )
    finally:
        executor.stop()


def test_wait_action_consumes_zero_quota_and_aborts_under_30ms() -> None:
    """ActionKind.WAIT touches no driver, uses zero rate quota, and aborts < 30ms on stop."""
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant("v2_wait")
    perception = _StubPerception(_make_snapshot())

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
        tap_hold_s=0.005,
    )
    executor.start()
    try:
        session = stop_signal.session_counter

        # 1. Execute WAIT without touching driver or consuming rate timestamps
        wait_short = SemanticAction(kind=ActionKind.WAIT, name="wait_orb", x=0, y=0, wait_ms=50.0)
        t0 = time.monotonic()
        rec_wait = executor.submit(
            _make_envelope(wait_short, action_id="wait-1", session=session, grant_id=grant.grant_id)
        ).result(timeout=1.0)
        elapsed_s = time.monotonic() - t0

        assert rec_wait.status is VerifyStatus.VERIFIED
        assert rec_wait.cancel_reason is None
        assert elapsed_s >= 0.045
        assert driver.events == []
        assert len(executor._normal_action_timestamps) == 0

        # 2. Immediately following TAP must dispatch with zero rate-limit delay
        tap = SemanticAction(kind=ActionKind.TAP, name="collect_orb", x=500, y=450)
        t_tap = time.monotonic()
        rec_tap = executor.submit(
            _make_envelope(
                tap, action_id="tap-after-wait", session=session, grant_id=grant.grant_id
            )
        ).result(timeout=1.0)
        assert rec_tap.status is VerifyStatus.VERIFIED
        assert rec_tap.dispatched_at is not None
        assert (rec_tap.dispatched_at - t_tap) < 0.08
        assert len(executor._normal_action_timestamps) == 1

        # 3. Long WAIT aborts in < 30ms when StopSignal fires
        wait_long = SemanticAction(kind=ActionKind.WAIT, name="wait_long", x=0, y=0, wait_ms=2000.0)
        fut_long = executor.submit(
            _make_envelope(
                wait_long, action_id="wait-abort", session=session, grant_id=grant.grant_id
            )
        )
        time.sleep(0.025)
        stop_t = time.monotonic()
        stop_signal.trigger_stop("escape_hotkey")
        rec_abort = fut_long.result(timeout=1.0)

        abort_ms = (rec_abort.finished_at - stop_t) * 1000.0
        assert abort_ms < 30.0, f"WAIT stop abort too slow: {abort_ms:.2f}ms"
        assert rec_abort.status is VerifyStatus.CANCELLED
        assert rec_abort.cancel_reason == "stopped"
        assert rec_abort.cleanup_clean is True
        # No extra driver events from either WAIT
        assert len([e for e in driver.events if e[1] == "touch_down"]) == 1
    finally:
        executor.stop()


def test_local_pre_dispatch_check_for_batch_steps_gt_zero() -> None:
    """batch_step_index > 0 uses local_pre_dispatch_check instead of stale VLM target match."""
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant("v2_local_check")

    orig_sig = TargetSignature(label="shop_slot_0", slot_index=0)
    stale_sig = TargetSignature(label="other_target", slot_index=9)
    perception = _StubPerception(_make_snapshot(phase=MatchPhase.PVP_PREP, target=orig_sig))

    local_calls: list[tuple[str, int]] = []
    local_result: list[str | None] = [None]

    def local_check(env: ActionEnvelope) -> str | None:
        local_calls.append((env.action_id, env.action.batch_step_index))
        return local_result[0]

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
        tap_hold_s=0.002,
        local_pre_dispatch_check=local_check,
    )
    executor.start()
    try:
        session = stop_signal.session_counter

        # Step 0 keeps full latest_snap check: mismatched target cancels with stale_target
        step0_bad = SemanticAction(
            kind=ActionKind.TAP, name="buy_0", x=400, y=900, batch_step_index=0
        )
        rec0_bad = executor.submit(
            _make_envelope(
                step0_bad,
                action_id="step0-stale",
                session=session,
                grant_id=grant.grant_id,
                target=stale_sig,
            )
        ).result(timeout=1.0)
        assert rec0_bad.status is VerifyStatus.CANCELLED
        assert rec0_bad.cancel_reason == "stale_target"
        assert local_calls == []

        # Step 1 skips stale VLM target match and invokes local_pre_dispatch_check -> VERIFIED
        step1_ok = SemanticAction(
            kind=ActionKind.TAP, name="buy_1", x=550, y=900, batch_step_index=1
        )
        rec1_ok = executor.submit(
            _make_envelope(
                step1_ok,
                action_id="step1-ok",
                session=session,
                grant_id=grant.grant_id,
                target=stale_sig,
            )
        ).result(timeout=2.0)
        assert rec1_ok.status is VerifyStatus.VERIFIED
        assert local_calls == [("step1-ok", 1)]

        # Step 2 cancels when local_pre_dispatch_check detects a modal popup shift
        local_result[0] = "modal_popup_shift"
        step2_modal = SemanticAction(
            kind=ActionKind.TAP, name="buy_2", x=700, y=900, batch_step_index=2
        )
        rec2_modal = executor.submit(
            _make_envelope(
                step2_modal,
                action_id="step2-modal",
                session=session,
                grant_id=grant.grant_id,
                target=orig_sig,
            )
        ).result(timeout=2.0)
        assert rec2_modal.status is VerifyStatus.CANCELLED
        assert rec2_modal.cancel_reason == "modal_popup_shift"
        assert rec2_modal.dispatched_at is None
        assert local_calls == [("step1-ok", 1), ("step2-modal", 2)]
        assert len([e for e in driver.events if e[1] == "touch_down"]) == 1
    finally:
        executor.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 RegisterHotKey requires Windows")
def test_manual_mode_ignores_mouse_keys_and_wm_hotkey_triggers_escape_stop() -> None:
    """In manual mode, mouse/keys never trigger stop; WM_HOTKEY fires escape_hotkey < 50ms."""
    stop_signal = StopSignal()
    cursor_calls = 0

    def counting_cursor() -> tuple[int, int]:
        nonlocal cursor_calls
        cursor_calls += 1
        return (100 + cursor_calls * 50, 100)

    guard = NativeInputGuard(
        stop_signal,
        takeover_mode="manual",
        poll_interval_ms=15,
        cursor_pos_getter=counting_cursor,
    )
    guard.start()
    try:
        assert guard.is_running
        assert guard.takeover_mode == "manual"
        assert guard.active_escape_hotkey in {"Ctrl+Shift+F12", "Ctrl+Alt+Pause"}

        guard.arm()
        assert guard.is_armed
        # Manual mode must NEVER poll GetCursorPos
        time.sleep(0.05)
        assert cursor_calls == 0

        # Physical keys, mouse moves, buttons, and RAWINPUT packets must all be ignored
        assert guard.dispatch_key_down(VK_ESCAPE, PHYSICAL_HANDLE) is None
        assert guard.dispatch_key_down(0x41, PHYSICAL_HANDLE) is None
        assert guard.dispatch_mouse_relative(500, 500, PHYSICAL_HANDLE) is None
        assert guard.dispatch_mouse_button(RI_MOUSE_LEFT_BUTTON_DOWN, PHYSICAL_HANDLE) is None
        assert guard.poll_cursor_once() is None

        raw_key = RAWINPUT()
        raw_key.header.dwType = RIM_TYPEKEYBOARD
        raw_key.header.hDevice = PHYSICAL_HANDLE
        raw_key.data.keyboard.Message = WM_KEYDOWN
        raw_key.data.keyboard.VKey = VK_ESCAPE
        assert guard.dispatch_raw_input(raw_key) is None

        raw_mouse = RAWINPUT()
        raw_mouse.header.dwType = RIM_TYPEMOUSE
        raw_mouse.header.hDevice = PHYSICAL_HANDLE
        raw_mouse.data.mouse.usFlags = MOUSE_MOVE_RELATIVE
        raw_mouse.data.mouse.lLastX = 200
        raw_mouse.data.mouse.lLastY = 200
        assert guard.dispatch_raw_input(raw_mouse) is None
        assert not stop_signal.is_stopped

        # Post real WM_HOTKEY to the live Win32 message-pump window
        assert guard._hwnd is not None
        t0 = time.perf_counter()
        posted = guard._win32.user32.PostMessageW(guard._hwnd, WM_HOTKEY, ESCAPE_HOTKEY_ID, 0)
        assert posted
        assert stop_signal.event.wait(timeout=0.5)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert stop_signal.is_stopped is True
        assert stop_signal.last_reason == "escape_hotkey"
        assert guard.is_armed is False
        assert elapsed_ms < 50.0, f"WM_HOTKEY stop latency too high: {elapsed_ms:.2f}ms"
    finally:
        assert guard.stop(timeout=1.0)
        assert guard.active_escape_hotkey is None
        assert not guard.is_running


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 RegisterHotKey requires Windows")
def test_manual_mode_hotkey_fallback_and_no_crash_when_all_occupied(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When Ctrl+Shift+F12 fails, fallback to Ctrl+Alt+Pause; if both fail, warn & never crash."""
    caplog.set_level(logging.WARNING, logger="lingpaw.safety.native_input_guard")

    # Case 1: primary fails (returns 0), fallback succeeds (returns 1)
    stop_signal = StopSignal()
    guard = NativeInputGuard(stop_signal, takeover_mode="manual")
    reg_calls: list[tuple[int, int, int]] = []
    unreg_calls: list[int] = []

    def fake_register(_hwnd: int, hotkey_id: int, fs_modifiers: int, vk: int) -> int:
        reg_calls.append((hotkey_id, fs_modifiers, vk))
        if vk == VK_F12:
            return 0
        return 1

    def fake_unregister(_hwnd: int, hotkey_id: int) -> int:
        unreg_calls.append(hotkey_id)
        return 1

    guard._win32.user32 = _FakeHotKeyUser32(
        guard._win32.user32,
        register_fn=fake_register,
        unregister_fn=fake_unregister,
    )
    guard.start()
    try:
        assert guard.active_escape_hotkey == "Ctrl+Alt+Pause"
        assert reg_calls == [
            (ESCAPE_HOTKEY_ID, MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, VK_F12),
            (ESCAPE_HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_PAUSE),
        ]
        assert any("falling back to Ctrl+Alt+Pause" in rec.message for rec in caplog.records)
    finally:
        assert guard.stop(timeout=1.0)
    assert unreg_calls == [ESCAPE_HOTKEY_ID]

    # Case 2: both hotkeys fail -> warning logged, active_escape_hotkey is None, no crash
    caplog.clear()
    guard2 = NativeInputGuard(StopSignal(), takeover_mode="manual")
    unreg_calls_2: list[int] = []
    guard2._win32.user32 = _FakeHotKeyUser32(
        guard2._win32.user32,
        register_fn=lambda _h, _id, _m, _vk: 0,
        unregister_fn=lambda _h, hid: (unreg_calls_2.append(hid) or 1),
    )
    guard2.start()
    try:
        assert guard2.is_running
        assert guard2.active_escape_hotkey is None
        assert any("continuing without global hotkey" in rec.message for rec in caplog.records)
    finally:
        assert guard2.stop(timeout=1.0)
    assert unreg_calls_2 == []


class _FakeHotKeyUser32:
    """Proxy wrapping real user32 while intercepting RegisterHotKey/UnregisterHotKey."""

    def __init__(self, real_u32: Any, *, register_fn: Any, unregister_fn: Any) -> None:
        self._real = real_u32
        self._register_fn = register_fn
        self._unregister_fn = unregister_fn

    def RegisterHotKey(self, hwnd: int, hotkey_id: int, fs_modifiers: int, vk: int) -> int:
        return int(self._register_fn(hwnd, hotkey_id, fs_modifiers, vk))

    def UnregisterHotKey(self, hwnd: int, hotkey_id: int) -> int:
        return int(self._unregister_fn(hwnd, hotkey_id))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_state_update_protocol_and_ws_broadcast_with_v2_live_status() -> None:
    """state_update carries thought_pill, active_batch, and takeover_mode through WS cleanly."""
    # Direct builder validation (with and without optional fields)
    msg_full = build_state_update(
        seq=1,
        phase="pvp_prep",
        session_counter=2,
        grant_active=True,
        grant_id="grant-xyz",
        is_stopped=False,
        last_stop_reason=None,
        frame_id=5,
        state_revision=5,
        thought_pill="3-2 稳50利息，先买巴德和璐璐" + "x" * 100,  # truncated to 80
        active_batch="2/4 buy_xp" + "y" * 100,  # truncated to 64
        takeover_mode="manual",
    )
    validated = validate_message(msg_full)
    assert len(validated["payload"]["thought_pill"]) == 80
    assert len(validated["payload"]["active_batch"]) == 64
    assert validated["payload"]["takeover_mode"] == "manual"

    # Invalid takeover_mode must be rejected by strict schema
    bad_payload = dict(validated["payload"])
    bad_payload["takeover_mode"] = "invalid_mode"
    with pytest.raises(ProtocolValidationError):
        validate_message({**validated, "payload": bad_payload})

    # Live BrainRuntime(takeover_mode="manual") + WS broadcast_state()
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=lambda fid, rev: _make_snapshot(fid, rev),
        takeover_mode="manual",
        min_post_release_gap_s=0.13,
    )
    assert runtime.takeover_mode == "manual"
    assert runtime.thought_pill is None
    assert runtime.active_batch is None

    app = create_brain_app(runtime, TEST_OWNER_TOKEN)
    client = TestClient(app)

    hello = build_hello(TEST_OWNER_TOKEN, seq=0, client_nonce="v2_stage_nonce_01234567")
    with client.websocket_connect("/v1/session") as ws:
        ws.send_text(json.dumps(hello))
        ack = validate_message(json.loads(ws.receive_text()))
        assert ack["type"] == "hello_ack"

        init_state = validate_message(json.loads(ws.receive_text()))
        assert init_state["type"] == "state_update"
        assert init_state["payload"]["takeover_mode"] == "manual"
        assert init_state["payload"]["thought_pill"] is None
        assert init_state["payload"]["active_batch"] is None

        runtime.set_live_status(
            thought_pill="3-2 稳50利息，先买巴德和璐璐",
            active_batch="2/4 buy_xp",
        )
        assert runtime.thought_pill == "3-2 稳50利息，先买巴德和璐璐"
        assert runtime.active_batch == "2/4 buy_xp"

        # Trigger state broadcast through BrainApp.broadcast_state()
        sent = asyncio.run(app.broadcast_state())
        assert sent == 1
        pushed = validate_message(json.loads(ws.receive_text()))
        assert pushed["type"] == "state_update"
        assert pushed["payload"]["thought_pill"] == "3-2 稳50利息，先买巴德和璐璐"
        assert pushed["payload"]["active_batch"] == "2/4 buy_xp"
        assert pushed["payload"]["takeover_mode"] == "manual"

        # Broadcast with explicit override kwargs and verify clearing via set_live_status()
        sent2 = asyncio.run(
            app.broadcast_state(thought_pill="选秀提前量", active_batch="1/1 carousel")
        )
        assert sent2 == 1
        pushed2 = validate_message(json.loads(ws.receive_text()))
        assert pushed2["payload"]["thought_pill"] == "选秀提前量"
        assert pushed2["payload"]["active_batch"] == "1/1 carousel"

        runtime.set_live_status(thought_pill=None, active_batch=None)
        sent3 = asyncio.run(app.broadcast_state())
        assert sent3 == 1
        pushed3 = validate_message(json.loads(ws.receive_text()))
        assert pushed3["payload"]["thought_pill"] is None
        assert pushed3["payload"]["active_batch"] is None
