"""Unit tests for M0-B StopSignal, SingleMatchGrantManager, and shared safety models."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from lingpaw.safety import (
    ActionEnvelope,
    ActionKind,
    DriverIoError,
    EmulatorDriver,
    GrantToken,
    MatchPhase,
    PerceptionProvider,
    SemanticAction,
    SingleMatchGrant,
    SingleMatchGrantManager,
    StateSnapshot,
    StopSignal,
    TargetSignature,
    VerifyStatus,
)


class TestStopSignal:
    def test_initial_state_and_basic_trigger_reset(self) -> None:
        stop = StopSignal()
        assert stop.is_stopped is False
        assert stop.event.is_set() is False
        assert stop.session_counter == 0
        assert stop.last_reason is None
        assert stop.last_triggered_at_monotonic is None

        before = time.monotonic()
        session_1 = stop.trigger_stop("esc_pressed")
        after = time.monotonic()

        assert session_1 == 1
        assert stop.is_stopped is True
        assert stop.event.is_set() is True
        assert stop.session_counter == 1
        assert stop.last_reason == "esc_pressed"
        assert stop.last_triggered_at_monotonic is not None
        assert before <= stop.last_triggered_at_monotonic <= after

        session_2 = stop.trigger_stop("mouse_moved")
        assert session_2 == 2
        assert stop.session_counter == 2
        assert stop.last_reason == "mouse_moved"

        new_session = stop.reset_for_new_session()
        assert new_session == 3
        assert stop.session_counter == 3
        assert stop.is_stopped is False
        assert stop.event.is_set() is False
        assert stop.last_reason is None
        assert stop.last_triggered_at_monotonic is None

    def test_event_is_set_before_acquiring_counter_lock(self) -> None:
        """Even if `_counter_lock` is contended, `event` is set immediately without blocking."""
        stop = StopSignal()
        started = threading.Event()
        finished = threading.Event()

        def worker() -> None:
            started.set()
            stop.trigger_stop("physical_key")
            finished.set()

        with stop._counter_lock:
            thread = threading.Thread(target=worker)
            thread.start()
            assert started.wait(timeout=1.0)
            # `event` must be set even while `_counter_lock` is held by this thread.
            assert stop.event.wait(timeout=0.5) is True
            assert stop.is_stopped is True
            assert finished.is_set() is False

        thread.join(timeout=1.0)
        assert finished.is_set() is True
        assert stop.session_counter == 1

    def test_trigger_stop_cannot_be_lost_to_concurrent_reset(self) -> None:
        """If `reset_for_new_session` clears `event` while `trigger_stop` waits on `_counter_lock`,
        the stop linearized after reset MUST leave `event` set (`is_stopped is True`)."""
        stop = StopSignal()
        started = threading.Event()
        finished = threading.Event()

        def trigger_worker() -> None:
            started.set()
            stop.trigger_stop("physical_esc")
            finished.set()

        with stop._counter_lock:
            thread = threading.Thread(target=trigger_worker)
            thread.start()
            assert started.wait(timeout=1.0)
            # Wait for pre-lock `event.set()` from `trigger_stop`, then simulate
            # `reset_for_new_session` clearing `event` right before releasing `_counter_lock`.
            assert stop.event.wait(timeout=0.5) is True
            stop._session_counter += 1
            stop._last_reason = None
            stop._last_triggered_at_monotonic = None
            stop.event.clear()

        thread.join(timeout=1.0)
        assert finished.is_set() is True
        assert stop.is_stopped is True
        assert stop.event.is_set() is True
        assert stop.last_reason == "physical_esc"
        assert stop.session_counter == 2

    def test_concurrent_triggers_preserve_strict_monotonic_counter(self) -> None:
        stop = StopSignal()
        num_threads = 8
        triggers_per_thread = 100
        barrier = threading.Barrier(num_threads)

        def burst(tid: int) -> list[int]:
            barrier.wait()
            return [stop.trigger_stop(f"t{tid}_{i}") for i in range(triggers_per_thread)]

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            results = list(pool.map(burst, range(num_threads)))

        all_sessions = [s for batch in results for s in batch]
        expected_total = num_threads * triggers_per_thread
        assert len(all_sessions) == expected_total
        assert sorted(all_sessions) == list(range(1, expected_total + 1))
        assert stop.session_counter == expected_total
        assert stop.is_stopped is True

    def test_callbacks_run_outside_lock_and_isolate_errors(self) -> None:
        stop = StopSignal()
        received: list[tuple[str, int, int]] = []

        def broken_callback(reason: str, session: int) -> None:
            raise RuntimeError(f"boom:{reason}:{session}")

        def healthy_callback(reason: str, session: int) -> None:
            # Reading `session_counter` acquires `_counter_lock`; must not deadlock.
            received.append((reason, session, stop.session_counter))

        stop.register_callback(broken_callback)
        stop.register_callback(healthy_callback)
        stop.register_callback(healthy_callback)  # duplicate registration ignored

        session = stop.trigger_stop("heartbeat_timeout")
        assert session == 1
        assert received == [("heartbeat_timeout", 1, 1)]

        stop.unregister_callback(healthy_callback)
        stop.unregister_callback(healthy_callback)  # idempotent
        stop.trigger_stop("ui_button")
        assert len(received) == 1

    def test_waiter_wakes_immediately_on_trigger(self) -> None:
        stop = StopSignal()
        woke_at: list[float] = []
        ready = threading.Event()

        def waiter() -> None:
            ready.set()
            if stop.event.wait(timeout=2.0):
                woke_at.append(time.monotonic())

        t = threading.Thread(target=waiter)
        t.start()
        assert ready.wait(timeout=1.0)
        triggered_at = time.monotonic()
        stop.trigger_stop("esc")
        t.join(timeout=1.0)

        assert len(woke_at) == 1
        assert (woke_at[0] - triggered_at) < 0.05


class TestSingleMatchGrantManager:
    def test_issue_validate_replace_and_revoke(self) -> None:
        mgr = SingleMatchGrantManager()
        assert mgr.current_grant() is None
        assert mgr.is_valid(None) is False
        assert mgr.is_valid("") is False
        assert mgr.is_valid("nonexistent") is False

        grant_1 = mgr.issue_grant()
        assert isinstance(grant_1, GrantToken)
        assert isinstance(grant_1, SingleMatchGrant)
        assert grant_1.match_label == "standard_match"
        assert mgr.current_grant() == grant_1
        assert mgr.is_valid(grant_1.grant_id) is True

        # Issuing a new grant supersedes the previous one (strict single-match boundary).
        grant_2 = mgr.issue_grant("custom_match")
        assert grant_2.grant_id != grant_1.grant_id
        assert grant_2.match_label == "custom_match"
        assert mgr.is_valid(grant_1.grant_id) is False
        assert mgr.is_valid(grant_2.grant_id) is True

        mgr.revoke("human_override")
        assert mgr.current_grant() is None
        assert mgr.is_valid(grant_2.grant_id) is False
        assert mgr.last_revoke_reason == "human_override"
        assert mgr.last_revoked_at_monotonic is not None

    @pytest.mark.parametrize(
        "terminal_phase",
        [
            MatchPhase.END_SCREEN,
            MatchPhase.IDLE,
            MatchPhase.STOPPED,
            MatchPhase.HARD_STOPPED,
        ],
    )
    def test_auto_revoke_on_terminal_phases(self, terminal_phase: MatchPhase) -> None:
        mgr = SingleMatchGrantManager()
        grant = mgr.issue_grant()
        assert mgr.is_valid(grant.grant_id) is True

        mgr.on_phase_transition(terminal_phase)
        assert mgr.current_grant() is None
        assert mgr.is_valid(grant.grant_id) is False
        assert mgr.last_revoke_reason == f"phase_transition:{terminal_phase.value}"

    @pytest.mark.parametrize(
        "active_phase",
        [
            MatchPhase.AUTHORIZED,
            MatchPhase.LOBBY,
            MatchPhase.QUEUE_SEARCHING,
            MatchPhase.QUEUE_ACCEPT,
            MatchPhase.LOADING,
            MatchPhase.ENCOUNTER_OR_PORTAL,
            MatchPhase.CAROUSEL,
            MatchPhase.AUGMENT_OR_ANVIL,
            MatchPhase.PVE_PREP,
            MatchPhase.PVP_PREP,
            MatchPhase.COMBAT,
            MatchPhase.KNOWN_POPUP,
            MatchPhase.DISCONNECTED,
            MatchPhase.PAUSED_UNKNOWN,
        ],
    )
    def test_active_phases_preserve_grant(self, active_phase: MatchPhase) -> None:
        mgr = SingleMatchGrantManager()
        grant = mgr.issue_grant()
        mgr.on_phase_transition(active_phase)
        assert mgr.is_valid(grant.grant_id) is True
        assert mgr.current_grant() == grant

    def test_blank_match_label_rejected(self) -> None:
        mgr = SingleMatchGrantManager()
        with pytest.raises(ValueError, match="match_label"):
            mgr.issue_grant("   ")

    def test_concurrent_grant_lifecycle_thread_safety(self) -> None:
        mgr = SingleMatchGrantManager()

        def churn(idx: int) -> None:
            for step in range(50):
                tok = mgr.issue_grant(f"match_{idx}_{step}")
                _ = mgr.is_valid(tok.grant_id)
                if step % 2 == 0:
                    mgr.on_phase_transition(MatchPhase.END_SCREEN)
                else:
                    mgr.revoke("test")

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(churn, range(6)))

        mgr.on_phase_transition(MatchPhase.IDLE)
        assert mgr.current_grant() is None


class TestSafetyModels:
    def test_enums_cover_plan_states(self) -> None:
        assert len(MatchPhase) == 18
        assert {s.value for s in VerifyStatus} == {
            "verified",
            "rejected",
            "uncertain",
            "cancelled",
        }
        assert {k.value for k in ActionKind} == {"tap", "drag", "wait"}

    def test_semantic_action_validation(self) -> None:
        tap = SemanticAction(kind=ActionKind.TAP, name="buy_shop_0", x=400, y=950)
        assert tap.contact == 1

        drag = SemanticAction(
            kind=ActionKind.DRAG,
            name="move_unit",
            x=400,
            y=700,
            end_x=800,
            end_y=500,
            pickup_hold_ms=130.0,
            drop_hover_ms=100.0,
            batch_step_index=1,
            is_resource_or_irreversible=False,
        )
        assert drag.end_x == 800
        assert drag.pickup_hold_ms == 130.0
        assert drag.drop_hover_ms == 100.0
        assert drag.batch_step_index == 1

        wait = SemanticAction(kind=ActionKind.WAIT, name="orb_walk", x=0, y=0, wait_ms=1600.0)
        assert wait.wait_ms == 1600.0

        with pytest.raises(ValueError, match="end_x"):
            SemanticAction(kind=ActionKind.DRAG, name="bad_drag", x=10, y=20)
        with pytest.raises(ValueError, match="contact"):
            SemanticAction(kind=ActionKind.TAP, name="bad_contact", x=10, y=20, contact=0)
        with pytest.raises(ValueError, match="drag_steps"):
            SemanticAction(kind=ActionKind.TAP, name="bad_steps", x=10, y=20, drag_steps=0)
        with pytest.raises(ValueError, match="step_delay_s"):
            SemanticAction(kind=ActionKind.TAP, name="bad_delay", x=10, y=20, step_delay_s=-0.1)
        with pytest.raises(ValueError, match="hold_ms"):
            SemanticAction(kind=ActionKind.TAP, name="bad_hold", x=10, y=20, hold_ms=-1.0)
        with pytest.raises(ValueError, match="pickup_hold_ms"):
            SemanticAction(
                kind=ActionKind.DRAG,
                name="bad_pickup",
                x=10,
                y=20,
                end_x=30,
                end_y=40,
                pickup_hold_ms=-1.0,
            )
        with pytest.raises(ValueError, match="drop_hover_ms"):
            SemanticAction(
                kind=ActionKind.DRAG,
                name="bad_hover",
                x=10,
                y=20,
                end_x=30,
                end_y=40,
                drop_hover_ms=-1.0,
            )
        with pytest.raises(ValueError, match="wait_ms"):
            SemanticAction(kind=ActionKind.WAIT, name="bad_wait", x=0, y=0, wait_ms=-1.0)
        with pytest.raises(ValueError, match="batch_step_index"):
            SemanticAction(kind=ActionKind.TAP, name="bad_idx", x=10, y=20, batch_step_index=-1)
        with pytest.raises(ValueError, match="name"):
            SemanticAction(kind=ActionKind.TAP, name="  ", x=10, y=20)

    def test_state_snapshot_target_matching_and_envelope(self) -> None:
        sig = TargetSignature(
            label="shop_slot_0",
            slot_index=0,
            expected_text="Ahri",
            expected_cost=4,
            token="tok_a",
        )
        wrong_cost = TargetSignature(
            label="shop_slot_0",
            slot_index=0,
            expected_text="Ahri",
            expected_cost=3,
            token="tok_a",
        )
        snap = StateSnapshot(
            frame_id=10,
            state_revision=5,
            phase=MatchPhase.PVP_PREP,
            captured_at_monotonic=time.monotonic(),
            target_signatures={"shop_slot_0": sig},
        )
        assert snap.matches_target(sig) is True
        assert snap.matches_target(wrong_cost) is False

        # Also works when keyed by an external slot key rather than `sig.label`.
        snap_alt_key = StateSnapshot(
            frame_id=11,
            state_revision=6,
            phase=MatchPhase.PVP_PREP,
            captured_at_monotonic=time.monotonic(),
            target_signatures={"slot_0": sig},
        )
        assert snap_alt_key.matches_target(sig) is True
        empty_snap = StateSnapshot(12, 7, MatchPhase.PVP_PREP, time.monotonic())
        assert empty_snap.matches_target(sig) is False

        env = ActionEnvelope(
            action_id="act-1",
            action=SemanticAction(
                kind=ActionKind.TAP,
                name="buy_shop_slot",
                x=500,
                y=960,
                is_resource_or_irreversible=True,
            ),
            expected_session=1,
            frame_id=10,
            state_revision=5,
            expected_phase=MatchPhase.PVP_PREP,
            expires_at_monotonic=time.monotonic() + 2.0,
            target_identity=sig,
            grant_id="grant-123",
        )
        assert env.target_identity == sig
        assert env.grant_id == "grant-123"

    def test_protocols_and_driver_io_error(self) -> None:
        class _DummyDriver:
            def raw_touch_down(self, contact: int, x: int, y: int) -> int:
                return 0

            def raw_touch_up(self, contact: int) -> int:
                return 0

        class _DummyPerception:
            def get_latest_snapshot(self) -> StateSnapshot:
                return StateSnapshot(1, 1, MatchPhase.IDLE, time.monotonic())

            def capture_fresh_snapshot(self) -> StateSnapshot:
                return StateSnapshot(2, 2, MatchPhase.IDLE, time.monotonic())

        assert isinstance(_DummyDriver(), EmulatorDriver)
        assert isinstance(_DummyPerception(), PerceptionProvider)
        assert issubclass(DriverIoError, RuntimeError)
