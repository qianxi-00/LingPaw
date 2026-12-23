"""Shared safety lifecycle for a single authorized task at a time."""

from __future__ import annotations

import threading
from pathlib import Path

from lingpaw.core.safety import (
    ConfirmGate,
    GrantPolicy,
    PhysicalInputLease,
    PhysicalInputLeaseManager,
    StopSignal,
    TakeoverMode,
    TaskScopeGrant,
    TaskScopeGrantManager,
)
from lingpaw.core.safety.runtime_bridge import (
    TERMINAL_PHASES,
    ExecutorGrantBridge,
    HeartbeatWatchdog,
    IdempotentTouchGuard,
    PerceptionProvider,
    RuntimeInputGuard,
    SingleConsumerActionExecutor,
)


class CoreSafetyRuntime:
    """Keep the manual escape hotkey live while a strict guard covers physical leases."""

    def __init__(
        self,
        *,
        takeover_mode: TakeoverMode = "manual",
        tail_settle_s: float = 0.30,
        heartbeat_timeout_s: float = HeartbeatWatchdog.DEFAULT_TIMEOUT_SECONDS,
        touch_guard: IdempotentTouchGuard | None = None,
        perception: PerceptionProvider | None = None,
        min_post_release_gap_s: float = 0.0,
    ) -> None:
        self._lifecycle_lock = threading.RLock()
        self._running = False
        self.stop_signal = StopSignal()
        self.grant_manager = TaskScopeGrantManager(self.stop_signal)
        self.confirm_gate = ConfirmGate(self.stop_signal)
        self.input_guard = RuntimeInputGuard(self.stop_signal, takeover_mode=takeover_mode)
        self.strict_guard = (
            self.input_guard
            if takeover_mode == "strict"
            else RuntimeInputGuard(self.stop_signal, takeover_mode="strict")
        )
        self.physical_leases = PhysicalInputLeaseManager(
            self.stop_signal,
            takeover_mode=takeover_mode,
            tail_settle_s=tail_settle_s,
            on_mode_change=self._change_mode,
            lifecycle_lock=self._lifecycle_lock,
        )
        bridge = ExecutorGrantBridge(self.grant_manager)
        self.heartbeat_watchdog = HeartbeatWatchdog(
            self.stop_signal, bridge, timeout_s=heartbeat_timeout_s
        )
        self.executor: SingleConsumerActionExecutor | None = None
        if touch_guard is not None and perception is not None:
            self.executor = SingleConsumerActionExecutor(
                touch_guard,
                self.stop_signal,
                bridge,
                perception,
                min_post_release_gap_s=min_post_release_gap_s,
            )
        elif touch_guard is not None or perception is not None:
            raise ValueError("The executor requires both touch_guard and perception")
        self.stop_signal.register_callback(self._on_stop)

    def _change_mode(self, mode: TakeoverMode) -> None:
        if mode == "strict":
            if not self.strict_guard.is_running:
                raise RuntimeError("Physical takeover monitor is not running")
            self.strict_guard.arm()
        else:
            self.strict_guard.disarm()

    def _on_stop(self, _reason: str, session: int) -> None:
        with self._lifecycle_lock:
            if session != self.stop_signal.session_counter:
                return
            self.heartbeat_watchdog.disarm()
            self.input_guard.disarm()
            if self.strict_guard is not self.input_guard:
                self.strict_guard.disarm()

    async def start(self) -> None:
        try:
            self.input_guard.start()
            if self.strict_guard is not self.input_guard:
                self.strict_guard.start()
            await self.heartbeat_watchdog.start()
            if self.executor is not None:
                self.executor.start()
            with self._lifecycle_lock:
                self._running = True
        except BaseException:
            await self.stop()
            raise

    def authorize(
        self,
        policy: GrantPolicy,
        label: str,
        *,
        allowed_windows: tuple[str, ...] = (),
        workspace_path: str | Path | None = None,
    ) -> TaskScopeGrant:
        """Start a new session only on explicit human authorization from the control loop."""
        with self._lifecycle_lock:
            if not (
                self._running
                and self.heartbeat_watchdog.is_running
                and self.input_guard.is_running
                and self.strict_guard.is_running
            ):
                raise RuntimeError("Start the safety runtime before authorization")
            if self.grant_manager.current_grant() is not None:
                self.trigger_emergency_stop("grant_replaced")
            self.stop_signal.reset_for_new_session()
            grant = self.grant_manager.issue(
                policy, label, allowed_windows=allowed_windows, workspace_path=workspace_path
            )
            self.input_guard.arm()
            self.heartbeat_watchdog.arm()
            if not self.grant_manager.validate(grant.grant_id):
                self.trigger_emergency_stop("interrupted_authorization")
                raise InterruptedError("Session ended while arming guards")
            return grant

    def physical_input(self, grant_id: str, window_title: str) -> PhysicalInputLease:
        """Acquire immediately before physical dispatch to an exact allowlisted window."""
        with self._lifecycle_lock:
            if not window_title or not self.grant_manager.validate(
                grant_id, window_title=window_title
            ):
                raise PermissionError("No active grant for this window")
            lease = self.physical_leases.acquire()
            if not self.strict_guard.is_running or not self.strict_guard.is_armed:
                self.trigger_emergency_stop("physical_guard_unavailable")
                raise InterruptedError("Strict takeover is unavailable")
            if not self.grant_manager.validate(grant_id, window_title=window_title):
                lease.release()
                raise InterruptedError("Grant changed during acquisition")
            return lease

    def record_heartbeat(self) -> float:
        return self.heartbeat_watchdog.record_heartbeat()

    def on_phase_observed(self, phase: str) -> None:
        with self._lifecycle_lock:
            if phase in TERMINAL_PHASES and self.grant_manager.current_grant() is not None:
                self.trigger_emergency_stop(f"phase_transition:{phase}")

    def trigger_emergency_stop(self, reason: str) -> int:
        return self.stop_signal.trigger_stop(reason)

    async def stop(self) -> None:
        with self._lifecycle_lock:
            self._running = False
            if not self.stop_signal.is_stopped:
                self.trigger_emergency_stop("runtime_stopped")
        await self.heartbeat_watchdog.stop()
        if self.executor is not None:
            self.executor.stop()
        if self.strict_guard is not self.input_guard:
            self.strict_guard.stop()
        self.input_guard.stop()
