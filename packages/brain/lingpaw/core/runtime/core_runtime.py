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
from lingpaw.safety.native_input_guard import DEFAULT_ESCAPE_HOTKEY


class CoreSafetyRuntime:
    """Keep the manual escape hotkey live; create a strict guard only when requested."""

    def __init__(
        self,
        *,
        takeover_mode: TakeoverMode = "manual",
        escalate_to_strict: bool = False,
        escape_hotkey: str = DEFAULT_ESCAPE_HOTKEY,
        allow_stop_button_only: bool = False,
        tail_settle_s: float = 0.30,
        heartbeat_timeout_s: float = HeartbeatWatchdog.DEFAULT_TIMEOUT_SECONDS,
        touch_guard: IdempotentTouchGuard | None = None,
        perception: PerceptionProvider | None = None,
        min_post_release_gap_s: float = 0.0,
        stop_signal: StopSignal | None = None,
    ) -> None:
        self._lifecycle_lock = threading.RLock()
        self._running = False
        self._takeover_mode: TakeoverMode = takeover_mode
        self._escalate_to_strict = bool(escalate_to_strict)
        self._allow_stop_button_only = bool(allow_stop_button_only)
        self.stop_signal = stop_signal if stop_signal is not None else StopSignal()
        self.grant_manager = TaskScopeGrantManager(self.stop_signal)
        self.confirm_gate = ConfirmGate(self.stop_signal)
        self.input_guard = RuntimeInputGuard(
            self.stop_signal,
            takeover_mode=takeover_mode,
            escape_hotkey=escape_hotkey,
        )
        if takeover_mode == "strict":
            self.strict_guard: RuntimeInputGuard | None = self.input_guard
        elif self._escalate_to_strict:
            self.strict_guard = RuntimeInputGuard(self.stop_signal, takeover_mode="strict")
        else:
            self.strict_guard = None

        self.physical_leases = PhysicalInputLeaseManager(
            self.stop_signal,
            takeover_mode=takeover_mode,
            escalate_to_strict=self._escalate_to_strict,
            tail_settle_s=tail_settle_s,
            on_mode_change=self._change_mode if self.strict_guard is not None else None,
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

    @property
    def takeover_mode(self) -> TakeoverMode:
        return self._takeover_mode

    @property
    def has_strict_guard(self) -> bool:
        return self.strict_guard is not None

    @property
    def strict_guard_armed(self) -> bool:
        return self.strict_guard is not None and self.strict_guard.is_armed

    @property
    def active_escape_hotkey(self) -> str | None:
        return self.input_guard.active_escape_hotkey

    def _manual_hotkey_ready(self) -> bool:
        if self._takeover_mode != "manual":
            return True
        return self.input_guard.active_escape_hotkey is not None or self._allow_stop_button_only

    def _change_mode(self, mode: TakeoverMode) -> None:
        if self.strict_guard is None:
            return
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
            if self.strict_guard is not None and self.strict_guard is not self.input_guard:
                self.strict_guard.disarm()

    async def start(self) -> None:
        try:
            self.input_guard.start()
            if self.strict_guard is not None and self.strict_guard is not self.input_guard:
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
            strict_ok = self.strict_guard is None or self.strict_guard.is_running
            if not (
                self._running
                and self.heartbeat_watchdog.is_running
                and self.input_guard.is_running
                and strict_ok
            ):
                raise RuntimeError("Start the safety runtime before authorization")
            if not self._manual_hotkey_ready():
                raise RuntimeError(
                    "Manual global escape hotkey unavailable; refusing authorization (fail-closed)"
                )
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

    def physical_input(
        self,
        grant_id: str,
        window_title: str | None = None,
        *,
        hwnd: int | None = None,
        pid: int | None = None,
    ) -> PhysicalInputLease:
        """Acquire immediately before physical dispatch to an allowlisted or owned aux window."""
        with self._lifecycle_lock:
            has_title = isinstance(window_title, str) and bool(window_title)
            has_aux = type(hwnd) is int and hwnd > 0 and type(pid) is int and pid > 0
            if (not has_title and not has_aux) or not self.grant_manager.validate(
                grant_id,
                window_title=window_title if has_title else None,
                hwnd=hwnd,
                pid=pid,
            ):
                raise PermissionError("No active grant for this window")
            if not self.input_guard.is_running or not self._manual_hotkey_ready():
                self.trigger_emergency_stop("escape_hotkey_unavailable")
                raise InterruptedError("Manual escape hotkey guard is unavailable")
            lease = self.physical_leases.acquire()
            if self.physical_leases.escalates_to_strict and (
                self.strict_guard is None
                or not self.strict_guard.is_running
                or not self.strict_guard.is_armed
            ):
                lease.release()
                self.trigger_emergency_stop("physical_guard_unavailable")
                raise InterruptedError("Strict takeover is unavailable")
            if not self.grant_manager.validate(
                grant_id,
                window_title=window_title if has_title else None,
                hwnd=hwnd,
                pid=pid,
            ):
                lease.release()
                raise InterruptedError("Grant changed during acquisition")
            return lease

    def record_heartbeat(self) -> float:
        return self.heartbeat_watchdog.record_heartbeat()

    def on_phase_observed(self, phase: str) -> None:
        with self._lifecycle_lock:
            if phase in TERMINAL_PHASES and self.grant_manager.current_grant() is not None:
                self.trigger_emergency_stop(f"phase_transition:{phase}")

    def complete_grant_session(self, grant_id: str, reason: str) -> bool:
        """Atomically revoke the matching grant and disarm guards without triggering StopSignal."""
        with self._lifecycle_lock:
            cur = self.grant_manager.current_grant()
            if not grant_id or cur is None or cur.grant_id != grant_id:
                return False
            self.grant_manager.revoke(reason)
            self.heartbeat_watchdog.disarm()
            self.input_guard.disarm()
            if self.strict_guard is not None and self.strict_guard is not self.input_guard:
                self.strict_guard.disarm()
            self.physical_leases.reset()
            return True

    def settle_active_session(self, reason: str) -> bool:
        """Revoke any active core grant and disarm guards/leases without triggering StopSignal."""
        with self._lifecycle_lock:
            had_grant = self.grant_manager.current_grant() is not None
            if had_grant:
                self.grant_manager.revoke(reason)
            self.heartbeat_watchdog.disarm()
            self.input_guard.disarm()
            if self.strict_guard is not None and self.strict_guard is not self.input_guard:
                self.strict_guard.disarm()
            self.physical_leases.reset()
            return had_grant

    def trigger_stop_for_session(self, expected_session: int, reason: str) -> int | None:
        """Trigger emergency stop only if `expected_session` is still current and active."""
        with self._lifecycle_lock:
            if (
                self.stop_signal.session_counter != expected_session
                or self.stop_signal.is_stopped
            ):
                return None
            return self.stop_signal.trigger_stop(reason)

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
        if self.strict_guard is not None and self.strict_guard is not self.input_guard:
            self.strict_guard.stop()
        self.input_guard.stop()
