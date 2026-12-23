"""Per-execution capability boundary. Scripts never receive a host reference."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, wait
from contextlib import AbstractContextManager, ExitStack
from typing import Any

from lingpaw.safety.stop_signal import StopSignal

from .ast_validator import LOCAL_METHODS
from .models import (
    DEFAULT_QUOTA,
    FatalPolicyError,
    PTCQuotaConfig,
    StopAbortedError,
    ToolDescriptor,
    ToolResult,
)

DispatchGuard = Callable[[ToolDescriptor, tuple[Any, ...], dict[str, Any]], bool]
ConfirmCallback = Callable[[str], bool | Future[bool]]
LeaseFactory = Callable[[], AbstractContextManager[Any]]
_CANCEL_GRACE_S = 0.25
_logger = logging.getLogger(__name__)


def bounded_copy(value: Any, quota: PTCQuotaConfig, *, host_return: bool = False) -> Any:
    """Bound expanded values, not just their outer length (including shared subtrees)."""
    remaining = 16384
    sequence_limit = min(quota.max_sequence_len, 256) if host_return else quota.max_sequence_len
    dict_limit = min(quota.max_sequence_len, 128) if host_return else quota.max_sequence_len

    def copy(item: Any, depth: int) -> Any:
        nonlocal remaining
        remaining -= 1
        if depth > 16 or remaining < 0:
            raise FatalPolicyError("value_complexity")
        if item is None or type(item) is bool:
            return item
        if type(item) is int:
            if abs(item) > quota.max_int_abs:
                raise FatalPolicyError("integer_limit")
            return item
        if type(item) is float:
            if not math.isfinite(item):
                raise FatalPolicyError("nonfinite_float")
            return item
        if type(item) is str:
            if len(item) > quota.max_string_len:
                raise FatalPolicyError("string_limit")
            return item
        if type(item) is list or type(item) is tuple:
            if len(item) > sequence_limit:
                raise FatalPolicyError("sequence_limit")
            items = [copy(child, depth + 1) for child in item]
            return tuple(items) if type(item) is tuple else items
        if type(item) is dict:
            if len(item) > dict_limit or any(type(key) is not str for key in item):
                raise FatalPolicyError("invalid_dict")
            return {copy(key, depth + 1): copy(child, depth + 1) for key, child in item.items()}
        raise FatalPolicyError("unsanitized_value")

    return copy(value, 0)


def sanitize_tool_return(value: Any) -> Any:
    return bounded_copy(value, DEFAULT_QUOTA, host_return=True)


class HostToolProxy:
    """A single run's guard, call budgets, stop epoch, deadline and audit trace.

    Write adapters must enqueue through the host's single consumer. Blocking operations
    return futures; confirmations must consume a trusted, unexpired UI decision.
    """

    def __init__(
        self,
        tools: Mapping[str, ToolDescriptor],
        *,
        stop_signal: StopSignal,
        quota: PTCQuotaConfig = DEFAULT_QUOTA,
        pre_dispatch_guard: DispatchGuard | None = None,
        confirm_callback: ConfirmCallback | None = None,
        physical_lease_factory: LeaseFactory | None = None,
        shadow_mode: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.tools = dict(tools)
        for name, tool in self.tools.items():
            if name != tool.name or name in LOCAL_METHODS or name.startswith("_"):
                raise ValueError("Invalid or reserved tool name")
            if tool.effect_class not in ("read_only", "idempotent_nav", "side_effect_mutating"):
                raise ValueError("Invalid tool effect class")
        self.stop_signal = stop_signal
        self.session = stop_signal.session_counter
        self.quota = quota
        self.pre_dispatch_guard = pre_dispatch_guard
        self.confirm_callback = confirm_callback
        self.physical_lease_factory = physical_lease_factory
        self.shadow_mode = shadow_mode
        self.clock = clock
        self.started = clock()
        self.deadline = self.started + quota.max_wall_time_s
        self.read_calls = 0
        self.write_calls = 0
        self.statements_executed = 0
        self.tool_trace: list[str] = []
        self.done_summary: str | None = None

    def check_active(self) -> None:
        if self.stop_signal.is_stopped:
            raise StopAbortedError("stop_requested")
        if self.stop_signal.session_counter != self.session:
            raise StopAbortedError("session_changed")
        if self.clock() > self.deadline:
            raise FatalPolicyError("deadline_exceeded")

    def step(self, method: str | None = None) -> None:
        self.check_active()
        if self.statements_executed + len(self.tool_trace) >= self.quota.max_statement_steps:
            raise FatalPolicyError("fuel_exhausted")
        if method is None:
            self.statements_executed += 1
        else:
            self.tool_trace.append(method)

    def _resolve(
        self,
        result: Any,
        tool: ToolDescriptor | None = None,
        lease: ExitStack | None = None,
        cancel: Callable[[], None] | None = None,
    ) -> Any:
        if not isinstance(result, Future):
            return result
        try:
            while not result.done():
                self.check_active()
                self.stop_signal.event.wait(min(0.005, self.deadline - self.clock()))
        except (FatalPolicyError, StopAbortedError) as error:
            if isinstance(error, FatalPolicyError) and tool is not None:
                self.stop_signal.trigger_stop("ptc_tool_timeout")
            if tool is not None and tool.cancel_hook is not None:
                try:
                    tool.cancel_hook()
                except Exception:
                    _logger.error("Tool cancellation hook failed")
            if cancel is not None:
                cancel()
            elif tool is None or tool.effect_class == "read_only":
                result.cancel()
            if not result.done():
                wait((result,), timeout=_CANCEL_GRACE_S)
            if lease is not None and not result.done():
                held = lease.pop_all()
                result.add_done_callback(lambda _: held.close())
            raise
        return result.result()

    def _invoke(
        self,
        tool: ToolDescriptor,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        lease: ExitStack | None,
    ) -> Any:
        future: Future[Any] = Future()
        pending: Future[Any] | None = None
        cancelled = threading.Event()

        def cancel() -> None:
            cancelled.set()
            if tool.effect_class == "read_only":
                future.cancel()
                if pending is not None:
                    pending.cancel()

        def worker() -> None:
            nonlocal pending
            if not future.set_running_or_notify_cancel():
                return
            try:
                self.check_active()
                result = tool.handler(*args, **kwargs)
                if isinstance(result, Future):
                    pending = result
                    if cancelled.is_set() and tool.effect_class == "read_only":
                        pending.cancel()
                    result = pending.result()
                future.set_result(result)
            except BaseException as error:
                future.set_exception(error)

        thread = threading.Thread(target=worker, name="lingpaw-ptc-tool", daemon=True)
        thread.start()
        try:
            return self._resolve(future, tool, lease, cancel)
        finally:
            thread.join(timeout=_CANCEL_GRACE_S if future.done() else 0.0)

    def _dispatch(self, tool: ToolDescriptor, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        physical = tool.requires_physical_lease or tool.name.startswith(("pointer_", "keyboard_"))
        physical = physical or tool.name in {"send_keys", "synthetic_key", "uia_key"}
        if physical and tool.effect_class == "read_only":
            raise FatalPolicyError("invalid_physical_tool")
        if tool.effect_class == "read_only":
            if self.read_calls >= self.quota.max_read_calls:
                raise FatalPolicyError("read_quota")
            self.read_calls += 1
        else:
            if self.write_calls >= self.quota.max_write_calls:
                raise FatalPolicyError("write_quota")
            self.write_calls += 1
            if self.shadow_mode:
                return ToolResult(ok=True, code="shadow")
        matcher = tool.high_risk_matcher
        reason = matcher(*args, **kwargs) if matcher is not None else None
        if reason is not None or tool.effect_class == "side_effect_mutating":
            self.check_active()
            if (
                self.confirm_callback is None
                or self._resolve(self.confirm_callback(reason or tool.name)) is not True
            ):
                raise FatalPolicyError("confirmation_denied")
        self.check_active()
        if self.pre_dispatch_guard is None:
            if tool.effect_class != "read_only":
                raise FatalPolicyError("guard_required")
        elif self.pre_dispatch_guard(tool, args, kwargs) is not True:
            raise FatalPolicyError("dispatch_denied")
        self.check_active()
        with ExitStack() as lease:
            if physical:
                if self.physical_lease_factory is None:
                    raise FatalPolicyError("lease_required")
                lease.enter_context(self.physical_lease_factory())
            self.check_active()
            return self._invoke(tool, args, kwargs, lease if physical else None)
        raise FatalPolicyError("lease_failed")

    def sleep_ms(self, ms: int) -> None:
        if type(ms) is not int or not 50 <= ms <= 2500:
            raise FatalPolicyError("sleep_bounds")
        self.check_active()
        if not self.shadow_mode:
            remaining = self.deadline - self.clock()
            self.stop_signal.event.wait(min(ms / 1000, remaining))
            self.check_active()
            if remaining < ms / 1000:
                raise FatalPolicyError("deadline_exceeded")

    def done(self, summary: str) -> None:
        if type(summary) is not str or len(summary) > self.quota.max_string_len:
            raise FatalPolicyError("invalid_summary")
        self.done_summary = summary

    def call(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        self.step(name)
        try:
            if name == "sleep_ms":
                self.sleep_ms(*args, **kwargs)
                return None
            if name == "done":
                self.done(*args, **kwargs)
                return None
            tool = self.tools.get(name)
            if tool is None:
                raise FatalPolicyError("unknown_tool")
            result = self._dispatch(
                tool, bounded_copy(args, self.quota), bounded_copy(kwargs, self.quota)
            )
            self.check_active()
            if type(result) is ToolResult:
                result = {
                    "ok": result.ok,
                    "data": result.data,
                    "code": result.code,
                    "message": result.message,
                    "candidates": result.candidates,
                }
            return sanitize_tool_return(result)
        except FatalPolicyError as error:
            if error.code != "deadline_exceeded":
                self.check_active()
            raise
        except Exception as error:
            self.check_active()
            raise FatalPolicyError("tool_error") from error
