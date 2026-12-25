"""Static AST whitelist policy for pure-computation snippets and skill analyzers."""

from __future__ import annotations

import ast
import hashlib
import string
from dataclasses import dataclass
from typing import Final

MAX_COMPUTE_SOURCE_CHARS: Final[int] = 24_000
MAX_EXPONENT_LITERAL: Final[int] = 1000
MAX_SHIFT_LITERAL: Final[int] = 4096

ALLOWED_COMPUTE_MODULES: Final[frozenset[str]] = frozenset(
    {
        "math",
        "collections",
        "itertools",
        "functools",
        "heapq",
        "bisect",
        "statistics",
        "json",
        "re",
        "dataclasses",
        "typing",
        "copy",
        "operator",
        "enum",
        "string",
    }
)

ALLOWED_COMPUTE_SUBMODULES: Final[frozenset[str]] = frozenset({"collections.abc"})

ALLOWED_DUNDER_NAMES: Final[frozenset[str]] = frozenset(
    {
        "__init__",
        "__repr__",
        "__str__",
        "__len__",
        "__lt__",
        "__le__",
        "__eq__",
        "__ne__",
        "__gt__",
        "__ge__",
        "__hash__",
    }
)

FORBIDDEN_BUILTINS: Final[frozenset[str]] = frozenset(
    {
        "open",
        "exec",
        "eval",
        "compile",
        "__import__",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "breakpoint",
        "input",
        "memoryview",
        "dir",
        "help",
        "exit",
        "quit",
    }
)

FORBIDDEN_MODULES: Final[frozenset[str]] = frozenset(
    {
        "os",
        "sys",
        "subprocess",
        "socket",
        "pathlib",
        "io",
        "ctypes",
        "importlib",
        "builtins",
        "pickle",
        "shutil",
        "http",
        "urllib",
        "threading",
        "multiprocessing",
        "signal",
        "gc",
        "inspect",
        "traceback",
        "code",
        "tempfile",
        "glob",
        "sqlite3",
        "webbrowser",
        "codecs",
    }
)

FORBIDDEN_ATTRIBUTES: Final[frozenset[str]] = frozenset(
    {
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        "cr_frame",
        "cr_code",
        "cr_await",
        "ag_frame",
        "ag_code",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_back",
        "f_code",
        "tb_frame",
        "tb_next",
        "func_globals",
        "func_code",
        "im_func",
        "im_self",
        "im_class",
        "co_code",
        "co_consts",
        "format_map",
        "get_type_hints",
        "Formatter",
        "make_dataclass",
        "ForwardRef",
        "_evaluate",
    }
)


@dataclass(frozen=True, slots=True)
class AstPolicyVerdict:
    """Result of static AST safety validation for compute code."""

    ok: bool
    violations: tuple[str, ...]
    sha256: str


def _is_dunder(name: str) -> bool:
    return len(name) >= 4 and name.startswith("__") and name.endswith("__")


def _extract_numeric_constant(node: ast.AST) -> int | float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        if isinstance(node.value, bool):
            return int(node.value)
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        inner = _extract_numeric_constant(node.operand)
        if inner is None:
            return None
        return -inner if isinstance(node.op, ast.USub) else +inner
    return None


def _is_allowed_module(module_name: str) -> bool:
    return module_name in ALLOWED_COMPUTE_MODULES or module_name in ALLOWED_COMPUTE_SUBMODULES


def _is_safe_format_literal(template: str) -> bool:
    """Allow literal ``.format(...)`` ONLY when fields have no attribute/index traversal."""
    try:
        for _literal, field_name, format_spec, _conv in string.Formatter().parse(template):
            if field_name is not None and (
                any(ch in field_name for ch in (".", "[", "]"))
                or "__" in field_name
                or field_name.startswith("_")
            ):
                return False
            if format_spec and any(ch in format_spec for ch in ("{", "}")):
                return False
    except ValueError:
        return False
    return True


def _check_attrgetter_or_methodcaller_args(node: ast.Call, violations: list[str]) -> None:
    func = node.func
    target_name: str | None = None
    if isinstance(func, ast.Name) and func.id in ("attrgetter", "methodcaller"):
        target_name = func.id
    elif isinstance(func, ast.Attribute) and func.attr in ("attrgetter", "methodcaller"):
        target_name = func.attr
    if target_name is None:
        return
    for arg in node.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            for segment in arg.value.split("."):
                if (
                    segment.startswith("_")
                    or segment in ("format", "format_map")
                    or segment in FORBIDDEN_ATTRIBUTES
                    or segment in FORBIDDEN_MODULES
                ):
                    violations.append(
                        f"forbidden_attribute_accessor: {target_name}({arg.value!r}) "
                        f"at line {node.lineno}"
                    )
                    return


def _check_pow_call(node: ast.Call, violations: list[str]) -> None:
    exp_node: ast.AST | None = node.args[1] if len(node.args) >= 2 else None
    mod_node: ast.AST | None = node.args[2] if len(node.args) >= 3 else None
    for kw in node.keywords:
        if kw.arg == "exp":
            exp_node = kw.value
        elif kw.arg == "mod":
            mod_node = kw.value
    has_non_none_mod = mod_node is not None and not (
        isinstance(mod_node, ast.Constant) and mod_node.value is None
    )
    if exp_node is not None and not has_non_none_mod:
        exp = _extract_numeric_constant(exp_node)
        if exp is not None and exp > MAX_EXPONENT_LITERAL:
            violations.append(
                f"exponent_too_large: pow(..., {exp}) > {MAX_EXPONENT_LITERAL} "
                f"at line {node.lineno}"
            )


class _ComputeAstAuditor(ast.NodeVisitor):
    """AST visitor enforcing the pure-computation static whitelist."""

    def __init__(self) -> None:
        self.violations: list[str] = []
        self._safe_format_attr_nodes: set[int] = set()

    def _check_identifier(self, name: str | None, lineno: int, *, context: str) -> None:
        if not name:
            return
        if _is_dunder(name) and name not in ALLOWED_DUNDER_NAMES:
            self.violations.append(f"forbidden_dunder: {name!r} ({context}) at line {lineno}")
        elif name in FORBIDDEN_BUILTINS:
            self.violations.append(f"forbidden_name: {name!r} ({context}) at line {lineno}")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if not _is_allowed_module(alias.name):
                self.violations.append(f"forbidden_import: {alias.name!r} at line {node.lineno}")
            if alias.asname is not None:
                self._check_identifier(alias.asname, node.lineno, context="import_alias")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level != 0:
            self.violations.append(f"forbidden_relative_import at line {node.lineno}")
            return
        module = node.module or ""
        if not _is_allowed_module(module):
            self.violations.append(f"forbidden_import: {module!r} at line {node.lineno}")
            return
        for alias in node.names:
            imported = alias.name
            if imported == "*":
                self.violations.append(
                    f"forbidden_star_import: from {module} import * at line {node.lineno}"
                )
            elif (
                imported.startswith("_")
                or imported in FORBIDDEN_MODULES
                or imported in FORBIDDEN_BUILTINS
                or imported in FORBIDDEN_ATTRIBUTES
            ):
                self.violations.append(
                    f"forbidden_import_symbol: {module}.{imported} at line {node.lineno}"
                )
            if alias.asname is not None:
                self._check_identifier(alias.asname, node.lineno, context="import_alias")

    def visit_Name(self, node: ast.Name) -> None:
        self._check_identifier(node.id, node.lineno, context="name")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        attr = node.attr
        if _is_dunder(attr) and attr not in ALLOWED_DUNDER_NAMES:
            self.violations.append(f"forbidden_dunder: {attr!r} (attribute) at line {node.lineno}")
        elif attr == "format":
            if id(node) not in self._safe_format_attr_nodes:
                self.violations.append(f"forbidden_attribute: 'format' at line {node.lineno}")
        elif attr in FORBIDDEN_ATTRIBUTES:
            self.violations.append(f"forbidden_attribute: {attr!r} at line {node.lineno}")
        elif attr in FORBIDDEN_MODULES and isinstance(node.value, ast.Name):
            self.violations.append(f"forbidden_module_attribute: {attr!r} at line {node.lineno}")
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._check_identifier(node.name, node.lineno, context="function_def")
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.violations.append(
            f"forbidden_async: async def {node.name!r} is not allowed at line {node.lineno}"
        )

    def visit_Await(self, node: ast.Await) -> None:
        self.violations.append(f"forbidden_async: await is not allowed at line {node.lineno}")

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self.violations.append(f"forbidden_async: async for is not allowed at line {node.lineno}")

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self.violations.append(f"forbidden_async: async with is not allowed at line {node.lineno}")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._check_identifier(node.name, node.lineno, context="class_def")
        for kw in node.keywords:
            if kw.arg == "metaclass":
                self.violations.append(f"forbidden_metaclass at line {node.lineno}")
        self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> None:
        self._check_identifier(node.arg, node.lineno, context="arg")
        self.generic_visit(node)

    def visit_keyword(self, node: ast.keyword) -> None:
        if node.arg is not None and _is_dunder(node.arg) and node.arg not in ALLOWED_DUNDER_NAMES:
            self.violations.append(
                f"forbidden_dunder: {node.arg!r} (keyword) at line {node.lineno}"
            )
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name is not None:
            self._check_identifier(node.name, node.lineno, context="except_name")
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        for name in node.names:
            self._check_identifier(name, node.lineno, context="global")

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        for name in node.names:
            self._check_identifier(name, node.lineno, context="nonlocal")

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            if node.func.id in FORBIDDEN_BUILTINS:
                self.violations.append(f"forbidden_call: {node.func.id!r} at line {node.lineno}")
            elif node.func.id == "pow":
                _check_pow_call(node, self.violations)
            elif node.func.id == "type":
                has_starred = any(isinstance(arg, ast.Starred) for arg in node.args)
                if len(node.args) != 1 or node.keywords or has_starred:
                    self.violations.append(
                        f"forbidden_type_creation: only 1-arg type(obj) is allowed "
                        f"at line {node.lineno}"
                    )
        elif isinstance(node.func, ast.Attribute):
            if node.func.attr == "format":
                if (
                    isinstance(node.func.value, ast.Constant)
                    and isinstance(node.func.value.value, str)
                    and _is_safe_format_literal(node.func.value.value)
                ):
                    self._safe_format_attr_nodes.add(id(node.func))
                else:
                    self.violations.append(
                        f"forbidden_format_call: unsafe or dynamic .format() at line {node.lineno}"
                    )
            elif node.func.attr in FORBIDDEN_BUILTINS:
                self.violations.append(
                    f"forbidden_call: {node.func.attr!r} at line {node.lineno}"
                )

        _check_attrgetter_or_methodcaller_args(node, self.violations)
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, ast.Pow):
            exp = _extract_numeric_constant(node.right)
            if exp is not None and exp > MAX_EXPONENT_LITERAL:
                self.violations.append(
                    f"exponent_too_large: ** {exp} > {MAX_EXPONENT_LITERAL} at line {node.lineno}"
                )
        elif isinstance(node.op, ast.LShift):
            shift = _extract_numeric_constant(node.right)
            if shift is not None and shift > MAX_SHIFT_LITERAL:
                self.violations.append(
                    f"shift_too_large: << {shift} > {MAX_SHIFT_LITERAL} at line {node.lineno}"
                )
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.op, ast.Pow):
            exp = _extract_numeric_constant(node.value)
            if exp is not None and exp > MAX_EXPONENT_LITERAL:
                self.violations.append(
                    f"exponent_too_large: **= {exp} > {MAX_EXPONENT_LITERAL} at line {node.lineno}"
                )
        elif isinstance(node.op, ast.LShift):
            shift = _extract_numeric_constant(node.value)
            if shift is not None and shift > MAX_SHIFT_LITERAL:
                self.violations.append(
                    f"shift_too_large: <<= {shift} > {MAX_SHIFT_LITERAL} at line {node.lineno}"
                )
        self.generic_visit(node)


def compute_source_sha256(source: str) -> str:
    """Return canonical lowercase hex SHA-256 digest of *source*."""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def validate_compute_source(
    source: str,
    *,
    max_chars: int = MAX_COMPUTE_SOURCE_CHARS,
) -> AstPolicyVerdict:
    """Validate pure-computation Python source against the static AST whitelist."""
    if not isinstance(source, str):
        return AstPolicyVerdict(
            ok=False,
            violations=("invalid_source_type: source must be str",),
            sha256="",
        )

    sha = compute_source_sha256(source)
    if "\x00" in source:
        return AstPolicyVerdict(
            ok=False,
            violations=("invalid_source: NUL byte is forbidden",),
            sha256=sha,
        )

    effective_cap = max(1, min(int(max_chars), MAX_COMPUTE_SOURCE_CHARS))
    if len(source) > effective_cap:
        return AstPolicyVerdict(
            ok=False,
            violations=(f"source_too_large: {len(source)} > {effective_cap} chars",),
            sha256=sha,
        )

    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        line_info = f"line {exc.lineno}" if exc.lineno is not None else "unknown line"
        return AstPolicyVerdict(
            ok=False,
            violations=(f"syntax_error: {line_info}: {exc.msg}",),
            sha256=sha,
        )
    except (ValueError, RecursionError) as exc:
        return AstPolicyVerdict(
            ok=False,
            violations=(f"parse_error: {exc}",),
            sha256=sha,
        )

    auditor = _ComputeAstAuditor()
    auditor.visit(tree)

    if auditor.violations:
        # Preserve order while deduplicating identical violation entries.
        unique = tuple(dict.fromkeys(auditor.violations))
        return AstPolicyVerdict(ok=False, violations=unique, sha256=sha)

    return AstPolicyVerdict(ok=True, violations=(), sha256=sha)


__all__ = [
    "ALLOWED_COMPUTE_MODULES",
    "ALLOWED_COMPUTE_SUBMODULES",
    "ALLOWED_DUNDER_NAMES",
    "AstPolicyVerdict",
    "FORBIDDEN_ATTRIBUTES",
    "FORBIDDEN_BUILTINS",
    "FORBIDDEN_MODULES",
    "MAX_COMPUTE_SOURCE_CHARS",
    "MAX_EXPONENT_LITERAL",
    "MAX_SHIFT_LITERAL",
    "compute_source_sha256",
    "validate_compute_source",
]
