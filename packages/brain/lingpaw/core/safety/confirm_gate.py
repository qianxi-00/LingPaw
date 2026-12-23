"""One-shot preview and commit decisions, shared by the control loop and input thread."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Literal
from uuid import uuid4

from lingpaw.core.safety.runtime_bridge import StopSignal

ConfirmSource = Literal["ui_click", "physical_key"]
ConfirmStatus = Literal["approved", "denied", "cancelled", "expired", "already_consumed"]
NormalizedBox = tuple[float, float, float, float]


def is_normalized_box(box: Sequence[float]) -> bool:
    """Coordinates are relative to the target ClientRect on a 0..1000 scale."""
    if len(box) != 4 or any(type(value) not in (int, float) for value in box):
        return False
    left, top, right, bottom = box
    return 0 <= left < right <= 1000 and 0 <= top < bottom <= 1000


@dataclass(frozen=True, slots=True)
class ConfirmRequest:
    cartridge_id: str
    action_summary: str
    risk_reason: str
    roi_norm_box: NormalizedBox | None
    expires_at_mono: float
    confirm_id: str = field(default_factory=lambda: str(uuid4()), init=False)

    def __post_init__(self) -> None:
        texts = (self.cartridge_id, self.action_summary, self.risk_reason)
        if not all(text.strip() for text in texts):
            raise ValueError("A confirmation requires a cartridge, action and risk")
        if self.roi_norm_box is not None and not is_normalized_box(self.roi_norm_box):
            raise ValueError("Expected a 0..1000 normalized [left, top, right, bottom] box")


@dataclass
class _Pending:
    request: ConfirmRequest
    session: int
    result: Future[ConfirmStatus] = field(default_factory=Future)


class ConfirmGate:
    """Only an explicit 'approved' result permits commit, subject to rechecking the grant."""

    def __init__(
        self, stop_signal: StopSignal, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._stop = stop_signal
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}
        self._expired: set[str] = set()
        stop_signal.register_callback(self._on_stop)

    def _open(
        self,
        cartridge_id: str,
        action_summary: str,
        risk_reason: str,
        roi_norm_box: NormalizedBox | None,
        timeout_s: float,
    ) -> _Pending:
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be finite and positive")
        with self._lock:
            session = self._stop.session_counter
            if self._stop.is_stopped:
                raise InterruptedError("Cannot request confirmation after stop")
            now = self._clock()
            for pending in tuple(self._pending.values()):
                if now >= pending.request.expires_at_mono:
                    self._finish(pending, "expired")
            request = ConfirmRequest(
                cartridge_id, action_summary, risk_reason, roi_norm_box, now + timeout_s
            )
            entry = _Pending(request, session)
            self._pending[request.confirm_id] = entry
            return entry

    def request(
        self,
        *,
        cartridge_id: str,
        action_summary: str,
        risk_reason: str,
        roi_norm_box: NormalizedBox | None = None,
        timeout_s: float = 30.0,
    ) -> ConfirmRequest:
        entry = self._open(cartridge_id, action_summary, risk_reason, roi_norm_box, timeout_s)
        return entry.request

    def decide(self, confirm_id: str, *, approved: bool, source: ConfirmSource) -> ConfirmStatus:
        if source not in ("ui_click", "physical_key") or not isinstance(approved, bool):
            raise ValueError("An explicit UI click or physical key decision is required")
        with self._lock:
            entry = self._pending.get(confirm_id)
            if entry is None:
                return "expired" if confirm_id in self._expired else "already_consumed"
            if self._clock() >= entry.request.expires_at_mono:
                return self._finish(entry, "expired")
            if self._stop.session_counter != entry.session or self._stop.is_stopped:
                return self._finish(entry, "cancelled")
            return self._finish(entry, "approved" if approved else "denied")

    def _finish(self, entry: _Pending, status: ConfirmStatus) -> ConfirmStatus:
        """Consume under the gate lock, then notify any asyncio waiter thread-safely."""
        confirm_id = entry.request.confirm_id
        del self._pending[confirm_id]
        if status == "cancelled" and self._clock() >= entry.request.expires_at_mono:
            status = "expired"
        if status == "expired":
            self._expired.add(confirm_id)
        entry.result.set_result(status)
        return status

    def _on_stop(self, _reason: str, session: int) -> None:
        with self._lock:
            for entry in tuple(self._pending.values()):
                if entry.session < session:
                    self._finish(entry, "cancelled")

    def cancel_all(self) -> None:
        with self._lock:
            for entry in tuple(self._pending.values()):
                self._finish(entry, "cancelled")

    async def request_and_wait(
        self,
        *,
        cartridge_id: str,
        action_summary: str,
        risk_reason: str,
        on_request: Callable[[ConfirmRequest], None],
        roi_norm_box: NormalizedBox | None = None,
        timeout_s: float = 30.0,
    ) -> ConfirmStatus:
        """Publish through a nonblocking hook, e.g. Queue.put_nowait, and wait without polling."""
        entry = self._open(cartridge_id, action_summary, risk_reason, roi_norm_box, timeout_s)
        try:
            on_request(entry.request)
            remaining = entry.request.expires_at_mono - self._clock()
            await asyncio.wait([asyncio.wrap_future(entry.result)], timeout=max(0.0, remaining))
            with self._lock:
                if not entry.result.done():
                    self._finish(entry, "expired")
            return entry.result.result()
        finally:
            with self._lock:
                if not entry.result.done():
                    self._finish(entry, "cancelled")
