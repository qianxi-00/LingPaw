"""Offline tests for the five-unit thread-isolated BrainRuntime (plan §3.1, §4.1, §6.1)."""

from __future__ import annotations

import asyncio
import time

import cv2
import numpy as np
import pytest

from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.action_executor import ExecutionRecord
from lingpaw.safety.models import (
    ActionEnvelope,
    ActionKind,
    MatchPhase,
    SemanticAction,
    StateSnapshot,
    TargetSignature,
    VerifyStatus,
)
from lingpaw.safety.touch_guard import MockEmulatorDriver


def _fixed_cursor() -> tuple[int, int]:
    """Deterministic cursor stub so ambient developer mouse motion never flakes tests."""
    return (500, 500)


def _make_prep_snapshot(
    frame_id: int,
    state_revision: int,
    *,
    phase: MatchPhase = MatchPhase.PVP_PREP,
    target: TargetSignature | None = None,
) -> StateSnapshot:
    sig = target or TargetSignature(label="shop_slot_0", slot_index=0, expected_cost=2)
    return StateSnapshot(
        frame_id=frame_id,
        state_revision=state_revision,
        phase=phase,
        captured_at_monotonic=time.monotonic(),
        target_signatures={sig.label: sig},
    )


def _make_envelope(
    runtime: BrainRuntime,
    *,
    action_id: str,
    action: SemanticAction,
    grant_id: str | None,
    phase: MatchPhase = MatchPhase.PVP_PREP,
    target: TargetSignature | None = None,
    ttl_s: float = 5.0,
) -> ActionEnvelope:
    snap = runtime.visual_pool.get_latest_snapshot()
    sig = target or TargetSignature(label="shop_slot_0", slot_index=0, expected_cost=2)
    return ActionEnvelope(
        action_id=action_id,
        action=action,
        expected_session=runtime.stop_signal.session_counter,
        frame_id=snap.frame_id,
        state_revision=snap.state_revision,
        expected_phase=phase,
        expires_at_monotonic=time.monotonic() + ttl_s,
        target_identity=sig,
        grant_id=grant_id,
    )


@pytest.mark.asyncio
async def test_five_unit_thread_isolation_and_monotonic_snapshots() -> None:
    """AsyncIO loop, InputGuard, VisualPool, and ActionExecutor must run on 4 distinct threads."""
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_prep_snapshot,
        cursor_pos_getter=_fixed_cursor,
    )

    await runtime.start()
    try:
        report = runtime.thread_isolation_report()
        assert set(report.keys()) == {
            "asyncio_loop",
            "native_input_guard",
            "visual_pool",
            "action_executor",
        }
        tids = list(report.values())
        assert all(tid is not None for tid in tids), f"Expected all thread IDs active: {report}"
        assert len(set(tids)) == 4, f"Threads must be strictly isolated: {report}"

        # Verify VisualPerceptionPool advances frame_id & state_revision monotonically
        snap1 = runtime.visual_pool.get_latest_snapshot()
        snap2 = await runtime.visual_pool.capture_async()
        snap3 = runtime.visual_pool.capture_fresh_snapshot()
        assert snap1.frame_id < snap2.frame_id < snap3.frame_id
        assert snap1.state_revision < snap2.state_revision < snap3.state_revision
        assert runtime.visual_pool.get_latest_snapshot().frame_id == snap3.frame_id

        # Execute an action via AsyncPlanner (Unit 4) and confirm Unit 5 ran on its own thread
        grant = runtime.authorize_single_match("isolation_test")
        tap = SemanticAction(kind=ActionKind.TAP, name="buy_slot_0", x=480, y=960)
        env = _make_envelope(runtime, action_id="iso-1", action=tap, grant_id=grant.grant_id)
        record = await runtime.planner.submit_envelope(env)
        assert record.status is VerifyStatus.VERIFIED
        assert record.executor_thread_ident == report["action_executor"]
        assert record.executor_thread_ident != report["asyncio_loop"]
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_asyncio_loop_stays_responsive_during_slow_visual_and_drag() -> None:
    """Event-loop tick jitter must stay < 25ms during 80ms CV work + 120ms executor drag."""
    driver = MockEmulatorDriver()
    blank_frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    slow_visual_enabled = False

    def slow_cv_producer(frame_id: int, state_revision: int) -> StateSnapshot:
        if slow_visual_enabled:
            # Perform real OpenCV work (releases GIL) for at least 80ms on VisualPool thread
            deadline = time.monotonic() + 0.080
            while time.monotonic() < deadline:
                cv2.GaussianBlur(blank_frame, (9, 9), 0)
        return _make_prep_snapshot(frame_id, state_revision)

    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=slow_cv_producer,
        heartbeat_timeout_s=2.5,
        cursor_pos_getter=_fixed_cursor,
    )

    await runtime.start()
    try:
        grant = runtime.authorize_single_match("jitter_test")
        slow_visual_enabled = True

        # Probe AsyncIO event-loop tick jitter while slow CV (80ms) and slow drag (120ms) run
        tick_interval_s = 0.010
        max_jitter_s = 0.0
        probe_done = asyncio.Event()

        async def jitter_probe() -> None:
            nonlocal max_jitter_s
            while not probe_done.is_set():
                t0 = time.monotonic()
                await asyncio.sleep(tick_interval_s)
                elapsed = time.monotonic() - t0
                jitter = max(0.0, elapsed - tick_interval_s)
                if jitter > max_jitter_s:
                    max_jitter_s = jitter

        drag_action = SemanticAction(
            kind=ActionKind.DRAG,
            name="move_unit",
            x=400,
            y=700,
            end_x=800,
            end_y=450,
            drag_steps=10,
            step_delay_s=0.012,  # >= 120ms segmented drag
        )
        env = _make_envelope(
            runtime,
            action_id="drag-120ms",
            action=drag_action,
            grant_id=grant.grant_id,
        )

        probe_task = asyncio.create_task(jitter_probe())
        t_start = time.monotonic()
        visual_task = asyncio.create_task(runtime.visual_pool.capture_async())
        drag_task = asyncio.create_task(runtime.planner.submit_envelope(env))

        snap, record = await asyncio.gather(visual_task, drag_task)
        total_wall_s = time.monotonic() - t_start
        probe_done.set()
        await probe_task

        assert snap.frame_id >= 2
        assert record.status is VerifyStatus.VERIFIED
        assert record.dispatched_at is not None
        assert (record.finished_at - record.dispatched_at) >= 0.115
        # Parallel execution proves visual work and drag ran concurrently off the event loop
        assert total_wall_s >= 0.115
        assert max_jitter_s < 0.025, (
            f"AsyncIO tick jitter exceeded 25ms: {max_jitter_s * 1000:.2f}ms"
        )
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_heartbeat_timeout_interrupts_active_drag_under_50ms_and_releases_contacts() -> None:
    """Heartbeat watchdog (0.12s) must fire stop, revoke grant, abort drag < 50ms, 0 contacts."""
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_prep_snapshot,
        heartbeat_timeout_s=0.12,
        heartbeat_poll_interval_s=0.005,
        cursor_pos_getter=_fixed_cursor,
    )

    await runtime.start()
    try:
        grant = runtime.authorize_single_match("heartbeat_timeout_test")
        assert runtime.input_guard.is_armed is True
        assert runtime.heartbeat_watchdog.is_armed is True

        # Long segmented drag (~500ms) that will still be active when 0.12s heartbeat expires
        long_drag = SemanticAction(
            kind=ActionKind.DRAG,
            name="long_board_drag",
            x=300,
            y=800,
            end_x=1000,
            end_y=400,
            drag_steps=25,
            step_delay_s=0.020,
        )
        env = _make_envelope(
            runtime,
            action_id="drag-hb-abort",
            action=long_drag,
            grant_id=grant.grant_id,
        )

        # Submit drag without sending any heartbeats
        drag_task = asyncio.create_task(runtime.planner.submit_envelope(env))

        # Wait briefly until drag has actually pressed down on the mock driver
        deadline = time.monotonic() + 0.08
        while time.monotonic() < deadline and not driver.events:
            await asyncio.sleep(0.002)
        assert any(op == "touch_down" for _, op, _, _, _ in driver.events)

        record = await asyncio.wait_for(drag_task, timeout=1.0)

        assert runtime.stop_signal.is_stopped is True
        assert runtime.stop_signal.last_reason == "heartbeat_timeout"
        assert runtime.stop_signal.last_triggered_at_monotonic is not None

        assert runtime.grant_manager.current_grant() is None
        assert runtime.grant_manager.last_revoke_reason == "heartbeat_timeout"
        assert runtime.input_guard.is_armed is False
        assert runtime.heartbeat_watchdog.is_armed is False

        assert record.status is VerifyStatus.CANCELLED
        assert record.cancel_reason == "stopped"
        assert record.cleanup_clean is True

        interrupt_latency_s = record.finished_at - runtime.stop_signal.last_triggered_at_monotonic
        assert interrupt_latency_s < 0.050, (
            f"Heartbeat drag interruption took {interrupt_latency_s * 1000:.2f}ms (>= 50ms)"
        )
        assert runtime.touch_guard.active_contacts == frozenset()
        assert any(op == "touch_up" for _, op, _, _, _ in driver.events)
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_end_screen_transition_auto_revokes_grant_and_blocks_subsequent_actions() -> None:
    """EndScreen -> Idle must automatically revoke SingleMatchGrant and reject follow-up actions."""
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_prep_snapshot,
        heartbeat_timeout_s=2.5,
        cursor_pos_getter=_fixed_cursor,
    )

    await runtime.start()
    try:
        grant = runtime.authorize_single_match("end_screen_test")
        runtime.on_phase_observed(MatchPhase.PVP_PREP)

        tap = SemanticAction(kind=ActionKind.TAP, name="buy_slot_0", x=480, y=960)
        first_env = _make_envelope(
            runtime,
            action_id="pre-end",
            action=tap,
            grant_id=grant.grant_id,
        )
        first_record = await runtime.planner.submit_envelope(first_env)
        assert first_record.status is VerifyStatus.VERIFIED
        events_before_end = len(driver.events)
        assert events_before_end > 0

        # Transition to EndScreen -> automatic revocation to Idle & disarm input guard
        runtime.on_phase_observed(MatchPhase.END_SCREEN)
        assert runtime.current_phase is MatchPhase.IDLE
        assert runtime.grant_manager.current_grant() is None
        assert runtime.grant_manager.last_revoke_reason == "phase_transition:end_screen"
        assert runtime.input_guard.is_armed is False
        assert runtime.heartbeat_watchdog.is_armed is False

        # Subsequent action reusing the old grant must be blocked before touching driver
        second_env = _make_envelope(
            runtime,
            action_id="post-end-blocked",
            action=tap,
            grant_id=grant.grant_id,
        )
        second_record = await runtime.planner.submit_envelope(second_env)
        assert second_record.status is VerifyStatus.CANCELLED
        assert second_record.cancel_reason == "grant_invalid"
        assert second_record.dispatched_at is None
        assert len(driver.events) == events_before_end
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_async_planner_background_task_submits_via_non_blocking_future() -> None:
    """Unit 4 AsyncPlanner background task reads latest snapshot and submits envelopes to Unit 5."""
    driver = MockEmulatorDriver()
    records: list[ExecutionRecord] = []
    submitted_once = False
    got_record = asyncio.Event()

    runtime: BrainRuntime | None = None

    async def planner_step(snap: StateSnapshot) -> ActionEnvelope | None:
        nonlocal submitted_once
        assert runtime is not None
        grant = runtime.grant_manager.current_grant()
        if submitted_once or grant is None:
            return None
        submitted_once = True
        tap = SemanticAction(kind=ActionKind.TAP, name="planner_tap", x=600, y=900)
        sig = TargetSignature(label="shop_slot_0", slot_index=0, expected_cost=2)
        return ActionEnvelope(
            action_id="bg-plan-1",
            action=tap,
            expected_session=runtime.stop_signal.session_counter,
            frame_id=snap.frame_id,
            state_revision=snap.state_revision,
            expected_phase=MatchPhase.PVP_PREP,
            expires_at_monotonic=time.monotonic() + 5.0,
            target_identity=sig,
            grant_id=grant.grant_id,
        )

    def on_record(rec: ExecutionRecord) -> None:
        records.append(rec)
        got_record.set()

    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_prep_snapshot,
        planner_step=planner_step,
        planner_tick_interval_s=0.01,
        on_execution_record=on_record,
        cursor_pos_getter=_fixed_cursor,
    )

    await runtime.start()
    try:
        assert runtime.planner.is_running is True
        runtime.authorize_single_match("bg_planner_test")
        await asyncio.wait_for(got_record.wait(), timeout=1.0)
        assert len(records) == 1
        assert records[0].action_id == "bg-plan-1"
        assert records[0].status is VerifyStatus.VERIFIED
    finally:
        await runtime.stop()
        assert runtime.planner.is_running is False


@pytest.mark.asyncio
async def test_record_heartbeat_keeps_session_alive_and_emergency_stop_disarms() -> None:
    """Periodic heartbeats prevent timeout; explicit trigger_emergency_stop revokes & disarms."""
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_prep_snapshot,
        heartbeat_timeout_s=0.10,
        heartbeat_poll_interval_s=0.005,
        cursor_pos_getter=_fixed_cursor,
    )

    await runtime.start()
    try:
        grant = runtime.authorize_single_match("heartbeat_keepalive_test")
        # Keep sending heartbeats well past the 0.10s timeout window
        for _ in range(5):
            await asyncio.sleep(0.03)
            runtime.record_heartbeat()

        assert runtime.stop_signal.is_stopped is False
        assert runtime.grant_manager.is_valid(grant.grant_id) is True
        assert runtime.input_guard.is_armed is True

        # Explicit emergency stop revokes grant, sets stop signal, and disarms guards
        runtime.trigger_emergency_stop("ui_stop_button")
        assert runtime.stop_signal.is_stopped is True
        assert runtime.stop_signal.last_reason == "ui_stop_button"
        assert runtime.grant_manager.current_grant() is None
        assert runtime.input_guard.is_armed is False
        assert runtime.heartbeat_watchdog.is_armed is False
        assert runtime.current_phase is MatchPhase.STOPPED
    finally:
        await runtime.stop()
