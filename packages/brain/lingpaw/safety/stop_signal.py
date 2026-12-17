"""Lock-free priority emergency stop primitive (plan §2, §4.2 B, R03)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

StopCallback = Callable[[str, int], None]


class StopSignal:
    """Lock-free emergency stop signal decoupled from all driver I/O and execution locks.

    `trigger_stop()` sets `self.event` BEFORE acquiring the nanosecond `_counter_lock`,
    so blocked waiters and polling loops observe the stop immediately without waiting on
    any action execution lock.
    """

    def __init__(self) -> None:
        self.event = threading.Event()
        self._counter_lock = threading.Lock()
        self._session_counter = 0
        self._last_reason: str | None = None
        self._last_triggered_at_monotonic: float | None = None
        self._callbacks: list[StopCallback] = []

    def register_callback(self, callback: StopCallback) -> None:
        """Register a lightweight callback invoked (outside lock) on `trigger_stop()`."""
        with self._counter_lock:
            if callback not in self._callbacks:
                self._callbacks.append(callback)

    def unregister_callback(self, callback: StopCallback) -> None:
        """Unregister a previously registered stop callback (no-op if absent)."""
        with self._counter_lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

    def trigger_stop(self, reason: str) -> int:
        """Signal an immediate stop, increment `session_counter`, and notify callbacks."""
        self.event.set()
        triggered_at = time.monotonic()
        with self._counter_lock:
            self.event.set()
            self._session_counter += 1
            session = self._session_counter
            self._last_reason = reason
            self._last_triggered_at_monotonic = triggered_at
            callbacks = tuple(self._callbacks)

        for callback in callbacks:
            try:
                callback(reason, session)
            except Exception:
                logger.exception("StopSignal callback raised an exception for reason=%s", reason)

        return session

    def reset_for_new_session(self) -> int:
        """Clear the stop event and advance `session_counter` for a fresh session."""
        with self._counter_lock:
            self._session_counter += 1
            session = self._session_counter
            self._last_reason = None
            self._last_triggered_at_monotonic = None
            self.event.clear()
            return session

    @property
    def session_counter(self) -> int:
        with self._counter_lock:
            return self._session_counter

    @property
    def is_stopped(self) -> bool:
        return self.event.is_set()

    @property
    def last_reason(self) -> str | None:
        with self._counter_lock:
            return self._last_reason

    @property
    def last_triggered_at_monotonic(self) -> float | None:
        with self._counter_lock:
            return self._last_triggered_at_monotonic


__all__ = ["StopCallback", "StopSignal"]
