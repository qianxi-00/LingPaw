"""Offline safety and execution gates for the restricted tool interpreter."""

from __future__ import annotations

import ast
import asyncio
import json
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import pytest
from pydantic import ValidationError

from lingpaw.core.ptc import (
    FatalPolicyError,
    PTCQuotaConfig,
    PTCStaticValidator,
    RestrictedPTCRunner,
    StopAbortedError,
    ToolDescriptor,
    ToolResult,
    sanitize_tool_return,
)
from lingpaw.runtime.five_unit_runtime import VisualPerceptionPool
from lingpaw.safety.action_executor import ExecutionRecord, SingleConsumerActionExecutor
from lingpaw.safety.models import (
    ActionEnvelope,
    ActionKind,
    MatchPhase,
    SemanticAction,
    SingleMatchGrantManager,
    StateSnapshot,
    TargetSignature,
    VerifyStatus,
)
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import IdempotentTouchGuard, MockEmulatorDriver


@pytest.mark.parametrize(
    "source",
    [
        "import os",
        "from sys import path",
        "def work(): pass",
        "class Thing: pass",
        "try:\n    run()\nexcept: pass",
        "while True: break",
        "with obj: pass",
        "raise error",
        "del value",
        "global name",
        "lambda: 1",
        "[num for num in items]",
        "{num for num in items}",
        "{num: num for num in items}",
        "(num for num in items)",
        "await action()",
        "yield 1",
        "val = 2 ** 3",
        "val = 1 << 2",
        "val **= 2",
        "val <<= 2",
        "_private = 1",
        "ctx._hidden()",
        "ctx.read(_key=1)",
        "ctx.read(**opts)",
        "ctx.read(*args)",
        "ctx.read(name=1, name=2)",
        "value = ctx",
        "value = ctx.read",
        "ctx.read().attr",
        "other.read()",
        "ctx.inner.read()",
        "ctx.read()()",
        "d.pop('a')",
        "d.setdefault('a', 1)",
        "d.update({'a': 1})",
        "s.format('x')",
        "lst.append(1)",
        "x.__class__()",
        "fn = s.lower",
        "fn = d.get",
        "d.get(key='a')",
        "s.strip(chars=' ')",
        "str.lower('A')",
        "str = 1",
        "alias = str",
        "open('path')",
        "getattr(ctx, 'read')",
        "ctx = 1",
        "len = 1",
        "alias = max",
        "obj[0] = 5",
        "one = two = 1",
        "one, (two, num) = val",
        "break",
        "continue",
        "for idx in []:\n    break\nelse:\n    ctx.done('no')",
        "f'{data.attr}'",
        "f'{x.__class__}'",
        "f'{d.pop(\"a\")}'",
        "f'{num:{width}}'",
        "f'{num:{obj.width}}'",
        "f'{num:999999999}'",
        "f'{\"a\":999999}'",
        "f'{num:.2f}'",
        "f'{num!r}'",
        "f'{num!s}'",
        "f'{num!a}'",
        "1e999",
        "1j",
        "{**opts}",
        "val = (",
        "ctx.read()\x00",
        "if True: pass",
    ],
)
def test_preflight_rejects_unsafe_syntax_even_in_dead_code(source: str) -> None:
    with pytest.raises(FatalPolicyError):
        PTCStaticValidator().validate(source)


def test_utf8_byte_limit_precedes_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    validator = PTCStaticValidator()
    validator.validate("#" * 8192)
    monkeypatch.setattr(ast, "parse", lambda *_args, **_kwargs: pytest.fail("oversized text"))
    with pytest.raises(FatalPolicyError, match="source_too_large"):
        validator.validate("#" + "字" * 2731)


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("1\n" * 150, "node_limit"),
        ("-" * 16 + "1", "depth_limit"),
        (
            "".join("    " * i + "if True:\n" for i in range(8)) + "    " * 8 + "x = 1",
            "depth_limit",
        ),
        (repr("a" * 4097), "literal_limit"),
        (repr(b"a" * 4097), "literal_limit"),
        ("1000000001", "integer_limit"),
    ],
)
def test_default_static_limits(source: str, code: str) -> None:
    with pytest.raises(FatalPolicyError, match=code):
        PTCStaticValidator().validate(source)


@pytest.mark.parametrize(
    ("name", "limit"),
    [
        ("max_loop_iterations", 16),
        ("max_read_calls", 24),
        ("max_write_calls", 12),
        ("max_source_bytes", 8192),
        ("max_ast_nodes", 300),
        ("max_ast_depth", 8),
        ("max_expr_depth", 16),
        ("max_literal_len", 4096),
        ("max_wall_time_s", 8.0),
    ],
)
def test_quota_overrides_can_only_tighten_limits(name: str, limit: int | float) -> None:
    PTCQuotaConfig.model_validate({name: limit})
    PTCQuotaConfig.model_validate({name: limit - 1})
    with pytest.raises(ValidationError):
        PTCQuotaConfig.model_validate({name: limit + 1})


def test_container_literal_and_inclusive_thresholds() -> None:
    validator = PTCStaticValidator(PTCQuotaConfig(max_literal_len=2))
    validator.validate("items = [1, 2]\npair = ('ab', 1)\nopts = {'ab': 1, 'cd': 2}")
    for text in ("[1,2,3]", "(1,2,3)", "{'a': 1, 'b': 2, 'c': 3}"):
        with pytest.raises(FatalPolicyError):
            validator.validate(text)
    PTCStaticValidator().validate("-" * 15 + "1\n" + repr("a" * 4096))
    nested_7 = "".join("    " * i + "if True:\n" for i in range(7)) + "    " * 7 + "x = 1"
    PTCStaticValidator().validate(nested_7)


def test_entire_script_checked_before_first_dispatch() -> None:
    called: list[str] = []
    runner = RestrictedPTCRunner({"probe": ToolDescriptor("probe", called.append, "read_only")})
    result = runner.run("ctx.probe('first')\nif False: ctx.unknown()")
    assert result.aborted_reason == "unknown_tool"
    assert not called and result.fuel_used == 0


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("part='a'\nfor idx in range(16):\n    part += part", "string_limit"),
        ("part=[1]\nfor idx in range(16):\n    part += part", "sequence_limit"),
        ("'a' + 'b' * 4096", "string_limit"),
        ("(1,) * 1000000000", "sequence_limit"),
        ("1000000000 * 's'", "string_limit"),
        ("-1000000000 - 1", "integer_limit"),
        ("value = 50000\nvalue *= value", "integer_limit"),
        ("round(10, -1000000000)", "precision_limit"),
        ("1e300 * 1e300", "nonfinite_float"),
        ("'%999999999s' % 'a'", "invalid_sequence_operation"),
        ("count = 17\nfor idx in range(count): break", "loop_limit"),
        ("for idx in [1] * 17: break", "loop_limit"),
        ("for idx in 'ab': break", "loop_limit"),
        ("for idx in range(1,3): break", "invalid_range"),
        ("val = [0] * 4096\nlarge = [val] * 4096", "value_complexity"),
        ("1 / 0", "invalid_operation"),
        ("ctx.sleep_ms(49)", "sleep_bounds"),
        ("ctx.sleep_ms(2501)", "sleep_bounds"),
        ("ctx.sleep_ms(True)", "sleep_bounds"),
        ("text='a'*4096\nctx.done(f'{text}!')", "string_limit"),
    ],
)
def test_runtime_bounds_terminate_before_next_statement(source: str, reason: str) -> None:
    report = RestrictedPTCRunner().run(source + "\nctx.done('unreachable')")
    assert not report.ok and report.aborted_reason == reason
    assert not report.done_summary and json.loads(report.compact_receipt)["code"] == reason


def test_valid_control_flow_and_all_pure_builtins() -> None:
    report = RestrictedPTCRunner().run("""
values = [2, 4, 6, 8]
total = 0
for index, value in enumerate(values):
    if index == 0: continue
    if index > 2: break
    total += value
small, big = min(values), max(values)
size = len(range(16))
number = round(abs(-3.125), 2)
flags = {"one": any([False, True]), "all": all([True, True])}
if flags["one"] and flags["all"] and small < big < total:
    ctx.done(f"{total}:{size}:{number}:{1}")
ctx.done("not reached")
""")
    assert report.ok and report.done_summary == "10:16:3.12:1"
    assert report.tool_trace == ("done",)


def test_calibrated_ergonomics_methods_str_fstring_and_expr_depth() -> None:
    runner = RestrictedPTCRunner(
        {
            "read": ToolDescriptor(
                "read",
                lambda: ToolResult(
                    ok=True,
                    code="OK_200",
                    data={"items": [{"name": "  Hello_World!  "}]},
                ),
                "read_only",
            )
        }
    )
    report = runner.run("""
r = ctx.read()
items = r.get("data", {}).get("items", [])
item = items[0]
if item.get("name", "").lower().strip() == "hello_world!":
    upper = item.get("name", "").strip().upper()
    trimmed = "---abc---".strip("-")
    ok_prefix = upper.startswith("HELLO")
    ok_suffix = upper.endswith("!")
    fallback = r.get("missing", "fb")
    none_val = r.get("missing")
    s_vals = f"{str(42)}:{str(True)}:{str(None)}:{str(1.5)}:{str('ok')}"
    ctx.done(
        f"{r['code']}|{len(items)}|{item.get('name', '').lower().strip()}|"
        f"{trimmed}|{ok_prefix}|{ok_suffix}|{fallback}|{none_val}|{s_vals}"
    )
""")
    assert report.ok
    assert report.done_summary == (
        "OK_200|1|hello_world!|abc|True|True|fb|None|42:True:None:1.5:ok"
    )

    # Expression depths 9..16 succeed inside nested control flow
    deep_expr = (
        "if True:\n    if True:\n        x = "
        + " + ".join(["1"] * 12)
        + "\n        ctx.done(f'{x}')"
    )
    deep_report = RestrictedPTCRunner().run(deep_expr)
    assert deep_report.ok and deep_report.done_summary == "12"


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("x = str([1, 2, 3])", "invalid_str"),
        ("x = str({'a': 1})", "invalid_str"),
        ("x = str((1, 2))", "invalid_str"),
        ("x = str()", "invalid_str"),
        ("x = str(1, 2)", "invalid_str"),
        ("s = 'ß' * 3000\nx = s.upper()", "string_limit"),
        ("s = 'abc'\nx = s.lower(1)", "forbidden_call"),
        ("s = 'abc'\nx = s.strip(1)", "forbidden_call"),
        ("s = 'abc'\nx = s.startswith(1)", "forbidden_call"),
        ("s = 'abc'\nx = s.endswith(1)", "forbidden_call"),
        ("d = {'a': 1}\nx = d.get()", "forbidden_call"),
        ("d = {'a': 1}\nx = d.get('a', 1, 2)", "forbidden_call"),
        ("d = {'a': 1}\nx = d.get([1])", "forbidden_call"),
        ("n = 42\nx = n.lower()", "forbidden_call"),
        ("s = 'abc'\nx = s.get('a')", "forbidden_call"),
        ("xs = [1, 2]\nx = f'{xs}'", "unsafe_fstring"),
        ("d = {'a': 1}\nx = f'{d}'", "unsafe_fstring"),
    ],
)
def test_calibrated_ergonomics_security_bounds_remain_blocked(source: str, reason: str) -> None:
    report = RestrictedPTCRunner().run(source + "\nctx.done('unreachable')")
    assert not report.ok and report.aborted_reason == reason
    assert not report.done_summary


def test_core_ptc_has_no_dynamic_exec_or_getattr_dispatch() -> None:
    from pathlib import Path

    import lingpaw.core.ptc.ast_validator as validator_mod
    import lingpaw.core.ptc.interpreter as interp_mod

    banned = {"eval", "exec", "compile", "__import__", "getattr", "setattr", "delattr"}
    for mod in (validator_mod, interp_mod):
        tree = ast.parse(Path(str(mod.__file__)).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in banned


def test_statement_and_tool_fuel_are_distinct_and_reset_per_run() -> None:
    runner = RestrictedPTCRunner(quota=PTCQuotaConfig(max_statement_steps=3))
    for _ in range(2):
        report = runner.run("total = 1\nctx.done('ok')")
        assert report.ok and report.fuel_used == 3 and report.statements_executed == 2
    report = runner.run("total = 1\ntotal += 1\nctx.done('over')")
    assert report.aborted_reason == "fuel_exhausted" and report.statements_executed == 3
    assert not report.tool_trace


@pytest.mark.parametrize(
    "value",
    [
        object(),
        ValueError(),
        lambda: None,
        {1: 0},
        10**9 + 1,
        -(10**9 + 1),
        float("nan"),
        float("inf"),
        "a" * 4097,
        [0] * 257,
        tuple(range(257)),
        {str(num): num for num in range(129)},
        {"nested": (1, [object()])},
        {"x" * 4097: True},
        ToolResult(ok=True),
    ],
)
def test_sanitizer_rejects_unsafe_values(value: object) -> None:
    with pytest.raises(FatalPolicyError):
        sanitize_tool_return(value)


def test_sanitizer_enforces_exact_types_depth_and_defensive_copies() -> None:
    class Impostor(list[Any]):
        pass

    cycle: list[Any] = []
    cycle.append(cycle)
    for value in (cycle, Impostor()):
        with pytest.raises(FatalPolicyError):
            sanitize_tool_return(value)
    payload = {"safe": ([None, True, 10**9, -1.25, "文" * 4096],)}
    copied = sanitize_tool_return(payload)
    assert copied == payload and copied["safe"][0] is not payload["safe"][0]


def test_business_failure_can_recover_but_bad_host_objects_cannot() -> None:
    missing = ToolResult(ok=False, code="missing", candidates=("next",))
    runner = RestrictedPTCRunner(
        {
            "lookup": ToolDescriptor("lookup", lambda: missing, "read_only"),
            "bad": ToolDescriptor("bad", lambda: ToolResult(ok=True, data=object()), "read_only"),
        }
    )
    report = runner.run("""
result = ctx.lookup()
if not result["ok"]:
    ctx.done(result["candidates"][0])
ctx.bad()
""")
    assert report.ok and report.read_calls == 1 and report.done_summary == "next"
    report = runner.run("ctx.bad()\nctx.done('unsafe')")
    assert not report.ok and report.aborted_reason == "unsanitized_value"
    assert not report.done_summary


def test_shadow_mode_branches_on_sanitized_reads_without_real_writes() -> None:
    def forbidden(*_args: Any) -> Any:
        pytest.fail("shadow call reached a host hook")

    runner = RestrictedPTCRunner(
        {
            "pointer_click": ToolDescriptor(
                "pointer_click", forbidden, "idempotent_nav", forbidden
            ),
            "read": ToolDescriptor("read", lambda: ToolResult(ok=True, data=[42]), "read_only"),
            "bad": ToolDescriptor("bad", object, "read_only"),
            "save": ToolDescriptor("save", forbidden, "side_effect_mutating"),
        },
        shadow_mode=True,
        pre_dispatch_guard=lambda tool, *_: tool.effect_class == "read_only",
        confirm_callback=forbidden,
        physical_lease_factory=forbidden,
    )
    report = runner.run("""
result = ctx.read()
if result["data"][0] == 42:
    ctx.pointer_click(1)
    ctx.save()
    ctx.sleep_ms(2500)
    ctx.done("ok")
""")
    assert report.shadow_mode and report.ok and report.elapsed_ms < 1000
    assert report.tool_trace == ("read", "pointer_click", "save", "sleep_ms", "done")
    assert report.done_summary == "ok" and report.write_calls == 2 and report.read_calls == 1
    assert runner.run("ctx.bad()").aborted_reason == "unsanitized_value"
    reads = runner.run("ctx.read()\n" * 25)
    writes = runner.run("ctx.pointer_click()\n" * 13)
    assert reads.aborted_reason == "read_quota" and reads.read_calls == 24
    assert writes.aborted_reason == "write_quota" and writes.write_calls == 12


def test_guard_confirmation_and_lease_are_fail_closed_and_in_order() -> None:
    events: list[str] = []

    @contextmanager
    def lease() -> Iterator[None]:
        events.append("acquire")
        try:
            yield
        finally:
            events.append("release")

    def authorize(reason: str) -> bool:
        events.append(reason)
        return True

    tools = {
        "pointer_click": ToolDescriptor(
            "pointer_click",
            events.append,
            "side_effect_mutating",
            lambda target: "confirm:" + target,
        )
    }
    script = "ctx.pointer_click('target')"
    options: dict[str, Any] = {}
    for missing, update in [
        ("confirmation_denied", {"confirm_callback": lambda reason: False}),
        ("confirmation_denied", {"confirm_callback": authorize}),
        ("guard_required", {"pre_dispatch_guard": lambda *_args: False}),
        ("dispatch_denied", {"pre_dispatch_guard": lambda *_args: authorize("guard")}),
        ("lease_required", {"physical_lease_factory": lease}),
    ]:
        assert RestrictedPTCRunner(tools, **options).run(script).aborted_reason == missing
        assert "target" not in events
        options.update(update)
    events.clear()
    assert RestrictedPTCRunner(tools, **options).run(script).ok
    assert events == ["confirm:target", "guard", "acquire", "target", "release"]


def test_mutating_tool_needs_confirmation_even_without_matcher() -> None:
    runner = RestrictedPTCRunner(
        {
            "save": ToolDescriptor(
                "save", lambda: pytest.fail("unconfirmed"), "side_effect_mutating"
            )
        },
        pre_dispatch_guard=lambda *_args: True,
    )
    assert runner.run("ctx.save()").aborted_reason == "confirmation_denied"


def test_stop_followed_by_reset_never_reauthorizes_in_flight_dispatch() -> None:
    stop = StopSignal()

    def guard(*_args: Any) -> bool:
        stop.trigger_stop("handoff")
        stop.reset_for_new_session()
        return True

    runner = RestrictedPTCRunner(
        {"write": ToolDescriptor("write", lambda: pytest.fail("stale write"), "idempotent_nav")},
        stop_signal=stop,
        pre_dispatch_guard=guard,
    )
    with pytest.raises(StopAbortedError, match="session_changed"):
        runner.run("ctx.write()")
    assert runner.last_report is not None and runner.last_report.aborted_reason == "stopped"


@pytest.mark.parametrize("blocking_tool", [False, True])
async def test_preempts_worker_in_under_20ms(
    monkeypatch: pytest.MonkeyPatch, blocking_tool: bool
) -> None:
    signal = StopSignal()
    entered = threading.Event()
    pending: Future[None] = Future()
    real_wait = signal.event.wait

    def wait(timeout: float | None = None) -> bool:
        assert threading.current_thread().name == "lingpaw-ptc-worker"
        entered.set()
        return real_wait(timeout)

    monkeypatch.setattr(signal.event, "wait", wait)
    runner = RestrictedPTCRunner(
        {"read": ToolDescriptor("read", lambda: pending, "read_only")}, stop_signal=signal
    )
    script = "ctx.read()" if blocking_tool else "ctx.sleep_ms(2500)"
    running = asyncio.create_task(runner.run_async(script + "\nctx.done('late')"))
    assert await asyncio.to_thread(entered.wait, 2.0)
    started = time.perf_counter()
    signal.trigger_stop("takeover")
    with pytest.raises(StopAbortedError, match="stop_requested") as stopped:
        await running
    assert time.perf_counter() - started < 0.020
    assert stopped.value.report is runner.last_report and runner.last_report is not None
    assert not runner.last_report.ok and runner.last_report.aborted_reason == "stopped"
    assert not blocking_tool or pending.cancelled()
    assert not issubclass(StopAbortedError, Exception)


def test_deadline_and_receipts() -> None:
    report = RestrictedPTCRunner(quota=PTCQuotaConfig(max_wall_time_s=0.03)).run(
        "ctx.sleep_ms(2500)"
    )
    assert report.aborted_reason == "deadline_exceeded" and report.elapsed_ms < 1000
    summary = RestrictedPTCRunner().run("ctx.done('界' * 4096)")
    assert len(summary.done_summary) == 4096 and len(summary.compact_receipt.encode()) <= 80
    assert json.loads(summary.compact_receipt)["ok"]


async def test_stop_releases_physical_lease_and_cancels_pending_action() -> None:
    entered = threading.Event()
    released = threading.Event()
    pending: Future[None] = Future()
    stop = StopSignal()

    @contextmanager
    def lease() -> Iterator[None]:
        try:
            yield
        finally:
            released.set()

    def submit() -> Future[None]:
        entered.set()
        return pending

    runner = RestrictedPTCRunner(
        {
            "pointer_click": ToolDescriptor(
                "pointer_click", submit, "idempotent_nav", cancel_hook=pending.cancel
            )
        },
        stop_signal=stop,
        pre_dispatch_guard=lambda *_args: True,
        physical_lease_factory=lease,
    )
    running = asyncio.create_task(runner.run_async("ctx.pointer_click()"))
    assert await asyncio.to_thread(entered.wait, 2.0)
    stop.trigger_stop("takeover")
    with pytest.raises(StopAbortedError):
        await running
    assert released.is_set() and pending.cancelled()


async def test_write_deadline_keeps_lease_until_real_executor_finishes_cleanup() -> None:
    entered, proceed = threading.Event(), threading.Event()
    stop = StopSignal()
    grants = SingleMatchGrantManager()
    target = TargetSignature("button")
    snapshot = StateSnapshot(1, 1, MatchPhase.LOBBY, time.monotonic(), {target.label: target})
    perception = VisualPerceptionPool(lambda *_: snapshot, initial_snapshot=snapshot)
    action = ActionEnvelope(
        action_id="delayed-tap",
        action=SemanticAction(ActionKind.TAP, "tap", 10, 20),
        expected_session=stop.session_counter,
        frame_id=1,
        state_revision=1,
        expected_phase=snapshot.phase,
        expires_at_monotonic=time.monotonic() + 10,
        target_identity=target,
        grant_id=grants.issue_grant().grant_id,
    )

    class SlowDriver(MockEmulatorDriver):
        def raw_touch_down(self, contact: int, x: int, y: int) -> int:
            entered.set()
            proceed.wait(2.0)
            return super().raw_touch_down(contact, x, y)

    driver = SlowDriver()
    guard = IdempotentTouchGuard(driver)
    executor = SingleConsumerActionExecutor(guard, stop, grants, perception)
    submitted: list[Future[ExecutionRecord]] = []
    lease_exits: list[float] = []

    def submit() -> Future[ExecutionRecord]:
        submitted.append(executor.submit(action))
        return submitted[0]

    @contextmanager
    def lease() -> Iterator[None]:
        try:
            yield
        finally:
            lease_exits.append(time.monotonic())

    runner = RestrictedPTCRunner(
        {"pointer_click": ToolDescriptor("pointer_click", submit, "idempotent_nav")},
        stop_signal=stop,
        pre_dispatch_guard=lambda *_: True,
        physical_lease_factory=lease,
        clock=lambda: 10.0 if entered.is_set() else 0.0,
    )
    executor.start()
    try:
        running = asyncio.create_task(runner.run_async("ctx.pointer_click()"))
        assert await asyncio.to_thread(entered.wait, 1.0)
        assert await asyncio.to_thread(stop.event.wait, 1.0)
        assert stop.last_reason == "ptc_tool_timeout" and not lease_exits
        proceed.set()
        report = await asyncio.wait_for(running, 1.0)
        assert report.aborted_reason == "deadline_exceeded"
        record = submitted[0].result(timeout=1.0)
        assert record.status == VerifyStatus.CANCELLED and record.cleanup_clean
        assert not guard.active_contacts and record.finished_at <= lease_exits[0]
        assert [event[1] for event in driver.events] == ["touch_down", "touch_up"]
        assert not any(
            stamp > lease_exits[0] for stamp, op, *_ in driver.events if op == "touch_down"
        )
    finally:
        proceed.set()
        executor.stop()
        perception.shutdown()


@pytest.mark.parametrize("abort", ["stop", "timeout", "cancel"])
@pytest.mark.parametrize("returns_future", [False, True])
async def test_running_read_is_cancelled_and_worker_reaped(
    abort: str, returns_future: bool
) -> None:
    entered, cancel, cleaned = threading.Event(), threading.Event(), threading.Event()
    signal = StopSignal()

    def read() -> None:
        entered.set()
        cancel.wait(2.0)
        cleaned.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        tool = ToolDescriptor(
            "read",
            (lambda: pool.submit(read)) if returns_future else read,
            "read_only",
            cancel_hook=cancel.set,
        )
        runner = RestrictedPTCRunner(
            {"read": tool},
            stop_signal=signal,
            clock=lambda: 10.0 if abort == "timeout" and entered.is_set() else 0.0,
        )
        running = asyncio.create_task(runner.run_async("ctx.read()\nctx.done('late')"))
        try:
            assert await asyncio.to_thread(entered.wait, 1.0)
            if abort == "timeout":
                assert (await running).aborted_reason == "deadline_exceeded"
            elif abort == "cancel":
                running.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await running
                assert signal.last_reason == "ptc_cancelled"
            else:
                signal.trigger_stop("takeover")
                with pytest.raises(StopAbortedError):
                    await running
            assert cancel.is_set() and cleaned.is_set()
            assert runner.last_report is not None and not runner.last_report.done_summary
            assert not any(
                worker.name in {"lingpaw-ptc-worker", "lingpaw-ptc-tool"}
                for worker in threading.enumerate()
            )
        finally:
            cancel.set()


async def test_stop_does_not_wait_for_diagnostic_counter_lock() -> None:
    entered = threading.Event()
    locked = threading.Event()
    release = threading.Event()
    stop = StopSignal()
    pending: Future[None] = Future()

    def read() -> Future[None]:
        entered.set()
        return pending

    def contend() -> None:
        with stop._counter_lock:
            stop.event.set()
            locked.set()
            release.wait(timeout=0.5)

    runner = RestrictedPTCRunner(
        {"read": ToolDescriptor("read", read, "read_only")},
        stop_signal=stop,
    )
    running = asyncio.create_task(runner.run_async("ctx.read()"))
    assert await asyncio.to_thread(entered.wait, 2.0)
    locker = threading.Thread(target=contend)
    started = time.perf_counter()
    locker.start()
    assert await asyncio.to_thread(locked.wait, 1.0)
    try:
        with pytest.raises(StopAbortedError):
            await running
        assert time.perf_counter() - started < 0.020
    finally:
        release.set()
        locker.join(timeout=1.0)


def test_confirmation_deadline_and_initial_stop_prevent_dispatch() -> None:
    pending: Future[bool] = Future()
    stop = StopSignal()
    runner = RestrictedPTCRunner(
        {
            "write": ToolDescriptor(
                "write", lambda: pytest.fail("must not dispatch"), "side_effect_mutating"
            )
        },
        stop_signal=stop,
        confirm_callback=lambda reason: pending,
        quota=PTCQuotaConfig(max_wall_time_s=0.03),
    )
    result = runner.run("ctx.write()")
    assert result.aborted_reason == "deadline_exceeded" and pending.cancelled()
    stop.trigger_stop("already_stopped")
    with pytest.raises(StopAbortedError):
        runner.run("ctx.write()")


def test_clock_is_checked_after_dispatch_and_on_each_expression() -> None:
    now = 1.0

    def read() -> None:
        nonlocal now
        now = 100.0

    runner = RestrictedPTCRunner(
        {"read": ToolDescriptor("read", read, "read_only")},
        clock=lambda: now,
    )
    report = runner.run("ctx.read()\nctx.done('too late')")
    assert report.aborted_reason == "deadline_exceeded" and not report.done_summary


def test_tool_exceptions_are_policy_failures_without_leaking_host_details() -> None:
    def fail() -> None:
        raise ValueError("private host data")

    runner = RestrictedPTCRunner({"read": ToolDescriptor("read", fail, "read_only")})
    report = runner.run("ctx.read()")
    assert report.aborted_reason == "tool_error"
    assert "private" not in report.compact_receipt
