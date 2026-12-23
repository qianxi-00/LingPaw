"""Bounded AST tree walk on an isolated interpreter thread."""

from __future__ import annotations

import ast
import asyncio
import json
import math
import operator
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from contextlib import suppress
from functools import partial
from typing import Any

from lingpaw.safety.stop_signal import StopSignal

from .ast_validator import PTCStaticValidator
from .host_proxy import (
    ConfirmCallback,
    DispatchGuard,
    HostToolProxy,
    LeaseFactory,
    bounded_copy,
)
from .models import (
    DEFAULT_QUOTA,
    FatalPolicyError,
    PTCExecutionReport,
    PTCQuotaConfig,
    StopAbortedError,
    ToolDescriptor,
)

_ARITHMETIC: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_COMPARE: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
    ast.In: lambda left, right: left in right,
    ast.NotIn: lambda left, right: left not in right,
}
_PURE: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "all": all,
    "any": any,
    "len": len,
    "max": max,
    "min": min,
    "round": round,
}


class _Done(Exception):
    pass


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _TreeWalk:
    def __init__(self, host: HostToolProxy) -> None:
        self.host = host
        self.quota = host.quota
        self.locals: dict[str, Any] = {}

    def _bind(self, target: ast.expr, value: Any) -> None:
        if isinstance(target, ast.Name):
            self.locals[target.id] = value
        elif isinstance(target, ast.Tuple) and isinstance(value, (list, tuple)):
            for part, item in zip(target.elts, value, strict=True):
                self._bind(part, item)
        else:
            raise FatalPolicyError("invalid_unpack")

    def block(self, statements: list[ast.stmt]) -> None:
        for statement in statements:
            self.host.step()
            if isinstance(statement, ast.Assign):
                self._bind(statement.targets[0], self._expr(statement.value))
            elif isinstance(statement, ast.AugAssign):
                value = self._binary(
                    statement.op, self._expr(statement.target), self._expr(statement.value)
                )
                self._bind(statement.target, value)
            elif isinstance(statement, ast.Expr):
                self._expr(statement.value)
            elif isinstance(statement, ast.If):
                self.block(statement.body if self._expr(statement.test) else statement.orelse)
            elif isinstance(statement, ast.For):
                items = self._expr(statement.iter)
                if not isinstance(items, (list, tuple)) or (
                    len(items) > self.quota.max_loop_iterations
                ):
                    raise FatalPolicyError("loop_limit")
                for item in items:
                    self._bind(statement.target, item)
                    try:
                        self.block(statement.body)
                    except _Break:
                        break
                    except _Continue:
                        continue
            elif isinstance(statement, ast.Break):
                raise _Break
            elif isinstance(statement, ast.Continue):
                raise _Continue
            else:
                raise FatalPolicyError("forbidden_statement")

    def _binary(self, operation: ast.operator, left: Any, right: Any) -> Any:
        if isinstance(operation, ast.Mult) and isinstance(right, (str, list, tuple)):
            left, right = right, left
        if isinstance(left, (str, list, tuple)):
            if isinstance(operation, ast.Add) and type(right) is type(left):
                size = len(left) + len(right)
            elif isinstance(operation, ast.Mult) and type(right) is int:
                size = len(left) * max(0, right)
            else:
                raise FatalPolicyError("invalid_sequence_operation")
            if isinstance(left, str):
                if size > self.quota.max_string_len:
                    raise FatalPolicyError("string_limit")
            elif size > self.quota.max_sequence_len:
                raise FatalPolicyError("sequence_limit")
        elif not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
            raise FatalPolicyError("invalid_operands")
        return bounded_copy(_ARITHMETIC[type(operation)](left, right), self.quota)

    def _builtin(self, name: str, args: list[Any]) -> Any:
        if name == "str":
            if len(args) != 1:
                raise FatalPolicyError("invalid_str")
            value = args[0]
            if value is not None and type(value) not in (bool, int, float, str):
                raise FatalPolicyError("invalid_str")
            if type(value) is float and not math.isfinite(value):
                raise FatalPolicyError("nonfinite_float")
            rendered = str(value)
            if len(rendered) > self.quota.max_string_len:
                raise FatalPolicyError("string_limit")
            return rendered
        if name == "round" and len(args) == 2 and (type(args[1]) is not int or abs(args[1]) > 324):
            raise FatalPolicyError("precision_limit")
        if name == "range":
            if len(args) != 1 or type(args[0]) is not int:
                raise FatalPolicyError("invalid_range")
            if args[0] > min(self.quota.max_loop_iterations, self.quota.max_sequence_len):
                raise FatalPolicyError("loop_limit")
            return list(range(args[0]))
        if name == "enumerate":
            if not 1 <= len(args) <= 2 or not isinstance(args[0], (list, tuple, str)):
                raise FatalPolicyError("invalid_enumerate")
            if len(args[0]) > self.quota.max_sequence_len:
                raise FatalPolicyError("sequence_limit")
            return bounded_copy(list(enumerate(*args)), self.quota)
        return bounded_copy(_PURE[name](*args), self.quota)

    def _call_value_method(self, target: Any, name: str, args: list[Any]) -> Any:
        if type(target) is str:
            if name == "lower":
                if args:
                    raise FatalPolicyError("forbidden_call")
                return bounded_copy(target.lower(), self.quota)
            if name == "upper":
                if args:
                    raise FatalPolicyError("forbidden_call")
                return bounded_copy(target.upper(), self.quota)
            if name == "strip":
                if not args:
                    return bounded_copy(target.strip(), self.quota)
                if len(args) == 1 and type(args[0]) is str:
                    return bounded_copy(target.strip(args[0]), self.quota)
                raise FatalPolicyError("forbidden_call")
            if name == "startswith":
                if len(args) == 1 and type(args[0]) is str:
                    return target.startswith(args[0])
                raise FatalPolicyError("forbidden_call")
            if name == "endswith":
                if len(args) == 1 and type(args[0]) is str:
                    return target.endswith(args[0])
                raise FatalPolicyError("forbidden_call")
            raise FatalPolicyError("forbidden_call")
        if type(target) is dict and name == "get":
            if not 1 <= len(args) <= 2:
                raise FatalPolicyError("forbidden_call")
            key = args[0]
            if key is not None and type(key) not in (bool, int, float, str):
                raise FatalPolicyError("forbidden_call")
            default = args[1] if len(args) == 2 else None
            return bounded_copy(target.get(key, default), self.quota)
        raise FatalPolicyError("forbidden_call")

    def _expr(self, node: ast.expr) -> Any:
        self.host.check_active()
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return self.locals[node.id]
        if isinstance(node, (ast.Tuple, ast.List)):
            items = [self._expr(item) for item in node.elts]
            return bounded_copy(tuple(items) if isinstance(node, ast.Tuple) else items, self.quota)
        if isinstance(node, ast.Dict):
            mapping: dict[str, Any] = {}
            for key, value in zip(node.keys, node.values, strict=True):
                if key is None or type(label := self._expr(key)) is not str:
                    raise FatalPolicyError("invalid_dict")
                mapping[label] = self._expr(value)
            return bounded_copy(mapping, self.quota)
        if isinstance(node, ast.Subscript):
            target = self._expr(node.value)
            if isinstance(node.slice, ast.Slice):
                parts = (node.slice.lower, node.slice.upper, node.slice.step)
                index = slice(*(None if part is None else self._expr(part) for part in parts))
                return target[index]
            return target[self._expr(node.slice)]
        if isinstance(node, ast.IfExp):
            return self._expr(node.body if self._expr(node.test) else node.orelse)
        if isinstance(node, ast.BinOp):
            return self._binary(node.op, self._expr(node.left), self._expr(node.right))
        if isinstance(node, ast.UnaryOp):
            operand = self._expr(node.operand)
            if isinstance(node.op, ast.Not):
                return not operand
            return bounded_copy(-operand if isinstance(node.op, ast.USub) else +operand, self.quota)
        if isinstance(node, ast.BoolOp):
            for child in node.values:
                value = self._expr(child)
                if bool(value) == isinstance(node.op, ast.Or):
                    return value
            return value
        if isinstance(node, ast.Compare):
            left = self._expr(node.left)
            for operation, other in zip(node.ops, node.comparators, strict=True):
                right = self._expr(other)
                if not _COMPARE[type(operation)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.JoinedStr):
            text = ""
            for field in node.values:
                text += self._expr(field)
                if len(text) > self.quota.max_string_len:
                    raise FatalPolicyError("string_limit")
            return text
        if isinstance(node, ast.FormattedValue):
            if node.conversion != -1 or node.format_spec is not None:
                raise FatalPolicyError("unsafe_fstring")
            scalar = self._expr(node.value)
            if scalar is not None and type(scalar) not in (bool, int, float, str):
                raise FatalPolicyError("unsafe_fstring")
            if type(scalar) is float and not math.isfinite(scalar):
                raise FatalPolicyError("nonfinite_float")
            piece = str(scalar)
            if len(piece) > self.quota.max_string_len:
                raise FatalPolicyError("string_limit")
            return piece
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                args = [self._expr(argument) for argument in node.args]
                return self._builtin(node.func.id, args)
            if isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "ctx":
                    args = [self._expr(argument) for argument in node.args]
                    kwargs = {
                        item.arg: self._expr(item.value) for item in node.keywords if item.arg
                    }
                    result = self.host.call(node.func.attr, tuple(args), kwargs)
                    if self.host.done_summary is not None:
                        raise _Done
                    return bounded_copy(result, self.quota)
                if node.keywords:
                    raise FatalPolicyError("forbidden_call")
                target = self._expr(node.func.value)
                args = [self._expr(argument) for argument in node.args]
                return self._call_value_method(target, node.func.attr, args)
        raise FatalPolicyError("forbidden_expression")


def _report(host: HostToolProxy, reason: str | None) -> PTCExecutionReport:
    summary = host.done_summary or ""
    detail = (reason or summary)[:80]
    while True:
        receipt = json.dumps(
            {"ok": reason is None, "code" if reason else "summary": detail},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if len(receipt.encode("utf-8", errors="replace")) <= 80:
            break
        detail = detail[:-1]
    return PTCExecutionReport(
        ok=reason is None,
        done_summary=summary,
        compact_receipt=receipt,
        statements_executed=host.statements_executed,
        read_calls=host.read_calls,
        write_calls=host.write_calls,
        elapsed_ms=(host.clock() - host.started) * 1000,
        shadow_mode=host.shadow_mode,
        aborted_reason=reason,
        tool_trace=tuple(host.tool_trace),
    )


class RestrictedPTCRunner:
    def __init__(
        self,
        tools: Mapping[str, ToolDescriptor] | None = None,
        *,
        stop_signal: StopSignal | None = None,
        quota: PTCQuotaConfig = DEFAULT_QUOTA,
        pre_dispatch_guard: DispatchGuard | None = None,
        confirm_callback: ConfirmCallback | None = None,
        physical_lease_factory: LeaseFactory | None = None,
        shadow_mode: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.stop_signal = stop_signal or StopSignal()
        self._new_host = partial(
            HostToolProxy,
            dict(tools or {}),
            stop_signal=self.stop_signal,
            quota=quota,
            pre_dispatch_guard=pre_dispatch_guard,
            confirm_callback=confirm_callback,
            physical_lease_factory=physical_lease_factory,
            shadow_mode=shadow_mode,
            clock=clock,
        )
        self.last_report: PTCExecutionReport | None = None

    def _execute(self, source: str, host: HostToolProxy) -> PTCExecutionReport:
        reason: str | None = None
        try:
            host.check_active()
            tree = PTCStaticValidator(host.quota, tools=host.tools).validate(source)
            with suppress(_Done):
                _TreeWalk(host).block(tree.body)
            host.check_active()
        except StopAbortedError as error:
            error.report = self.last_report = _report(host, "stopped")
            raise
        except FatalPolicyError as error:
            reason = error.code
        except (ArithmeticError, LookupError, TypeError, ValueError, RecursionError):
            reason = "invalid_operation"
        report = _report(host, reason)
        self.last_report = report
        return report

    def _submit(self, source: str) -> tuple[Future[PTCExecutionReport], threading.Thread]:
        host = self._new_host()
        future: Future[PTCExecutionReport] = Future()

        def worker() -> None:
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(self._execute(source, host))
            except BaseException as error:
                future.set_exception(error)

        thread = threading.Thread(target=worker, name="lingpaw-ptc-worker", daemon=True)
        thread.start()
        return future, thread

    def run(self, source: str) -> PTCExecutionReport:
        future, thread = self._submit(source)
        try:
            return future.result()
        finally:
            thread.join(timeout=0.5)

    async def run_async(self, source: str) -> PTCExecutionReport:
        future, thread = self._submit(source)
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            self.stop_signal.trigger_stop("ptc_cancelled")
            await asyncio.to_thread(thread.join, 0.5)
            raise
        finally:
            if future.done():
                thread.join(timeout=0.5)
