"""Bind core safety to the existing input, watchdog and serial dispatch primitives."""

from __future__ import annotations

from typing import TYPE_CHECKING

from lingpaw.runtime.five_unit_runtime import HeartbeatWatchdog
from lingpaw.safety.action_executor import ExecutionRecord, SingleConsumerActionExecutor
from lingpaw.safety.models import (
    ActionEnvelope,
    PerceptionProvider,
    SingleMatchGrantManager,
    VerifyStatus,
)
from lingpaw.safety.native_input_guard import NativeInputGuard, TakeoverMode
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import IdempotentTouchGuard

if TYPE_CHECKING:
    from lingpaw.core.safety.grants import TaskScopeGrantManager

TERMINAL_PHASES = frozenset(phase.value for phase in SingleMatchGrantManager.AUTO_REVOKE_PHASES) | {
    "completed",
    "cancelled",
    "failed",
}


class RuntimeInputGuard(NativeInputGuard):
    """Leave disarming to the runtime's generation-checked stop callback only."""

    def _trigger_if_needed(self, reason: str | None) -> str | None:
        if reason is not None:
            self._stop_signal.trigger_stop(reason)
        return reason


class ExecutorGrantBridge(SingleMatchGrantManager):
    """Adapt the two legacy consumers without granting unscoped touch access to other tasks."""

    def __init__(self, grants: TaskScopeGrantManager) -> None:
        super().__init__()
        self._grants = grants

    def is_valid(self, grant_id: str | None) -> bool:
        grant = self._grants.current_grant()
        return grant is not None and grant.policy == "single_match" and grant.grant_id == grant_id

    def revoke(self, reason: str) -> None:
        self._grants.revoke(reason)


__all__ = [
    "TERMINAL_PHASES",
    "ActionEnvelope",
    "ExecutionRecord",
    "ExecutorGrantBridge",
    "HeartbeatWatchdog",
    "IdempotentTouchGuard",
    "NativeInputGuard",
    "PerceptionProvider",
    "RuntimeInputGuard",
    "SingleConsumerActionExecutor",
    "StopSignal",
    "TakeoverMode",
    "VerifyStatus",
]
