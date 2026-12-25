"""Isolated persistent JSON-line compute worker (run via ``python -I -m ...``)."""

from __future__ import annotations

import ast
import builtins as _py_builtins
import importlib
import io
import json
import operator as _py_operator
import sys
import time
import traceback
import types
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from lingpaw.core.compute.ast_policy import (
    ALLOWED_COMPUTE_MODULES,
    ALLOWED_COMPUTE_SUBMODULES,
    FORBIDDEN_ATTRIBUTES,
    FORBIDDEN_BUILTINS,
    FORBIDDEN_MODULES,
    MAX_EXPONENT_LITERAL,
    validate_compute_source,
)

MAX_RESULT_JSON_BYTES: Final[int] = 16 * 1024
MAX_STDOUT_CHARS: Final[int] = 4_096
MAX_COMPILED_CACHE_ENTRIES: Final[int] = 64
MAX_TRACEBACK_LINES: Final[int] = 16
MAX_ERROR_CHARS: Final[int] = 1_000
MAX_SELFTEST_FAILURES: Final[int] = 32
MAX_IPC_RESPONSE_BYTES: Final[int] = 256 * 1024


class _SafeModuleProxy:
    """Read-only module proxy exposing only allowlisted public non-module attributes."""

    __slots__ = ("_name", "_exports")

    def __init__(self, name: str, exports: dict[str, Any]) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_exports", exports)

    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            name = object.__getattribute__(self, "_name")
            raise AttributeError(f"module {name!r} has no attribute {item!r}")
        exports: dict[str, Any] = object.__getattribute__(self, "_exports")
        if item in exports:
            return exports[item]
        name = object.__getattribute__(self, "_name")
        raise AttributeError(f"module {name!r} has no attribute {item!r}")

    def __setattr__(self, key: str, value: Any) -> None:
        raise AttributeError("sandbox module proxy is read-only")

    def __delattr__(self, key: str) -> None:
        raise AttributeError("sandbox module proxy is read-only")

    def __repr__(self) -> str:
        name = object.__getattribute__(self, "_name")
        return f"<safe module {name!r}>"


def _validate_safe_attr_path(attr_path: str) -> None:
    for segment in attr_path.split("."):
        if (
            not segment
            or segment.startswith("_")
            or segment in ("format", "format_map")
            or segment in FORBIDDEN_ATTRIBUTES
            or segment in FORBIDDEN_MODULES
        ):
            raise PermissionError(f"forbidden attribute path: {attr_path!r}")


def _safe_attrgetter(*attrs: str) -> Callable[[Any], Any]:
    for attr in attrs:
        if not isinstance(attr, str):
            raise TypeError("attrgetter expects string attribute names")
        _validate_safe_attr_path(attr)
    return _py_operator.attrgetter(*attrs)


def _safe_methodcaller(name: str, /, *args: Any, **kwargs: Any) -> Callable[[Any], Any]:
    if not isinstance(name, str):
        raise TypeError("methodcaller expects a string method name")
    _validate_safe_attr_path(name)
    return _py_operator.methodcaller(name, *args, **kwargs)


_PROXY_CACHE: dict[str, _SafeModuleProxy] = {}


def _get_safe_module_proxy(module_name: str) -> _SafeModuleProxy:
    cached = _PROXY_CACHE.get(module_name)
    if cached is not None:
        return cached

    if (
        module_name not in ALLOWED_COMPUTE_MODULES
        and module_name not in ALLOWED_COMPUTE_SUBMODULES
    ):
        raise ImportError(f"module {module_name!r} is not allowed in compute sandbox")

    real_mod = importlib.import_module(module_name)
    raw_names = getattr(real_mod, "__all__", None)
    names: Sequence[str] = raw_names if isinstance(raw_names, (list, tuple)) else dir(real_mod)

    exports: dict[str, Any] = {}
    for attr in names:
        if not isinstance(attr, str) or attr.startswith("_"):
            continue
        if attr in FORBIDDEN_BUILTINS or attr in FORBIDDEN_MODULES or attr in FORBIDDEN_ATTRIBUTES:
            continue
        try:
            val = getattr(real_mod, attr)
        except AttributeError:
            continue
        if isinstance(val, types.ModuleType):
            continue
        exports[attr] = val

    if module_name == "operator":
        exports["attrgetter"] = _safe_attrgetter
        exports["methodcaller"] = _safe_methodcaller
    elif module_name == "collections":
        exports["abc"] = _get_safe_module_proxy("collections.abc")

    proxy = _SafeModuleProxy(module_name, exports)
    _PROXY_CACHE[module_name] = proxy
    return proxy


def _safe_import(
    name: str,
    globals_: Mapping[str, Any] | None = None,
    locals_: Mapping[str, Any] | None = None,
    fromlist: Sequence[str] | None = (),
    level: int = 0,
) -> _SafeModuleProxy:
    _ = globals_, locals_
    if level != 0:
        raise ImportError("relative imports are not allowed in compute sandbox")
    if name not in ALLOWED_COMPUTE_MODULES and name not in ALLOWED_COMPUTE_SUBMODULES:
        raise ImportError(f"import of {name!r} is not allowed in compute sandbox")

    if fromlist:
        for item in fromlist:
            if not isinstance(item, str) or item == "*" or item.startswith("_"):
                raise ImportError(f"import of {item!r} from {name!r} is not allowed")
            if (
                item in FORBIDDEN_MODULES
                or item in FORBIDDEN_BUILTINS
                or item in FORBIDDEN_ATTRIBUTES
            ):
                raise ImportError(f"import of {item!r} from {name!r} is not allowed")
        return _get_safe_module_proxy(name)

    if name == "collections.abc":
        _get_safe_module_proxy("collections.abc")
        return _get_safe_module_proxy("collections")
    return _get_safe_module_proxy(name)


def _safe_pow(base: Any, exp: Any, mod: Any = None) -> Any:
    if mod is None:
        if (
            isinstance(exp, (int, float))
            and not isinstance(exp, bool)
            and exp > MAX_EXPONENT_LITERAL
        ):
            raise ValueError(f"exponent {exp} exceeds sandbox limit {MAX_EXPONENT_LITERAL}")
        return _py_builtins.pow(base, exp)
    return _py_builtins.pow(base, exp, mod)


def _safe_type(obj: Any, /) -> type[Any]:
    """Allow 1-arg runtime type inspection while blocking 3-arg type() & metaclass access."""
    if obj is _py_builtins.type or isinstance(obj, _py_builtins.type):
        raise PermissionError("metaclass access via type() is not allowed in compute sandbox")
    return _py_builtins.type(obj)


def _safe_build_class(func: Any, name: str, *bases: Any, **kwds: Any) -> Any:
    if "metaclass" in kwds:
        raise PermissionError("custom metaclass is not allowed in compute sandbox")
    for base in bases:
        if base is _py_builtins.type or (
            isinstance(base, _py_builtins.type) and issubclass(base, _py_builtins.type)
        ):
            raise PermissionError("subclassing type/metaclass is not allowed in compute sandbox")
    return _py_builtins.__build_class__(func, name, *bases, **kwds)


class _BoundedStdout:
    """In-memory bounded stdout buffer for captured ``print()`` output."""

    __slots__ = ("_chunks", "_size", "_truncated", "_limit")

    def __init__(self, limit: int = MAX_STDOUT_CHARS) -> None:
        self._chunks: list[str] = []
        self._size = 0
        self._truncated = False
        self._limit = max(64, limit)

    def write(self, text: str) -> int:
        if not text:
            return 0
        remaining = self._limit - self._size
        if remaining <= 0:
            self._truncated = True
            return len(text)
        if len(text) > remaining:
            self._chunks.append(text[:remaining])
            self._size = self._limit
            self._truncated = True
        else:
            self._chunks.append(text)
            self._size += len(text)
        return len(text)

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        raw = "".join(self._chunks)
        if self._truncated:
            return raw + "\n...[stdout truncated]"
        return raw


_BASE_SAFE_BUILTINS: Final[dict[str, Any]] = {
    # Core types & class support
    "bool": bool,
    "int": int,
    "float": float,
    "complex": complex,
    "str": str,
    "bytes": bytes,
    "bytearray": bytearray,
    "list": list,
    "tuple": tuple,
    "dict": dict,
    "set": set,
    "frozenset": frozenset,
    "slice": slice,
    "range": range,
    "object": object,
    "type": _safe_type,
    "super": super,
    "classmethod": classmethod,
    "staticmethod": staticmethod,
    "property": property,
    # Pure functions
    "abs": abs,
    "all": all,
    "any": any,
    "ascii": ascii,
    "bin": bin,
    "callable": callable,
    "chr": chr,
    "divmod": divmod,
    "enumerate": enumerate,
    "filter": filter,
    "format": format,
    "hash": hash,
    "hex": hex,
    "id": id,
    "isinstance": isinstance,
    "issubclass": issubclass,
    "iter": iter,
    "len": len,
    "map": map,
    "max": max,
    "min": min,
    "next": next,
    "oct": oct,
    "ord": ord,
    "pow": _safe_pow,
    "repr": repr,
    "reversed": reversed,
    "round": round,
    "sorted": sorted,
    "sum": sum,
    "zip": zip,
    # Constants
    "True": True,
    "False": False,
    "None": None,
    "NotImplemented": NotImplemented,
    "Ellipsis": Ellipsis,
    # Standard exceptions
    "BaseException": BaseException,
    "Exception": Exception,
    "ArithmeticError": ArithmeticError,
    "AssertionError": AssertionError,
    "AttributeError": AttributeError,
    "EOFError": EOFError,
    "FloatingPointError": FloatingPointError,
    "GeneratorExit": GeneratorExit,
    "IndexError": IndexError,
    "KeyError": KeyError,
    "LookupError": LookupError,
    "MemoryError": MemoryError,
    "NameError": NameError,
    "NotImplementedError": NotImplementedError,
    "OverflowError": OverflowError,
    "PermissionError": PermissionError,
    "RecursionError": RecursionError,
    "RuntimeError": RuntimeError,
    "StopIteration": StopIteration,
    "SyntaxError": SyntaxError,
    "TypeError": TypeError,
    "UnboundLocalError": UnboundLocalError,
    "ValueError": ValueError,
    "ZeroDivisionError": ZeroDivisionError,
    # Restricted hooks
    "__import__": _safe_import,
    "__build_class__": _safe_build_class,
}


def _make_safe_builtins(stdout_box: list[_BoundedStdout]) -> dict[str, Any]:
    def _safe_print(*args: Any, sep: str = " ", end: str = "\n", **_kwargs: Any) -> None:
        text = str(sep).join(str(a) for a in args) + str(end)
        stdout_box[0].write(text)

    ns = dict(_BASE_SAFE_BUILTINS)
    ns["print"] = _safe_print
    return ns


@dataclass(slots=True)
class _CachedSkillModule:
    source: str
    namespace: dict[str, Any]
    analyze_fn: Callable[[Any, Any], Any]
    stdout_box: list[_BoundedStdout]


_SKILL_CACHE: OrderedDict[str, _CachedSkillModule] = OrderedDict()

# Register empty placeholder modules so stdlib ``dataclasses`` can resolve
# ``sys.modules.get(cls.__module__).__dict__`` on Python 3.11-3.13+.
for _virtual_mod_name in ("__compute__", "__compute_skill__", "__compute_selftest__"):
    sys.modules.setdefault(_virtual_mod_name, types.ModuleType(_virtual_mod_name))


def _truncate_text(text: str, limit: int = MAX_ERROR_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 3)] + "..."


def _bounded_error_text(exc: BaseException, *, limit: int = MAX_ERROR_CHARS) -> str:
    return _truncate_text(f"{type(exc).__name__}: {exc}", limit)


def _format_traceback_lines(exc: BaseException) -> list[str]:
    tb = traceback.TracebackException.from_exception(exc)
    lines: list[str] = []
    for frame in tb.stack:
        if frame.filename.startswith("<"):
            lines.append(_truncate_text(f"{frame.filename}:{frame.lineno} in {frame.name}", 240))
    lines.append(_bounded_error_text(exc))
    if len(lines) > MAX_TRACEBACK_LINES:
        return lines[-MAX_TRACEBACK_LINES:]
    return lines


def _validate_json_result(value: Any) -> tuple[bool, str]:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        return False, f"result_not_json_serializable: {exc}"
    if len(encoded) > MAX_RESULT_JSON_BYTES:
        return (
            False,
            f"result_too_large: {len(encoded)} bytes > {MAX_RESULT_JSON_BYTES} bytes",
        )
    return True, ""


def _handle_calc(req: Mapping[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    code = req.get("code")
    if not isinstance(code, str):
        return {"ok": False, "error": "invalid_request: code must be str"}

    verdict = validate_compute_source(code)
    if not verdict.ok:
        return {
            "ok": False,
            "error": "ast_policy_rejected",
            "violations": list(verdict.violations),
            "code_sha256": verdict.sha256,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    stdout_buf = _BoundedStdout()
    stdout_box = [stdout_buf]
    ns: dict[str, Any] = {
        "__builtins__": _make_safe_builtins(stdout_box),
        "__name__": "__compute__",
        "SCENE": req.get("scene") if req.get("scene") is not None else {},
        "HISTORY": req.get("history") if req.get("history") is not None else [],
    }

    try:
        tree = ast.parse(code, mode="exec")
        last_expr_val: Any = None
        has_last_expr = bool(tree.body) and isinstance(tree.body[-1], ast.Expr)
        if has_last_expr:
            last_expr = tree.body[-1]
            assert isinstance(last_expr, ast.Expr)
            prefix_mod = ast.Module(body=tree.body[:-1], type_ignores=[])
            if prefix_mod.body:
                exec(compile(prefix_mod, "<calc>", "exec"), ns)
            expr_code = compile(ast.Expression(body=last_expr.value), "<calc>", "eval")
            last_expr_val = eval(expr_code, ns)
        else:
            exec(compile(tree, "<calc>", "exec"), ns)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return {
            "ok": False,
            "error": _bounded_error_text(exc),
            "traceback_lines": _format_traceback_lines(exc),
            "stdout": stdout_buf.getvalue(),
            "code_sha256": verdict.sha256,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    result_val = ns.get("result", last_expr_val if has_last_expr else None)
    valid_json, json_err = _validate_json_result(result_val)
    if not valid_json:
        return {
            "ok": False,
            "error": json_err,
            "stdout": stdout_buf.getvalue(),
            "code_sha256": verdict.sha256,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    return {
        "ok": True,
        "result": result_val,
        "stdout": stdout_buf.getvalue(),
        "code_sha256": verdict.sha256,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def _get_or_compile_skill(code: str) -> tuple[_CachedSkillModule | None, dict[str, Any] | None]:
    verdict = validate_compute_source(code)
    if not verdict.ok:
        return None, {
            "ok": False,
            "error": "ast_policy_rejected",
            "violations": list(verdict.violations),
            "code_sha256": verdict.sha256,
        }

    cached = _SKILL_CACHE.get(verdict.sha256)
    if cached is not None and cached.source == code:
        _SKILL_CACHE.move_to_end(verdict.sha256)
        return cached, None

    stdout_box = [_BoundedStdout()]
    ns: dict[str, Any] = {
        "__builtins__": _make_safe_builtins(stdout_box),
        "__name__": "__compute_skill__",
    }
    try:
        compiled = compile(code, "<skill>", "exec")
        exec(compiled, ns)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return None, {
            "ok": False,
            "error": _bounded_error_text(exc),
            "traceback_lines": _format_traceback_lines(exc),
            "stdout": stdout_box[0].getvalue(),
            "code_sha256": verdict.sha256,
        }

    analyze_fn = ns.get("analyze")
    if not callable(analyze_fn):
        return None, {
            "ok": False,
            "error": "missing_entrypoint: analyzer must define callable analyze(scene, history)",
            "code_sha256": verdict.sha256,
        }

    entry = _CachedSkillModule(
        source=code,
        namespace=ns,
        analyze_fn=analyze_fn,
        stdout_box=stdout_box,
    )
    _SKILL_CACHE[verdict.sha256] = entry
    while len(_SKILL_CACHE) > MAX_COMPILED_CACHE_ENTRIES:
        _SKILL_CACHE.popitem(last=False)
    return entry, None


def _handle_skill(req: Mapping[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    code = req.get("code")
    if not isinstance(code, str):
        return {"ok": False, "error": "invalid_request: code must be str"}

    # Fast cache lookup by provided sha256 if exact source matches (skips re-parsing AST on hot hit)
    req_sha = req.get("code_sha256")
    cached: _CachedSkillModule | None = None
    if isinstance(req_sha, str) and req_sha:
        candidate = _SKILL_CACHE.get(req_sha)
        if candidate is not None and candidate.source == code:
            _SKILL_CACHE.move_to_end(req_sha)
            cached = candidate
            sha = req_sha
        else:
            sha = ""
    else:
        sha = ""

    if cached is None:
        cached, err_resp = _get_or_compile_skill(code)
        if err_resp is not None:
            err_resp["duration_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return err_resp
        assert cached is not None
        verdict = validate_compute_source(code)
        sha = verdict.sha256

    stdout_buf = _BoundedStdout()
    cached.stdout_box[0] = stdout_buf
    scene = req.get("scene") if req.get("scene") is not None else {}
    history = req.get("history") if req.get("history") is not None else []

    try:
        result_val = cached.analyze_fn(scene, history)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return {
            "ok": False,
            "error": _bounded_error_text(exc),
            "traceback_lines": _format_traceback_lines(exc),
            "stdout": stdout_buf.getvalue(),
            "code_sha256": sha,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    valid_json, json_err = _validate_json_result(result_val)
    if not valid_json:
        return {
            "ok": False,
            "error": json_err,
            "stdout": stdout_buf.getvalue(),
            "code_sha256": sha,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    return {
        "ok": True,
        "result": result_val,
        "stdout": stdout_buf.getvalue(),
        "code_sha256": sha,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def _normalize_test_snippets(raw_tests: Any) -> tuple[list[str], str]:
    if isinstance(raw_tests, str):
        stripped = raw_tests.strip()
        if not stripped:
            return [], "tests must be non-empty"
        return [stripped], ""
    if isinstance(raw_tests, list):
        snippets: list[str] = []
        for idx, item in enumerate(raw_tests):
            if not isinstance(item, str) or not item.strip():
                return [], f"test snippet at index {idx} must be a non-empty string"
            snippets.append(item)
        if not snippets:
            return [], "at least one self-test is required"
        return snippets, ""
    return [], "tests must be a string or list of strings"


def _handle_selftest(req: Mapping[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    code = req.get("code")
    if not isinstance(code, str):
        return {"ok": False, "error": "invalid_request: code must be str"}

    verdict = validate_compute_source(code)
    if not verdict.ok:
        return {
            "ok": False,
            "passed": 0,
            "failed": 0,
            "total": 0,
            "failures": [],
            "error": "ast_policy_rejected",
            "violations": list(verdict.violations),
            "code_sha256": verdict.sha256,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    snippets, test_err = _normalize_test_snippets(req.get("tests"))
    if test_err:
        return {
            "ok": False,
            "passed": 0,
            "failed": 0,
            "total": 0,
            "failures": [],
            "error": test_err,
            "code_sha256": verdict.sha256,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    for idx, snippet in enumerate(snippets):
        t_verdict = validate_compute_source(snippet)
        if not t_verdict.ok:
            return {
                "ok": False,
                "passed": 0,
                "failed": 1,
                "total": 1,
                "failures": [
                    {
                        "test_index": idx,
                        "test_name": f"test_{idx}",
                        "error_type": "AstPolicyError",
                        "message": "; ".join(t_verdict.violations),
                        "traceback_lines": [],
                    }
                ],
                "error": "test_ast_policy_rejected",
                "violations": list(t_verdict.violations),
                "code_sha256": verdict.sha256,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

    stdout_buf = _BoundedStdout()
    stdout_box = [stdout_buf]
    base_ns: dict[str, Any] = {
        "__builtins__": _make_safe_builtins(stdout_box),
        "__name__": "__compute_selftest__",
    }
    try:
        exec(compile(code, "<skill>", "exec"), base_ns)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return {
            "ok": False,
            "passed": 0,
            "failed": 1,
            "total": 1,
            "failures": [
                {
                    "test_index": -1,
                    "test_name": "module_load",
                    "error_type": type(exc).__name__,
                    "message": _truncate_text(str(exc)),
                    "traceback_lines": _format_traceback_lines(exc),
                }
            ],
            "error": _truncate_text(f"module_load_failed: {type(exc).__name__}: {exc}"),
            "stdout": stdout_buf.getvalue(),
            "code_sha256": verdict.sha256,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    if not callable(base_ns.get("analyze")):
        return {
            "ok": False,
            "passed": 0,
            "failed": 1,
            "total": 1,
            "failures": [
                {
                    "test_index": -1,
                    "test_name": "entrypoint_check",
                    "error_type": "ValueError",
                    "message": "analyzer must define callable analyze(scene, history)",
                    "traceback_lines": [],
                }
            ],
            "error": "missing_entrypoint: analyzer must define callable analyze(scene, history)",
            "stdout": stdout_buf.getvalue(),
            "code_sha256": verdict.sha256,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    passed = 0
    failed = 0
    failures: list[dict[str, Any]] = []
    base_keys = frozenset(base_ns.keys())

    for idx, snippet in enumerate(snippets):
        test_ns = dict(base_ns)
        filename = f"<selftest_{idx}>"
        try:
            exec(compile(snippet, filename, "exec"), test_ns)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            failed += 1
            if len(failures) < MAX_SELFTEST_FAILURES:
                failures.append(
                    {
                        "test_index": idx,
                        "test_name": f"test_{idx}",
                        "error_type": type(exc).__name__,
                        "message": _truncate_text(str(exc)),
                        "traceback_lines": _format_traceback_lines(exc),
                    }
                )
            continue

        # If the snippet defined `def test_*()` functions, invoke each individually.
        defined_test_fns = [
            (name, val)
            for name, val in test_ns.items()
            if name not in base_keys and name.startswith("test_") and callable(val)
        ]
        if defined_test_fns:
            for fn_name, fn in defined_test_fns:
                try:
                    fn()
                    passed += 1
                except BaseException as exc:
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        raise
                    failed += 1
                    if len(failures) < MAX_SELFTEST_FAILURES:
                        failures.append(
                            {
                                "test_index": idx,
                                "test_name": fn_name,
                                "error_type": type(exc).__name__,
                                "message": _truncate_text(str(exc)),
                                "traceback_lines": _format_traceback_lines(exc),
                            }
                        )
        else:
            passed += 1

    total = passed + failed
    ok = failed == 0 and passed > 0
    return {
        "ok": ok,
        "passed": passed,
        "failed": failed,
        "total": total,
        "failures": failures,
        "stdout": stdout_buf.getvalue(),
        "error": "" if ok else f"selftest_failed: {failed}/{total} failed",
        "code_sha256": verdict.sha256,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def dispatch_request(req: Mapping[str, Any]) -> dict[str, Any]:
    """Process one decoded compute worker request and return a JSON-serializable reply."""
    req_id = req.get("id")
    mode = req.get("mode")

    if mode == "ping":
        reply: dict[str, Any] = {"ok": True, "pong": True}
    elif mode == "calc":
        reply = _handle_calc(req)
    elif mode == "skill":
        reply = _handle_skill(req)
    elif mode == "selftest":
        reply = _handle_selftest(req)
    else:
        reply = {"ok": False, "error": f"unsupported_mode: {mode!r}"}

    reply["id"] = req_id
    return reply


def main() -> None:
    """Run persistent JSON-line IPC loop over private UTF-8 binary stdin/stdout streams."""
    proto_in = sys.stdin.buffer
    proto_out = sys.stdout.buffer
    # Isolate sys.stdout/sys.stderr so user code can never corrupt the JSON-line channel.
    sys.stdout = io.StringIO()
    sys.stderr = io.StringIO()

    while True:
        raw_bytes = proto_in.readline()
        if not raw_bytes:
            break
        line = raw_bytes.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            resp: dict[str, Any] = {"id": None, "ok": False, "error": f"invalid_json: {exc}"}
        else:
            if not isinstance(payload, dict):
                resp = {"id": None, "ok": False, "error": "invalid_request: expected JSON object"}
            else:
                resp = dispatch_request(payload)

        encoded_bytes = (json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode(
            "utf-8"
        )
        if len(encoded_bytes) > MAX_IPC_RESPONSE_BYTES:
            encoded_bytes = (
                json.dumps(
                    {
                        "id": resp.get("id"),
                        "ok": False,
                        "error": f"response_too_large: exceeds {MAX_IPC_RESPONSE_BYTES} bytes",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
        proto_out.write(encoded_bytes)
        proto_out.flush()


if __name__ == "__main__":
    main()
