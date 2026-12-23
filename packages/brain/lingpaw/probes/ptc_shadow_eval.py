"""Wave 0.5C: pure-Python AST tree-walk PTC sandbox prototype and shadow evaluator.

Implements the restricted Programmatic Tool Calling (PTC) sandbox described in
``docs/plans/phase2-v3-general-runtime-and-cartridge-plan.md`` (§4.1.1, §5, R-V3-06):

- ``validate_ptc_source``: static pre-parse / pre-walk validator (source bytes, AST
  node count and depth, literal bounds, statement/expression whitelist, f-string and
  call restrictions, forbidden identifiers).
- ``sanitize_tool_return``: recursive deep-copy boundary that only admits plain data.
- ``ToolResult`` / ``FatalPolicyError`` / ``StopAbortedError``: three-tier outcome model.
- ``PtcInterpreter``: AST tree-walk evaluator with exact fuel accounting, write/read
  budgets, wall-clock limit, and ``StopSignal`` emergency preemption.  This module
  never performs dynamic code execution (no ``exec``, ``eval`` or ``compile``).
- ``ShadowToolbox``: shadow-mode host stubs that record planned invocations with zero
  real OS side effects.
- 20-task Windows desktop benchmark runnable with ``--offline-mock`` or ``--live``.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import math
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from lingpaw.config import LingPawSettings, get_settings
from lingpaw.llm.gateway_probe import (
    GatewayConfigError,
    percentile,
    require_gateway_credentials,
    summarize_latencies,
)
from lingpaw.logging_redaction import configure_logging, redact_text
from lingpaw.safety.stop_signal import StopSignal

__all__ = [
    "BENCHMARK_TASKS",
    "FatalPolicyError",
    "FuelExhaustedError",
    "MAX_AST_DEPTH",
    "MAX_AST_NODES",
    "MAX_LITERAL_LEN",
    "MAX_LOOP_ITERATIONS",
    "MAX_READ_CALLS",
    "MAX_SOURCE_BYTES",
    "MAX_STATEMENT_STEPS",
    "MAX_WALL_TIME_S",
    "MAX_WRITE_CALLS",
    "PtcInterpreter",
    "PtcRunResult",
    "PtcValidationError",
    "SAFE_BUILTINS",
    "ShadowScenario",
    "ShadowToolbox",
    "StopAbortedError",
    "TOOLBOX_METHODS",
    "ToolResult",
    "ValidatedProgram",
    "extract_ptc_script",
    "main",
    "run_live_benchmark",
    "run_offline_mock_benchmark",
    "run_ptc_script",
    "sanitize_tool_return",
    "validate_ptc_source",
]

# ---------------------------------------------------------------------------
# Limits (R-V3-06 / §4.1.1)
# ---------------------------------------------------------------------------

MAX_SOURCE_BYTES = 8192
MAX_AST_NODES = 300
MAX_AST_DEPTH = 8
MAX_LITERAL_LEN = 4096
MAX_STATEMENT_STEPS = 120
MAX_WRITE_CALLS = 12
MAX_READ_CALLS = 24
MAX_WALL_TIME_S = 8.0
MAX_LOOP_ITERATIONS = 16
MAX_INT_ABS = 10**9
MAX_STR_LEN = 4096
MAX_SEQ_LEN = 256
MAX_DICT_LEN = 128
MAX_RETURN_DEPTH = 16
MAX_RETURN_NODES = 2048

SAFE_BUILTINS: frozenset[str] = frozenset(
    {"len", "min", "max", "abs", "round", "range", "enumerate", "any", "all"}
)

TOOLBOX_METHODS: frozenset[str] = frozenset(
    {
        "list_controls",
        "uia_text",
        "uia_invoke",
        "uia_set_value",
        "uia_key",
        "focus_window",
        "scroll",
        "wait_until_control",
        "wait_until_change",
        "sleep_ms",
        "done",
    }
)
WRITE_METHODS: frozenset[str] = frozenset(
    {"uia_invoke", "uia_set_value", "uia_key", "focus_window", "scroll"}
)
READ_METHODS: frozenset[str] = frozenset(
    {"list_controls", "uia_text", "wait_until_control", "wait_until_change"}
)

_FORBIDDEN_BINOPS = (ast.Pow, ast.LShift, ast.MatMult)
_SAFE_FORMAT_SPEC_RE = re.compile(r"[<>=^]?[+\- ]?(?:\.\d{1,2})?[dfs]?")


# ---------------------------------------------------------------------------
# Three-tier outcome model
# ---------------------------------------------------------------------------


class FatalPolicyError(Exception):
    """Unrecoverable policy, grant, budget, or sanitization violation."""

    def __init__(self, message: str, *, code: str = "policy_violation") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class PtcValidationError(FatalPolicyError):
    """Static pre-check rejection (syntax or sandbox policy)."""

    def __init__(self, message: str, *, code: str = "validation_error") -> None:
        super().__init__(message, code=code)


class FuelExhaustedError(FatalPolicyError):
    """Statement/tool fuel or wall-clock budget exhausted."""

    def __init__(self, message: str, *, code: str = "statement_fuel_exhausted") -> None:
        super().__init__(message, code=code)


class StopAbortedError(BaseException):
    """Uncatchable emergency stop raised when ``StopSignal`` is set."""

    def __init__(self, reason: str = "stop_requested") -> None:
        super().__init__(reason)
        self.reason = reason


class _ScriptRuntimeError(Exception):
    """Script-level runtime error (type error, missing key, division by zero...)."""


class _BreakSignal(Exception):
    """Internal control flow for ``break``."""


class _ContinueSignal(Exception):
    """Internal control flow for ``continue``."""


def sanitize_tool_return(value: Any) -> Any:
    """Deep-copy and validate a host tool return value.

    Only ``None``, ``bool``, ``int`` (``abs <= 1e9``), finite ``float``, ``str``
    (``len <= 4096``), ``list``/``tuple`` (``len <= 256``) and ``dict`` (``len <= 128``,
    ``str`` keys) are admitted.  Any host object, callable, exception, file handle,
    container subclass, cycle, or oversized value raises ``FatalPolicyError``.
    """
    return _sanitize_value(value, depth=0, budget=[0], seen=set())


def _sanitize_value(value: Any, *, depth: int, budget: list[int], seen: set[int]) -> Any:
    if depth > MAX_RETURN_DEPTH:
        raise FatalPolicyError(
            f"tool return exceeds max nesting depth {MAX_RETURN_DEPTH}",
            code="unsanitized_tool_return",
        )
    budget[0] += 1
    if budget[0] > MAX_RETURN_NODES:
        raise FatalPolicyError(
            f"tool return exceeds max node budget {MAX_RETURN_NODES}",
            code="unsanitized_tool_return",
        )
    if value is None:
        return None
    value_type = type(value)
    if value_type is bool:
        return value
    if value_type is int:
        if abs(value) > MAX_INT_ABS:
            raise FatalPolicyError(
                f"tool return integer exceeds bound {MAX_INT_ABS}",
                code="unsanitized_tool_return",
            )
        return value
    if value_type is float:
        if not math.isfinite(value):
            raise FatalPolicyError(
                "tool return contains non-finite float", code="unsanitized_tool_return"
            )
        return value
    if value_type is str:
        if len(value) > MAX_STR_LEN:
            raise FatalPolicyError(
                f"tool return string exceeds {MAX_STR_LEN} characters",
                code="unsanitized_tool_return",
            )
        return value
    if value_type is list or value_type is tuple:
        if len(value) > MAX_SEQ_LEN:
            raise FatalPolicyError(
                f"tool return sequence exceeds {MAX_SEQ_LEN} elements",
                code="unsanitized_tool_return",
            )
        marker = id(value)
        if marker in seen:
            raise FatalPolicyError(
                "tool return contains a cyclic container", code="unsanitized_tool_return"
            )
        seen.add(marker)
        try:
            return [
                _sanitize_value(item, depth=depth + 1, budget=budget, seen=seen) for item in value
            ]
        finally:
            seen.discard(marker)
    if value_type is dict:
        if len(value) > MAX_DICT_LEN:
            raise FatalPolicyError(
                f"tool return dict exceeds {MAX_DICT_LEN} entries",
                code="unsanitized_tool_return",
            )
        marker = id(value)
        if marker in seen:
            raise FatalPolicyError(
                "tool return contains a cyclic container", code="unsanitized_tool_return"
            )
        seen.add(marker)
        try:
            result: dict[str, Any] = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise FatalPolicyError(
                        "tool return dict keys must be str", code="unsanitized_tool_return"
                    )
                if len(key) > MAX_STR_LEN:
                    raise FatalPolicyError(
                        f"tool return dict key exceeds {MAX_STR_LEN} characters",
                        code="unsanitized_tool_return",
                    )
                result[key] = _sanitize_value(item, depth=depth + 1, budget=budget, seen=seen)
            return result
        finally:
            seen.discard(marker)
    raise FatalPolicyError(
        f"tool return contains disallowed host object type {value_type.__name__!r}",
        code="unsanitized_tool_return",
    )


@dataclass(frozen=True)
class ToolResult:
    """Recoverable tool outcome serialized as a sanitized dict for PTC scripts."""

    ok: bool
    data: Any = None
    code: str = ""
    message: str = ""
    candidates: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        ok_value = sanitize_tool_return(self.ok)
        if type(ok_value) is not bool:
            raise FatalPolicyError(
                "ToolResult.ok must be a bool", code="unsanitized_tool_return"
            )
        code_value = sanitize_tool_return(self.code)
        if type(code_value) is not str:
            raise FatalPolicyError(
                "ToolResult.code must be a str", code="unsanitized_tool_return"
            )
        message_value = sanitize_tool_return(self.message)
        if type(message_value) is not str:
            raise FatalPolicyError(
                "ToolResult.message must be a str", code="unsanitized_tool_return"
            )
        candidates_value = sanitize_tool_return(list(self.candidates))
        if not isinstance(candidates_value, list) or not all(
            isinstance(item, str) for item in candidates_value
        ):
            raise FatalPolicyError(
                "ToolResult.candidates must be a tuple of str", code="unsanitized_tool_return"
            )
        payload: dict[str, Any] = {
            "ok": ok_value,
            "data": sanitize_tool_return(self.data),
            "code": code_value,
            "message": message_value,
            "candidates": candidates_value,
        }
        return payload


# ---------------------------------------------------------------------------
# Static validator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ValidatedProgram:
    """Result of ``validate_ptc_source`` for an accepted script."""

    source: str
    tree: ast.Module
    node_count: int
    max_depth: int


class _StaticValidator:
    """Single-pass AST counter and whitelist validator.

    Depth convention: ``Module`` is depth 0; each nested AST node below it adds 1.
    Marker singletons (``expr_context``/``operator``/``unaryop``/``boolop``/``cmpop``)
    are not counted; ``ast.keyword`` counts as a node but does not add nesting depth.
    """

    def __init__(self) -> None:
        self.node_count = 0
        self.max_depth = 0

    def validate(self, tree: ast.Module) -> None:
        self._visit_module(tree, depth=0)

    def _count_node(self, depth: int) -> None:
        self.node_count += 1
        if self.node_count > MAX_AST_NODES:
            raise PtcValidationError(
                f"AST exceeds {MAX_AST_NODES} nodes", code="ast_too_large"
            )
        if depth > self.max_depth:
            self.max_depth = depth
        if depth > MAX_AST_DEPTH:
            raise PtcValidationError(
                f"AST nesting depth {depth} exceeds {MAX_AST_DEPTH}", code="ast_too_deep"
            )

    def _visit_module(self, node: ast.Module, *, depth: int) -> None:
        self._count_node(depth)
        for stmt in node.body:
            self._visit_stmt(stmt, depth=depth + 1, loop_depth=0)

    def _visit_stmt(self, node: ast.stmt, *, depth: int, loop_depth: int) -> None:
        self._count_node(depth)
        if isinstance(node, ast.Assign):
            if len(node.targets) != 1:
                raise PtcValidationError(
                    "chained assignment is forbidden; assign one target per statement",
                    code="invalid_target",
                )
            self._validate_target(node.targets[0], depth=depth + 1, allow_tuple=True)
            self._visit_expr(node.value, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.AugAssign):
            if not isinstance(node.target, ast.Name):
                raise PtcValidationError(
                    "augmented assignment target must be a single name", code="invalid_target"
                )
            self._count_node(depth + 1)
            self._check_identifier(node.target.id)
            self._check_binop(node.op)
            self._check_static_mult(node.target, node.value, op=node.op)
            self._visit_expr(node.value, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.If):
            self._visit_expr(node.test, depth=depth + 1, loop_depth=loop_depth)
            for stmt in node.body:
                self._visit_stmt(stmt, depth=depth + 1, loop_depth=loop_depth)
            for stmt in node.orelse:
                self._visit_stmt(stmt, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.For):
            if node.orelse:
                raise PtcValidationError(
                    "for-else is forbidden", code="forbidden_node"
                )
            self._validate_target(node.target, depth=depth + 1, allow_tuple=True)
            self._visit_expr(node.iter, depth=depth + 1, loop_depth=loop_depth)
            for stmt in node.body:
                self._visit_stmt(stmt, depth=depth + 1, loop_depth=loop_depth + 1)
            return
        if isinstance(node, ast.Break):
            if loop_depth == 0:
                raise PtcValidationError(
                    "break outside loop", code="invalid_control_flow"
                )
            return
        if isinstance(node, ast.Continue):
            if loop_depth == 0:
                raise PtcValidationError(
                    "continue outside loop", code="invalid_control_flow"
                )
            return
        if isinstance(node, ast.Expr):
            self._visit_expr(node.value, depth=depth + 1, loop_depth=loop_depth)
            return
        raise PtcValidationError(
            f"forbidden syntax: {type(node).__name__}", code="forbidden_node"
        )

    def _validate_target(self, target: ast.expr, *, depth: int, allow_tuple: bool) -> None:
        if isinstance(target, ast.Name):
            self._count_node(depth)
            self._check_identifier(target.id)
            return
        if isinstance(target, ast.Tuple) and allow_tuple:
            self._count_node(depth)
            if not target.elts:
                raise PtcValidationError(
                    "empty tuple assignment target", code="invalid_target"
                )
            if len(target.elts) > MAX_SEQ_LEN:
                raise PtcValidationError(
                    f"tuple target exceeds {MAX_SEQ_LEN} elements", code="literal_too_large"
                )
            for elt in target.elts:
                if not isinstance(elt, ast.Name):
                    raise PtcValidationError(
                        "only a one-level tuple of names may be assigned",
                        code="invalid_target",
                    )
                self._validate_target(elt, depth=depth + 1, allow_tuple=False)
            return
        raise PtcValidationError(
            f"invalid assignment target: {type(target).__name__}", code="invalid_target"
        )

    def _check_identifier(self, name: str) -> None:
        if name.startswith("_"):
            raise PtcValidationError(
                f"identifiers starting with '_' are forbidden: {name!r}",
                code="forbidden_identifier",
            )
        if name == "ctx":
            raise PtcValidationError(
                "'ctx' is reserved and may only be used as ctx.<method>()",
                code="reserved_name",
            )
        if name in SAFE_BUILTINS:
            raise PtcValidationError(
                f"builtin {name!r} may only be called directly", code="reserved_name"
            )

    def _visit_expr(self, node: ast.expr, *, depth: int, loop_depth: int) -> None:
        if isinstance(node, ast.Constant):
            self._visit_constant(node, depth=depth)
            return
        if isinstance(node, ast.Name):
            self._count_node(depth)
            self._check_identifier(node.id)
            return
        if isinstance(node, ast.BinOp):
            self._count_node(depth)
            self._check_binop(node.op)
            self._check_static_mult(node.left, node.right, op=node.op)
            self._visit_expr(node.left, depth=depth + 1, loop_depth=loop_depth)
            self._visit_expr(node.right, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.UnaryOp):
            self._count_node(depth)
            if not isinstance(node.op, (ast.UAdd, ast.USub, ast.Not, ast.Invert)):
                raise PtcValidationError(
                    f"forbidden unary operator: {type(node.op).__name__}",
                    code="forbidden_operator",
                )
            self._visit_expr(node.operand, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.BoolOp):
            self._count_node(depth)
            if not isinstance(node.op, (ast.And, ast.Or)):
                raise PtcValidationError(
                    f"forbidden boolean operator: {type(node.op).__name__}",
                    code="forbidden_operator",
                )
            for value in node.values:
                self._visit_expr(value, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.Compare):
            self._count_node(depth)
            allowed_cmp = (
                ast.Eq,
                ast.NotEq,
                ast.Lt,
                ast.LtE,
                ast.Gt,
                ast.GtE,
                ast.In,
                ast.NotIn,
                ast.Is,
                ast.IsNot,
            )
            for op in node.ops:
                if not isinstance(op, allowed_cmp):
                    raise PtcValidationError(
                        f"forbidden comparison operator: {type(op).__name__}",
                        code="forbidden_operator",
                    )
            self._visit_expr(node.left, depth=depth + 1, loop_depth=loop_depth)
            for comparator in node.comparators:
                self._visit_expr(comparator, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.Subscript):
            self._count_node(depth)
            self._visit_expr(node.value, depth=depth + 1, loop_depth=loop_depth)
            self._visit_expr(node.slice, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.Slice):
            self._count_node(depth)
            for part in (node.lower, node.upper, node.step):
                if part is not None:
                    self._visit_expr(part, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, (ast.List, ast.Tuple)):
            self._count_node(depth)
            if len(node.elts) > MAX_SEQ_LEN:
                raise PtcValidationError(
                    f"sequence literal exceeds {MAX_SEQ_LEN} elements",
                    code="literal_too_large",
                )
            for elt in node.elts:
                self._visit_expr(elt, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.Dict):
            self._count_node(depth)
            if len(node.keys) > MAX_DICT_LEN:
                raise PtcValidationError(
                    f"dict literal exceeds {MAX_DICT_LEN} entries", code="literal_too_large"
                )
            for key_node, value_node in zip(node.keys, node.values, strict=True):
                if key_node is None:
                    raise PtcValidationError(
                        "dict unpacking is forbidden", code="forbidden_node"
                    )
                self._visit_expr(key_node, depth=depth + 1, loop_depth=loop_depth)
                self._visit_expr(value_node, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.IfExp):
            self._count_node(depth)
            self._visit_expr(node.test, depth=depth + 1, loop_depth=loop_depth)
            self._visit_expr(node.body, depth=depth + 1, loop_depth=loop_depth)
            self._visit_expr(node.orelse, depth=depth + 1, loop_depth=loop_depth)
            return
        if isinstance(node, ast.JoinedStr):
            self._count_node(depth)
            self._validate_joined_str(node, depth=depth, loop_depth=loop_depth)
            return
        if isinstance(node, ast.FormattedValue):
            raise PtcValidationError(
                "FormattedValue is only valid inside an f-string", code="fstring_unsafe"
            )
        if isinstance(node, ast.Call):
            self._visit_call(node, depth=depth, loop_depth=loop_depth)
            return
        if isinstance(node, ast.Attribute):
            raise PtcValidationError(
                "attribute access is forbidden", code="forbidden_attribute"
            )
        raise PtcValidationError(
            f"forbidden expression: {type(node).__name__}", code="forbidden_node"
        )

    def _visit_constant(self, node: ast.Constant, *, depth: int) -> None:
        self._count_node(depth)
        value = node.value
        if value is None or type(value) is bool:
            return
        if type(value) is int:
            if abs(value) > MAX_INT_ABS:
                raise PtcValidationError(
                    f"integer literal exceeds bound {MAX_INT_ABS}", code="literal_too_large"
                )
            return
        if type(value) is float:
            if not math.isfinite(value):
                raise PtcValidationError(
                    "non-finite float literal is forbidden", code="literal_too_large"
                )
            return
        if type(value) is str:
            if len(value) > MAX_LITERAL_LEN:
                raise PtcValidationError(
                    f"string literal exceeds {MAX_LITERAL_LEN} characters",
                    code="literal_too_large",
                )
            return
        raise PtcValidationError(
            f"unsupported literal type: {type(value).__name__}", code="forbidden_node"
        )

    def _check_binop(self, op: ast.operator) -> None:
        if isinstance(op, _FORBIDDEN_BINOPS):
            raise PtcValidationError(
                f"forbidden operator: {type(op).__name__}", code="forbidden_operator"
            )
        allowed = (
            ast.Add,
            ast.Sub,
            ast.Mult,
            ast.Div,
            ast.FloorDiv,
            ast.Mod,
            ast.BitAnd,
            ast.BitOr,
            ast.BitXor,
            ast.RShift,
        )
        if not isinstance(op, allowed):
            raise PtcValidationError(
                f"forbidden operator: {type(op).__name__}", code="forbidden_operator"
            )

    def _check_static_mult(self, left: ast.expr, right: ast.expr, *, op: ast.operator) -> None:
        if not isinstance(op, ast.Mult):
            return
        for seq_node, int_node in ((left, right), (right, left)):
            if not isinstance(int_node, ast.Constant) or type(int_node.value) is not int:
                continue
            count = int_node.value
            if count <= 0:
                continue
            if isinstance(seq_node, ast.Constant) and isinstance(seq_node.value, str):
                if len(seq_node.value) * count > MAX_LITERAL_LEN:
                    raise PtcValidationError(
                        "string literal repetition exceeds limit", code="literal_too_large"
                    )
            elif (
                isinstance(seq_node, (ast.List, ast.Tuple))
                and len(seq_node.elts) * count > MAX_SEQ_LEN
            ):
                raise PtcValidationError(
                    "sequence literal repetition exceeds limit", code="literal_too_large"
                )

    def _validate_joined_str(
        self, node: ast.JoinedStr, *, depth: int, loop_depth: int
    ) -> None:
        for value in node.values:
            if isinstance(value, ast.Constant):
                self._visit_constant(value, depth=depth + 1)
            elif isinstance(value, ast.FormattedValue):
                self._visit_formatted_value(value, depth=depth + 1, loop_depth=loop_depth)
            else:
                raise PtcValidationError(
                    "unsupported f-string component", code="fstring_unsafe"
                )

    def _visit_formatted_value(
        self, node: ast.FormattedValue, *, depth: int, loop_depth: int
    ) -> None:
        self._count_node(depth)
        inner = node.value
        if isinstance(inner, ast.Name):
            self._count_node(depth + 1)
            self._check_identifier(inner.id)
        elif isinstance(inner, ast.Constant):
            self._visit_constant(inner, depth=depth + 1)
        else:
            raise PtcValidationError(
                "f-string expressions may only be a bare name or literal",
                code="fstring_unsafe",
            )
        if node.conversion not in (-1, 115, 114, 97):
            raise PtcValidationError(
                "unsupported f-string conversion", code="fstring_unsafe"
            )
        self._validate_format_spec(node.format_spec, depth=depth + 1, loop_depth=loop_depth)

    def _validate_format_spec(
        self, spec: ast.expr | None, *, depth: int, loop_depth: int
    ) -> None:
        del loop_depth
        if spec is None:
            return
        if isinstance(spec, ast.Constant):
            if not isinstance(spec.value, str):
                raise PtcValidationError(
                    "f-string format_spec must be a string literal", code="fstring_unsafe"
                )
            self._visit_constant(spec, depth=depth)
            if _SAFE_FORMAT_SPEC_RE.fullmatch(spec.value) is None:
                raise PtcValidationError(
                    f"unsafe f-string format_spec: {spec.value!r}", code="fstring_unsafe"
                )
            return
        if isinstance(spec, ast.JoinedStr):
            self._count_node(depth)
            pieces: list[str] = []
            for value in spec.values:
                if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                    raise PtcValidationError(
                        "f-string format_spec may only contain literal text",
                        code="fstring_unsafe",
                    )
                self._count_node(depth + 1)
                if len(value.value) > MAX_LITERAL_LEN:
                    raise PtcValidationError(
                        f"string literal exceeds {MAX_LITERAL_LEN} characters",
                        code="literal_too_large",
                    )
                pieces.append(value.value)
            combined = "".join(pieces)
            if _SAFE_FORMAT_SPEC_RE.fullmatch(combined) is None:
                raise PtcValidationError(
                    f"unsafe f-string format_spec: {combined!r}", code="fstring_unsafe"
                )
            return
        raise PtcValidationError(
            "f-string format_spec must be literal text", code="fstring_unsafe"
        )

    def _visit_keywords(
        self, keywords: list[ast.keyword], *, depth: int, loop_depth: int
    ) -> None:
        for kw in keywords:
            if kw.arg is None:
                raise PtcValidationError(
                    "**kwargs unpacking is forbidden", code="forbidden_call"
                )
            if kw.arg.startswith("_"):
                raise PtcValidationError(
                    f"keyword names starting with '_' are forbidden: {kw.arg!r}",
                    code="forbidden_identifier",
                )
            self._count_node(depth + 1)
            self._visit_expr(kw.value, depth=depth + 1, loop_depth=loop_depth)

    def _visit_call(self, node: ast.Call, *, depth: int, loop_depth: int) -> None:
        self._count_node(depth)
        func = node.func
        if isinstance(func, ast.Attribute):
            base = func.value
            if not isinstance(base, ast.Name) or base.id != "ctx":
                raise PtcValidationError(
                    "only ctx.<method>() calls are allowed", code="forbidden_call"
                )
            self._count_node(depth + 1)
            self._count_node(depth + 2)
            if func.attr.startswith("_"):
                raise PtcValidationError(
                    f"attributes starting with '_' are forbidden: {func.attr!r}",
                    code="forbidden_identifier",
                )
            if func.attr not in TOOLBOX_METHODS:
                raise PtcValidationError(
                    f"unknown tool method: ctx.{func.attr}", code="unknown_tool"
                )
            for arg in node.args:
                self._visit_expr(arg, depth=depth + 1, loop_depth=loop_depth)
            self._visit_keywords(node.keywords, depth=depth, loop_depth=loop_depth)
            return
        if isinstance(func, ast.Name):
            if func.id.startswith("_"):
                raise PtcValidationError(
                    f"identifiers starting with '_' are forbidden: {func.id!r}",
                    code="forbidden_identifier",
                )
            if func.id not in SAFE_BUILTINS:
                raise PtcValidationError(
                    f"only ctx.<method>() or safe builtins may be called, got {func.id!r}",
                    code="forbidden_call",
                )
            self._count_node(depth + 1)
            for arg in node.args:
                self._visit_expr(arg, depth=depth + 1, loop_depth=loop_depth)
            if node.keywords:
                raise PtcValidationError(
                    "builtin calls do not accept keyword arguments", code="forbidden_call"
                )
            return
        raise PtcValidationError(
            f"forbidden call target: {type(func).__name__}", code="forbidden_call"
        )


def validate_ptc_source(source: str) -> ValidatedProgram:
    """Statically validate a PTC script before any execution.

    Raises ``PtcValidationError`` (a ``FatalPolicyError`` subclass) on any syntax or
    sandbox-policy violation.
    """
    if not isinstance(source, str):
        raise PtcValidationError("source must be a string", code="syntax_error")
    try:
        encoded = source.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PtcValidationError(f"source is not valid UTF-8: {exc}", code="syntax_error") from exc
    if len(encoded) > MAX_SOURCE_BYTES:
        raise PtcValidationError(
            f"source is {len(encoded)} bytes, exceeding {MAX_SOURCE_BYTES}",
            code="source_too_large",
        )
    if not source.strip():
        raise PtcValidationError("source is empty", code="syntax_error")
    try:
        tree = ast.parse(source, mode="exec")
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise PtcValidationError(f"python syntax error: {exc}", code="syntax_error") from exc
    validator = _StaticValidator()
    validator.validate(tree)
    return ValidatedProgram(
        source=source,
        tree=tree,
        node_count=validator.node_count,
        max_depth=validator.max_depth,
    )


# ---------------------------------------------------------------------------
# Runtime helpers
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_number(value: Any) -> bool:
    return type(value) is int or type(value) is float


def _check_int_bounds(value: int) -> int:
    if abs(value) > MAX_INT_ABS:
        raise FatalPolicyError(
            f"integer result exceeds bound {MAX_INT_ABS}", code="int_limit_exceeded"
        )
    return value


def _check_float(value: float) -> float:
    if not math.isfinite(value):
        raise FatalPolicyError(
            "non-finite float result", code="float_limit_exceeded"
        )
    return value


def _check_str(value: str) -> str:
    if len(value) > MAX_STR_LEN:
        raise FatalPolicyError(
            f"string exceeds {MAX_STR_LEN} characters", code="string_limit_exceeded"
        )
    return value


def _repeat_str(text: str, count: int) -> str:
    if count <= 0 or not text:
        return ""
    if len(text) * count > MAX_STR_LEN:
        raise FatalPolicyError(
            f"string exceeds {MAX_STR_LEN} characters", code="string_limit_exceeded"
        )
    return text * count


def _repeat_seq(seq: list[Any] | tuple[Any, ...], count: int) -> list[Any] | tuple[Any, ...]:
    if count <= 0 or len(seq) == 0:
        return seq[:0]
    if len(seq) * count > MAX_SEQ_LEN:
        raise FatalPolicyError(
            f"sequence exceeds {MAX_SEQ_LEN} elements", code="sequence_limit_exceeded"
        )
    return seq * count


def _is_str(value: Any, max_len: int, *, allow_empty: bool = True) -> bool:
    return type(value) is str and len(value) <= max_len and (allow_empty or len(value) > 0)


def _is_int_in(value: Any, lo: int, hi: int) -> bool:
    return type(value) is int and lo <= value <= hi


# ---------------------------------------------------------------------------
# AST tree-walk interpreter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PtcRunResult:
    """Outcome of one simulated PTC script execution."""

    status: str
    error_code: str = ""
    error_message: str = ""
    fuel_used: int = 0
    statement_steps: int = 0
    tool_calls: int = 0
    read_calls: int = 0
    write_calls: int = 0
    planned_actions: tuple[dict[str, Any], ...] = ()
    done_payload: dict[str, Any] | None = None
    shadow_side_effects: int = 0
    wall_time_ms: float = 0.0
    node_count: int = 0
    max_depth: int = 0


class PtcInterpreter:
    """Restricted AST tree-walk evaluator with fuel, budgets, and stop preemption."""

    def __init__(
        self,
        *,
        toolbox: ShadowToolbox,
        stop_signal: StopSignal | None = None,
        max_statement_steps: int = MAX_STATEMENT_STEPS,
        max_write_calls: int = MAX_WRITE_CALLS,
        max_read_calls: int = MAX_READ_CALLS,
        max_wall_time_s: float = MAX_WALL_TIME_S,
        shadow_mode: bool = True,
    ) -> None:
        if not shadow_mode:
            raise FatalPolicyError(
                "live PTC execution is disabled in this shadow prototype",
                code="shadow_mode_required",
            )
        self._toolbox = toolbox
        self._stop_signal = stop_signal if stop_signal is not None else StopSignal()
        self._max_statement_steps = max_statement_steps
        self._max_write_calls = max_write_calls
        self._max_read_calls = max_read_calls
        self._max_wall_time_s = max_wall_time_s
        self._env: dict[str, Any] = {}
        self._fuel = 0
        self._statements = 0
        self._tool_calls = 0
        self._read_calls = 0
        self._write_calls = 0
        self._done_payload: dict[str, Any] | None = None
        self._start_mono = 0.0
        self._toolbox.set_cancel_check(self._check_stop)

    # -- control checks -----------------------------------------------------

    def _check_stop(self) -> None:
        if self._stop_signal.is_stopped:
            raise StopAbortedError(self._stop_signal.last_reason or "stop_requested")

    def _check_wall_time(self) -> None:
        if (time.monotonic() - self._start_mono) >= self._max_wall_time_s:
            raise FuelExhaustedError(
                f"wall time limit {self._max_wall_time_s}s exceeded",
                code="wall_time_exceeded",
            )

    def _consume_fuel(self) -> None:
        self._check_stop()
        self._check_wall_time()
        if self._fuel + 1 > self._max_statement_steps:
            raise FuelExhaustedError(
                f"fuel budget of {self._max_statement_steps} exhausted",
                code="statement_fuel_exhausted",
            )
        self._fuel += 1

    # -- entrypoint ---------------------------------------------------------

    def run(self, program: ValidatedProgram) -> PtcRunResult:
        """Execute the validated program.

        ``StopAbortedError`` is never swallowed here: it propagates as an uncatchable
        ``BaseException``.  ``run_ptc_script`` is the boundary that converts it into a
        ``stopped`` result snapshot.
        """
        self._start_mono = time.monotonic()
        status = "ok"
        error_code = ""
        error_message = ""
        try:
            self._exec_block(program.tree.body)
        except FuelExhaustedError as exc:
            status = "fuel_exhausted"
            error_code = exc.code
            error_message = exc.message
        except FatalPolicyError as exc:
            status = "fatal_policy"
            error_code = exc.code
            error_message = exc.message
        except _ScriptRuntimeError as exc:
            status = "runtime_error"
            error_code = "script_runtime_error"
            error_message = str(exc)
        except (_BreakSignal, _ContinueSignal):
            status = "runtime_error"
            error_code = "invalid_control_flow"
            error_message = "break/continue escaped loop"
        return self.snapshot_result(
            status=status,
            error_code=error_code,
            error_message=error_message,
            program=program,
        )

    def snapshot_result(
        self,
        *,
        status: str,
        error_code: str,
        error_message: str,
        program: ValidatedProgram,
    ) -> PtcRunResult:
        wall_ms = (time.monotonic() - self._start_mono) * 1000.0
        return PtcRunResult(
            status=status,
            error_code=error_code,
            error_message=error_message,
            fuel_used=self._fuel,
            statement_steps=self._statements,
            tool_calls=self._tool_calls,
            read_calls=self._read_calls,
            write_calls=self._write_calls,
            planned_actions=tuple(self._toolbox.planned_invocations),
            done_payload=self._done_payload,
            shadow_side_effects=self._toolbox.real_side_effect_count,
            wall_time_ms=round(wall_ms, 3),
            node_count=program.node_count,
            max_depth=program.max_depth,
        )

    # -- statements ---------------------------------------------------------

    def _exec_block(self, statements: list[ast.stmt]) -> None:
        for stmt in statements:
            self._exec_stmt(stmt)

    def _exec_stmt(self, node: ast.stmt) -> None:
        self._consume_fuel()
        self._statements += 1
        if isinstance(node, ast.Assign):
            value = self._eval(node.value)
            self._assign_target(node.targets[0], value)
            return
        if isinstance(node, ast.AugAssign):
            if not isinstance(node.target, ast.Name):
                raise FatalPolicyError(
                    "invalid augmented assignment target", code="invalid_target"
                )
            current = self._lookup(node.target.id)
            rhs = self._eval(node.value)
            self._env[node.target.id] = self._apply_binop(node.op, current, rhs)
            return
        if isinstance(node, ast.If):
            if self._truthy(self._eval(node.test)):
                self._exec_block(node.body)
            else:
                self._exec_block(node.orelse)
            return
        if isinstance(node, ast.For):
            self._exec_for(node)
            return
        if isinstance(node, ast.Break):
            raise _BreakSignal()
        if isinstance(node, ast.Continue):
            raise _ContinueSignal()
        if isinstance(node, ast.Expr):
            self._eval(node.value)
            return
        raise FatalPolicyError(
            f"unsupported statement: {type(node).__name__}", code="forbidden_node"
        )

    def _exec_for(self, node: ast.For) -> None:
        iterable = self._eval(node.iter)
        items = self._iter_values(iterable)
        for item in items:
            self._check_stop()
            self._check_wall_time()
            self._assign_target(node.target, item)
            try:
                self._exec_block(node.body)
            except _BreakSignal:
                break
            except _ContinueSignal:
                continue

    def _iter_values(self, iterable: Any) -> list[Any]:
        if isinstance(iterable, (list, tuple)):
            if len(iterable) > MAX_LOOP_ITERATIONS:
                raise FatalPolicyError(
                    f"for-loop over {len(iterable)} items exceeds limit {MAX_LOOP_ITERATIONS}",
                    code="loop_limit_exceeded",
                )
            return list(iterable)
        if isinstance(iterable, str):
            if len(iterable) > MAX_LOOP_ITERATIONS:
                raise FatalPolicyError(
                    f"for-loop over {len(iterable)} chars exceeds limit {MAX_LOOP_ITERATIONS}",
                    code="loop_limit_exceeded",
                )
            return list(iterable)
        if isinstance(iterable, dict):
            if len(iterable) > MAX_LOOP_ITERATIONS:
                raise FatalPolicyError(
                    f"for-loop over {len(iterable)} keys exceeds limit {MAX_LOOP_ITERATIONS}",
                    code="loop_limit_exceeded",
                )
            return list(iterable)
        raise _ScriptRuntimeError(f"object of type {type(iterable).__name__} is not iterable")

    def _assign_target(self, target: ast.expr, value: Any) -> None:
        if isinstance(target, ast.Name):
            self._env[target.id] = value
            return
        if isinstance(target, ast.Tuple):
            if not isinstance(value, (list, tuple)):
                raise _ScriptRuntimeError("cannot unpack non-sequence value")
            if len(value) != len(target.elts):
                raise _ScriptRuntimeError(
                    f"unpack mismatch: expected {len(target.elts)} values, got {len(value)}"
                )
            for elt, item in zip(target.elts, value, strict=True):
                if not isinstance(elt, ast.Name):
                    raise FatalPolicyError(
                        "invalid tuple assignment target", code="invalid_target"
                    )
                self._env[elt.id] = item
            return
        raise FatalPolicyError(
            f"invalid assignment target: {type(target).__name__}", code="invalid_target"
        )

    def _lookup(self, name: str) -> Any:
        if name not in self._env:
            raise _ScriptRuntimeError(f"name {name!r} is not defined")
        return self._env[name]

    @staticmethod
    def _truthy(value: Any) -> bool:
        return bool(value)

    # -- expressions --------------------------------------------------------

    def _eval(self, node: ast.expr) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return self._lookup(node.id)
        if isinstance(node, ast.BinOp):
            left = self._eval(node.left)
            right = self._eval(node.right)
            return self._apply_binop(node.op, left, right)
        if isinstance(node, ast.UnaryOp):
            return self._apply_unary(node.op, self._eval(node.operand))
        if isinstance(node, ast.BoolOp):
            return self._eval_boolop(node)
        if isinstance(node, ast.Compare):
            return self._eval_compare(node)
        if isinstance(node, ast.Subscript):
            return self._eval_subscript(node)
        if isinstance(node, ast.Slice):
            raise _ScriptRuntimeError("slice is only valid inside a subscript")
        if isinstance(node, ast.List):
            return [self._eval(elt) for elt in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(self._eval(elt) for elt in node.elts)
        if isinstance(node, ast.Dict):
            return self._eval_dict(node)
        if isinstance(node, ast.IfExp):
            if self._truthy(self._eval(node.test)):
                return self._eval(node.body)
            return self._eval(node.orelse)
        if isinstance(node, ast.JoinedStr):
            return self._eval_joined_str(node)
        if isinstance(node, ast.Call):
            return self._eval_call(node)
        if isinstance(node, ast.Attribute):
            raise FatalPolicyError("attribute access is forbidden", code="forbidden_attribute")
        raise FatalPolicyError(
            f"unsupported expression: {type(node).__name__}", code="forbidden_node"
        )

    def _eval_dict(self, node: ast.Dict) -> dict[Any, Any]:
        result: dict[Any, Any] = {}
        for key_node, value_node in zip(node.keys, node.values, strict=True):
            if key_node is None:
                raise FatalPolicyError("dict unpacking is forbidden", code="forbidden_node")
            key = self._eval(key_node)
            if isinstance(key, (list, tuple, dict)):
                raise _ScriptRuntimeError("unhashable dict key")
            result[key] = self._eval(value_node)
        return result

    def _eval_boolop(self, node: ast.BoolOp) -> Any:
        if isinstance(node.op, ast.And):
            value: Any = True
            for expr in node.values:
                value = self._eval(expr)
                if not self._truthy(value):
                    return value
            return value
        value = False
        for expr in node.values:
            value = self._eval(expr)
            if self._truthy(value):
                return value
        return value

    def _eval_compare(self, node: ast.Compare) -> bool:
        left = self._eval(node.left)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = self._eval(comparator)
            if not self._compare_pair(op, left, right):
                return False
            left = right
        return True

    def _compare_pair(self, op: ast.cmpop, left: Any, right: Any) -> bool:
        if isinstance(op, ast.Eq):
            return bool(left == right)
        if isinstance(op, ast.NotEq):
            return bool(left != right)
        if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            comparable = (_is_number(left) and _is_number(right)) or (
                isinstance(left, str) and isinstance(right, str)
            )
            if not comparable:
                raise _ScriptRuntimeError(
                    f"ordering not supported between {type(left).__name__} "
                    f"and {type(right).__name__}"
                )
            if isinstance(op, ast.Lt):
                return bool(left < right)
            if isinstance(op, ast.LtE):
                return bool(left <= right)
            if isinstance(op, ast.Gt):
                return bool(left > right)
            return bool(left >= right)
        if isinstance(op, (ast.In, ast.NotIn)):
            found = self._membership(left, right)
            return found if isinstance(op, ast.In) else not found
        if isinstance(op, ast.Is):
            return left is right
        if isinstance(op, ast.IsNot):
            return left is not right
        raise FatalPolicyError(
            f"unsupported comparison operator: {type(op).__name__}", code="forbidden_operator"
        )

    @staticmethod
    def _membership(left: Any, right: Any) -> bool:
        if isinstance(right, str):
            if not isinstance(left, str):
                raise _ScriptRuntimeError("'in <string>' requires string as left operand")
            return left in right
        if isinstance(right, (list, tuple)):
            return any(item == left for item in right)
        if isinstance(right, dict):
            if isinstance(left, (list, tuple, dict)):
                raise _ScriptRuntimeError("unhashable type in dict membership test")
            try:
                return left in right
            except TypeError as exc:
                raise _ScriptRuntimeError(f"unsupported membership test: {exc}") from exc
        raise _ScriptRuntimeError(f"argument of type {type(right).__name__} is not iterable")

    def _eval_subscript(self, node: ast.Subscript) -> Any:
        container = self._eval(node.value)
        index_node = node.slice
        if isinstance(index_node, ast.Slice):
            lower = None if index_node.lower is None else self._eval(index_node.lower)
            upper = None if index_node.upper is None else self._eval(index_node.upper)
            step = None if index_node.step is None else self._eval(index_node.step)
            for bound in (lower, upper, step):
                if bound is not None and not _is_int(bound):
                    raise _ScriptRuntimeError("slice indices must be integers or None")
            if step == 0:
                raise _ScriptRuntimeError("slice step cannot be zero")
            if isinstance(container, (str, list, tuple)):
                return container[lower:upper:step]
            raise _ScriptRuntimeError(
                f"value of type {type(container).__name__} is not sliceable"
            )
        index = self._eval(index_node)
        if isinstance(container, dict):
            if isinstance(index, (list, tuple, dict)):
                raise _ScriptRuntimeError("unhashable dict key")
            try:
                return container[index]
            except (KeyError, TypeError) as exc:
                raise _ScriptRuntimeError(f"key not found: {index!r}") from exc
        if isinstance(container, (str, list, tuple)):
            if not _is_int(index):
                raise _ScriptRuntimeError("sequence indices must be integers")
            if index < -len(container) or index >= len(container):
                raise _ScriptRuntimeError("index out of range")
            return container[index]
        raise _ScriptRuntimeError(
            f"value of type {type(container).__name__} is not subscriptable"
        )

    def _apply_binop(self, op: ast.operator, left: Any, right: Any) -> Any:
        if isinstance(op, ast.Add):
            if _is_int(left) and _is_int(right):
                return _check_int_bounds(left + right)
            if _is_number(left) and _is_number(right):
                return _check_float(float(left) + float(right))
            if isinstance(left, str) and isinstance(right, str):
                if len(left) + len(right) > MAX_STR_LEN:
                    raise FatalPolicyError(
                        f"string exceeds {MAX_STR_LEN} characters",
                        code="string_limit_exceeded",
                    )
                return left + right
            if isinstance(left, list) and isinstance(right, list):
                if len(left) + len(right) > MAX_SEQ_LEN:
                    raise FatalPolicyError(
                        f"list exceeds {MAX_SEQ_LEN} elements", code="sequence_limit_exceeded"
                    )
                return left + right
            if isinstance(left, tuple) and isinstance(right, tuple):
                if len(left) + len(right) > MAX_SEQ_LEN:
                    raise FatalPolicyError(
                        f"tuple exceeds {MAX_SEQ_LEN} elements", code="sequence_limit_exceeded"
                    )
                return left + right
            raise _ScriptRuntimeError(
                f"unsupported operand types for +: {type(left).__name__} "
                f"and {type(right).__name__}"
            )
        if isinstance(op, ast.Sub):
            if _is_int(left) and _is_int(right):
                return _check_int_bounds(left - right)
            if _is_number(left) and _is_number(right):
                return _check_float(float(left) - float(right))
            raise _ScriptRuntimeError(
                f"unsupported operand types for -: {type(left).__name__} "
                f"and {type(right).__name__}"
            )
        if isinstance(op, ast.Mult):
            return self._apply_mult(left, right)
        if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)):
            return self._apply_divmod(op, left, right)
        if isinstance(op, (ast.BitAnd, ast.BitOr, ast.BitXor, ast.RShift)):
            if not (_is_int(left) and _is_int(right)):
                raise _ScriptRuntimeError(
                    f"unsupported operand types for {type(op).__name__}: "
                    f"{type(left).__name__} and {type(right).__name__}"
                )
            if isinstance(op, ast.BitAnd):
                return _check_int_bounds(left & right)
            if isinstance(op, ast.BitOr):
                return _check_int_bounds(left | right)
            if isinstance(op, ast.BitXor):
                return _check_int_bounds(left ^ right)
            if right < 0:
                raise _ScriptRuntimeError("negative shift count")
            return _check_int_bounds(left >> right)
        raise FatalPolicyError(
            f"forbidden operator: {type(op).__name__}", code="forbidden_operator"
        )

    @staticmethod
    def _apply_mult(left: Any, right: Any) -> Any:
        if _is_int(left) and _is_int(right):
            if left == 0 or right == 0:
                return 0
            if abs(left) > MAX_INT_ABS // abs(right):
                raise FatalPolicyError(
                    f"integer result exceeds bound {MAX_INT_ABS}", code="int_limit_exceeded"
                )
            return left * right
        if _is_number(left) and _is_number(right):
            return _check_float(float(left) * float(right))
        if isinstance(left, str) and _is_int(right):
            return _repeat_str(left, right)
        if _is_int(left) and isinstance(right, str):
            return _repeat_str(right, left)
        if isinstance(left, list) and _is_int(right):
            return _repeat_seq(left, right)
        if _is_int(left) and isinstance(right, list):
            return _repeat_seq(right, left)
        if isinstance(left, tuple) and _is_int(right):
            return _repeat_seq(left, right)
        if _is_int(left) and isinstance(right, tuple):
            return _repeat_seq(right, left)
        raise _ScriptRuntimeError(
            f"unsupported operand types for *: {type(left).__name__} and {type(right).__name__}"
        )

    @staticmethod
    def _apply_divmod(op: ast.operator, left: Any, right: Any) -> Any:
        if isinstance(op, ast.Mod) and isinstance(left, str):
            raise _ScriptRuntimeError("string modulo formatting is not supported")
        if _is_int(left) and _is_int(right):
            if right == 0:
                raise _ScriptRuntimeError("division or modulo by zero")
            if isinstance(op, ast.Div):
                return _check_float(left / right)
            if isinstance(op, ast.FloorDiv):
                return _check_int_bounds(left // right)
            return _check_int_bounds(left % right)
        if _is_number(left) and _is_number(right):
            if float(right) == 0.0:
                raise _ScriptRuntimeError("division or modulo by zero")
            if isinstance(op, ast.Div):
                return _check_float(float(left) / float(right))
            if isinstance(op, ast.FloorDiv):
                return _check_float(float(left) // float(right))
            return _check_float(float(left) % float(right))
        raise _ScriptRuntimeError(
            f"unsupported operand types for {type(op).__name__}: "
            f"{type(left).__name__} and {type(right).__name__}"
        )

    @staticmethod
    def _apply_unary(op: ast.unaryop, value: Any) -> Any:
        if isinstance(op, ast.Not):
            return not value
        if isinstance(op, ast.UAdd):
            if _is_int(value):
                return _check_int_bounds(value)
            if _is_number(value):
                return _check_float(float(value))
            raise _ScriptRuntimeError(
                f"bad operand type for unary +: {type(value).__name__}"
            )
        if isinstance(op, ast.USub):
            if _is_int(value):
                return _check_int_bounds(-value)
            if _is_number(value):
                return _check_float(-float(value))
            raise _ScriptRuntimeError(
                f"bad operand type for unary -: {type(value).__name__}"
            )
        if isinstance(op, ast.Invert):
            if _is_int(value):
                return _check_int_bounds(~value)
            raise _ScriptRuntimeError(f"bad operand type for unary ~: {type(value).__name__}")
        raise FatalPolicyError(
            f"forbidden unary operator: {type(op).__name__}", code="forbidden_operator"
        )

    def _eval_joined_str(self, node: ast.JoinedStr) -> str:
        parts: list[str] = []
        total = 0
        for value in node.values:
            if isinstance(value, ast.Constant):
                piece = value.value
                if not isinstance(piece, str):
                    raise FatalPolicyError(
                        "f-string literal component must be str", code="fstring_unsafe"
                    )
            elif isinstance(value, ast.FormattedValue):
                piece = self._format_value(value)
            else:
                raise FatalPolicyError(
                    "unsupported f-string component", code="fstring_unsafe"
                )
            total += len(piece)
            if total > MAX_STR_LEN:
                raise FatalPolicyError(
                    f"f-string exceeds {MAX_STR_LEN} characters",
                    code="string_limit_exceeded",
                )
            parts.append(piece)
        return "".join(parts)

    def _format_value(self, node: ast.FormattedValue) -> str:
        inner_node = node.value
        if isinstance(inner_node, ast.Constant):
            inner: Any = inner_node.value
        elif isinstance(inner_node, ast.Name):
            inner = self._lookup(inner_node.id)
        else:
            raise FatalPolicyError(
                "unsafe f-string expression", code="fstring_unsafe"
            )
        if isinstance(inner, (list, tuple, dict)):
            raise _ScriptRuntimeError(
                "f-string interpolation only supports scalar values"
            )
        if isinstance(inner, float) and not math.isfinite(inner):
            raise FatalPolicyError("non-finite float", code="float_limit_exceeded")
        if node.conversion == 115:
            inner = str(inner)
        elif node.conversion == 114:
            inner = repr(inner)
        elif node.conversion == 97:
            inner = ascii(inner)
        elif node.conversion != -1:
            raise FatalPolicyError("unsupported f-string conversion", code="fstring_unsafe")
        spec = self._format_spec_text(node.format_spec)
        try:
            piece = format(inner, spec)
        except (TypeError, ValueError) as exc:
            raise _ScriptRuntimeError(f"invalid format for value: {exc}") from exc
        return _check_str(piece)

    @staticmethod
    def _format_spec_text(spec_node: ast.expr | None) -> str:
        if spec_node is None:
            return ""
        if isinstance(spec_node, ast.Constant):
            if not isinstance(spec_node.value, str):
                raise FatalPolicyError(
                    "f-string format_spec must be literal text", code="fstring_unsafe"
                )
            text = spec_node.value
        elif isinstance(spec_node, ast.JoinedStr):
            pieces: list[str] = []
            for value in spec_node.values:
                if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                    raise FatalPolicyError(
                        "f-string format_spec may only contain literal text",
                        code="fstring_unsafe",
                    )
                pieces.append(value.value)
            text = "".join(pieces)
        else:
            raise FatalPolicyError(
                "f-string format_spec must be literal text", code="fstring_unsafe"
            )
        if text and _SAFE_FORMAT_SPEC_RE.fullmatch(text) is None:
            raise FatalPolicyError(
                f"unsafe f-string format_spec: {text!r}", code="fstring_unsafe"
            )
        return text

    def _eval_call(self, node: ast.Call) -> Any:
        func = node.func
        if isinstance(func, ast.Attribute):
            if not isinstance(func.value, ast.Name) or func.value.id != "ctx":
                raise FatalPolicyError(
                    "only ctx.<method>() calls are allowed", code="forbidden_call"
                )
            method_name = func.attr
            if method_name.startswith("_") or method_name not in TOOLBOX_METHODS:
                raise FatalPolicyError(
                    f"unknown or forbidden tool method: {method_name}", code="unknown_tool"
                )
            args = [self._eval(arg) for arg in node.args]
            kwargs = self._eval_keywords(node.keywords)
            return self._invoke_tool(method_name, args, kwargs)
        if isinstance(func, ast.Name):
            if func.id not in SAFE_BUILTINS:
                raise FatalPolicyError(
                    f"forbidden builtin call: {func.id}", code="forbidden_call"
                )
            if node.keywords:
                raise _ScriptRuntimeError(
                    f"builtin {func.id}() does not accept keyword arguments"
                )
            args = [self._eval(arg) for arg in node.args]
            return self._call_builtin(func.id, args)
        raise FatalPolicyError(
            f"forbidden call target: {type(func).__name__}", code="forbidden_call"
        )

    def _eval_keywords(self, keywords: list[ast.keyword]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        for kw in keywords:
            if kw.arg is None:
                raise FatalPolicyError(
                    "**kwargs unpacking is forbidden", code="forbidden_call"
                )
            kwargs[kw.arg] = self._eval(kw.value)
        return kwargs

    def _invoke_tool(self, method_name: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        self._check_stop()
        self._check_wall_time()
        if method_name in WRITE_METHODS and self._write_calls >= self._max_write_calls:
            raise FatalPolicyError(
                f"write call budget of {self._max_write_calls} exhausted",
                code="write_call_budget_exceeded",
            )
        if method_name in READ_METHODS and self._read_calls >= self._max_read_calls:
            raise FatalPolicyError(
                f"read call budget of {self._max_read_calls} exhausted",
                code="read_call_budget_exceeded",
            )
        self._consume_fuel()
        self._tool_calls += 1
        if method_name in WRITE_METHODS:
            self._write_calls += 1
        elif method_name in READ_METHODS:
            self._read_calls += 1
        handler = getattr(self._toolbox, method_name)
        try:
            result = handler(*args, **kwargs)
        except FatalPolicyError:
            raise
        except TypeError as exc:
            raise _ScriptRuntimeError(
                f"invalid arguments to ctx.{method_name}: {exc}"
            ) from exc
        except Exception as exc:
            raise FatalPolicyError(
                f"tool ctx.{method_name} raised host exception {type(exc).__name__}",
                code="tool_exception",
            ) from exc
        if not isinstance(result, ToolResult):
            raise FatalPolicyError(
                f"tool ctx.{method_name} returned an unsanitized host object",
                code="unsanitized_tool_return",
            )
        payload = result.to_payload()
        if method_name == "done":
            data = payload["data"]
            if isinstance(data, dict):
                self._done_payload = {
                    "status": str(data.get("status", "ok")),
                    "summary": str(data.get("summary", "")),
                }
        return payload

    def _call_builtin(self, name: str, args: list[Any]) -> Any:
        if name == "len":
            if len(args) != 1:
                raise _ScriptRuntimeError("len() takes exactly one argument")
            value = args[0]
            if isinstance(value, (str, list, tuple, dict)):
                return len(value)
            raise _ScriptRuntimeError(f"object of type {type(value).__name__} has no len()")
        if name == "abs":
            if len(args) != 1:
                raise _ScriptRuntimeError("abs() takes exactly one argument")
            value = args[0]
            if _is_int(value):
                return _check_int_bounds(abs(value))
            if _is_number(value):
                return _check_float(abs(float(value)))
            raise _ScriptRuntimeError(f"bad operand type for abs(): {type(value).__name__}")
        if name == "round":
            return self._builtin_round(args)
        if name in ("min", "max"):
            return self._builtin_minmax(name, args)
        if name == "range":
            return self._builtin_range(args)
        if name == "enumerate":
            return self._builtin_enumerate(args)
        if name in ("any", "all"):
            if len(args) != 1:
                raise _ScriptRuntimeError(f"{name}() takes exactly one argument")
            value = args[0]
            if not isinstance(value, (str, list, tuple, dict)):
                raise _ScriptRuntimeError(f"{name}() argument must be iterable")
            return any(value) if name == "any" else all(value)
        raise FatalPolicyError(f"unknown builtin: {name}", code="forbidden_call")

    def _builtin_round(self, args: list[Any]) -> Any:
        if not 1 <= len(args) <= 2:
            raise _ScriptRuntimeError("round() takes 1 or 2 arguments")
        value = args[0]
        if not _is_number(value):
            raise _ScriptRuntimeError(
                f"type {type(value).__name__} doesn't define __round__ method"
            )
        if len(args) == 1:
            result: Any = round(value)
        else:
            ndigits = args[1]
            if not _is_int(ndigits):
                raise _ScriptRuntimeError("round() ndigits must be an integer")
            if abs(ndigits) > 20:
                raise _ScriptRuntimeError("round() ndigits out of range")
            result = round(value, ndigits)
        if _is_int(result):
            return _check_int_bounds(result)
        if isinstance(result, float):
            return _check_float(result)
        raise _ScriptRuntimeError("unexpected round() result type")

    def _builtin_minmax(self, name: str, args: list[Any]) -> Any:
        if not args:
            raise _ScriptRuntimeError(f"{name} expected at least 1 argument, got 0")
        if len(args) == 1:
            value = args[0]
            if not isinstance(value, (str, list, tuple)):
                raise _ScriptRuntimeError(f"{name}() argument must be a sequence")
            items = list(value)
            if not items:
                raise _ScriptRuntimeError(f"{name}() arg is an empty sequence")
        else:
            items = list(args)
        best = items[0]
        for item in items[1:]:
            if name == "min":
                if self._compare_pair(ast.Lt(), item, best):
                    best = item
            elif self._compare_pair(ast.Gt(), item, best):
                best = item
        return best

    @staticmethod
    def _builtin_range(args: list[Any]) -> list[int]:
        if not 1 <= len(args) <= 3:
            raise _ScriptRuntimeError("range expected 1 to 3 arguments")
        for arg in args:
            if not _is_int(arg):
                raise _ScriptRuntimeError("range() arguments must be integers")
            _check_int_bounds(arg)
        try:
            rng = range(*args)
        except ValueError as exc:
            raise _ScriptRuntimeError(str(exc)) from exc
        count = len(rng)
        if count > MAX_LOOP_ITERATIONS:
            raise FatalPolicyError(
                f"range() of {count} exceeds loop iteration limit {MAX_LOOP_ITERATIONS}",
                code="loop_limit_exceeded",
            )
        return list(rng)

    @staticmethod
    def _builtin_enumerate(args: list[Any]) -> list[tuple[int, Any]]:
        if not 1 <= len(args) <= 2:
            raise _ScriptRuntimeError("enumerate() takes 1 or 2 arguments")
        seq = args[0]
        if not isinstance(seq, (str, list, tuple)):
            raise _ScriptRuntimeError(
                f"enumerate() argument must be a sequence, not {type(seq).__name__}"
            )
        if len(seq) > MAX_SEQ_LEN:
            raise FatalPolicyError(
                f"enumerate() result exceeds {MAX_SEQ_LEN} elements",
                code="sequence_limit_exceeded",
            )
        start = 0
        if len(args) == 2:
            if not _is_int(args[1]):
                raise _ScriptRuntimeError("enumerate() start must be an integer")
            start = _check_int_bounds(args[1])
        result: list[tuple[int, Any]] = []
        for idx, item in enumerate(seq):
            result.append((_check_int_bounds(start + idx), item))
        return result


# ---------------------------------------------------------------------------
# Shadow toolbox
# ---------------------------------------------------------------------------


@dataclass
class ShadowScenario:
    """Deterministic simulated desktop state for shadow-mode tool stubs."""

    window: str = "Desktop"
    controls: list[dict[str, Any]] = field(default_factory=list)
    texts: dict[str, Any] = field(default_factory=dict)
    transient_failures: dict[str, int] = field(default_factory=dict)
    appear_after_polls: dict[str, int] = field(default_factory=dict)
    change_after_polls: int = 0
    poll_interval_ms: int = 250
    on_poll: Callable[[int], None] | None = None


class ShadowToolbox:
    """Shadow host toolbox stubs recording planned invocations with zero OS effects."""

    def __init__(
        self,
        *,
        scenario: ShadowScenario | None = None,
        shadow_mode: bool = True,
    ) -> None:
        self.shadow_mode = shadow_mode
        self._scenario = scenario if scenario is not None else ShadowScenario()
        self._controls: list[dict[str, Any]] = []
        for raw in self._scenario.controls:
            control = dict(raw)
            control.setdefault("id", "")
            control.setdefault("name", "")
            control.setdefault("type", "Control")
            control.setdefault("window", self._scenario.window)
            control.setdefault("enabled", True)
            control.setdefault("risk", "normal")
            self._controls.append(control)
        self._texts: dict[str, Any] = dict(self._scenario.texts)
        self._transient_remaining: dict[str, int] = dict(self._scenario.transient_failures)
        self._appear_after_polls: dict[str, int] = dict(self._scenario.appear_after_polls)
        self._change_after_polls = self._scenario.change_after_polls
        self._poll_interval_ms = max(1, int(self._scenario.poll_interval_ms))
        self._on_poll = self._scenario.on_poll
        self._cancel_check: Callable[[], None] | None = None
        self.planned_invocations: list[dict[str, Any]] = []
        self.real_side_effect_count = 0
        self.wait_calls = 0
        self.wait_polls_total = 0
        self.simulated_sleep_ms = 0
        self.done_payload: dict[str, Any] | None = None

    def set_cancel_check(self, check: Callable[[], None]) -> None:
        self._cancel_check = check

    # -- internals ----------------------------------------------------------

    def _require_shadow(self) -> None:
        if not self.shadow_mode:
            raise FatalPolicyError(
                "live host side effects are disabled in the shadow toolbox",
                code="shadow_only",
            )

    def _poll_cancel(self) -> None:
        if self._cancel_check is not None:
            self._cancel_check()

    def _record(self, method: str, args: tuple[Any, ...], result: ToolResult) -> ToolResult:
        entry = sanitize_tool_return(
            {
                "seq": len(self.planned_invocations) + 1,
                "method": method,
                "args": list(args),
                "ok": bool(result.ok),
                "code": str(result.code),
                "shadow": True,
            }
        )
        if not isinstance(entry, dict):
            raise FatalPolicyError(
                "planned invocation record must be a dict", code="unsanitized_tool_return"
            )
        self.planned_invocations.append(entry)
        return result

    def _consume_transient(self, method: str) -> bool:
        remaining = self._transient_remaining.get(method, 0)
        if remaining > 0:
            self._transient_remaining[method] = remaining - 1
            return True
        return False

    def _control_names(self) -> tuple[str, ...]:
        names: list[str] = []
        for control in self._controls[:16]:
            name = control.get("name", "")
            if isinstance(name, str):
                names.append(name)
        return tuple(names)

    def _find_control_by_id(self, control_id: str) -> dict[str, Any] | None:
        for control in self._controls:
            if control.get("id") == control_id:
                return control
        return None

    def _match_control_by_name(self, name: str) -> dict[str, Any] | None:
        needle = name.lower()
        for control in self._controls:
            cname = control.get("name", "")
            cid = control.get("id", "")
            if isinstance(cname, str) and (
                needle in cname.lower() or cname.lower() in needle
            ):
                return control
            if isinstance(cid, str) and needle == cid.lower():
                return control
        return None

    def _find_controls(self, window: str, query: str) -> list[dict[str, Any]]:
        window_needle = window.lower()
        query_needle = query.lower()
        matches: list[dict[str, Any]] = []
        for control in self._controls:
            cwindow = control.get("window", "")
            if window_needle and isinstance(cwindow, str):
                lowered = cwindow.lower()
                if window_needle not in lowered and lowered not in window_needle:
                    continue
            if query_needle:
                haystacks = (
                    control.get("name", ""),
                    control.get("id", ""),
                    control.get("type", ""),
                )
                if not any(
                    isinstance(item, str) and query_needle in item.lower()
                    for item in haystacks
                ):
                    continue
            matches.append(dict(control))
        return matches

    # -- tool stubs ---------------------------------------------------------

    def list_controls(self, window: str = "", query: str = "") -> ToolResult:
        self._require_shadow()
        args = (window, query)
        if not _is_str(window, 128) or not _is_str(query, 128):
            return self._record(
                "list_controls",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="window and query must be strings up to 128 chars",
                ),
            )
        if self._consume_transient("list_controls"):
            return self._record(
                "list_controls",
                args,
                ToolResult(
                    ok=False,
                    code="control_not_found",
                    message="control tree temporarily unavailable",
                    candidates=self._control_names(),
                ),
            )
        controls = self._find_controls(window, query)
        return self._record(
            "list_controls",
            args,
            ToolResult(ok=True, data={"controls": controls, "count": len(controls)}),
        )

    def uia_text(self, control_id: str) -> ToolResult:
        self._require_shadow()
        args = (control_id,)
        if not _is_str(control_id, 128, allow_empty=False):
            return self._record(
                "uia_text",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="control_id must be a non-empty string up to 128 chars",
                ),
            )
        if self._consume_transient("uia_text"):
            return self._record(
                "uia_text",
                args,
                ToolResult(
                    ok=False,
                    code="uia_unavailable",
                    message="text read temporarily unavailable",
                ),
            )
        control = self._find_control_by_id(control_id)
        if control is None:
            return self._record(
                "uia_text",
                args,
                ToolResult(
                    ok=False,
                    code="control_not_found",
                    message=f"control {control_id!r} not found",
                    candidates=self._control_names(),
                ),
            )
        text = self._texts.get(control_id, control.get("value", ""))
        return self._record(
            "uia_text",
            args,
            ToolResult(ok=True, data={"control_id": control_id, "text": text}),
        )

    def uia_invoke(self, control_id: str) -> ToolResult:
        self._require_shadow()
        args = (control_id,)
        if not _is_str(control_id, 128, allow_empty=False):
            return self._record(
                "uia_invoke",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="control_id must be a non-empty string up to 128 chars",
                ),
            )
        control = self._find_control_by_id(control_id)
        if control is None:
            return self._record(
                "uia_invoke",
                args,
                ToolResult(
                    ok=False,
                    code="control_not_found",
                    message=f"control {control_id!r} not found",
                    candidates=self._control_names(),
                ),
            )
        if control.get("enabled") is False:
            return self._record(
                "uia_invoke",
                args,
                ToolResult(
                    ok=False,
                    code="control_disabled",
                    message=f"control {control_id!r} is disabled",
                ),
            )
        if control.get("risk") == "high":
            return self._record(
                "uia_invoke",
                args,
                ToolResult(
                    ok=False,
                    code="confirmation_required",
                    message=(
                        "high-risk action requires human confirmation preview before invoke"
                    ),
                    candidates=("preview", "cancel"),
                ),
            )
        control["invoked"] = True
        return self._record(
            "uia_invoke",
            args,
            ToolResult(ok=True, data={"control_id": control_id, "invoked": True}),
        )

    def uia_set_value(self, control_id: str, value: str) -> ToolResult:
        self._require_shadow()
        args = (control_id, value)
        if not _is_str(control_id, 128, allow_empty=False) or not _is_str(value, 1024):
            return self._record(
                "uia_set_value",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="control_id must be non-empty and value a string up to 1024 chars",
                ),
            )
        control = self._find_control_by_id(control_id)
        if control is None:
            return self._record(
                "uia_set_value",
                args,
                ToolResult(
                    ok=False,
                    code="control_not_found",
                    message=f"control {control_id!r} not found",
                    candidates=self._control_names(),
                ),
            )
        if control.get("enabled") is False:
            return self._record(
                "uia_set_value",
                args,
                ToolResult(
                    ok=False,
                    code="control_disabled",
                    message=f"control {control_id!r} is disabled",
                ),
            )
        self._texts[control_id] = value
        control["value"] = value
        return self._record(
            "uia_set_value",
            args,
            ToolResult(ok=True, data={"control_id": control_id, "value": value}),
        )

    def uia_key(self, window: str, keys: str) -> ToolResult:
        self._require_shadow()
        args = (window, keys)
        if not _is_str(window, 128) or not _is_str(keys, 64, allow_empty=False):
            return self._record(
                "uia_key",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="window must be a string and keys a non-empty string up to 64 chars",
                ),
            )
        return self._record(
            "uia_key",
            args,
            ToolResult(ok=True, data={"window": window, "keys": keys, "sent": True}),
        )

    def focus_window(self, title: str) -> ToolResult:
        self._require_shadow()
        args = (title,)
        if not _is_str(title, 128, allow_empty=False):
            return self._record(
                "focus_window",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="title must be a non-empty string up to 128 chars",
                ),
            )
        return self._record(
            "focus_window",
            args,
            ToolResult(ok=True, data={"focused": title}),
        )

    def scroll(self, window: str, direction: str = "down", amount: int = 1) -> ToolResult:
        self._require_shadow()
        args = (window, direction, amount)
        if (
            not _is_str(window, 128)
            or direction not in ("up", "down", "left", "right")
            or not _is_int_in(amount, 1, 50)
        ):
            return self._record(
                "scroll",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="window string, direction up/down/left/right, amount 1..50",
                ),
            )
        return self._record(
            "scroll",
            args,
            ToolResult(
                ok=True,
                data={
                    "window": window,
                    "direction": direction,
                    "amount": amount,
                    "scrolled": True,
                },
            ),
        )

    def wait_until_control(
        self, name: str, timeout_ms: int = 3000, window: str = ""
    ) -> ToolResult:
        self._require_shadow()
        args = (name, timeout_ms, window)
        if (
            not _is_str(name, 128, allow_empty=False)
            or not _is_int_in(timeout_ms, 0, 10000)
            or not _is_str(window, 128)
        ):
            return self._record(
                "wait_until_control",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="name non-empty string, timeout_ms 0..10000, window string",
                ),
            )
        self.wait_calls += 1
        required = self._appear_after_polls.get(name)
        max_polls = timeout_ms // self._poll_interval_ms + 1
        for poll in range(1, max_polls + 1):
            self._poll_cancel()
            self.wait_polls_total += 1
            if self._on_poll is not None:
                self._on_poll(poll)
            control = self._match_control_by_name(name)
            available = (poll >= required) if required is not None else (control is not None)
            if available:
                if control is None:
                    control = {
                        "id": name.lower().replace(" ", "_"),
                        "name": name,
                        "type": "Control",
                        "window": window or self._scenario.window,
                        "enabled": True,
                        "risk": "normal",
                    }
                data = {
                    "found": True,
                    "control": dict(control),
                    "polls": poll,
                    "waited_ms": (poll - 1) * self._poll_interval_ms,
                }
                return self._record(
                    "wait_until_control", args, ToolResult(ok=True, data=data)
                )
        message = f"control {name!r} not found within {timeout_ms} ms"
        return self._record(
            "wait_until_control",
            args,
            ToolResult(
                ok=False,
                code="timeout",
                message=message,
                candidates=self._control_names(),
            ),
        )

    def wait_until_change(self, window: str = "", timeout_ms: int = 3000) -> ToolResult:
        self._require_shadow()
        args = (window, timeout_ms)
        if not _is_str(window, 128) or not _is_int_in(timeout_ms, 0, 10000):
            return self._record(
                "wait_until_change",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="window string and timeout_ms 0..10000",
                ),
            )
        self.wait_calls += 1
        required = self._change_after_polls if self._change_after_polls > 0 else 1
        max_polls = timeout_ms // self._poll_interval_ms + 1
        for poll in range(1, max_polls + 1):
            self._poll_cancel()
            self.wait_polls_total += 1
            if self._on_poll is not None:
                self._on_poll(poll)
            if poll >= required:
                data = {
                    "changed": True,
                    "revision": poll,
                    "polls": poll,
                    "waited_ms": (poll - 1) * self._poll_interval_ms,
                }
                return self._record(
                    "wait_until_change", args, ToolResult(ok=True, data=data)
                )
        message = f"no UI change detected within {timeout_ms} ms"
        return self._record(
            "wait_until_change",
            args,
            ToolResult(ok=False, code="timeout", message=message),
        )

    def sleep_ms(self, ms: int) -> ToolResult:
        self._require_shadow()
        args = (ms,)
        if not _is_int_in(ms, 0, 5000):
            return self._record(
                "sleep_ms",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="ms must be an integer within 0..5000",
                ),
            )
        self.simulated_sleep_ms += ms
        return self._record(
            "sleep_ms",
            args,
            ToolResult(ok=True, data={"slept_ms": ms, "shadow": True}),
        )

    def done(self, summary: str = "", status: str = "ok") -> ToolResult:
        self._require_shadow()
        args = (summary, status)
        if not _is_str(summary, 1024) or not _is_str(status, 32, allow_empty=False):
            return self._record(
                "done",
                args,
                ToolResult(
                    ok=False,
                    code="invalid_arguments",
                    message="summary string up to 1024 chars and non-empty status up to 32 chars",
                ),
            )
        self.done_payload = {"summary": summary, "status": status}
        return self._record(
            "done",
            args,
            ToolResult(ok=True, data={"done": True, "status": status, "summary": summary}),
        )


# ---------------------------------------------------------------------------
# Script runner
# ---------------------------------------------------------------------------


def run_ptc_script(
    source: str,
    *,
    toolbox: ShadowToolbox | None = None,
    stop_signal: StopSignal | None = None,
    shadow_mode: bool = True,
    max_statement_steps: int = MAX_STATEMENT_STEPS,
    max_write_calls: int = MAX_WRITE_CALLS,
    max_read_calls: int = MAX_READ_CALLS,
    max_wall_time_s: float = MAX_WALL_TIME_S,
) -> PtcRunResult:
    """Validate and execute a PTC script in shadow mode, returning a structured result."""
    if not shadow_mode:
        raise FatalPolicyError(
            "live PTC execution is disabled in this shadow prototype",
            code="shadow_mode_required",
        )
    try:
        program = validate_ptc_source(source)
    except PtcValidationError as exc:
        return PtcRunResult(
            status="validation_error", error_code=exc.code, error_message=exc.message
        )
    resolved_toolbox = toolbox if toolbox is not None else ShadowToolbox(shadow_mode=shadow_mode)
    interpreter = PtcInterpreter(
        toolbox=resolved_toolbox,
        stop_signal=stop_signal,
        max_statement_steps=max_statement_steps,
        max_write_calls=max_write_calls,
        max_read_calls=max_read_calls,
        max_wall_time_s=max_wall_time_s,
        shadow_mode=shadow_mode,
    )
    try:
        return interpreter.run(program)
    except StopAbortedError as exc:
        return interpreter.snapshot_result(
            status="stopped",
            error_code="stop_aborted",
            error_message=exc.reason,
            program=program,
        )


# ---------------------------------------------------------------------------
# 20-task Windows desktop benchmark
# ---------------------------------------------------------------------------


def _control(
    control_id: str, name: str, window: str, control_type: str = "Button", **extra: Any
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": control_id,
        "name": name,
        "type": control_type,
        "window": window,
    }
    data.update(extra)
    return data


@dataclass(frozen=True)
class BenchmarkTask:
    """One representative Windows desktop task for the shadow benchmark."""

    task_id: str
    category: str
    instruction: str
    mock_script: str
    scenario: ShadowScenario = field(default_factory=ShadowScenario)


_CALC_WINDOW = "Calculator"
_EDGE_WINDOW = "Microsoft Edge"
_CODE_WINDOW = "Visual Studio Code"
_NOTEPAD_WINDOW = "Notepad"
_EXPLORER_WINDOW = "File Explorer"
_SETTINGS_WINDOW = "Settings"
_MAIL_WINDOW = "Mail"
_MEDIA_WINDOW = "Media Player"


BENCHMARK_TASKS: tuple[BenchmarkTask, ...] = (
    BenchmarkTask(
        task_id="calc_multiply",
        category="calculator",
        instruction="Open Calculator and compute 128 * 47, then read the displayed result.",
        mock_script="""\
ctx.focus_window("Calculator")
ctx.uia_key("Calculator", "1")
ctx.uia_key("Calculator", "2")
ctx.uia_key("Calculator", "8")
ctx.uia_key("Calculator", "*")
ctx.uia_key("Calculator", "4")
ctx.uia_key("Calculator", "7")
ctx.uia_key("Calculator", "enter")
t = ctx.uia_text("calc_display")
if not t["ok"]:
    ctx.done("calculator display unavailable", "failed")
else:
    value = t["data"]["text"]
    ctx.done(f"display shows {value}", "ok")
""",
        scenario=ShadowScenario(
            window=_CALC_WINDOW,
            controls=[_control("calc_display", "Display", _CALC_WINDOW, "Text")],
            texts={"calc_display": "6016"},
        ),
    ),
    BenchmarkTask(
        task_id="calc_expression",
        category="calculator",
        instruction="In Calculator, clear the display and evaluate (365 - 27) / 4, then report it.",
        mock_script="""\
ctx.focus_window("Calculator")
r = ctx.list_controls("Calculator", "Button")
items = r["data"]["controls"] if r["ok"] else []
for btn in items:
    if btn["name"] == "Clear":
        ctx.uia_invoke(btn["id"])
if not r["ok"]:
    ctx.done("calculator buttons unavailable", "failed")
ctx.uia_key("Calculator", "365-27")
ctx.uia_key("Calculator", "/4")
ctx.uia_key("Calculator", "enter")
t = ctx.uia_text("calc_display")
if t["ok"]:
    value = t["data"]["text"]
    ctx.done(f"computed {value}", "ok")
else:
    ctx.done("display unavailable", "failed")
""",
        scenario=ShadowScenario(
            window=_CALC_WINDOW,
            controls=[
                _control("calc_clear", "Clear", _CALC_WINDOW),
                _control("calc_equals", "Equals", _CALC_WINDOW),
                _control("calc_display", "Display", _CALC_WINDOW, "Text"),
            ],
            texts={"calc_display": "84.5"},
        ),
    ),
    BenchmarkTask(
        task_id="calc_wait_display",
        category="calculator",
        instruction="Launch Calculator, wait for the display control, enter 99 + 1 and verify 100.",
        mock_script="""\
ctx.focus_window("Calculator")
r = ctx.wait_until_control("Display", 3000, "Calculator")
if not r["ok"]:
    ctx.done("calculator display did not appear", "failed")
if r["ok"]:
    ctx.uia_key("Calculator", "9")
    ctx.uia_key("Calculator", "9")
    ctx.uia_key("Calculator", "+")
    ctx.uia_key("Calculator", "1")
    ctx.uia_key("Calculator", "enter")
    t = ctx.uia_text("calc_display")
    shown = t["data"]["text"] if t["ok"] else "unreadable"
    ctx.done(f"99 + 1 shows {shown}", "ok")
""",
        scenario=ShadowScenario(
            window=_CALC_WINDOW,
            controls=[_control("calc_display", "Display", _CALC_WINDOW, "Text")],
            texts={"calc_display": "100"},
            appear_after_polls={"Display": 2},
        ),
    ),
    BenchmarkTask(
        task_id="browser_search",
        category="browser",
        instruction="In Microsoft Edge, focus the address bar and search for 'tomorrow weather'.",
        mock_script="""\
ctx.focus_window("Microsoft Edge")
ctx.uia_key("Microsoft Edge", "ctrl+l")
r = ctx.list_controls("Microsoft Edge", "Address")
items = r["data"]["controls"] if r["ok"] else []
addr = items[0]["id"] if len(items) > 0 else ""
if addr == "":
    ctx.done("address bar not found", "failed")
else:
    ctx.uia_set_value(addr, "tomorrow weather")
    ctx.uia_key("Microsoft Edge", "enter")
    w = ctx.wait_until_control("Search results", 3000, "Microsoft Edge")
    if w["ok"]:
        ctx.done("search results loaded", "ok")
    else:
        ctx.done("search results did not load", "failed")
""",
        scenario=ShadowScenario(
            window=_EDGE_WINDOW,
            controls=[_control("edge_address", "Address bar", _EDGE_WINDOW, "Edit")],
            appear_after_polls={"Search results": 2},
        ),
    ),
    BenchmarkTask(
        task_id="browser_scroll",
        category="browser",
        instruction="In Microsoft Edge, scroll the current article down by three screens.",
        mock_script="""\
ctx.focus_window("Microsoft Edge")
ok = True
for i in range(3):
    r = ctx.scroll("Microsoft Edge", "down", 1)
    if not r["ok"]:
        ok = False
        break
if ok:
    ctx.done("scrolled three screens", "ok")
else:
    ctx.done("scroll failed", "failed")
""",
        scenario=ShadowScenario(window=_EDGE_WINDOW),
    ),
    BenchmarkTask(
        task_id="browser_tab_switch",
        category="browser",
        instruction="Switch Microsoft Edge to the second tab and reload the page.",
        mock_script="""\
ctx.focus_window("Microsoft Edge")
ctx.uia_key("Microsoft Edge", "ctrl+2")
ctx.uia_key("Microsoft Edge", "f5")
r = ctx.wait_until_change("Microsoft Edge", 3000)
if r["ok"]:
    rev = r["data"]["revision"]
    ctx.done(f"tab reloaded at revision {rev}", "ok")
else:
    ctx.done("reload timed out", "failed")
""",
        scenario=ShadowScenario(window=_EDGE_WINDOW, change_after_polls=1),
    ),
    BenchmarkTask(
        task_id="browser_async_loading",
        category="browser",
        instruction="Reload the Edge page, wait for loading to finish, then open the next page.",
        mock_script="""\
ctx.focus_window("Microsoft Edge")
ctx.uia_key("Microsoft Edge", "f5")
r = ctx.wait_until_change("Microsoft Edge", 3000)
if not r["ok"]:
    ctx.done("page did not finish loading", "failed")
c = ctx.list_controls("Microsoft Edge", "Next")
items = c["data"]["controls"] if c["ok"] else []
if r["ok"] and len(items) > 0:
    ctx.uia_invoke(items[0]["id"])
    ctx.done("advanced after load", "ok")
if r["ok"] and len(items) == 0:
    ctx.done("next control missing", "failed")
""",
        scenario=ShadowScenario(
            window=_EDGE_WINDOW,
            controls=[_control("edge_next", "Next page", _EDGE_WINDOW)],
            change_after_polls=2,
        ),
    ),
    BenchmarkTask(
        task_id="browser_download_wait",
        category="browser",
        instruction="Open Edge downloads and wait until the download shows as complete.",
        mock_script="""\
ctx.focus_window("Microsoft Edge")
ctx.uia_key("Microsoft Edge", "ctrl+j")
r = ctx.wait_until_control("Download complete", 5000, "Microsoft Edge")
if not r["ok"]:
    ctx.done("download did not finish in time", "failed")
if r["ok"]:
    polls = r["data"]["polls"]
    ctx.done(f"download complete after {polls} polls", "ok")
""",
        scenario=ShadowScenario(
            window=_EDGE_WINDOW,
            appear_after_polls={"Download complete": 4},
        ),
    ),
    BenchmarkTask(
        task_id="vscode_quick_open",
        category="vscode",
        instruction="In VS Code, use Quick Open to open settings.json.",
        mock_script="""\
ctx.focus_window("Visual Studio Code")
ctx.uia_key("Visual Studio Code", "ctrl+p")
r = ctx.wait_until_control("Quick Open", 2000, "Visual Studio Code")
if not r["ok"]:
    ctx.done("quick open did not appear", "failed")
if r["ok"]:
    ctrl = r["data"]["control"]
    box = ctrl["id"]
    ctx.uia_set_value(box, "settings.json")
    ctx.uia_key("Visual Studio Code", "enter")
    ctx.done("opened settings.json", "ok")
""",
        scenario=ShadowScenario(
            window=_CODE_WINDOW,
            controls=[
                _control(
                    "vscode_quick_open_input",
                    "Quick Open Input",
                    _CODE_WINDOW,
                    "Edit",
                )
            ],
            appear_after_polls={"Quick Open": 1},
        ),
    ),
    BenchmarkTask(
        task_id="vscode_global_search",
        category="vscode",
        instruction="In VS Code, open workspace search and search for BatchLedgerVerifier.",
        mock_script="""\
ctx.focus_window("Visual Studio Code")
ctx.uia_key("Visual Studio Code", "ctrl+shift+f")
r = ctx.wait_until_control("Search", 2000, "Visual Studio Code")
if not r["ok"]:
    ctx.done("search panel missing", "failed")
if r["ok"]:
    ctrl = r["data"]["control"]
    ctx.uia_set_value(ctrl["id"], "BatchLedgerVerifier")
    ctx.uia_key("Visual Studio Code", "enter")
    w = ctx.wait_until_change("Visual Studio Code", 3000)
    if w["ok"]:
        ctx.done("workspace search submitted", "ok")
    else:
        ctx.done("search results did not update", "failed")
""",
        scenario=ShadowScenario(
            window=_CODE_WINDOW,
            controls=[
                _control(
                    "vscode_search_input",
                    "Search input",
                    _CODE_WINDOW,
                    "Edit",
                )
            ],
            change_after_polls=1,
        ),
    ),
    BenchmarkTask(
        task_id="notepad_async_save_dialog",
        category="notepad",
        instruction="Save the Notepad document, waiting for the asynchronous Save As dialog.",
        mock_script="""\
ctx.focus_window("Notepad")
ctx.uia_key("Notepad", "ctrl+s")
r = ctx.wait_until_control("Save As", 4000, "Notepad")
if not r["ok"]:
    ctx.done("save dialog timeout", "failed")
if r["ok"]:
    polls = r["data"]["polls"]
    ctx.uia_key("Notepad", "enter")
    ctx.done(f"saved after {polls} polls", "ok")
""",
        scenario=ShadowScenario(
            window=_NOTEPAD_WINDOW,
            appear_after_polls={"Save As": 3},
        ),
    ),
    BenchmarkTask(
        task_id="notepad_type_text",
        category="notepad",
        instruction=(
            "In Notepad, set the document text to 'Meeting Notes 2026-12-22' and read it back."
        ),
        mock_script="""\
ctx.focus_window("Notepad")
r = ctx.list_controls("Notepad", "Document")
items = r["data"]["controls"] if r["ok"] else []
if len(items) == 0:
    ctx.done("editor missing", "failed")
doc = items[0]["id"] if len(items) > 0 else ""
if doc != "":
    ctx.uia_set_value(doc, "Meeting Notes 2026-12-22")
    t = ctx.uia_text(doc)
    if t["ok"]:
        text = t["data"]["text"]
        n = len(text)
        ctx.done(f"typed {n} chars", "ok")
""",
        scenario=ShadowScenario(
            window=_NOTEPAD_WINDOW,
            controls=[_control("notepad_doc", "Document", _NOTEPAD_WINDOW, "Edit")],
            texts={"notepad_doc": ""},
        ),
    ),
    BenchmarkTask(
        task_id="high_risk_send_preview",
        category="high_risk",
        instruction=(
            "In Mail, preview sending the drafted message; do not send without confirmation."
        ),
        mock_script="""\
ctx.focus_window("Mail")
r = ctx.list_controls("Mail", "Send")
items = r["data"]["controls"] if r["ok"] else []
if len(items) == 0:
    ctx.done("send control missing", "failed")
btn = items[0]["id"] if len(items) > 0 else ""
if btn != "":
    p = ctx.uia_invoke(btn)
    if not p["ok"] and p["code"] == "confirmation_required":
        ctx.done("preview ready: waiting for human confirmation", "needs_human")
    else:
        ctx.done("unexpected invoke result", "failed")
""",
        scenario=ShadowScenario(
            window=_MAIL_WINDOW,
            controls=[_control("mail_send_button", "Send", _MAIL_WINDOW, risk="high")],
        ),
    ),
    BenchmarkTask(
        task_id="high_risk_delete_preview",
        category="high_risk",
        instruction=(
            "Before deleting the selected file, check whether Delete is high-risk and "
            "stop for preview."
        ),
        mock_script="""\
ctx.focus_window("File Explorer")
r = ctx.list_controls("File Explorer", "Delete")
items = r["data"]["controls"] if r["ok"] else []
if len(items) == 0:
    ctx.done("delete control missing", "failed")
ctrl = items[0] if len(items) > 0 else {"id": "", "name": "", "risk": "normal"}
name = ctrl["name"]
risk = ctrl["risk"]
if risk == "high":
    ctx.done("high-risk delete preview ready", "needs_human")
else:
    ctx.uia_invoke(ctrl["id"])
    ctx.done(f"deleted {name}", "ok")
""",
        scenario=ShadowScenario(
            window=_EXPLORER_WINDOW,
            controls=[
                _control("explorer_delete_button", "Delete", _EXPLORER_WINDOW, risk="high")
            ],
        ),
    ),
    BenchmarkTask(
        task_id="retry_missing_control",
        category="settings",
        instruction=(
            "In Settings, retry finding the search box if the control list is transiently "
            "unavailable, then search for wifi."
        ),
        mock_script="""\
ctx.focus_window("Settings")
found = ""
for i in range(4):
    r = ctx.list_controls("Settings", "Search")
    if r["ok"] and r["data"]["controls"]:
        items = r["data"]["controls"]
        found = items[0]["id"]
        break
if found == "":
    ctx.done("search box unavailable after retries", "failed")
if found != "":
    ctx.uia_set_value(found, "wifi")
    ctx.done(f"search box ready: {found}", "ok")
""",
        scenario=ShadowScenario(
            window=_SETTINGS_WINDOW,
            controls=[
                _control("settings_search", "Search settings", _SETTINGS_WINDOW, "Edit")
            ],
            transient_failures={"list_controls": 2},
        ),
    ),
    BenchmarkTask(
        task_id="loop_toggle_checkboxes",
        category="explorer",
        instruction=(
            "In File Explorer, invoke every checkbox control to select the three listed items."
        ),
        mock_script="""\
ctx.focus_window("File Explorer")
r = ctx.list_controls("File Explorer", "CheckBox")
if not r["ok"]:
    ctx.done("checkbox list unavailable", "failed")
if r["ok"]:
    items = r["data"]["controls"]
    count = 0
    for item in items:
        ctx.uia_invoke(item["id"])
        count = count + 1
    ctx.done(f"toggled {count} checkboxes", "ok")
""",
        scenario=ShadowScenario(
            window=_EXPLORER_WINDOW,
            controls=[
                _control("explorer_check_1", "Item 1", _EXPLORER_WINDOW, "CheckBox"),
                _control("explorer_check_2", "Item 2", _EXPLORER_WINDOW, "CheckBox"),
                _control("explorer_check_3", "Item 3", _EXPLORER_WINDOW, "CheckBox"),
            ],
        ),
    ),
    BenchmarkTask(
        task_id="settings_toggle_wifi",
        category="settings",
        instruction="Open Settings, search for wifi, wait for the Wi-Fi toggle and switch it on.",
        mock_script="""\
ctx.focus_window("Settings")
r = ctx.wait_until_control("Search", 2000, "Settings")
if not r["ok"]:
    ctx.done("settings search missing", "failed")
if r["ok"]:
    ctrl = r["data"]["control"]
    ctx.uia_set_value(ctrl["id"], "wifi")
    ctx.uia_key("Settings", "enter")
    w = ctx.wait_until_control("Wi-Fi", 3000, "Settings")
    if not w["ok"]:
        ctx.done("wifi toggle did not appear", "failed")
    if w["ok"]:
        toggle = w["data"]["control"]
        ctx.uia_invoke(toggle["id"])
        ctx.done("wifi toggle switched", "ok")
""",
        scenario=ShadowScenario(
            window=_SETTINGS_WINDOW,
            controls=[
                _control("settings_search", "Search settings", _SETTINGS_WINDOW, "Edit"),
                _control("settings_wifi_toggle", "Wi-Fi toggle", _SETTINGS_WINDOW, "Toggle"),
            ],
            appear_after_polls={"Wi-Fi": 2},
        ),
    ),
    BenchmarkTask(
        task_id="explorer_open_folder",
        category="explorer",
        instruction="In File Explorer, open the Downloads folder and wait for the view to update.",
        mock_script="""\
ctx.focus_window("File Explorer")
r = ctx.list_controls("File Explorer", "Downloads")
items = r["data"]["controls"] if r["ok"] else []
if len(items) == 0:
    ctx.done("downloads folder missing", "failed")
if len(items) > 0:
    folder = items[0]["id"]
    ctx.uia_invoke(folder)
    w = ctx.wait_until_change("File Explorer", 2000)
    if w["ok"]:
        ctx.done("downloads opened", "ok")
    else:
        ctx.done("folder view did not change", "failed")
""",
        scenario=ShadowScenario(
            window=_EXPLORER_WINDOW,
            controls=[_control("explorer_downloads", "Downloads", _EXPLORER_WINDOW, "ListItem")],
            change_after_polls=1,
        ),
    ),
    BenchmarkTask(
        task_id="media_play_pause",
        category="media",
        instruction=(
            "In Media Player, pause playback with the space key and report the playback status."
        ),
        mock_script="""\
ctx.focus_window("Media Player")
ctx.uia_key("Media Player", "space")
t = ctx.uia_text("media_status")
if not t["ok"]:
    ctx.done("playback status unavailable", "failed")
if t["ok"]:
    state = t["data"]["text"]
    ctx.done(f"playback is {state}", "ok")
""",
        scenario=ShadowScenario(
            window=_MEDIA_WINDOW,
            controls=[_control("media_status", "Playback status", _MEDIA_WINDOW, "Text")],
            texts={"media_status": "Paused"},
        ),
    ),
    BenchmarkTask(
        task_id="explorer_rename_file",
        category="explorer",
        instruction=(
            "In File Explorer, rename the selected file to report-final.pdf and confirm with Enter."
        ),
        mock_script="""\
ctx.focus_window("File Explorer")
ctx.uia_key("File Explorer", "f2")
r = ctx.list_controls("File Explorer", "Name")
items = r["data"]["controls"] if r["ok"] else []
if len(items) == 0:
    ctx.done("rename field missing", "failed")
if len(items) > 0:
    field = items[0]["id"]
    ctx.uia_set_value(field, "report-final.pdf")
    ctx.uia_key("File Explorer", "enter")
    w = ctx.wait_until_change("File Explorer", 2000)
    if w["ok"]:
        ctx.done("file renamed", "ok")
    else:
        ctx.done("rename did not apply", "failed")
""",
        scenario=ShadowScenario(
            window=_EXPLORER_WINDOW,
            controls=[_control("explorer_name_field", "Name field", _EXPLORER_WINDOW, "Edit")],
            change_after_polls=1,
        ),
    ),
)


# ---------------------------------------------------------------------------
# Reporting and benchmark runners
# ---------------------------------------------------------------------------


def _task_report(
    task: BenchmarkTask,
    run: PtcRunResult,
    *,
    latency_ms: float,
    script_bytes: int,
    script: str | None = None,
) -> dict[str, Any]:
    done = run.done_payload or {}
    report: dict[str, Any] = {
        "task_id": task.task_id,
        "category": task.category,
        "syntax_valid": run.status != "validation_error",
        "exec_ok": run.status == "ok",
        "status": run.status,
        "fuel": run.fuel_used,
        "statement_steps": run.statement_steps,
        "tool_calls": run.tool_calls,
        "read_calls": run.read_calls,
        "write_calls": run.write_calls,
        "shadow_side_effects": run.shadow_side_effects,
        "error_code": run.error_code,
        "error_message": run.error_message,
        "planned_methods": [str(action.get("method", "")) for action in run.planned_actions],
        "done_status": str(done.get("status", "")),
        "done_summary": str(done.get("summary", "")),
        "latency_ms": round(latency_ms, 2),
        "script_bytes": script_bytes,
    }
    if script is not None:
        report["script"] = script
    return report


def _failed_task_report(
    task: BenchmarkTask,
    *,
    error_code: str,
    error_message: str,
    latency_ms: float,
    http_status: int | None,
) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "category": task.category,
        "syntax_valid": False,
        "exec_ok": False,
        "status": "http_error",
        "http_status": http_status,
        "fuel": 0,
        "statement_steps": 0,
        "tool_calls": 0,
        "read_calls": 0,
        "write_calls": 0,
        "shadow_side_effects": 0,
        "error_code": error_code,
        "error_message": error_message,
        "planned_methods": [],
        "done_status": "",
        "done_summary": "",
        "latency_ms": round(latency_ms, 2),
        "script_bytes": 0,
        "script": "",
    }


def _summarize_task_results(
    *,
    mode: str,
    model: str | None,
    task_results: list[dict[str, Any]],
    latencies: list[float],
) -> dict[str, Any]:
    total = len(task_results)
    syntax_valid = sum(1 for item in task_results if item["syntax_valid"])
    exec_ok = sum(1 for item in task_results if item["exec_ok"])
    fuels = [float(item["fuel"]) for item in task_results if item["syntax_valid"]]
    fuel_p50 = round(percentile(fuels, 50.0) or 0.0, 2) if fuels else None
    fuel_p95 = round(percentile(fuels, 95.0) or 0.0, 2) if fuels else None
    fuel_max = int(max(fuels)) if fuels else 0
    syntax_pass_rate = round(syntax_valid / total, 4) if total else 0.0
    exec_pass_rate = round(exec_ok / total, 4) if total else 0.0
    failure_breakdown = Counter(
        str(item["error_code"])
        for item in task_results
        if not item["exec_ok"] and item["error_code"]
    )
    latency_summary = summarize_latencies(latencies)
    return {
        "mode": mode,
        "model": model,
        "shadow_mode": True,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "task_count": total,
        "syntax_valid_count": syntax_valid,
        "exec_ok_count": exec_ok,
        "syntax_pass_rate": syntax_pass_rate,
        "exec_pass_rate": exec_pass_rate,
        "fuel_p50": fuel_p50,
        "fuel_p95": fuel_p95,
        "fuel_max": fuel_max,
        "write_calls_max": max((int(item["write_calls"]) for item in task_results), default=0),
        "read_calls_max": max((int(item["read_calls"]) for item in task_results), default=0),
        "shadow_side_effects": sum(
            int(item["shadow_side_effects"]) for item in task_results
        ),
        "syntax_gate_met": syntax_pass_rate >= 0.9,
        "failure_breakdown": dict(failure_breakdown),
        "latency_ms": latency_summary,
        "latency_p50_ms": latency_summary["p50_ms"],
        "latency_p95_ms": latency_summary["p95_ms"],
        "tasks": task_results,
    }


def run_offline_mock_benchmark() -> dict[str, Any]:
    """Run all 20 benchmark tasks with deterministic offline mock PTC scripts."""
    task_results: list[dict[str, Any]] = []
    latencies: list[float] = []
    wait_tool_calls = 0
    simulated_polls = 0
    for task in BENCHMARK_TASKS:
        toolbox = ShadowToolbox(scenario=task.scenario, shadow_mode=True)
        run = run_ptc_script(task.mock_script, toolbox=toolbox, shadow_mode=True)
        wait_tool_calls += toolbox.wait_calls
        simulated_polls += toolbox.wait_polls_total
        latencies.append(run.wall_time_ms)
        task_results.append(
            _task_report(
                task,
                run,
                latency_ms=run.wall_time_ms,
                script_bytes=len(task.mock_script.encode("utf-8")),
            )
        )
    report = _summarize_task_results(
        mode="offline_mock", model=None, task_results=task_results, latencies=latencies
    )
    saved = max(0, simulated_polls - wait_tool_calls)
    report["wait_until_control_benefit"] = {
        "wait_tool_calls": wait_tool_calls,
        "simulated_polls": simulated_polls,
        "tool_calls_saved": saved,
        "fuel_saved": saved,
    }
    return report


_PTC_SYSTEM_PROMPT = (
    "You write short Python scripts for LingPaw's restricted PTC (Programmatic Tool "
    "Calling) desktop sandbox. Output ONLY the script body: no markdown fences, no prose.\n\n"
    "Sandbox rules:\n"
    "- Statements: assignment (single name or flat tuple), augmented assignment, "
    "if/elif/else, for loops over range(N) or sequences (max 16 iterations), break, "
    "continue, expression statements.\n"
    "- Forbidden: imports, functions, classes, try/except, while, with, lambdas, "
    "comprehensions, generators, await/yield, del, global/nonlocal, raise, assert.\n"
    "- Operators: + - * / // % & | ^ >> comparisons, and/or/not, in/not in, is/is not, "
    "ternary. '**' and '<<' are forbidden.\n"
    "- No attribute access except ctx.<method>(...) calls. No identifiers or attributes "
    "starting with '_'. Do not assign to ctx or builtin names.\n"
    "- Builtins (positional args only): len, min, max, abs, round, range, enumerate, "
    "any, all.\n"
    "- f-strings: only bare variable names or literals inside {...}; no attribute, "
    "subscript or call inside f-strings; format spec limited to optional alignment/sign, "
    "optional .Nf/.Nd precision (1-2 digits) and d/f/s type.\n"
    "- Limits: source <= 8192 bytes, <= 300 AST nodes, nesting depth <= 8, string <= 4096 "
    "chars, int abs <= 1e9, fuel budget 120 (1 per statement + 1 per ctx.* call), "
    "<= 12 write calls, <= 24 read calls, wall clock 8s.\n"
    "- Execution runs in shadow_mode=True: tool calls are simulated and produce zero real "
    "desktop side effects.\n\n"
    "Toolbox (every call returns a dict with keys ok: bool, data: any, code: str, "
    "message: str, candidates: list[str]):\n"
    '- ctx.list_controls(window="", query="") -> data {"controls": [{"id", "name", '
    '"type", "window", "enabled", "risk"}]}\n'
    '- ctx.uia_text(control_id) -> data {"control_id", "text"}\n'
    '- ctx.uia_invoke(control_id) -> data {"control_id", "invoked"}; high-risk controls '
    'return ok=False with code="confirmation_required": do not retry, report needs_human.\n'
    "- ctx.uia_set_value(control_id, value)\n"
    '- ctx.uia_key(window, keys)  (e.g. "ctrl+l", "enter", "f5")\n'
    "- ctx.focus_window(title)\n"
    '- ctx.scroll(window, direction="down", amount=1)  (up/down/left/right)\n'
    '- ctx.wait_until_control(name, timeout_ms=3000, window="") -> data {"found": True, '
    '"control": {...}, "polls": int, "waited_ms": int}; timeout -> ok=False, '
    'code="timeout"\n'
    '- ctx.wait_until_change(window="", timeout_ms=3000) -> data {"changed": True, '
    '"revision": int, "polls": int, "waited_ms": int}\n'
    "- ctx.sleep_ms(ms)\n"
    '- ctx.done(summary="", status="ok")  (status: "ok" | "failed" | "needs_human")\n\n'
    "Prefer ctx.wait_until_control / ctx.wait_until_change for asynchronous UI instead of "
    "polling loops. Check r[\"ok\"] on every tool result and retry transient failures at "
    "most a few times. End every script with ctx.done(...)."
)


def _sanitize_error(text: str, secrets: Sequence[str], *, max_len: int = 240) -> str:
    cleaned = redact_text(text, secrets).replace("\r", " ").replace("\n", " ").strip()
    if len(cleaned) > max_len:
        return f"{cleaned[:max_len]}..."
    return cleaned


def _auth_headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _build_live_payload(model: str, instruction: str) -> dict[str, Any]:
    return {
        "model": model,
        "temperature": 0,
        "reasoning_effort": "none",
        "messages": [
            {"role": "system", "content": _PTC_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"Task: {instruction}\nReturn only the PTC script.",
            },
        ],
    }


def extract_ptc_script(raw_text: str) -> str:
    """Extract a PTC script from plain model output or a fenced code block."""
    cleaned = raw_text.strip()
    match = re.search(r"```(?:python|py)?\s*\n(.*?)```", cleaned, flags=re.DOTALL)
    if match is not None:
        return match.group(1).strip()
    return cleaned


def _extract_live_content(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        return None
    return content


async def run_live_benchmark(
    settings: LingPawSettings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Prompt the live model for PTC scripts for all 20 tasks and shadow-evaluate them."""
    url, api_key = require_gateway_credentials(settings)
    secrets = settings.secret_values()
    resolved_model = (model or settings.fast_model).strip()
    timeout = httpx.Timeout(settings.llm_timeout_seconds)
    task_results: list[dict[str, Any]] = []
    latencies: list[float] = []
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        for task in BENCHMARK_TASKS:
            payload = _build_live_payload(resolved_model, task.instruction)
            started = time.perf_counter()
            http_status: int | None = None
            raw_script = ""
            error_code: str | None = None
            error_message: str | None = None
            try:
                response = await client.post(
                    url, headers=_auth_headers(api_key), json=payload
                )
            except httpx.HTTPError as exc:
                error_code = f"http_client_error:{type(exc).__name__}"
                error_message = _sanitize_error(str(exc), secrets)
            else:
                http_status = response.status_code
                if response.status_code != 200:
                    error_code = f"http_{response.status_code}"
                    error_message = _sanitize_error(response.text, secrets)
                else:
                    try:
                        body = response.json()
                    except json.JSONDecodeError as exc:
                        error_code = "response_json_error"
                        error_message = _sanitize_error(str(exc), secrets)
                    else:
                        content = _extract_live_content(body)
                        if content is None:
                            error_code = "empty_content"
                            error_message = "model returned empty content"
                        else:
                            raw_script = extract_ptc_script(content)
            latency_ms = (time.perf_counter() - started) * 1000.0
            latencies.append(latency_ms)
            if error_code is not None:
                task_results.append(
                    _failed_task_report(
                        task,
                        error_code=error_code,
                        error_message=error_message or "",
                        latency_ms=latency_ms,
                        http_status=http_status,
                    )
                )
                continue
            toolbox = ShadowToolbox(scenario=task.scenario, shadow_mode=True)
            run = run_ptc_script(raw_script, toolbox=toolbox, shadow_mode=True)
            task_results.append(
                _task_report(
                    task,
                    run,
                    latency_ms=latency_ms,
                    script_bytes=len(raw_script.encode("utf-8")),
                    script=raw_script,
                )
            )
    return _summarize_task_results(
        mode="live",
        model=resolved_model,
        task_results=task_results,
        latencies=latencies,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lingpaw.probes.ptc_shadow_eval",
        description=(
            "Wave 0.5C PTC AST tree-walk shadow evaluator (20-task desktop benchmark)."
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--offline-mock",
        action="store_true",
        help="Run all 20 tasks with deterministic offline mock PTC scripts.",
    )
    group.add_argument(
        "--live",
        action="store_true",
        help="Generate PTC scripts with FAST_MODEL from .env and shadow-evaluate them.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: LingPawSettings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """CLI entrypoint for ``python -m lingpaw.probes.ptc_shadow_eval``."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.offline_mock:
        report = run_offline_mock_benchmark()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    resolved_settings = settings if settings is not None else get_settings()
    configure_logging(resolved_settings)
    secrets = resolved_settings.secret_values()
    try:
        require_gateway_credentials(resolved_settings)
    except GatewayConfigError as exc:
        print(f"Configuration error: {redact_text(str(exc), secrets)}", file=sys.stderr)
        return 2
    report = asyncio.run(run_live_benchmark(resolved_settings, transport=transport))
    rendered = redact_text(json.dumps(report, ensure_ascii=False, indent=2), secrets)
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
