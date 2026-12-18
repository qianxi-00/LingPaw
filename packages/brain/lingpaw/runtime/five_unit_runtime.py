"""Five-unit thread-isolated runtime skeleton for LingPaw Brain (plan §3.1, §4.1, R01).

Execution topology inside the Python Brain process:
1. AsyncIO comm loop + ``HeartbeatWatchdog`` (caller's event loop, non-blocking)
2. ``NativeInputGuard`` (dedicated Win32 ``WM_INPUT`` + ``GetCursorPos`` thread)
3. ``VisualPerceptionPool`` (``ThreadPoolExecutor(max_workers=2)`` implementing
   ``PerceptionProvider`` with lock-free latest snapshot reads)
4. ``AsyncPlanner`` (async coroutine unit reading latest ``StateSnapshot`` and
   submitting ``ActionEnvelope``s via ``asyncio.wrap_future``)
5. ``SingleConsumerActionExecutor`` (sole action consumer thread + ``IdempotentTouchGuard``)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Final

from lingpaw.safety.action_executor import ExecutionRecord, SingleConsumerActionExecutor
from lingpaw.safety.models import (
    ActionEnvelope,
    EmulatorDriver,
    GrantToken,
    MatchPhase,
    PerceptionProvider,
    SingleMatchGrantManager,
    StateSnapshot,
    VerifyStatus,
)
from lingpaw.safety.native_input_guard import NativeInputGuard, TakeoverMode
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import IdempotentTouchGuard

logger = logging.getLogger(__name__)

SnapshotProducer = Callable[[int, int], StateSnapshot]
PlannerStep = Callable[[StateSnapshot], Awaitable[ActionEnvelope | None]]


class HeartbeatWatchdog:
    """Unit 1: AsyncIO heartbeat watchdog triggering lock-free stop on timeout (plan §4.1)."""

    DEFAULT_TIMEOUT_SECONDS: Final[float] = 2.5

    def __init__(
        self,
        stop_signal: StopSignal,
        grant_manager: SingleMatchGrantManager,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
        poll_interval_s: float | None = None,
        on_timeout: Callable[[str], None] | None = None,
    ) -> None:
        if timeout_s <= 0.0:
            raise ValueError(f"timeout_s must be > 0, got {timeout_s}")
        if poll_interval_s is not None and poll_interval_s <= 0.0:
            raise ValueError(f"poll_interval_s must be > 0, got {poll_interval_s}")

        self._stop_signal = stop_signal
        self._grant_manager = grant_manager
        self._timeout_s = timeout_s
        self._poll_interval_s = (
            poll_interval_s
            if poll_interval_s is not None
            else min(0.05, max(0.002, timeout_s / 6.0))
        )
        self._on_timeout = on_timeout

        self._armed = False
        self._last_heartbeat_monotonic = time.monotonic()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    @property
    def is_armed(self) -> bool:
        return self._armed

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def last_heartbeat_monotonic(self) -> float:
        return self._last_heartbeat_monotonic

    def record_heartbeat(self) -> float:
        """Record a fresh client heartbeat timestamp."""
        now = time.monotonic()
        self._last_heartbeat_monotonic = now
        return now

    def arm(self) -> None:
        """Arm timeout monitoring and reset the heartbeat deadline from now."""
        self._last_heartbeat_monotonic = time.monotonic()
        self._armed = True
        self._signal_wake()

    def disarm(self) -> None:
        """Disarm timeout monitoring (idle/stopped state)."""
        self._armed = False
        self._signal_wake()

    def _signal_wake(self) -> None:
        loop = self._loop
        wake = self._wake_event
        if loop is None or wake is None or loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            wake.set()
        else:
            loop.call_soon_threadsafe(wake.set)

    async def start(self) -> None:
        """Start the watchdog task on the current running asyncio event loop."""
        if self.is_running:
            return
        self._loop = asyncio.get_running_loop()
        self._wake_event = asyncio.Event()
        self._task = asyncio.create_task(self._watch_loop(), name="lingpaw-heartbeat-watchdog")

    async def stop(self) -> None:
        """Cancel and await the watchdog task cleanly."""
        self._armed = False
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._wake_event = None
        self._loop = None

    async def _watch_loop(self) -> None:
        assert self._wake_event is not None
        wake = self._wake_event
        while True:
            if not self._armed:
                wake.clear()
                if not self._armed:
                    await wake.wait()
                continue

            now = time.monotonic()
            remaining = (self._last_heartbeat_monotonic + self._timeout_s) - now
            if remaining <= 0.0:
                self._armed = False
                self._stop_signal.trigger_stop("heartbeat_timeout")
                self._grant_manager.revoke("heartbeat_timeout")
                if self._on_timeout is not None:
                    self._on_timeout("heartbeat_timeout")
                continue

            await asyncio.sleep(min(remaining, self._poll_interval_s))


class VisualPerceptionPool(PerceptionProvider):
    """Unit 3: Worker thread pool producing monotonic immutable ``StateSnapshot``s."""

    def __init__(
        self,
        producer: SnapshotProducer,
        *,
        max_workers: int = 2,
        initial_snapshot: StateSnapshot | None = None,
    ) -> None:
        if max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")
        self._producer = producer
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="lingpaw-visual",
        )
        self._seq_lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._shutdown = False

        if initial_snapshot is not None:
            self._latest_snapshot = initial_snapshot
            self._frame_id = initial_snapshot.frame_id
            self._state_revision = initial_snapshot.state_revision
        else:
            self._latest_snapshot = StateSnapshot(
                frame_id=0,
                state_revision=0,
                phase=MatchPhase.IDLE,
                captured_at_monotonic=time.monotonic(),
            )
            self._frame_id = 0
            self._state_revision = 0

        self._last_worker_thread_ident: int | None = None

    @property
    def last_worker_thread_ident(self) -> int | None:
        """OS thread ID of the most recent visual pool worker execution."""
        return self._last_worker_thread_ident

    def get_latest_snapshot(self) -> StateSnapshot:
        """Lock-free atomic reference read of the latest published snapshot."""
        return self._latest_snapshot

    def capture_fresh_snapshot(self) -> StateSnapshot:
        """Run a synchronous fresh capture on the visual worker pool."""
        if self._shutdown:
            raise RuntimeError("VisualPerceptionPool has been shut down")
        return self._pool.submit(self._run_capture).result()

    async def capture_async(self) -> StateSnapshot:
        """Run a fresh capture on the visual worker pool without blocking AsyncIO."""
        if self._shutdown:
            raise RuntimeError("VisualPerceptionPool has been shut down")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, self._run_capture)

    def shutdown(self, wait: bool = True) -> None:
        """Shut down the underlying worker thread pool."""
        self._shutdown = True
        self._pool.shutdown(wait=wait, cancel_futures=True)

    def _run_capture(self) -> StateSnapshot:
        self._last_worker_thread_ident = threading.get_ident()
        with self._seq_lock:
            self._frame_id += 1
            self._state_revision += 1
            frame_id = self._frame_id
            state_revision = self._state_revision

        raw_snap = self._producer(frame_id, state_revision)
        snap = replace(
            raw_snap,
            frame_id=max(raw_snap.frame_id, frame_id),
            state_revision=max(raw_snap.state_revision, state_revision),
        )
        with self._publish_lock:
            if snap.frame_id >= self._latest_snapshot.frame_id:
                self._latest_snapshot = snap
        return snap


class AsyncPlanner:
    """Unit 4: Async planner reading latest snapshots and submitting to Unit 5 non-blockingly."""

    def __init__(
        self,
        perception: PerceptionProvider,
        executor: SingleConsumerActionExecutor,
        stop_signal: StopSignal,
        grant_manager: SingleMatchGrantManager,
        *,
        planner_step: PlannerStep | None = None,
        tick_interval_s: float = 0.05,
        on_record: Callable[[ExecutionRecord], None] | None = None,
    ) -> None:
        if tick_interval_s <= 0.0:
            raise ValueError(f"tick_interval_s must be > 0, got {tick_interval_s}")
        self._perception = perception
        self._executor = executor
        self._stop_signal = stop_signal
        self._grant_manager = grant_manager
        self._planner_step = planner_step
        self._tick_interval_s = tick_interval_s
        self._on_record = on_record
        self._task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def latest_snapshot(self) -> StateSnapshot:
        """Read the latest perception snapshot without blocking."""
        return self._perception.get_latest_snapshot()

    async def submit_envelope(self, env: ActionEnvelope) -> ExecutionRecord:
        """Submit an ``ActionEnvelope`` to Unit 5 and await its result via ``wrap_future``."""
        loop = asyncio.get_running_loop()
        record = await asyncio.wrap_future(self._executor.submit(env), loop=loop)
        if self._on_record is not None:
            self._on_record(record)
        return record

    async def plan_and_submit(self, step: PlannerStep) -> ExecutionRecord | None:
        """Run one async planning step on the latest snapshot and submit if an envelope is built."""
        snap = self.latest_snapshot()
        env = await step(snap)
        if env is None:
            return None
        return await self.submit_envelope(env)

    async def start(self) -> None:
        """Start the optional background async planning coroutine task."""
        if self._planner_step is None or self.is_running:
            return
        self._task = asyncio.create_task(self._plan_loop(), name="lingpaw-async-planner")

    async def stop(self) -> None:
        """Cancel and await the background planning task cleanly."""
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _plan_loop(self) -> None:
        assert self._planner_step is not None
        while True:
            if not self._stop_signal.is_stopped and self._grant_manager.current_grant() is not None:
                await self.plan_and_submit(self._planner_step)
            await asyncio.sleep(self._tick_interval_s)


class BrainRuntime:
    """Facade wiring all five isolated execution units with ``StopSignal`` and grant control."""

    def __init__(
        self,
        driver: EmulatorDriver,
        snapshot_producer: SnapshotProducer,
        *,
        heartbeat_timeout_s: float = HeartbeatWatchdog.DEFAULT_TIMEOUT_SECONDS,
        heartbeat_poll_interval_s: float | None = None,
        mouse_threshold_px: float = 6.0,
        input_poll_interval_ms: int = 15,
        cursor_pos_getter: Callable[[], tuple[int, int] | None] | None = None,
        takeover_mode: TakeoverMode = "strict",
        tap_hold_s: float = 0.015,
        min_post_release_gap_s: float = 0.0,
        local_pre_dispatch_check: Callable[[ActionEnvelope], str | None] | None = None,
        post_verify: Callable[[ActionEnvelope], VerifyStatus] | None = None,
        planner_step: PlannerStep | None = None,
        planner_tick_interval_s: float = 0.05,
        on_execution_record: Callable[[ExecutionRecord], None] | None = None,
        visual_max_workers: int = 2,
        initial_snapshot: StateSnapshot | None = None,
        stop_signal: StopSignal | None = None,
        grant_manager: SingleMatchGrantManager | None = None,
        input_guard: NativeInputGuard | None = None,
    ) -> None:
        self._stop_signal = stop_signal or StopSignal()
        self._grant_manager = grant_manager or SingleMatchGrantManager()
        self._touch_guard = IdempotentTouchGuard(driver)

        # Unit 2: Dedicated Win32 native input listener thread
        self._input_guard = input_guard or NativeInputGuard(
            self._stop_signal,
            mouse_threshold_px=mouse_threshold_px,
            poll_interval_ms=input_poll_interval_ms,
            cursor_pos_getter=cursor_pos_getter,
            takeover_mode=takeover_mode,
        )
        self._takeover_mode: TakeoverMode = self._input_guard.takeover_mode
        self._thought_pill: str | None = None
        self._active_batch: str | None = None

        # Unit 1: AsyncIO heartbeat watchdog
        self._heartbeat_watchdog = HeartbeatWatchdog(
            self._stop_signal,
            self._grant_manager,
            timeout_s=heartbeat_timeout_s,
            poll_interval_s=heartbeat_poll_interval_s,
            on_timeout=self._on_heartbeat_timeout,
        )

        # Unit 3: Visual perception worker pool
        self._visual_pool = VisualPerceptionPool(
            snapshot_producer,
            max_workers=visual_max_workers,
            initial_snapshot=initial_snapshot,
        )

        # Unit 5: Sole action consumer thread
        self._executor = SingleConsumerActionExecutor(
            touch_guard=self._touch_guard,
            stop_signal=self._stop_signal,
            grant_manager=self._grant_manager,
            perception=self._visual_pool,
            tap_hold_s=tap_hold_s,
            min_post_release_gap_s=min_post_release_gap_s,
            local_pre_dispatch_check=local_pre_dispatch_check,
            post_verify=post_verify,
        )

        # Unit 4: Async planner submitting non-blockingly to Unit 5
        self._planner = AsyncPlanner(
            perception=self._visual_pool,
            executor=self._executor,
            stop_signal=self._stop_signal,
            grant_manager=self._grant_manager,
            planner_step=planner_step,
            tick_interval_s=planner_tick_interval_s,
            on_record=on_execution_record,
        )

        self._asyncio_thread_ident: int | None = None
        self._current_phase = MatchPhase.IDLE
        self._running = False

    @property
    def stop_signal(self) -> StopSignal:
        return self._stop_signal

    @property
    def grant_manager(self) -> SingleMatchGrantManager:
        return self._grant_manager

    @property
    def touch_guard(self) -> IdempotentTouchGuard:
        return self._touch_guard

    @property
    def heartbeat_watchdog(self) -> HeartbeatWatchdog:
        return self._heartbeat_watchdog

    @property
    def input_guard(self) -> NativeInputGuard:
        return self._input_guard

    @property
    def visual_pool(self) -> VisualPerceptionPool:
        return self._visual_pool

    @property
    def planner(self) -> AsyncPlanner:
        return self._planner

    @property
    def executor(self) -> SingleConsumerActionExecutor:
        return self._executor

    @property
    def current_phase(self) -> MatchPhase:
        return self._current_phase

    @property
    def takeover_mode(self) -> TakeoverMode:
        return self._takeover_mode

    @property
    def escape_hotkey(self) -> str | None:
        return self._input_guard.active_escape_hotkey

    @property
    def thought_pill(self) -> str | None:
        return self._thought_pill

    @property
    def active_batch(self) -> str | None:
        return self._active_batch

    def set_live_status(
        self,
        thought_pill: str | None = None,
        active_batch: str | None = None,
    ) -> None:
        """Update the live thought pill and active batch badge pushed to Desktop Stage."""
        self._thought_pill = thought_pill[:80] if thought_pill is not None else None
        self._active_batch = active_batch[:64] if active_batch is not None else None

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self) -> None:
        """Start all 5 units on the caller's asyncio event loop without blocking it."""
        if self._running:
            return
        self._asyncio_thread_ident = threading.get_ident()
        self._stop_signal.register_callback(self._on_stop_signal)

        try:
            self._input_guard.start()
            self._executor.start()
            await self._heartbeat_watchdog.start()
            await self._visual_pool.capture_async()
            await self._planner.start()
        except Exception:
            await self.stop()
            raise

        self._running = True

    def authorize_single_match(self, label: str = "standard_match") -> GrantToken:
        """Issue a fresh single-match grant, reset session stop state, and arm safety guards."""
        self._stop_signal.reset_for_new_session()
        token = self._grant_manager.issue_grant(match_label=label)
        self._current_phase = MatchPhase.AUTHORIZED
        self._heartbeat_watchdog.arm()
        self._input_guard.arm()
        return token

    def record_heartbeat(self) -> float:
        """Refresh the AsyncIO heartbeat watchdog timestamp."""
        return self._heartbeat_watchdog.record_heartbeat()

    def on_phase_observed(self, phase: MatchPhase) -> None:
        """Update observed match phase and enforce ``EndScreen -> Idle`` grant revocation."""
        self._grant_manager.on_phase_transition(phase)
        if phase in SingleMatchGrantManager.AUTO_REVOKE_PHASES:
            self._input_guard.disarm()
            self._heartbeat_watchdog.disarm()
            self._current_phase = MatchPhase.IDLE if phase is MatchPhase.END_SCREEN else phase
            return
        self._current_phase = phase

    def trigger_emergency_stop(self, reason: str) -> int:
        """Trigger lock-free emergency stop, revoke single-match grant, and disarm guards."""
        session = self._stop_signal.trigger_stop(reason)
        self._input_guard.disarm()
        self._heartbeat_watchdog.disarm()
        if self._grant_manager.current_grant() is not None:
            self._grant_manager.revoke(reason)
        self._executor.drain_pending_on_stop()
        self._current_phase = MatchPhase.STOPPED
        return session

    async def stop(self) -> None:
        """Cleanly shut down all 5 execution units (idempotent)."""
        self._running = False
        self._stop_signal.unregister_callback(self._on_stop_signal)
        self._input_guard.disarm()
        self._heartbeat_watchdog.disarm()

        await self._planner.stop()
        await self._heartbeat_watchdog.stop()
        self._input_guard.stop(timeout=2.0)
        self._executor.stop(timeout_s=2.0)
        self._visual_pool.shutdown(wait=True)

    def thread_isolation_report(self) -> dict[str, int | None]:
        """Return OS thread IDs proving isolation across all dedicated execution units."""
        return {
            "asyncio_loop": self._asyncio_thread_ident,
            "native_input_guard": self._input_guard.thread_ident,
            "visual_pool": self._visual_pool.last_worker_thread_ident,
            "action_executor": self._executor.thread_ident,
        }

    def _on_stop_signal(self, reason: str, _session: int) -> None:
        self._input_guard.disarm()
        self._heartbeat_watchdog.disarm()
        if self._grant_manager.current_grant() is not None:
            self._grant_manager.revoke(reason)
        self._current_phase = MatchPhase.STOPPED

    def _on_heartbeat_timeout(self, _reason: str) -> None:
        self._input_guard.disarm()
        self._current_phase = MatchPhase.STOPPED


__all__ = [
    "AsyncPlanner",
    "BrainRuntime",
    "HeartbeatWatchdog",
    "PlannerStep",
    "SnapshotProducer",
    "VisualPerceptionPool",
]
