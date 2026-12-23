"""Parse once and reject unsupported syntax before any host interaction."""

from __future__ import annotations

import ast
import math
import re
from collections.abc import Collection

from .models import DEFAULT_QUOTA, FatalPolicyError, PTCQuotaConfig

SAFE_BUILTINS = frozenset({"len", "min", "max", "abs", "round", "range", "enumerate", "any", "all"})
LOCAL_METHODS = frozenset({"sleep_ms", "done"})
_ALLOWED = (
    ast.Module,
    ast.Assign,
    ast.AugAssign,
    ast.If,
    ast.For,
    ast.Break,
    ast.Continue,
    ast.Expr,
    ast.Name,
    ast.Load,
    ast.Store,
    ast.Constant,
    ast.List,
    ast.Tuple,
    ast.Dict,
    ast.Subscript,
    ast.Slice,
    ast.IfExp,
    ast.Call,
    ast.keyword,
    ast.Attribute,
    ast.JoinedStr,
    ast.FormattedValue,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.UnaryOp,
    ast.UAdd,
    ast.USub,
    ast.Not,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.Compare,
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


def _validate_target(target: ast.expr) -> None:
    if isinstance(target, ast.Name):
        return
    if isinstance(target, ast.Tuple) and all(isinstance(item, ast.Name) for item in target.elts):
        return
    raise FatalPolicyError("invalid_target")


def _validate_field(node: ast.FormattedValue) -> None:
    if not isinstance(node.value, (ast.Name, ast.Constant)) or node.conversion != -1:
        raise FatalPolicyError("unsafe_fstring")
    spec = node.format_spec
    if spec is None:
        return
    if not isinstance(spec, ast.JoinedStr):
        raise FatalPolicyError("unsafe_fstring")
    text = ""
    for part in spec.values:
        if not isinstance(part, ast.Constant) or type(part.value) is not str:
            raise FatalPolicyError("unsafe_fstring")
        text += part.value
    if not re.fullmatch(r"(?:\.[0-9]{1,2})?[dfs]?", text):
        raise FatalPolicyError("unsafe_fstring")


class PTCStaticValidator:
    def __init__(
        self, quota: PTCQuotaConfig = DEFAULT_QUOTA, *, tools: Collection[str] | None = None
    ) -> None:
        self.quota = quota
        self.tools = tools

    def validate(self, source: str) -> ast.Module:
        try:
            if (
                type(source) is not str
                or len(source) > self.quota.max_source_bytes
                or (len(source.encode("utf-8")) > self.quota.max_source_bytes)
            ):
                raise FatalPolicyError("source_too_large")
            tree = ast.parse(source, mode="exec")
        except (SyntaxError, ValueError, RecursionError, OverflowError) as error:
            raise FatalPolicyError("invalid_source") from error
        count = 0
        stack: list[tuple[ast.AST, ast.AST | None, int, int]] = [(tree, None, 0, 0)]
        while stack:
            node, parent, depth, loops = stack.pop()
            count += 1
            if count > self.quota.max_ast_nodes:
                raise FatalPolicyError("node_limit")
            if depth > self.quota.max_ast_depth:
                raise FatalPolicyError("depth_limit")
            self._validate_node(node, parent, loops)
            for child in ast.iter_child_nodes(node):
                stack.append((child, node, depth + 1, loops + isinstance(node, ast.For)))
        return tree

    def _validate_node(self, node: ast.AST, parent: ast.AST | None, loops: int) -> None:
        if not isinstance(node, _ALLOWED):
            raise FatalPolicyError("forbidden_syntax")
        if isinstance(node, ast.Assign):
            if len(node.targets) != 1:
                raise FatalPolicyError("invalid_target")
            _validate_target(node.targets[0])
        elif isinstance(node, ast.AugAssign):
            if not isinstance(node.target, ast.Name):
                raise FatalPolicyError("invalid_target")
        elif isinstance(node, ast.For):
            _validate_target(node.target)
            if node.orelse:
                raise FatalPolicyError("for_else")
        elif isinstance(node, (ast.Break, ast.Continue)) and not loops:
            raise FatalPolicyError("outside_loop")
        elif isinstance(node, ast.Name):
            if node.id.startswith("_"):
                raise FatalPolicyError("private_name")
            if node.id == "ctx" and not isinstance(parent, ast.Attribute):
                raise FatalPolicyError("reserved_name")
            if node.id in SAFE_BUILTINS and not (
                isinstance(parent, ast.Call) and parent.func is node
            ):
                raise FatalPolicyError("reserved_name")
        elif isinstance(node, ast.Attribute):
            if not (
                isinstance(parent, ast.Call)
                and parent.func is node
                and isinstance(node.value, ast.Name)
                and node.value.id == "ctx"
                and not node.attr.startswith("_")
            ):
                raise FatalPolicyError("forbidden_attribute")
            if (
                self.tools is not None
                and node.attr not in LOCAL_METHODS
                and node.attr not in self.tools
            ):
                raise FatalPolicyError("unknown_tool")
        elif isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Attribute) and not (
                isinstance(node.func, ast.Name)
                and node.func.id in SAFE_BUILTINS
                and not node.keywords
            ):
                raise FatalPolicyError("forbidden_call")
            if len({item.arg for item in node.keywords}) != len(node.keywords):
                raise FatalPolicyError("duplicate_keyword")
        elif isinstance(node, ast.keyword) and (node.arg is None or node.arg.startswith("_")):
            raise FatalPolicyError("forbidden_keyword")
        elif isinstance(node, ast.FormattedValue):
            _validate_field(node)
        elif isinstance(node, ast.Constant):
            self._validate_literal(node.value)
        elif isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) > min(
            self.quota.max_literal_len, self.quota.max_sequence_len
        ):
            raise FatalPolicyError("literal_limit")
        elif isinstance(node, ast.Dict) and (
            None in node.keys
            or len(node.keys) > min(self.quota.max_literal_len, self.quota.max_sequence_len)
        ):
            raise FatalPolicyError("invalid_dict")

    def _validate_literal(self, value: object) -> None:
        if isinstance(value, (str, bytes)) and len(value) > min(
            self.quota.max_literal_len, self.quota.max_string_len
        ):
            raise FatalPolicyError("literal_limit")
        if type(value) is int and abs(value) > self.quota.max_int_abs:
            raise FatalPolicyError("integer_limit")
        if type(value) is float and not math.isfinite(value):
            raise FatalPolicyError("nonfinite_float")
        if value is not None and type(value) not in (bool, int, float, str):
            raise FatalPolicyError("forbidden_literal")
