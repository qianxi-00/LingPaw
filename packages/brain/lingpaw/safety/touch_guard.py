"""Idempotent touch contact guard and thread-safe offline MockEmulatorDriver (plan §4.2 B)."""

from __future__ import annotations

import threading
import time
from typing import TypeAlias

from lingpaw.safety.models import DriverIoError, EmulatorDriver

TouchEvent: TypeAlias = tuple[float, str, int, int | None, int | None]


class IdempotentTouchGuard:
    """Single-executor touch guard that tracks active contacts and releases idempotently.

    Cleanup via ``release_all_active()`` is completely decoupled from the normal action
    rate limiter so emergency releases are never throttled.
    """

    def __init__(self, driver: EmulatorDriver) -> None:
        self._driver = driver
        self._active_contacts: set[int] = set()
        self.touch_down_calls: int = 0
        self.touch_up_calls: int = 0
        self.cleanup_calls: int = 0
        self.cleanup_retries: int = 0

    @property
    def active_contacts(self) -> frozenset[int]:
        """Read-only snapshot of currently active touch contacts."""
        return frozenset(self._active_contacts)

    def touch_down_or_move(self, contact: int, x: int, y: int) -> None:
        """Send touch-down or trajectory move; avoid polluting active contacts on initial fail."""
        was_active = contact in self._active_contacts
        self.touch_down_calls += 1
        rc = self._driver.raw_touch_down(contact, x, y)
        if rc != 0:
            if not was_active:
                self._active_contacts.discard(contact)
            raise DriverIoError(f"touch_down failed for contact={contact} rc={rc}")
        self._active_contacts.add(contact)

    def touch_up(self, contact: int) -> None:
        """Idempotently release an active contact; no-op if already released."""
        if contact not in self._active_contacts:
            return
        self.touch_up_calls += 1
        rc = self._driver.raw_touch_up(contact)
        if rc == 0:
            self._active_contacts.discard(contact)
        else:
            raise DriverIoError(f"touch_up failed for contact={contact} rc={rc}")

    def release_all_active(self) -> bool:
        """Release all active contacts with up to 2 attempts each, swallowing exceptions."""
        self.cleanup_calls += 1
        for contact in list(self._active_contacts):
            for attempt in range(2):
                if attempt > 0:
                    self.cleanup_retries += 1
                self.touch_up_calls += 1
                try:
                    if self._driver.raw_touch_up(contact) == 0:
                        self._active_contacts.discard(contact)
                        break
                except Exception:
                    pass
        return len(self._active_contacts) == 0


class MockEmulatorDriver:
    """Thread-safe offline recording driver implementing ``EmulatorDriver`` for M0-B tests."""

    def __init__(
        self,
        *,
        down_latency_s: float = 0.0,
        up_latency_s: float = 0.0,
        fail_first_down: bool = False,
        fail_down_count: int = 0,
        transient_up_failures: int = 0,
        persistent_up_failure: bool = False,
        raise_on_up_failure: bool = False,
        error_rc: int = -1,
    ) -> None:
        self._lock = threading.Lock()
        self._down_latency_s = down_latency_s
        self._up_latency_s = up_latency_s
        self._remaining_down_failures = max(fail_down_count, 1 if fail_first_down else 0)
        self._remaining_up_failures = transient_up_failures
        self._persistent_up_failure = persistent_up_failure
        self._raise_on_up_failure = raise_on_up_failure
        self._error_rc = error_rc
        self._events: list[TouchEvent] = []

    def raw_touch_down(self, contact: int, x: int, y: int) -> int:
        if self._down_latency_s > 0.0:
            time.sleep(self._down_latency_s)
        with self._lock:
            self._events.append((time.monotonic(), "touch_down", contact, x, y))
            if self._remaining_down_failures > 0:
                self._remaining_down_failures -= 1
                return self._error_rc
            return 0

    def raw_touch_up(self, contact: int) -> int:
        if self._up_latency_s > 0.0:
            time.sleep(self._up_latency_s)
        with self._lock:
            self._events.append((time.monotonic(), "touch_up", contact, None, None))
            should_fail = self._persistent_up_failure
            if not should_fail and self._remaining_up_failures > 0:
                self._remaining_up_failures -= 1
                should_fail = True
            if should_fail:
                if self._raise_on_up_failure:
                    raise RuntimeError(f"mock touch_up exception for contact={contact}")
                return self._error_rc
            return 0

    @property
    def events(self) -> list[TouchEvent]:
        """Thread-safe snapshot copy of recorded ``(monotonic_ts, op, contact, x, y)`` events."""
        with self._lock:
            return list(self._events)

    def clear_events(self) -> None:
        with self._lock:
            self._events.clear()


__all__ = ["IdempotentTouchGuard", "MockEmulatorDriver", "TouchEvent"]
