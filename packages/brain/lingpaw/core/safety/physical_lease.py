"""Temporarily enable physical takeover for pointer and keyboard injection."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable

from lingpaw.core.safety.runtime_bridge import StopSignal, TakeoverMode

MIN_TAIL_SETTLE_S = 0.30


class PhysicalInputLease:
    """An acquired lease. A stop invalidates it even before the context exits."""

    def __init__(self, manager: PhysicalInputLeaseManager) -> None:
        self._manager = manager
        self._entered = False

    @property
    def active(self) -> bool:
        return self._manager.is_active(self)

    def release(self) -> None:
        self._manager.release(self)

    def __enter__(self) -> PhysicalInputLease:
        with self._manager._lock:
            if not self.active:
                raise InterruptedError("Physical input lease is no longer active")
            if self._entered:
                raise RuntimeError("Physical input lease already entered")
            self._entered = True
            return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class PhysicalInputLeaseManager:
    """Serialize guard transitions. The hook must arm strict monitoring before returning."""

    def __init__(
        self,
        stop_signal: StopSignal,
        *,
        on_mode_change: Callable[[TakeoverMode], None],
        takeover_mode: TakeoverMode = "manual",
        tail_settle_s: float = MIN_TAIL_SETTLE_S,
        lifecycle_lock: threading.RLock | None = None,
    ) -> None:
        if takeover_mode not in ("manual", "strict"):
            raise ValueError("Unknown takeover mode")
        if not math.isfinite(tail_settle_s) or tail_settle_s < MIN_TAIL_SETTLE_S:
            raise ValueError("tail_settle_s must be finite and at least 0.30 seconds")
        self._stop = stop_signal
        self._base = takeover_mode
        self._mode = takeover_mode
        self._change = on_mode_change
        self._tail_settle_s = tail_settle_s
        self._lock = lifecycle_lock if lifecycle_lock is not None else threading.RLock()
        self._leases: set[PhysicalInputLease] = set()
        self._timer: threading.Timer | None = None
        self._session = stop_signal.session_counter
        stop_signal.register_callback(self._on_stop)

    @property
    def effective_mode(self) -> TakeoverMode:
        with self._lock:
            return self._mode

    def is_active(self, lease: PhysicalInputLease) -> bool:
        with self._lock:
            return (
                lease in self._leases
                and self._session == self._stop.session_counter
                and not self._stop.is_stopped
            )

    def acquire(self) -> PhysicalInputLease:
        with self._lock:
            if self._stop.is_stopped:
                raise InterruptedError("Cannot acquire physical input after stop")
            session = self._stop.session_counter
            if session != self._session:
                self._leases.clear()
                self._session = session
            self._cancel_timer()
            if self._mode != "strict":
                self._change("strict")
                self._mode = "strict"
            if self._stop.is_stopped or session != self._stop.session_counter:
                self._restore()
                raise InterruptedError("Session changed while arming physical input")
            lease = PhysicalInputLease(self)
            self._leases.add(lease)
            return lease

    def release(self, lease: PhysicalInputLease) -> None:
        with self._lock:
            if lease not in self._leases:
                return
            self._leases.remove(lease)
            if self._leases or self._base == "strict":
                return
            self._timer = threading.Timer(self._tail_settle_s, self._finish_tail)
            self._timer.daemon = True
            self._timer.start()

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _finish_tail(self) -> None:
        with self._lock:
            if self._timer is threading.current_thread():
                self._timer = None
                self._restore()

    def _restore(self) -> None:
        if self._mode != self._base:
            self._change(self._base)
            self._mode = self._base

    def _on_stop(self, _reason: str, session: int) -> None:
        with self._lock:
            if self._session < session:
                self._leases.clear()
                self._cancel_timer()
                self._restore()
