"""Offline concurrency, emergency-stop, touch-guard, and re-verification tests (M0-B)."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

from lingpaw.safety.action_executor import ExecutionRecord, SingleConsumerActionExecutor
from lingpaw.safety.models import (
    ActionEnvelope,
    ActionKind,
    DriverIoError,
    MatchPhase,
    SemanticAction,
    SingleMatchGrantManager,
    StateSnapshot,
    TargetSignature,
    VerifyStatus,
)
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import IdempotentTouchGuard, MockEmulatorDriver


class StubPerception:
    """Thread-safe stub implementing ``PerceptionProvider`` for deterministic offline tests."""

    def __init__(
        self,
        latest: StateSnapshot,
        fresh: StateSnapshot | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._latest = latest
        self._fresh = fresh
        self.fresh_capture_calls = 0

    def set_latest(self, snapshot: StateSnapshot) -> None:
        with self._lock:
            self._latest = snapshot

    def set_fresh(self, snapshot: StateSnapshot | None) -> None:
        with self._lock:
            self._fresh = snapshot

    def get_latest_snapshot(self) -> StateSnapshot:
        with self._lock:
            return self._latest

    def capture_fresh_snapshot(self) -> StateSnapshot:
        with self._lock:
            self.fresh_capture_calls += 1
            if self._fresh is not None:
                self._latest = self._fresh
            return self._latest


def _make_snapshot(
    *,
    phase: MatchPhase = MatchPhase.PVP_PREP,
    target: TargetSignature | None = None,
    captured_at: float | None = None,
    frame_id: int = 1,
    state_revision: int = 1,
) -> StateSnapshot:
    sig = target or TargetSignature(label="shop_slot_0", slot_index=0, expected_text="Ahri")
    return StateSnapshot(
        frame_id=frame_id,
        state_revision=state_revision,
        phase=phase,
        captured_at_monotonic=time.monotonic() if captured_at is None else captured_at,
        target_signatures={sig.label: sig},
    )


def _make_tap_envelope(
    *,
    action_id: str,
    session: int,
    grant_id: str | None,
    target: TargetSignature | None = None,
    phase: MatchPhase = MatchPhase.PVP_PREP,
    ttl_s: float = 15.0,
    is_resource_or_irreversible: bool = False,
) -> ActionEnvelope:
    sig = target or TargetSignature(label="shop_slot_0", slot_index=0, expected_text="Ahri")
    return ActionEnvelope(
        action_id=action_id,
        action=SemanticAction(
            kind=ActionKind.TAP,
            name="buy_shop_slot",
            x=420,
            y=920,
            is_resource_or_irreversible=is_resource_or_irreversible,
        ),
        expected_session=session,
        frame_id=1,
        state_revision=1,
        expected_phase=phase,
        expires_at_monotonic=time.monotonic() + ttl_s,
        target_identity=sig,
        grant_id=grant_id,
    )


def _make_drag_envelope(
    *,
    action_id: str,
    session: int,
    grant_id: str | None,
    drag_steps: int = 20,
    step_delay_s: float = 0.025,
    target: TargetSignature | None = None,
) -> ActionEnvelope:
    sig = target or TargetSignature(label="bench_0", slot_index=0)
    return ActionEnvelope(
        action_id=action_id,
        action=SemanticAction(
            kind=ActionKind.DRAG,
            name="move_unit",
            x=300,
            y=800,
            end_x=900,
            end_y=500,
            contact=1,
            drag_steps=drag_steps,
            step_delay_s=step_delay_s,
        ),
        expected_session=session,
        frame_id=1,
        state_revision=1,
        expected_phase=MatchPhase.PVP_PREP,
        expires_at_monotonic=time.monotonic() + 10.0,
        target_identity=sig,
        grant_id=grant_id,
    )


def test_rate_limit_concurrency_stress_8_threads_24_actions() -> None:
    """8 threads submitting 24 actions obey >=340ms spacing, <=3/1000ms, and single thread."""
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant("stress_match")
    perception = StubPerception(_make_snapshot())

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
        tap_hold_s=0.005,
    )
    executor.start()
    try:
        barrier = threading.Barrier(8)
        session = stop_signal.session_counter

        def producer(worker_idx: int) -> list[Future[ExecutionRecord]]:
            barrier.wait(timeout=2.0)
            futs: list[Future[ExecutionRecord]] = []
            for j in range(3):
                env = _make_tap_envelope(
                    action_id=f"w{worker_idx}-a{j}",
                    session=session,
                    grant_id=grant.grant_id,
                    ttl_s=30.0,
                )
                futs.append(executor.submit(env))
            return futs

        with ThreadPoolExecutor(max_workers=8) as pool:
            nested = list(pool.map(producer, range(8)))
        futures = [fut for group in nested for fut in group]
        assert len(futures) == 24

        records = [fut.result(timeout=20.0) for fut in futures]
        assert all(r.status is VerifyStatus.VERIFIED for r in records)
        assert all(r.cleanup_clean for r in records)

        # Every single normal action ran on ONE dedicated consumer thread != main thread.
        thread_idents = {r.executor_thread_ident for r in records}
        assert len(thread_idents) == 1
        assert executor.thread_ident is not None
        assert next(iter(thread_idents)) == executor.thread_ident
        assert executor.thread_ident != threading.get_ident()

        dispatched_times = sorted(
            r.dispatched_at for r in records if r.dispatched_at is not None
        )
        assert len(dispatched_times) == 24

        # Verify >= 340ms spacing between every consecutive pair.
        for prev_ts, cur_ts in zip(dispatched_times, dispatched_times[1:], strict=False):
            assert (cur_ts - prev_ts) >= SingleConsumerActionExecutor.MIN_INTERVAL_SECONDS - 1e-4

        # Verify NO sliding 1000ms window contains > 3 normal actions.
        for idx, start_ts in enumerate(dispatched_times):
            window_count = sum(
                1 for ts in dispatched_times[idx:] if (ts - start_ts) <= 1.0
            )
            assert window_count <= SingleConsumerActionExecutor.MAX_ACTIONS_PER_WINDOW

        # Cross-check driver-level touch_down timestamps obey the same rolling-window invariant.
        down_times = [ts for ts, op, _c, _x, _y in driver.events if op == "touch_down"]
        assert len(down_times) == 24
        for idx, start_ts in enumerate(down_times):
            window_count = sum(1 for ts in down_times[idx:] if (ts - start_ts) <= 1.0)
            assert window_count <= 3

        assert guard.active_contacts == frozenset()
    finally:
        executor.stop()


def test_mid_drag_emergency_stop_under_50ms_and_zero_subsequent_actions() -> None:
    """Mid-drag physical_esc aborts and releases contact < 50ms with 0 queued actions dispatched."""
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant()
    sig = TargetSignature(label="bench_0", slot_index=0)
    perception = StubPerception(_make_snapshot(target=sig))

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
    )
    executor.start()
    try:
        session = stop_signal.session_counter
        drag_fut = executor.submit(
            _make_drag_envelope(
                action_id="long-drag",
                session=session,
                grant_id=grant.grant_id,
                drag_steps=20,
                step_delay_s=0.03,
                target=sig,
            )
        )
        queued_futs = [
            executor.submit(
                _make_tap_envelope(
                    action_id=f"queued-{i}",
                    session=session,
                    grant_id=grant.grant_id,
                    target=sig,
                )
            )
            for i in range(5)
        ]

        # Wait until the drag is actively in flight (at least 2 touch_down points recorded).
        deadline = time.monotonic() + 2.0
        while len([e for e in driver.events if e[1] == "touch_down"]) < 2:
            assert time.monotonic() < deadline, "drag did not start in time"
            time.sleep(0.002)

        stop_t = time.monotonic()
        stop_signal.trigger_stop("physical_esc")

        drag_record = drag_fut.result(timeout=1.0)
        queued_records = [fut.result(timeout=1.0) for fut in queued_futs]

        abort_latency_ms = (drag_record.finished_at - stop_t) * 1000.0
        assert abort_latency_ms < 50.0, f"abort latency too high: {abort_latency_ms:.2f}ms"
        assert drag_record.status is VerifyStatus.CANCELLED
        assert drag_record.cancel_reason == "stopped"
        assert drag_record.cleanup_clean is True
        assert guard.active_contacts == frozenset()

        # Verify release touch_up occurred promptly and 0 subsequent normal actions ran.
        up_events = [e for e in driver.events if e[1] == "touch_up"]
        assert len(up_events) == 1
        assert (up_events[0][0] - stop_t) * 1000.0 < 50.0

        assert all(r.status is VerifyStatus.CANCELLED for r in queued_records)
        assert all(r.dispatched_at is None for r in queued_records)
        # Ensure drag was actually interrupted before finishing all 21 touch_down points.
        down_events = [e for e in driver.events if e[1] == "touch_down"]
        assert len(down_events) < 21
    finally:
        executor.stop()


def test_rate_wait_instant_wakeup_under_30ms() -> None:
    """Triggering StopSignal while consumer sleeps in rate wait cancels in < 30ms."""
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant()
    perception = StubPerception(_make_snapshot())

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
        tap_hold_s=0.002,
    )
    executor.start()
    try:
        session = stop_signal.session_counter
        rec1 = executor.submit(
            _make_tap_envelope(action_id="tap-1", session=session, grant_id=grant.grant_id)
        ).result(timeout=1.0)
        assert rec1.status is VerifyStatus.VERIFIED

        # Action 2 must enter the ~340ms rate-limit wait immediately.
        fut2 = executor.submit(
            _make_tap_envelope(action_id="tap-2", session=session, grant_id=grant.grant_id)
        )
        time.sleep(0.015)

        stop_t = time.monotonic()
        stop_signal.trigger_stop("physical_mouse_move")
        rec2 = fut2.result(timeout=1.0)

        wake_latency_ms = (rec2.finished_at - stop_t) * 1000.0
        assert wake_latency_ms < 30.0, f"rate-wait wakeup too slow: {wake_latency_ms:.2f}ms"
        assert rec2.status is VerifyStatus.CANCELLED
        assert rec2.cancel_reason == "stopped"
        assert rec2.dispatched_at is None
        assert len([e for e in driver.events if e[1] == "touch_down"]) == 1
    finally:
        executor.stop()


def test_touch_guard_failed_initial_press_does_not_pollute_active_contacts() -> None:
    driver = MockEmulatorDriver(fail_first_down=True)
    guard = IdempotentTouchGuard(driver)

    with pytest.raises(DriverIoError):
        guard.touch_down_or_move(1, 100, 200)

    assert guard.active_contacts == frozenset()
    assert guard.touch_down_calls == 1
    assert guard.release_all_active() is True
    assert guard.touch_up_calls == 0


def test_touch_guard_double_touch_up_is_idempotent() -> None:
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)

    guard.touch_down_or_move(1, 50, 60)
    assert guard.active_contacts == frozenset({1})

    guard.touch_up(1)
    guard.touch_up(1)  # Must be a complete no-op.

    assert guard.active_contacts == frozenset()
    assert guard.touch_up_calls == 1
    assert len([e for e in driver.events if e[1] == "touch_up"]) == 1


@pytest.mark.parametrize("raise_on_failure", [False, True])
def test_touch_guard_transient_up_error_succeeds_on_retry(raise_on_failure: bool) -> None:
    driver = MockEmulatorDriver(transient_up_failures=1, raise_on_up_failure=raise_on_failure)
    guard = IdempotentTouchGuard(driver)

    guard.touch_down_or_move(1, 120, 240)
    assert guard.release_all_active() is True
    assert guard.active_contacts == frozenset()
    assert guard.cleanup_calls == 1
    assert guard.cleanup_retries == 1
    assert guard.touch_up_calls == 2


def test_touch_guard_persistent_up_failure_triggers_executor_fault_stop() -> None:
    driver = MockEmulatorDriver(persistent_up_failure=True)
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant()
    perception = StubPerception(_make_snapshot())

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
        tap_hold_s=0.002,
    )
    executor.start()
    try:
        rec = executor.submit(
            _make_tap_envelope(
                action_id="fault-tap",
                session=stop_signal.session_counter,
                grant_id=grant.grant_id,
            )
        ).result(timeout=2.0)

        assert rec.cleanup_clean is False
        assert rec.status is VerifyStatus.CANCELLED
        assert rec.cancel_reason == "fault_touch_release_failed"
        assert stop_signal.is_stopped is True
        assert stop_signal.last_reason == "fault_touch_release_failed"
        assert grant_mgr.current_grant() is None
        assert grant_mgr.last_revoke_reason == "fault_touch_release_failed"
        assert guard.active_contacts == frozenset({1})
        assert guard.cleanup_retries == 1
    finally:
        executor.stop()


def test_release_all_active_never_blocked_by_rate_limiter_after_3_actions() -> None:
    """Even immediately after saturating 3 actions/1000ms, cleanup executes with zero delay."""
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant()
    sig = TargetSignature(label="bench_0", slot_index=0)
    perception = StubPerception(_make_snapshot(target=sig))

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
        tap_hold_s=0.002,
    )
    executor.start()
    try:
        session = stop_signal.session_counter
        # Run 2 fast taps, then a 3rd drag that saturates the 3-action/1000ms window.
        for i in range(2):
            rec = executor.submit(
                _make_tap_envelope(
                    action_id=f"sat-{i}",
                    session=session,
                    grant_id=grant.grant_id,
                    target=sig,
                )
            ).result(timeout=2.0)
            assert rec.status is VerifyStatus.VERIFIED

        drag_fut = executor.submit(
            _make_drag_envelope(
                action_id="sat-3-drag",
                session=session,
                grant_id=grant.grant_id,
                drag_steps=15,
                step_delay_s=0.02,
                target=sig,
            )
        )
        deadline = time.monotonic() + 2.0
        while len([e for e in driver.events if e[1] == "touch_down"]) < 4:
            assert time.monotonic() < deadline
            time.sleep(0.002)

        # Window now holds 3 normal actions; emergency stop must release immediately (< 30ms).
        stop_t = time.monotonic()
        stop_signal.trigger_stop("physical_esc")
        drag_rec = drag_fut.result(timeout=1.0)

        assert (drag_rec.finished_at - stop_t) * 1000.0 < 30.0
        assert drag_rec.cleanup_clean is True
        assert guard.active_contacts == frozenset()
        assert guard.cleanup_calls == 3
    finally:
        executor.stop()


def test_pre_dispatch_reverification_expired_and_grant_invalid_and_session_mismatch() -> None:
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant()
    perception = StubPerception(_make_snapshot())

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
    )
    executor.start()
    try:
        session = stop_signal.session_counter

        # 1. Expired envelope -> CANCELLED("expired")
        expired_rec = executor.submit(
            _make_tap_envelope(
                action_id="expired-1",
                session=session,
                grant_id=grant.grant_id,
                ttl_s=-0.05,
            )
        ).result(timeout=1.0)
        assert expired_rec.status is VerifyStatus.CANCELLED
        assert expired_rec.cancel_reason == "expired"
        assert expired_rec.dispatched_at is None

        # 2. Session mismatch -> CANCELLED("session_mismatch")
        mismatch_rec = executor.submit(
            _make_tap_envelope(
                action_id="bad-session",
                session=session + 99,
                grant_id=grant.grant_id,
            )
        ).result(timeout=1.0)
        assert mismatch_rec.status is VerifyStatus.CANCELLED
        assert mismatch_rec.cancel_reason == "session_mismatch"
        assert mismatch_rec.dispatched_at is None

        # 3. Revoked grant -> CANCELLED("grant_invalid")
        grant_mgr.revoke("match_ended")
        revoked_rec = executor.submit(
            _make_tap_envelope(
                action_id="revoked-grant",
                session=session,
                grant_id=grant.grant_id,
            )
        ).result(timeout=1.0)
        assert revoked_rec.status is VerifyStatus.CANCELLED
        assert revoked_rec.cancel_reason == "grant_invalid"
        assert revoked_rec.dispatched_at is None

        # Zero driver touches for any cancelled envelope.
        assert driver.events == []
    finally:
        executor.stop()


def test_pre_dispatch_reverification_stale_phase_and_stale_target_during_wait() -> None:
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant()
    orig_target = TargetSignature(
        label="shop_slot_0", slot_index=0, expected_text="Ahri", expected_cost=3
    )
    perception = StubPerception(_make_snapshot(phase=MatchPhase.PVP_PREP, target=orig_target))

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
        tap_hold_s=0.002,
    )
    executor.start()
    try:
        session = stop_signal.session_counter

        # First action dispatches to engage the 340ms rate-limit wait for the second.
        rec1 = executor.submit(
            _make_tap_envelope(
                action_id="seed-1",
                session=session,
                grant_id=grant.grant_id,
                target=orig_target,
            )
        ).result(timeout=1.0)
        assert rec1.status is VerifyStatus.VERIFIED

        # Submit action 2, then mutate phase to COMBAT while it waits in rate limiter.
        fut_phase = executor.submit(
            _make_tap_envelope(
                action_id="phase-mutated",
                session=session,
                grant_id=grant.grant_id,
                target=orig_target,
            )
        )
        time.sleep(0.02)
        perception.set_latest(_make_snapshot(phase=MatchPhase.COMBAT, target=orig_target))
        rec_phase = fut_phase.result(timeout=2.0)
        assert rec_phase.status is VerifyStatus.CANCELLED
        assert rec_phase.cancel_reason == "stale_phase"
        assert rec_phase.dispatched_at is None

        # Restore phase, mutate target identity, verify CANCELLED("stale_target").
        mutated_target = TargetSignature(
            label="shop_slot_0", slot_index=0, expected_text="Jinx", expected_cost=4
        )
        perception.set_latest(_make_snapshot(phase=MatchPhase.PVP_PREP, target=mutated_target))
        rec_target = executor.submit(
            _make_tap_envelope(
                action_id="target-mutated",
                session=session,
                grant_id=grant.grant_id,
                target=orig_target,
            )
        ).result(timeout=2.0)
        assert rec_target.status is VerifyStatus.CANCELLED
        assert rec_target.cancel_reason == "stale_target"
        assert rec_target.dispatched_at is None

        # Only the first seed action ever touched the driver.
        assert len([e for e in driver.events if e[1] == "touch_down"]) == 1
    finally:
        executor.stop()


def test_irreversible_action_with_stale_snapshot_triggers_fresh_capture() -> None:
    """Resource/irreversible action with >150ms old snapshot forces capture_fresh_snapshot()."""
    driver = MockEmulatorDriver()
    guard = IdempotentTouchGuard(driver)
    stop_signal = StopSignal()
    grant_mgr = SingleMatchGrantManager()
    grant = grant_mgr.issue_grant()

    orig_target = TargetSignature(
        label="shop_slot_2", slot_index=2, expected_text="Lux", expected_cost=2
    )
    mutated_target = TargetSignature(
        label="shop_slot_2", slot_index=2, expected_text="Garen", expected_cost=1
    )

    stale_snap = _make_snapshot(
        phase=MatchPhase.PVP_PREP,
        target=orig_target,
        captured_at=time.monotonic() - 0.25,  # > 150ms stale
        frame_id=10,
        state_revision=10,
    )
    fresh_mutated_snap = _make_snapshot(
        phase=MatchPhase.PVP_PREP,
        target=mutated_target,
        captured_at=time.monotonic(),
        frame_id=11,
        state_revision=11,
    )
    perception = StubPerception(latest=stale_snap, fresh=fresh_mutated_snap)

    executor = SingleConsumerActionExecutor(
        touch_guard=guard,
        stop_signal=stop_signal,
        grant_manager=grant_mgr,
        perception=perception,
    )
    executor.start()
    try:
        rec = executor.submit(
            _make_tap_envelope(
                action_id="buy-stale-snap",
                session=stop_signal.session_counter,
                grant_id=grant.grant_id,
                target=orig_target,
                is_resource_or_irreversible=True,
            )
        ).result(timeout=1.0)

        assert perception.fresh_capture_calls == 1
        assert rec.fresh_capture_triggered is True
        assert rec.status is VerifyStatus.CANCELLED
        assert rec.cancel_reason == "stale_target"
        assert rec.dispatched_at is None
        assert driver.events == []
    finally:
        executor.stop()
