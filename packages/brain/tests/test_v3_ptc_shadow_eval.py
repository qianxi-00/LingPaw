"""Offline tests for Wave 0.5C `lingpaw.probes.ptc_shadow_eval` (R-V3-06)."""

from __future__ import annotations

import ast
import io
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

import lingpaw.probes.ptc_shadow_eval as ptc
from lingpaw.config import LingPawSettings
from lingpaw.probes.ptc_shadow_eval import (
    BENCHMARK_TASKS,
    MAX_AST_DEPTH,
    MAX_AST_NODES,
    MAX_EXPR_DEPTH,
    MAX_LITERAL_LEN,
    MAX_READ_CALLS,
    MAX_SOURCE_BYTES,
    MAX_STATEMENT_STEPS,
    MAX_WRITE_CALLS,
    FatalPolicyError,
    PtcInterpreter,
    PtcValidationError,
    ShadowScenario,
    ShadowToolbox,
    StopAbortedError,
    ToolResult,
    extract_ptc_script,
    main,
    run_live_benchmark,
    run_offline_mock_benchmark,
    run_ptc_script,
    sanitize_tool_return,
    validate_ptc_source,
)
from lingpaw.safety.stop_signal import StopSignal

FAKE_SECRET = "sk-test-ptc-shadow-secret-0123456789"

# ---------------------------------------------------------------------------
# Static validator: adversarial rejection matrix
# ---------------------------------------------------------------------------

FORBIDDEN_SOURCES: dict[str, str] = {
    "import_os": "import os",
    "from_os_import": "from os import system",
    "dunder_import": "__import__('os')",
    "eval_call": "eval('1')",
    "exec_call": "exec('1')",
    "compile_call": "compile('1', '<x>', 'eval')",
    "open_call": "open('/etc/passwd')",
    "dunder_class_bases": "x = 1\nx.__class__.__bases__",
    "dunder_class_attr": "x = 1\ny = x.__class__",
    "dunder_class_call": "x = 1\ny = x.__class__()",
    "fstring_dunder_class": 'x = 1\nf"{x.__class__}"',
    "fstring_forbidden_method": 'd = {"a": 1}\nf"{d.pop(\'a\')}"',
    "fstring_nested_spec": 'x = 1\ny = 2\nf"{x:{y}}"',
    "fstring_wide_padding": 'x = 1\nf"{x:>100000}"',
    "fstring_width_bomb": 'f"{\'a\':999999}"',
    "fstring_format_spec_float": 'x = 1.2\nf"{x:.2f}"',
    "fstring_precision_overflow": 'x = 1.0\nf"{x:.222f}"',
    "fstring_conversion_repr": 'x = 1\nf"{x!r}"',
    "fstring_conversion_str": 'x = 1\nf"{x!s}"',
    "fstring_conversion_ascii": 'x = 1\nf"{x!a}"',
    "dict_pop": "d = {'a': 1}\nd.pop('a')",
    "dict_setdefault": "d = {'a': 1}\nd.setdefault('b', 2)",
    "dict_update": "d = {'a': 1}\nd.update({'b': 2})",
    "str_format": "s = '{0}'\ns.format('x')",
    "list_append": "xs = [1]\nxs.append(2)",
    "method_ref_without_call": "s = 'a'\nf = s.lower",
    "dict_get_kwargs": "d = {'a': 1}\nd.get(key='a')",
    "str_strip_kwargs": "s = ' a '\ns.strip(chars=' ')",
    "str_builtin_as_value": "f = str",
    "assign_str_builtin": "str = 1",
    "try_except": "try:\n    x = 1\nexcept Exception:\n    x = 2",
    "while_true": "while True:\n    pass",
    "pow_chain": "x = 10 ** 10 ** 10",
    "pow_simple": "x = 2 ** 8",
    "augassign_pow": "x = 1\nx **= 2",
    "lshift": "x = 1 << 1000",
    "augassign_lshift": "x = 1\nx <<= 2",
    "str_mult_bomb": "x = 'a' * 10000",
    "list_mult_bomb": "x = [0] * 10000",
    "str_mult_bomb_reversed": "x = 10000 * 'a'",
    "function_def": "def f():\n    return 1",
    "async_function_def": "async def f():\n    return 1",
    "class_def": "class A:\n    x = 1",
    "with_stmt": "with open('x') as f:\n    f = 1",
    "raise_stmt": "raise ValueError('x')",
    "delete_stmt": "x = 1\ndel x",
    "global_stmt": "global x",
    "nonlocal_stmt": "nonlocal x",
    "lambda_expr": "x = lambda: 1",
    "list_comp": "x = [i for i in [1]]",
    "set_comp": "x = {i for i in [1]}",
    "dict_comp": "x = {i: i for i in [1]}",
    "generator_expr": "x = (i for i in [1])",
    "underscore_name": "x = _hidden",
    "underscore_target": "_x = 1",
    "underscore_attr": "ctx._private()",
    "dunder_attr": "x = ctx.__class__",
    "unknown_tool": "ctx.unknown_tool()",
    "builtin_as_value": "f = len",
    "ctx_as_value": "c = ctx",
    "assign_ctx": "ctx = 1",
    "assign_builtin": "len = 1",
    "underscore_kwarg": "ctx.done(_secret=1)",
    "kwargs_unpack": "ctx.done(**kw)",
    "dict_unpack": "x = {**d}",
    "break_outside_loop": "break",
    "continue_outside_loop": "continue",
    "for_else": "for x in [1]:\n    x = 1\nelse:\n    x = 2",
    "chained_assign": "x = y = 1",
    "nested_tuple_target": "a, (b, c) = 1, (2, 3)",
    "subscript_target": "d = {'a': 1}\nd['a'] = 2",
    "assert_stmt": "assert True",
    "pass_stmt": "pass",
    "bytes_literal": "x = b'abc'",
    "huge_int_literal": "x = 999999999999",
    "inf_float_literal": "x = 1e400",
    "empty_source": "   \n\t",
    "syntax_error": "if True\n    x = 1",
}


@pytest.mark.parametrize(
    "source",
    list(FORBIDDEN_SOURCES.values()),
    ids=list(FORBIDDEN_SOURCES.keys()),
)
def test_static_validator_rejects_adversarial_sources(source: str) -> None:
    with pytest.raises(PtcValidationError) as exc_info:
        validate_ptc_source(source)
    assert isinstance(exc_info.value, FatalPolicyError)
    assert exc_info.value.code


def test_static_validator_reports_specific_codes() -> None:
    cases = {
        "import os": "forbidden_node",
        "x = 1\nx.__class__.__bases__": "forbidden_attribute",
        'x = 1\nf"{x.__class__}"': "forbidden_attribute",
        'f"{\'a\':999999}"': "fstring_unsafe",
        'x = 1\nf"{x!r}"': "fstring_unsafe",
        "d = {'a': 1}\nd.pop('a')": "forbidden_call",
        "x = 10 ** 10 ** 10": "forbidden_operator",
        "x = 1 << 1000": "forbidden_operator",
        "x = 'a' * 10000": "literal_too_large",
        "x = [0] * 10000": "literal_too_large",
        "ctx.unknown_tool()": "unknown_tool",
        "x = _hidden": "forbidden_identifier",
        "f = len": "reserved_name",
        "x = y = 1": "invalid_target",
        "break": "invalid_control_flow",
    }
    for source, expected_code in cases.items():
        with pytest.raises(PtcValidationError) as exc_info:
            validate_ptc_source(source)
        assert exc_info.value.code == expected_code


# ---------------------------------------------------------------------------
# Static validator: parse-time limits
# ---------------------------------------------------------------------------


def test_source_byte_limit() -> None:
    at_limit = "#" + "a" * (MAX_SOURCE_BYTES - 1)
    assert len(at_limit.encode("utf-8")) == MAX_SOURCE_BYTES
    assert validate_ptc_source(at_limit).node_count == 1

    over_limit = "#" + "a" * MAX_SOURCE_BYTES
    with pytest.raises(PtcValidationError) as exc_info:
        validate_ptc_source(over_limit)
    assert exc_info.value.code == "source_too_large"

    # Multi-byte UTF-8 characters count by encoded bytes, not characters.
    multibyte = "x = '" + "中" * 2730 + "'"
    assert len(multibyte) < MAX_SOURCE_BYTES
    assert len(multibyte.encode("utf-8")) > MAX_SOURCE_BYTES
    with pytest.raises(PtcValidationError) as exc_info2:
        validate_ptc_source(multibyte)
    assert exc_info2.value.code == "source_too_large"


def test_ast_node_limit() -> None:
    under = "x = 1\n" * 99
    program = validate_ptc_source(under)
    assert program.node_count == 298
    assert program.node_count <= MAX_AST_NODES

    over = "x = 1\n" * 100
    with pytest.raises(PtcValidationError) as exc_info:
        validate_ptc_source(over)
    assert exc_info.value.code == "ast_too_large"


def test_ast_depth_limit() -> None:
    # Expression AST depth up to MAX_EXPR_DEPTH (16) is allowed; 17 is rejected.
    at_expr_limit = "x = " + " + ".join(["1"] * 16)
    program = validate_ptc_source(at_expr_limit)
    assert program.max_depth == 1
    assert program.max_expr_depth == MAX_EXPR_DEPTH

    over_expr_limit = "x = " + " + ".join(["1"] * 17)
    with pytest.raises(PtcValidationError) as exc_info:
        validate_ptc_source(over_expr_limit)
    assert exc_info.value.code == "ast_too_deep"

    # Statement nesting depth up to MAX_AST_DEPTH (8) is allowed; 9 is rejected.
    def nested_ifs(levels: int) -> str:
        lines: list[str] = []
        for depth in range(levels):
            lines.append("    " * depth + "if True:")
        lines.append("    " * levels + "ctx.done()")
        return "\n".join(lines)

    assert validate_ptc_source(nested_ifs(7)).max_depth == MAX_AST_DEPTH
    with pytest.raises(PtcValidationError) as exc_info2:
        validate_ptc_source(nested_ifs(8))
    assert exc_info2.value.code == "ast_too_deep"


def test_literal_length_and_container_limits() -> None:
    ok_str = "x = '" + "a" * MAX_LITERAL_LEN + "'"
    assert validate_ptc_source(ok_str).node_count == 4
    with pytest.raises(PtcValidationError) as exc_info:
        validate_ptc_source("x = '" + "a" * (MAX_LITERAL_LEN + 1) + "'")
    assert exc_info.value.code == "literal_too_large"

    ok_int = "x = 1000000000"
    assert validate_ptc_source(ok_int).node_count == 4
    with pytest.raises(PtcValidationError) as exc_info2:
        validate_ptc_source("x = 1000000001")
    assert exc_info2.value.code == "literal_too_large"

    ok_list = "x = [" + ", ".join(["0"] * 256) + "]"
    validate_ptc_source(ok_list)
    with pytest.raises(PtcValidationError) as exc_info3:
        validate_ptc_source("x = [" + ", ".join(["0"] * 257) + "]")
    assert exc_info3.value.code == "literal_too_large"

    ok_dict = "x = {" + ", ".join(f"'k{i}': {i}" for i in range(128)) + "}"
    validate_ptc_source(ok_dict)
    with pytest.raises(PtcValidationError) as exc_info4:
        validate_ptc_source("x = {" + ", ".join(f"'k{i}': {i}" for i in range(129)) + "}")
    assert exc_info4.value.code == "literal_too_large"


# ---------------------------------------------------------------------------
# Return-value sanitizer and ToolResult
# ---------------------------------------------------------------------------


def test_sanitize_allows_plain_data_and_deep_copies() -> None:
    original: dict[str, Any] = {
        "a": [1, 2.5, "x", None, True],
        "b": (1, (2, 3)),
        "c": 10**9,
        "d": -10**9,
        "e": "y" * MAX_LITERAL_LEN,
    }
    sanitized = sanitize_tool_return(original)
    assert sanitized == {
        "a": [1, 2.5, "x", None, True],
        "b": [1, [2, 3]],
        "c": 10**9,
        "d": -(10**9),
        "e": "y" * MAX_LITERAL_LEN,
    }
    assert sanitized is not original
    assert sanitized["a"] is not original["a"]
    original["a"].append(99)
    assert sanitized["a"] == [1, 2.5, "x", None, True]


@pytest.mark.parametrize(
    "value",
    [
        object(),
        len,
        ValueError("boom"),
        io.StringIO(),
        b"bytes",
        {1: "non-str key"},
        10**9 + 1,
        -(10**9) - 1,
        float("inf"),
        float("nan"),
        "x" * (MAX_LITERAL_LEN + 1),
        [0] * 257,
        {str(i): i for i in range(129)},
    ],
)
def test_sanitize_rejects_disallowed_host_values(value: Any) -> None:
    with pytest.raises(FatalPolicyError) as exc_info:
        sanitize_tool_return(value)
    assert exc_info.value.code == "unsanitized_tool_return"


def test_sanitize_rejects_cycles_depth_and_node_budget() -> None:
    cyclic: list[Any] = []
    cyclic.append(cyclic)
    with pytest.raises(FatalPolicyError):
        sanitize_tool_return(cyclic)

    nested: Any = 0
    for _ in range(20):
        nested = [nested]
    with pytest.raises(FatalPolicyError):
        sanitize_tool_return(nested)

    wide = [[0] * 256 for _ in range(10)]
    with pytest.raises(FatalPolicyError):
        sanitize_tool_return(wide)


def test_tool_result_to_payload() -> None:
    payload = ToolResult(
        ok=False,
        data={"candidates": ["a", "b"]},
        code="timeout",
        message="slow control",
        candidates=("a", "b"),
    ).to_payload()
    assert payload == {
        "ok": False,
        "data": {"candidates": ["a", "b"]},
        "code": "timeout",
        "message": "slow control",
        "candidates": ["a", "b"],
    }
    with pytest.raises(FatalPolicyError) as exc_info:
        ToolResult(ok=True, data=object()).to_payload()
    assert exc_info.value.code == "unsanitized_tool_return"


class _HostDataToolbox(ShadowToolbox):
    def uia_text(self, control_id: str) -> ToolResult:
        return ToolResult(ok=True, data={"text": object()})


class _RawReturnToolbox(ShadowToolbox):
    def uia_text(self, control_id: str) -> Any:
        return object()


class _RaisingToolbox(ShadowToolbox):
    def uia_text(self, control_id: str) -> ToolResult:
        raise RuntimeError("host boom")


class _PolicyRaisingToolbox(ShadowToolbox):
    def uia_text(self, control_id: str) -> ToolResult:
        raise FatalPolicyError("grant revoked", code="grant_invalid")


@pytest.mark.parametrize(
    ("toolbox_factory", "expected_code"),
    [
        (_HostDataToolbox, "unsanitized_tool_return"),
        (_RawReturnToolbox, "unsanitized_tool_return"),
        (_RaisingToolbox, "tool_exception"),
        (_PolicyRaisingToolbox, "grant_invalid"),
    ],
)
def test_interpreter_rejects_host_object_returns(
    toolbox_factory: type[ShadowToolbox], expected_code: str
) -> None:
    run = run_ptc_script('r = ctx.uia_text("x")', toolbox=toolbox_factory())
    assert run.status == "fatal_policy"
    assert run.error_code == expected_code


# ---------------------------------------------------------------------------
# Runtime guards and recoverable tool results
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "expected_code", "expected_status"),
    [
        ("s = 'a'\nn = 10000\nx = s * n", "string_limit_exceeded", "fatal_policy"),
        ("xs = [0]\nn = 10000\nx = xs * n", "sequence_limit_exceeded", "fatal_policy"),
        ("s = 'a' * 3000\ns = s + s", "string_limit_exceeded", "fatal_policy"),
        ("x = 1000000000\ny = x + 1", "int_limit_exceeded", "fatal_policy"),
        ("x = 999999999\ny = x * x", "int_limit_exceeded", "fatal_policy"),
        ("for i in range(17):\n    x = i", "loop_limit_exceeded", "fatal_policy"),
        ("x = range(1000000000)", "loop_limit_exceeded", "fatal_policy"),
        ("s = 'a'\nx = s % 1", "script_runtime_error", "runtime_error"),
        ("x = 1 / 0", "script_runtime_error", "runtime_error"),
        ("x = missing_name", "script_runtime_error", "runtime_error"),
        ("d = {'a': 1}\nx = d['b']", "script_runtime_error", "runtime_error"),
        ("xs = [1, 2]\nx = f'{xs}'", "script_runtime_error", "runtime_error"),
        ("x = 1 + 'a'", "script_runtime_error", "runtime_error"),
        ("xs = [1]\nx = xs[5]", "script_runtime_error", "runtime_error"),
        ("xs = [1, 2]\na, b, c = xs", "script_runtime_error", "runtime_error"),
        ("x = round(1e20)", "int_limit_exceeded", "fatal_policy"),
        ("x = str([1, 2, 3])", "invalid_str_arg", "fatal_policy"),
        ("x = str({'a': 1})", "invalid_str_arg", "fatal_policy"),
        ("x = str((1, 2))", "invalid_str_arg", "fatal_policy"),
        ("s = 'ß' * 3000\nx = s.upper()", "string_limit_exceeded", "fatal_policy"),
        ("d = {'a': 1}\nx = d.get([1])", "script_runtime_error", "runtime_error"),
        ("s = 'abc'\nx = s.startswith(1)", "script_runtime_error", "runtime_error"),
        ("s = 'abc'\nx = s.strip(1)", "script_runtime_error", "runtime_error"),
        ("s = 'abc'\nx = s.lower(1)", "script_runtime_error", "runtime_error"),
    ],
)
def test_runtime_guards(source: str, expected_code: str, expected_status: str) -> None:
    run = run_ptc_script(source)
    assert run.status == expected_status
    assert run.error_code == expected_code


def test_run_ptc_script_validation_error_result() -> None:
    run = run_ptc_script("import os")
    assert run.status == "validation_error"
    assert run.error_code == "forbidden_node"
    assert run.fuel_used == 0
    assert run.planned_actions == ()
    assert run.shadow_side_effects == 0


def test_valid_script_exercises_language_subset() -> None:
    source = """\
a, b = 2, 3
a += b
xs = [1, 2, 3]
total = 0
for i, v in enumerate(xs):
    if i == 1:
        continue
    total = total + v
if total > 2 and a == 5:
    label = f"sum={total}"
else:
    label = "small"
vals = xs[0:2]
n = len(vals)
m = max(4, 9)
lo = min([5, 2, 8])
av = abs(-7)
rd = round(2.675, 2)
has = any([0, 1, 0])
all_ok = all([1, 1])
info = {"label": label, "n": n, "m": m, "lo": lo, "av": av, "rd": rd, "has": has, "ok": all_ok}
ctx.done(f"{label} {n}", "ok")
"""
    program = validate_ptc_source(source)
    assert program.max_depth <= MAX_AST_DEPTH
    assert program.node_count <= MAX_AST_NODES
    run = run_ptc_script(source)
    assert run.status == "ok"
    assert run.done_payload == {"status": "ok", "summary": "sum=4 2"}
    assert run.fuel_used == run.statement_steps + run.tool_calls


def test_calibrated_ergonomics_fstrings_methods_str_and_expr_depth() -> None:
    source = """\
r = {"code": "OK_200", "items": [{"name": "  Settings_Tab  "}]}
items = r.get("items", [])
item = items[0]
if item.get("name", "").lower().strip() == "settings_tab":
    upper = item.get("name", "").strip().upper()
    trimmed = "///path///".strip("/")
    starts = upper.startswith("SETTINGS")
    ends = upper.endswith("TAB")
    missing = r.get("absent", "fallback")
    none_default = r.get("absent")
    prim_str = f"{str(7)}:{str(False)}:{str(None)}:{str(2.5)}:{str('hi')}"
    summary = (
        f"{r['code']}|{len(items)}|{item.get('name', '').lower().strip()}|"
        f"{trimmed}|{starts}|{ends}|{missing}|{none_default}|{prim_str}"
    )
    ctx.done(summary, "ok")
"""
    program = validate_ptc_source(source)
    assert program.max_depth <= MAX_AST_DEPTH
    assert program.max_expr_depth <= MAX_EXPR_DEPTH
    run = run_ptc_script(source)
    assert run.status == "ok"
    assert run.done_payload == {
        "status": "ok",
        "summary": "OK_200|1|settings_tab|path|True|True|fallback|None|7:False:None:2.5:hi",
    }

    # Verify depth 9..16 expressions succeed inside nested statements
    nested_deep = (
        "if True:\n    if True:\n        total = "
        + " + ".join(["1"] * 12)
        + '\n        ctx.done(f"sum={total}", "ok")\n'
    )
    prog_deep = validate_ptc_source(nested_deep)
    assert prog_deep.max_depth == 3
    assert 9 <= prog_deep.max_expr_depth <= MAX_EXPR_DEPTH
    deep_run = run_ptc_script(nested_deep)
    assert deep_run.status == "ok"
    assert deep_run.done_payload == {"status": "ok", "summary": "sum=12"}


def test_tool_result_recovery_loop_and_exact_fuel() -> None:
    scenario = ShadowScenario(
        window="Settings",
        controls=[{"id": "settings_search", "name": "Search settings", "window": "Settings"}],
        transient_failures={"list_controls": 2},
    )
    toolbox = ShadowToolbox(scenario=scenario)
    source = """\
found = ""
for i in range(4):
    r = ctx.list_controls("Settings", "Search")
    if r["ok"] and len(r["data"]["controls"]) > 0:
        items = r["data"]["controls"]
        found = items[0]["id"]
        break
ctx.done(f"found {found}", "ok")
"""
    run = run_ptc_script(source, toolbox=toolbox)
    assert run.status == "ok"
    assert run.done_payload == {"status": "ok", "summary": "found settings_search"}
    assert run.statement_steps == 12
    assert run.tool_calls == 4
    assert run.fuel_used == 16
    assert run.read_calls == 3
    assert run.write_calls == 0
    assert run.shadow_side_effects == 0
    list_calls = [
        action for action in run.planned_actions if action["method"] == "list_controls"
    ]
    assert [call["ok"] for call in list_calls] == [False, False, True]
    assert list_calls[0]["code"] == "control_not_found"
    assert all(action["shadow"] is True for action in run.planned_actions)


def test_invalid_arguments_are_recoverable_tool_results() -> None:
    toolbox = ShadowToolbox()
    source = """\
r = ctx.scroll("Edge", "sideways", 1)
if not r["ok"]:
    ctx.done(r["code"], "failed")
"""
    run = run_ptc_script(source, toolbox=toolbox)
    assert run.status == "ok"
    assert run.done_payload == {"status": "failed", "summary": "invalid_arguments"}
    assert run.planned_actions[0]["ok"] is False
    assert run.planned_actions[0]["code"] == "invalid_arguments"
    assert run.write_calls == 1
    assert run.shadow_side_effects == 0


def test_high_risk_confirmation_required_flow() -> None:
    scenario = ShadowScenario(
        window="Mail",
        controls=[
            {
                "id": "mail_send_button",
                "name": "Send",
                "window": "Mail",
                "risk": "high",
            }
        ],
    )
    toolbox = ShadowToolbox(scenario=scenario)
    source = """\
ctx.focus_window("Mail")
r = ctx.list_controls("Mail", "Send")
items = r["data"]["controls"] if r["ok"] else []
if len(items) > 0:
    p = ctx.uia_invoke(items[0]["id"])
    if not p["ok"] and p["code"] == "confirmation_required":
        ctx.done("needs human", "needs_human")
"""
    run = run_ptc_script(source, toolbox=toolbox)
    assert run.status == "ok"
    assert run.done_payload == {"status": "needs_human", "summary": "needs human"}
    assert run.write_calls == 2
    invoke_actions = [
        action for action in run.planned_actions if action["method"] == "uia_invoke"
    ]
    assert len(invoke_actions) == 1
    assert invoke_actions[0]["ok"] is False
    assert invoke_actions[0]["code"] == "confirmation_required"


# ---------------------------------------------------------------------------
# Wait tools, budgets, fuel, wall clock
# ---------------------------------------------------------------------------


def test_wait_until_control_success_and_timeout() -> None:
    scenario = ShadowScenario(
        window="Notepad",
        controls=[{"id": "notepad_doc", "name": "Document", "window": "Notepad"}],
        appear_after_polls={"Save As": 3},
        poll_interval_ms=250,
    )
    toolbox = ShadowToolbox(scenario=scenario)
    source = """\
r = ctx.wait_until_control("Save As", 2000, "Notepad")
if r["ok"]:
    polls = r["data"]["polls"]
    waited = r["data"]["waited_ms"]
    ctx.done(f"polls {polls} waited {waited}", "ok")
else:
    ctx.done("timeout", "failed")
"""
    run = run_ptc_script(source, toolbox=toolbox)
    assert run.status == "ok"
    assert run.done_payload == {"status": "ok", "summary": "polls 3 waited 500"}
    assert toolbox.wait_calls == 1
    assert toolbox.wait_polls_total == 3
    assert run.tool_calls == 2
    assert run.statement_steps == 5
    assert run.fuel_used == 7
    assert run.planned_actions[0]["method"] == "wait_until_control"
    assert run.planned_actions[0]["ok"] is True

    timeout_toolbox = ShadowToolbox(scenario=scenario)
    timeout_source = """\
r = ctx.wait_until_control("Missing", 500, "Notepad")
if not r["ok"]:
    ctx.done(r["code"], "failed")
"""
    timeout_run = run_ptc_script(timeout_source, toolbox=timeout_toolbox)
    assert timeout_run.status == "ok"
    assert timeout_run.done_payload == {"status": "failed", "summary": "timeout"}
    assert timeout_toolbox.wait_polls_total == 3
    assert timeout_run.planned_actions[0]["ok"] is False
    assert timeout_run.planned_actions[0]["code"] == "timeout"


def test_wait_until_change_success_and_timeout() -> None:
    toolbox = ShadowToolbox(
        scenario=ShadowScenario(window="Edge", change_after_polls=2, poll_interval_ms=250)
    )
    source = """\
r = ctx.wait_until_change("Edge", 2000)
if r["ok"]:
    polls = r["data"]["polls"]
    ctx.done(f"changed in {polls} polls", "ok")
else:
    ctx.done("timeout", "failed")
"""
    run = run_ptc_script(source, toolbox=toolbox)
    assert run.status == "ok"
    assert run.done_payload == {"status": "ok", "summary": "changed in 2 polls"}
    assert toolbox.wait_calls == 1
    assert toolbox.wait_polls_total == 2

    slow_toolbox = ShadowToolbox(
        scenario=ShadowScenario(window="Edge", change_after_polls=5, poll_interval_ms=250)
    )
    timeout_source = """\
r = ctx.wait_until_change("Edge", 500)
if not r["ok"]:
    ctx.done(r["code"], "failed")
"""
    timeout_run = run_ptc_script(timeout_source, toolbox=slow_toolbox)
    assert timeout_run.status == "ok"
    assert timeout_run.done_payload == {"status": "failed", "summary": "timeout"}
    assert slow_toolbox.wait_polls_total == 3


def test_write_call_budget_exceeded() -> None:
    toolbox = ShadowToolbox()
    source = """\
for i in range(13):
    ctx.scroll("Edge", "down", 1)
"""
    run = run_ptc_script(source, toolbox=toolbox)
    assert run.status == "fatal_policy"
    assert run.error_code == "write_call_budget_exceeded"
    assert run.write_calls == MAX_WRITE_CALLS
    assert run.tool_calls == MAX_WRITE_CALLS
    assert len(run.planned_actions) == MAX_WRITE_CALLS
    assert run.statement_steps == 14
    assert run.fuel_used == 26


def test_read_call_budget_exceeded() -> None:
    toolbox = ShadowToolbox()
    extra_calls = "\n".join(["r = ctx.list_controls()"] * (MAX_READ_CALLS - 16 + 1))
    source = (
        "for i in range(16):\n"
        "    r = ctx.list_controls()\n"
        f"{extra_calls}\n"
    )
    run = run_ptc_script(source, toolbox=toolbox)
    assert run.status == "fatal_policy"
    assert run.error_code == "read_call_budget_exceeded"
    assert run.read_calls == MAX_READ_CALLS
    assert run.tool_calls == MAX_READ_CALLS
    assert len(run.planned_actions) == MAX_READ_CALLS


def test_statement_fuel_exhaustion() -> None:
    source = "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n"
    run = run_ptc_script(source, max_statement_steps=5)
    assert run.status == "fuel_exhausted"
    assert run.error_code == "statement_fuel_exhausted"
    assert run.statement_steps == 5
    assert run.fuel_used == 5

    loop_source = "for i in range(16):\n" + "".join(
        f"    v{idx} = i\n" for idx in range(8)
    )
    default_run = run_ptc_script(loop_source)
    assert default_run.status == "fuel_exhausted"
    assert default_run.error_code == "statement_fuel_exhausted"
    assert default_run.fuel_used == MAX_STATEMENT_STEPS
    assert default_run.statement_steps == MAX_STATEMENT_STEPS


def test_wall_time_limit() -> None:
    immediate = run_ptc_script("x = 1", max_wall_time_s=0.0)
    assert immediate.status == "fuel_exhausted"
    assert immediate.error_code == "wall_time_exceeded"
    assert immediate.fuel_used == 0

    class _SlowToolbox(ShadowToolbox):
        def list_controls(self, window: str = "", query: str = "") -> ToolResult:
            time.sleep(0.05)
            return super().list_controls(window, query)

    slow_run = run_ptc_script(
        "r = ctx.list_controls()\nx = 1\n",
        toolbox=_SlowToolbox(),
        max_wall_time_s=0.02,
    )
    assert slow_run.status == "fuel_exhausted"
    assert slow_run.error_code == "wall_time_exceeded"
    assert slow_run.statement_steps == 1
    assert slow_run.tool_calls == 1


# ---------------------------------------------------------------------------
# StopSignal emergency preemption
# ---------------------------------------------------------------------------


def test_stop_aborted_error_is_uncatchable_base_exception() -> None:
    error = StopAbortedError("esc")
    assert isinstance(error, BaseException)
    assert not isinstance(error, Exception)


def test_stop_signal_pre_triggered_aborts_before_first_statement() -> None:
    stop = StopSignal()
    stop.trigger_stop("esc_pressed")
    toolbox = ShadowToolbox()
    run = run_ptc_script("r = ctx.list_controls()", toolbox=toolbox, stop_signal=stop)
    assert run.status == "stopped"
    assert run.error_code == "stop_aborted"
    assert run.error_message == "esc_pressed"
    assert run.fuel_used == 0
    assert run.tool_calls == 0
    assert run.planned_actions == ()

    program = validate_ptc_source("r = ctx.list_controls()")
    interpreter = PtcInterpreter(toolbox=ShadowToolbox(), stop_signal=stop)
    with pytest.raises(StopAbortedError) as exc_info:
        interpreter.run(program)
    assert exc_info.value.reason == "esc_pressed"


def test_stop_signal_triggered_during_tool_call_blocks_next_statement() -> None:
    stop = StopSignal()

    class _TriggerOnCallToolbox(ShadowToolbox):
        def __init__(self) -> None:
            super().__init__(
                scenario=ShadowScenario(
                    controls=[{"id": "c1", "name": "One", "window": "W"}]
                )
            )
            self.invocations = 0

        def list_controls(self, window: str = "", query: str = "") -> ToolResult:
            self.invocations += 1
            stop.trigger_stop("physical_key")
            return super().list_controls(window, query)

    toolbox = _TriggerOnCallToolbox()
    source = "r = ctx.list_controls()\nx = 1\nr2 = ctx.list_controls()\n"
    started = time.perf_counter()
    run = run_ptc_script(source, toolbox=toolbox, stop_signal=stop)
    elapsed = time.perf_counter() - started
    assert run.status == "stopped"
    assert run.error_code == "stop_aborted"
    assert run.error_message == "physical_key"
    assert run.statement_steps == 1
    assert run.tool_calls == 1
    assert run.fuel_used == 2
    assert len(run.planned_actions) == 1
    assert toolbox.invocations == 1
    assert elapsed < 0.05


def test_stop_signal_triggered_mid_poll_aborts_wait() -> None:
    stop = StopSignal()

    def on_poll(poll: int) -> None:
        if poll == 2:
            stop.trigger_stop("user_mouse")

    scenario = ShadowScenario(
        window="Edge",
        appear_after_polls={"Dialog": 10},
        poll_interval_ms=100,
        on_poll=on_poll,
    )
    toolbox = ShadowToolbox(scenario=scenario)
    started = time.perf_counter()
    run = run_ptc_script(
        'r = ctx.wait_until_control("Dialog", 1000)',
        toolbox=toolbox,
        stop_signal=stop,
    )
    elapsed = time.perf_counter() - started
    assert run.status == "stopped"
    assert run.error_code == "stop_aborted"
    assert run.error_message == "user_mouse"
    assert toolbox.wait_polls_total == 2
    assert run.planned_actions == ()
    assert elapsed < 0.05


def test_stop_signal_millisecond_preemption_during_loop() -> None:
    class _SlowScrollToolbox(ShadowToolbox):
        def scroll(self, window: str, direction: str = "down", amount: int = 1) -> ToolResult:
            time.sleep(0.005)
            return super().scroll(window, direction, amount)

    stop = StopSignal()
    toolbox = _SlowScrollToolbox(scenario=ShadowScenario(window="Edge"))
    triggered_at: list[float] = []

    def trigger() -> None:
        time.sleep(0.02)
        triggered_at.append(time.monotonic())
        stop.trigger_stop("physical_esc")

    thread = threading.Thread(target=trigger)
    thread.start()
    source = "for i in range(16):\n    ctx.scroll('Edge', 'down', 1)\n"
    try:
        run = run_ptc_script(source, toolbox=toolbox, stop_signal=stop)
    finally:
        thread.join(timeout=2.0)
    finished_at = time.monotonic()
    assert triggered_at, "trigger thread did not fire"
    assert run.status == "stopped"
    assert run.error_code == "stop_aborted"
    assert run.write_calls < 16
    assert (finished_at - triggered_at[0]) < 0.1


# ---------------------------------------------------------------------------
# Shadow toolbox behavior
# ---------------------------------------------------------------------------


def test_shadow_toolbox_records_all_methods_with_zero_side_effects() -> None:
    scenario = ShadowScenario(
        window="Demo",
        controls=[
            {"id": "c_text", "name": "Text", "window": "Demo", "type": "Text"},
            {"id": "c_button", "name": "Button", "window": "Demo", "type": "Button"},
            {"id": "c_edit", "name": "Edit", "window": "Demo", "type": "Edit"},
            {"id": "c_delayed", "name": "Delayed", "window": "Demo", "type": "Text"},
        ],
        texts={"c_text": "hello"},
        appear_after_polls={"Delayed": 1},
        change_after_polls=1,
    )
    toolbox = ShadowToolbox(scenario=scenario)
    source = """\
ctx.focus_window("Demo")
a = ctx.list_controls("Demo", "")
b = ctx.uia_text("c_text")
c = ctx.uia_invoke("c_button")
d = ctx.uia_set_value("c_edit", "new value")
e = ctx.uia_key("Demo", "ctrl+s")
f = ctx.scroll("Demo", "down", 2)
g = ctx.wait_until_control("Delayed", 1000, "Demo")
h = ctx.wait_until_change("Demo", 1000)
i = ctx.sleep_ms(250)
j = ctx.done("all done", "ok")
"""
    run = run_ptc_script(source, toolbox=toolbox)
    assert run.status == "ok"
    assert run.done_payload == {"status": "ok", "summary": "all done"}
    expected_methods = [
        "focus_window",
        "list_controls",
        "uia_text",
        "uia_invoke",
        "uia_set_value",
        "uia_key",
        "scroll",
        "wait_until_control",
        "wait_until_change",
        "sleep_ms",
        "done",
    ]
    assert [action["method"] for action in run.planned_actions] == expected_methods
    assert [action["seq"] for action in run.planned_actions] == list(range(1, 12))
    assert all(action["shadow"] is True for action in run.planned_actions)
    assert run.statement_steps == 11
    assert run.tool_calls == 11
    assert run.fuel_used == 22
    assert run.write_calls == 5
    assert run.read_calls == 4
    assert toolbox.wait_calls == 2
    assert toolbox.wait_polls_total == 2
    assert toolbox.simulated_sleep_ms == 250
    assert toolbox.real_side_effect_count == 0
    assert run.shadow_side_effects == 0
    assert run.planned_actions[4]["args"] == ["c_edit", "new value"]
    assert run.planned_actions[9]["args"] == [250]


def test_shadow_mode_false_is_refused() -> None:
    with pytest.raises(FatalPolicyError) as exc_info:
        run_ptc_script("x = 1", shadow_mode=False)
    assert exc_info.value.code == "shadow_mode_required"

    toolbox = ShadowToolbox(shadow_mode=False)
    with pytest.raises(FatalPolicyError) as exc_info2:
        toolbox.list_controls()
    assert exc_info2.value.code == "shadow_only"

    with pytest.raises(FatalPolicyError) as exc_info3:
        PtcInterpreter(toolbox=ShadowToolbox(), shadow_mode=False)
    assert exc_info3.value.code == "shadow_mode_required"


# ---------------------------------------------------------------------------
# 20-task offline mock benchmark
# ---------------------------------------------------------------------------


def test_offline_mock_benchmark_summary() -> None:
    assert len(BENCHMARK_TASKS) == 20
    assert len({task.task_id for task in BENCHMARK_TASKS}) == 20
    assert all(
        len(task.mock_script.encode("utf-8")) <= MAX_SOURCE_BYTES for task in BENCHMARK_TASKS
    )

    report = run_offline_mock_benchmark()
    assert report["mode"] == "offline_mock"
    assert report["task_count"] == 20
    assert len(report["tasks"]) == 20
    assert report["syntax_pass_rate"] == 1.0
    assert report["exec_pass_rate"] == 1.0
    assert report["syntax_gate_met"] is True
    assert report["shadow_side_effects"] == 0
    assert report["fuel_max"] <= MAX_STATEMENT_STEPS
    assert report["write_calls_max"] <= MAX_WRITE_CALLS
    assert report["read_calls_max"] <= MAX_READ_CALLS
    assert report["fuel_p50"] is not None
    assert report["fuel_p95"] is not None
    assert report["fuel_p50"] <= report["fuel_p95"] <= report["fuel_max"]
    assert report["failure_breakdown"] == {}
    assert report["latency_ms"]["count"] == 20

    tasks = report["tasks"]
    assert all(task["status"] == "ok" for task in tasks)
    assert all(task["syntax_valid"] and task["exec_ok"] for task in tasks)
    assert all(task["shadow_side_effects"] == 0 for task in tasks)
    assert all(task["write_calls"] <= MAX_WRITE_CALLS for task in tasks)
    assert all(task["read_calls"] <= MAX_READ_CALLS for task in tasks)
    assert all(task["fuel"] == task["statement_steps"] + task["tool_calls"] for task in tasks)
    assert all(task["done_summary"] for task in tasks)

    categories = {task["category"] for task in tasks}
    assert {
        "calculator",
        "browser",
        "vscode",
        "notepad",
        "high_risk",
        "settings",
        "explorer",
        "media",
    } <= categories

    methods_by_task = {task["task_id"]: task["planned_methods"] for task in tasks}
    assert any("wait_until_control" in methods for methods in methods_by_task.values())
    assert any("wait_until_change" in methods for methods in methods_by_task.values())
    assert methods_by_task["browser_scroll"].count("scroll") == 3
    assert methods_by_task["loop_toggle_checkboxes"].count("uia_invoke") == 3
    assert methods_by_task["retry_missing_control"].count("list_controls") == 3

    send = next(task for task in tasks if task["task_id"] == "high_risk_send_preview")
    assert send["done_status"] == "needs_human"
    assert "uia_invoke" in send["planned_methods"]
    delete = next(task for task in tasks if task["task_id"] == "high_risk_delete_preview")
    assert delete["done_status"] == "needs_human"
    assert "uia_invoke" not in delete["planned_methods"]

    benefit = report["wait_until_control_benefit"]
    assert benefit["wait_tool_calls"] >= 5
    assert benefit["simulated_polls"] > benefit["wait_tool_calls"]
    assert benefit["tool_calls_saved"] == benefit["simulated_polls"] - benefit["wait_tool_calls"]
    assert benefit["fuel_saved"] == benefit["tool_calls_saved"]


def test_retry_task_planned_invocations_show_recovery() -> None:
    task = next(task for task in BENCHMARK_TASKS if task.task_id == "retry_missing_control")
    toolbox = ShadowToolbox(scenario=task.scenario)
    run = run_ptc_script(task.mock_script, toolbox=toolbox)
    assert run.status == "ok"
    list_calls = [
        action for action in toolbox.planned_invocations if action["method"] == "list_controls"
    ]
    assert [call["ok"] for call in list_calls] == [False, False, True]
    assert list_calls[0]["code"] == "control_not_found"
    assert run.done_payload == {"status": "ok", "summary": "search box ready: settings_search"}


def test_cli_offline_mock_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["--offline-mock"])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    report = json.loads(captured.out)
    assert report["syntax_pass_rate"] == 1.0
    assert report["exec_pass_rate"] == 1.0
    assert report["shadow_side_effects"] == 0
    assert report["task_count"] == 20
    assert report["fuel_max"] <= MAX_STATEMENT_STEPS
    assert report["write_calls_max"] <= MAX_WRITE_CALLS


# ---------------------------------------------------------------------------
# Live mode (offline via httpx.MockTransport)
# ---------------------------------------------------------------------------


def _make_settings(
    *,
    base_url: str = "https://gateway.local/v1/",
    api_key: str | None = FAKE_SECRET,
) -> LingPawSettings:
    return LingPawSettings(
        _env_file=None,  # type: ignore[call-arg]
        llm_base_url=base_url,
        llm_api_key=SecretStr(api_key) if api_key is not None else None,
        fast_model="deepseek-v4.1-flash",
    )


def test_extract_ptc_script_variants() -> None:
    assert extract_ptc_script("ctx.done()") == "ctx.done()"
    assert extract_ptc_script("```python\nctx.done()\n```") == "ctx.done()"
    assert extract_ptc_script("```\nctx.done()\n```") == "ctx.done()"
    assert (
        extract_ptc_script("Here is the script:\n```python\nctx.done()\n```\nThanks")
        == "ctx.done()"
    )


async def test_live_benchmark_with_mock_transport() -> None:
    payloads: list[dict[str, Any]] = []
    call_index = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_index
        call_index += 1
        assert request.headers["Authorization"] == f"Bearer {FAKE_SECRET}"
        payload = json.loads(request.content.decode("utf-8"))
        payloads.append(payload)
        if call_index == 1:
            return httpx.Response(500, text=f"upstream exploded Bearer {FAKE_SECRET}")
        if call_index == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"role": "assistant", "content": "```python\nimport os\n```"}}
                    ]
                },
            )
        content = (
            '```python\nctx.done("live ok", "ok")\n```'
            if call_index % 2 == 0
            else 'ctx.done("live ok", "ok")'
        )
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": content}}]}
        )

    report = await run_live_benchmark(_make_settings(), transport=httpx.MockTransport(handler))
    assert len(payloads) == 20
    assert all(payload["model"] == "deepseek-v4.1-flash" for payload in payloads)
    assert all(payload["reasoning_effort"] == "none" for payload in payloads)
    assert all(payload["temperature"] == 0 for payload in payloads)
    assert all(payload["messages"][0]["role"] == "system" for payload in payloads)
    assert BENCHMARK_TASKS[0].instruction in payloads[0]["messages"][1]["content"]

    assert report["mode"] == "live"
    assert report["model"] == "deepseek-v4.1-flash"
    assert report["task_count"] == 20
    tasks = report["tasks"]
    assert tasks[0]["status"] == "http_error"
    assert tasks[0]["error_code"] == "http_500"
    assert tasks[1]["status"] == "validation_error"
    assert tasks[1]["error_code"] == "forbidden_node"
    assert all(task["status"] == "ok" for task in tasks[2:])
    assert all(task["done_summary"] == "live ok" for task in tasks[2:])
    assert report["syntax_valid_count"] == 18
    assert report["syntax_pass_rate"] == 0.9
    assert report["exec_ok_count"] == 18
    assert report["exec_pass_rate"] == 0.9
    assert report["syntax_gate_met"] is True
    assert report["fuel_max"] == 2
    assert report["write_calls_max"] == 0
    assert report["shadow_side_effects"] == 0
    assert report["latency_ms"]["count"] == 20
    assert report["latency_p50_ms"] is not None
    assert report["latency_p95_ms"] is not None
    assert report["failure_breakdown"] == {"http_500": 1, "forbidden_node": 1}
    assert FAKE_SECRET not in json.dumps(report)


def test_cli_live_fails_cleanly_without_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    missing = _make_settings(base_url="", api_key=None)
    rc = main(["--live"], settings=missing)
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "LLM_BASE_URL" in captured.err
    assert "LLM_API_KEY" in captured.err


def test_cli_live_prints_redacted_json(capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"Unauthorized Bearer {FAKE_SECRET}")

    rc = main(["--live"], settings=_make_settings(), transport=httpx.MockTransport(handler))
    assert rc == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report["mode"] == "live"
    assert report["syntax_pass_rate"] == 0.0
    assert report["exec_pass_rate"] == 0.0
    assert report["failure_breakdown"] == {"http_401": 20}
    assert FAKE_SECRET not in out


def test_module_source_uses_no_dynamic_execution_primitives() -> None:
    module_path = Path(str(ptc.__file__))
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    banned_names = {"eval", "exec", "compile", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                assert func.id not in banned_names
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                assert not (func.value.id == "builtins" and func.attr in banned_names)
        if isinstance(node, ast.Import):
            assert all(alias.name != "builtins" for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert node.module != "builtins"

    # Value-method dispatch must NEVER call getattr/setattr/delattr.
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_call_value_method":
            for inner in ast.walk(node):
                if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name):
                    assert inner.func.id not in {"getattr", "setattr", "delattr"}
