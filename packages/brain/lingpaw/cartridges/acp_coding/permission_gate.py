"""Fail-closed, one-use ACP permissions bound to a native confirmation and stop epoch."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import replace

from lingpaw.safety.stop_signal import StopSignal

from .models import PermissionOutcome, PermissionRequest

ConfirmCallback = Callable[[PermissionRequest], Awaitable[Mapping[str, object]]]


class AcpPermissionGate:
    """One gate per ACP connection. Never reuse a server request within its session."""

    def __init__(
        self,
        stop_signal: StopSignal,
        confirm: ConfirmCallback,
        *,
        timeout_s: float = 60.0,
        wait_indefinitely_for_readonly: bool = True,
    ) -> None:
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("A finite positive permission timeout is required")
        self.stop_signal = stop_signal
        self._confirm = confirm
        self._timeout_s = timeout_s
        self._wait_readonly = wait_indefinitely_for_readonly
        self._lock = threading.Lock()
        self._seen: set[tuple[str, str | int]] = set()

    async def request_permission(self, request: PermissionRequest) -> PermissionOutcome:
        key = (request.session_id, request.request_id)
        epoch = self.stop_signal.session_counter
        with self._lock:
            if key in self._seen:
                return "denied"
            self._seen.add(key)
        loop = asyncio.get_running_loop()
        stopped = asyncio.Event()

        def on_stop(_reason: str, _session: int) -> None:
            if not loop.is_closed():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(stopped.set)

        def cancelled() -> bool:
            return self.stop_signal.is_stopped or epoch != self.stop_signal.session_counter

        timeout = self._timeout_s
        indefinite = request.action_kind == "read_only" and self._wait_readonly
        deadline = None if indefinite else time.monotonic() + timeout
        preview = replace(
            request, expires_at_mono_ms=None if deadline is None else int(deadline * 1000)
        )
        stop_wait = asyncio.create_task(stopped.wait())
        decision: asyncio.Future[Mapping[str, object]] | None = None
        self.stop_signal.register_callback(on_stop)
        try:
            if cancelled():
                return "cancelled"
            decision = asyncio.ensure_future(self._confirm(preview))
            await asyncio.wait(
                (stop_wait, decision),
                timeout=None if indefinite else timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancelled() or stop_wait.done() or decision.cancelled():
                return "cancelled"
            if not decision.done() or (deadline is not None and time.monotonic() >= deadline):
                return "timed_out_denied"
            result = decision.result()
            if (
                result.get("confirm_id") == preview.confirm_id
                and result.get("approved") is True
                and result.get("source") in ("ui_click", "physical_key")
            ):
                return "approved"
            return "denied"
        except Exception:
            return "denied"
        finally:
            self.stop_signal.unregister_callback(on_stop)
            stop_wait.cancel()
            if decision is not None:
                decision.cancel()
                decision.add_done_callback(
                    lambda done: None if done.cancelled() else done.exception()
                )
