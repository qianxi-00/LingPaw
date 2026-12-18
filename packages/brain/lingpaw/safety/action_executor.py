"""Single-consumer action executor with atomic rate limiting & pre-dispatch re-verification."""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Final

from lingpaw.safety.models import (
    ActionEnvelope,
    ActionKind,
    DriverIoError,
    PerceptionProvider,
    SingleMatchGrantManager,
    VerifyStatus,
)
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import IdempotentTouchGuard

_SHUTDOWN_SENTINEL: Final[object] = object()


@dataclass(frozen=True)
class ExecutionRecord:
    """Immutable audit record returned for every submitted ``ActionEnvelope``."""

    action_id: str
    status: VerifyStatus
    cancel_reason: str | None
    enqueued_at: float
    dispatched_at: float | None
    finished_at: float
    fresh_capture_triggered: bool
    cleanup_clean: bool
    executor_thread_ident: int


@dataclass(frozen=True)
class _QueuedEnvelope:
    env: ActionEnvelope
    enqueued_at: float
    future: Future[ExecutionRecord]


class SingleConsumerActionExecutor:
    """Process-wide sole action consumer enforcing rate limits, re-verification & safe release.

    All normal semantic actions are serialized through one dedicated consumer thread
    (``lingpaw-action-executor``). Cleanup via ``IdempotentTouchGuard.release_all_active()``
    always runs in ``finally`` and never consumes rate-limiter quota.
    """

    MAX_ACTIONS_PER_WINDOW: Final[int] = 3
    WINDOW_SECONDS: Final[float] = 1.0
    MIN_INTERVAL_SECONDS: Final[float] = 0.34
    SNAPSHOT_FRESHNESS_LIMIT_S: Final[float] = 0.15

    def __init__(
        self,
        touch_guard: IdempotentTouchGuard,
        stop_signal: StopSignal,
        grant_manager: SingleMatchGrantManager,
        perception: PerceptionProvider,
        *,
        tap_hold_s: float = 0.015,
        min_post_release_gap_s: float = 0.0,
        local_pre_dispatch_check: Callable[[ActionEnvelope], str | None] | None = None,
        post_verify: Callable[[ActionEnvelope], VerifyStatus] | None = None,
    ) -> None:
        if tap_hold_s < 0.0:
            raise ValueError("tap_hold_s must be >= 0.0")
        if min_post_release_gap_s < 0.0:
            raise ValueError("min_post_release_gap_s must be >= 0.0")
        self._touch_guard = touch_guard
        self._stop = stop_signal
        self._grant_manager = grant_manager
        self._perception = perception
        self._tap_hold_s = tap_hold_s
        self._min_post_release_gap_s = min_post_release_gap_s
        self._local_pre_dispatch_check = local_pre_dispatch_check
        self._post_verify = post_verify

        self._queue: queue.Queue[_QueuedEnvelope | object] = queue.Queue()
        self._normal_action_timestamps: deque[float] = deque()
        self._last_touch_up_at: float | None = None
        self._lifecycle_lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._started_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_ident: int | None = None

    def set_local_pre_dispatch_check(
        self, check: Callable[[ActionEnvelope], str | None] | None
    ) -> None:
        """Update the lightweight local pre-dispatch checker used on batch steps > 0."""
        self._local_pre_dispatch_check = check

    @property
    def thread_ident(self) -> int | None:
        """OS thread identifier of the single consumer thread, or ``None`` if not running."""
        return self._thread_ident

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        """Start the dedicated consumer thread (idempotent if already running)."""
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._shutdown_event.clear()
            self._started_event.clear()
            self._thread_ident = None
            self._stop.register_callback(self._on_stop_triggered)
            thread = threading.Thread(
                target=self._run_loop,
                name="lingpaw-action-executor",
                daemon=True,
            )
            self._thread = thread
            thread.start()
        self._started_event.wait(timeout=2.0)

    def stop(self, timeout_s: float = 2.0) -> None:
        """Stop the consumer thread cleanly and cancel any queued envelopes."""
        with self._lifecycle_lock:
            thread = self._thread
            self._shutdown_event.set()
            self._stop.unregister_callback(self._on_stop_triggered)
            if thread is not None:
                self._queue.put(_SHUTDOWN_SENTINEL)

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)

        self._drain_queue_with_reason("executor_stopped")
        with self._lifecycle_lock:
            if self._thread is thread:
                self._thread = None
                self._thread_ident = None

    def submit(self, env: ActionEnvelope) -> Future[ExecutionRecord]:
        """Non-blocking submit from any producer thread; resolves when consumed or cancelled."""
        enqueued_at = time.monotonic()
        future: Future[ExecutionRecord] = Future()

        if self._shutdown_event.is_set() or not self.is_running:
            future.set_result(
                self._make_cancelled_record(
                    env=env,
                    enqueued_at=enqueued_at,
                    reason="executor_not_running",
                    fresh_capture_triggered=False,
                    thread_ident=self._thread_ident or threading.get_ident(),
                )
            )
            return future

        if self._stop.is_stopped:
            future.set_result(
                self._make_cancelled_record(
                    env=env,
                    enqueued_at=enqueued_at,
                    reason="stopped",
                    fresh_capture_triggered=False,
                    thread_ident=self._thread_ident or threading.get_ident(),
                )
            )
            return future

        self._queue.put(_QueuedEnvelope(env=env, enqueued_at=enqueued_at, future=future))
        # Handle race where stop fired concurrently right as we enqueued.
        if self._stop.is_stopped:
            self.drain_pending_on_stop()
        return future

    def drain_pending_on_stop(self) -> int:
        """Cancel all queued envelopes immediately on stop so futures never hang."""
        return self._drain_queue_with_reason("stopped")

    def _on_stop_triggered(self, _reason: str, _session: int) -> None:
        self.drain_pending_on_stop()

    def _drain_queue_with_reason(self, reason: str) -> int:
        cancelled = 0
        saw_shutdown = False
        thread_ident = self._thread_ident or threading.get_ident()
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is _SHUTDOWN_SENTINEL:
                saw_shutdown = True
                continue
            assert isinstance(item, _QueuedEnvelope)
            if not item.future.done():
                item.future.set_result(
                    self._make_cancelled_record(
                        env=item.env,
                        enqueued_at=item.enqueued_at,
                        reason=reason,
                        fresh_capture_triggered=False,
                        thread_ident=thread_ident,
                    )
                )
                cancelled += 1
        if saw_shutdown:
            self._queue.put(_SHUTDOWN_SENTINEL)
        return cancelled

    def _run_loop(self) -> None:
        self._thread_ident = threading.get_ident()
        self._started_event.set()
        while True:
            item = self._queue.get()
            if item is _SHUTDOWN_SENTINEL:
                break
            assert isinstance(item, _QueuedEnvelope)
            if item.future.done():
                continue
            record = self._consume_one(item.env, item.enqueued_at)
            if not item.future.done():
                item.future.set_result(record)
            if self._stop.is_stopped:
                self.drain_pending_on_stop()

    def _consume_one(self, env: ActionEnvelope, enqueued_at: float) -> ExecutionRecord:
        thread_ident = threading.get_ident()

        if env.action.kind is ActionKind.WAIT:
            return self._consume_wait(env, enqueued_at, thread_ident)

        # 1. Rolling-window rate limiter wait (interruptible immediately by stop_signal).
        while True:
            pre_reason = self._check_session_grant_ttl(env)
            if pre_reason is not None:
                return self._make_cancelled_record(
                    env, enqueued_at, pre_reason, False, thread_ident
                )
            wait_s = self._compute_rate_slot_wait(time.monotonic())
            if wait_s <= 0.0:
                break
            if self._stop.event.wait(timeout=wait_s):
                return self._make_cancelled_record(env, enqueued_at, "stopped", False, thread_ident)

        # 2. Pre-dispatch re-verification AFTER rate wait (plan §4.2 B, R04, R-V2-06).
        post_wait_reason = self._check_session_grant_ttl(env)
        if post_wait_reason is not None:
            return self._make_cancelled_record(
                env, enqueued_at, post_wait_reason, False, thread_ident
            )

        fresh_capture_triggered = False
        local_check = self._local_pre_dispatch_check
        if env.action.batch_step_index > 0 and local_check is not None:
            local_reason = local_check(env)
            if local_reason is not None:
                return self._make_cancelled_record(
                    env, enqueued_at, local_reason, False, thread_ident
                )
            after_local_reason = self._check_session_grant_ttl(env)
            if after_local_reason is not None:
                return self._make_cancelled_record(
                    env, enqueued_at, after_local_reason, False, thread_ident
                )
        else:
            latest_snap = self._perception.get_latest_snapshot()
            if (
                env.action.is_resource_or_irreversible
                and (time.monotonic() - latest_snap.captured_at_monotonic)
                > self.SNAPSHOT_FRESHNESS_LIMIT_S
            ):
                fresh_capture_triggered = True
                latest_snap = self._perception.capture_fresh_snapshot()
                after_capture_reason = self._check_session_grant_ttl(env)
                if after_capture_reason is not None:
                    return self._make_cancelled_record(
                        env, enqueued_at, after_capture_reason, True, thread_ident
                    )

            if latest_snap.phase != env.expected_phase:
                return self._make_cancelled_record(
                    env, enqueued_at, "stale_phase", fresh_capture_triggered, thread_ident
                )
            if not latest_snap.matches_target(env.target_identity):
                return self._make_cancelled_record(
                    env, enqueued_at, "stale_target", fresh_capture_triggered, thread_ident
                )

        # 3. Atomically claim normal-action rate slot in sole consumer thread, then dispatch.
        dispatched_at = time.monotonic()
        self._prune_old_timestamps(dispatched_at)
        self._normal_action_timestamps.append(dispatched_at)

        aborted_by_stop = False
        driver_error: str | None = None
        cleanup_clean = True
        try:
            aborted_by_stop = self._dispatch_segmented(env)
        except DriverIoError as exc:
            driver_error = str(exc)
        finally:
            had_active = bool(self._touch_guard.active_contacts)
            cleanup_clean = self._touch_guard.release_all_active()
            if had_active:
                self._last_touch_up_at = time.monotonic()
            if not cleanup_clean:
                self._stop.trigger_stop("fault_touch_release_failed")
                self._grant_manager.revoke("fault_touch_release_failed")

        finished_at = time.monotonic()
        if not cleanup_clean:
            status = VerifyStatus.CANCELLED
            cancel_reason: str | None = "fault_touch_release_failed"
        elif aborted_by_stop or self._stop.is_stopped:
            status = VerifyStatus.CANCELLED
            cancel_reason = "stopped"
        elif driver_error is not None:
            status = VerifyStatus.REJECTED
            cancel_reason = driver_error
        else:
            status = (
                self._post_verify(env)
                if self._post_verify is not None
                else VerifyStatus.VERIFIED
            )
            cancel_reason = None

        return ExecutionRecord(
            action_id=env.action_id,
            status=status,
            cancel_reason=cancel_reason,
            enqueued_at=enqueued_at,
            dispatched_at=dispatched_at,
            finished_at=finished_at,
            fresh_capture_triggered=fresh_capture_triggered,
            cleanup_clean=cleanup_clean,
            executor_thread_ident=thread_ident,
        )

    def _check_session_grant_ttl(self, env: ActionEnvelope) -> str | None:
        if self._shutdown_event.is_set():
            return "executor_stopped"
        if self._stop.is_stopped:
            return "stopped"
        if self._stop.session_counter != env.expected_session:
            return "session_mismatch"
        if not self._grant_manager.is_valid(env.grant_id):
            return "grant_invalid"
        if time.monotonic() > env.expires_at_monotonic:
            return "expired"
        return None

    def _prune_old_timestamps(self, now: float) -> None:
        cutoff = now - self.WINDOW_SECONDS
        while self._normal_action_timestamps and self._normal_action_timestamps[0] <= cutoff:
            self._normal_action_timestamps.popleft()

    def _consume_wait(
        self, env: ActionEnvelope, enqueued_at: float, thread_ident: int
    ) -> ExecutionRecord:
        """Execute an interruptible WAIT without touching driver or consuming rate quota."""
        pre_reason = self._check_session_grant_ttl(env)
        if pre_reason is not None:
            return self._make_cancelled_record(env, enqueued_at, pre_reason, False, thread_ident)

        local_check = self._local_pre_dispatch_check
        if env.action.batch_step_index > 0 and local_check is not None:
            local_reason = local_check(env)
            if local_reason is not None:
                return self._make_cancelled_record(
                    env, enqueued_at, local_reason, False, thread_ident
                )
            after_local_reason = self._check_session_grant_ttl(env)
            if after_local_reason is not None:
                return self._make_cancelled_record(
                    env, enqueued_at, after_local_reason, False, thread_ident
                )

        dispatched_at = time.monotonic()
        wait_s = env.action.wait_ms / 1000.0
        aborted = False
        if wait_s > 0.0:
            aborted = self._stop.event.wait(timeout=wait_s)
        elif self._stop.is_stopped:
            aborted = True
        finished_at = time.monotonic()

        if aborted or self._stop.is_stopped:
            return ExecutionRecord(
                action_id=env.action_id,
                status=VerifyStatus.CANCELLED,
                cancel_reason="stopped",
                enqueued_at=enqueued_at,
                dispatched_at=dispatched_at,
                finished_at=finished_at,
                fresh_capture_triggered=False,
                cleanup_clean=True,
                executor_thread_ident=thread_ident,
            )

        return ExecutionRecord(
            action_id=env.action_id,
            status=VerifyStatus.VERIFIED,
            cancel_reason=None,
            enqueued_at=enqueued_at,
            dispatched_at=dispatched_at,
            finished_at=finished_at,
            fresh_capture_triggered=False,
            cleanup_clean=True,
            executor_thread_ident=thread_ident,
        )

    def _compute_rate_slot_wait(self, now: float) -> float:
        self._prune_old_timestamps(now)
        interval_wait = 0.0
        if self._normal_action_timestamps:
            interval_wait = (self._normal_action_timestamps[-1] + self.MIN_INTERVAL_SECONDS) - now
        window_wait = 0.0
        if len(self._normal_action_timestamps) >= self.MAX_ACTIONS_PER_WINDOW:
            window_wait = (self._normal_action_timestamps[0] + self.WINDOW_SECONDS) - now
        post_release_wait = 0.0
        if self._last_touch_up_at is not None and self._min_post_release_gap_s > 0.0:
            post_release_wait = (self._last_touch_up_at + self._min_post_release_gap_s) - now
        return max(0.0, interval_wait, window_wait, post_release_wait)

    def _dispatch_segmented(self, env: ActionEnvelope) -> bool:
        """Execute TAP or segmented DRAG; return ``True`` if aborted early by ``stop_signal``."""
        action = env.action
        if self._stop.is_stopped:
            return True

        if action.kind is ActionKind.TAP:
            hold_s = (action.hold_ms / 1000.0) if action.hold_ms > 0.0 else self._tap_hold_s
            self._touch_guard.touch_down_or_move(action.contact, action.x, action.y)
            if hold_s > 0.0 and self._stop.event.wait(timeout=hold_s):
                return True
            if self._stop.is_stopped:
                return True
            self._touch_guard.touch_up(action.contact)
            self._last_touch_up_at = time.monotonic()
            return False

        # ActionKind.DRAG
        assert action.end_x is not None and action.end_y is not None
        end_x = action.end_x
        end_y = action.end_y
        steps = action.drag_steps

        self._touch_guard.touch_down_or_move(action.contact, action.x, action.y)
        if action.pickup_hold_ms > 0.0 and self._stop.event.wait(
            timeout=action.pickup_hold_ms / 1000.0
        ):
            return True
        for step in range(1, steps + 1):
            if action.step_delay_s > 0.0:
                if self._stop.event.wait(timeout=action.step_delay_s):
                    return True
            elif self._stop.is_stopped:
                return True
            frac = step / steps
            ix = round(action.x + (end_x - action.x) * frac)
            iy = round(action.y + (end_y - action.y) * frac)
            self._touch_guard.touch_down_or_move(action.contact, ix, iy)

        if action.drop_hover_ms > 0.0 and self._stop.event.wait(
            timeout=action.drop_hover_ms / 1000.0
        ):
            return True
        if self._stop.is_stopped:
            return True
        self._touch_guard.touch_up(action.contact)
        self._last_touch_up_at = time.monotonic()
        return False

    @staticmethod
    def _make_cancelled_record(
        env: ActionEnvelope,
        enqueued_at: float,
        reason: str,
        fresh_capture_triggered: bool,
        thread_ident: int,
    ) -> ExecutionRecord:
        return ExecutionRecord(
            action_id=env.action_id,
            status=VerifyStatus.CANCELLED,
            cancel_reason=reason,
            enqueued_at=enqueued_at,
            dispatched_at=None,
            finished_at=time.monotonic(),
            fresh_capture_triggered=fresh_capture_triggered,
            cleanup_clean=True,
            executor_thread_ident=thread_ident,
        )


__all__ = ["ExecutionRecord", "SingleConsumerActionExecutor"]
