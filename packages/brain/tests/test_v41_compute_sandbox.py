"""Hermetic tests for Phase 2 compute sandbox, AST policy, memory analyzers, and skill runtime."""

from __future__ import annotations

import asyncio
import ctypes
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from lingpaw.core.compute import (
    ALLOWED_COMPUTE_MODULES,
    DEFAULT_MAX_PROMPT_CHARS,
    MAX_COMPUTE_SOURCE_CHARS,
    SkillAnalyzerRuntime,
    WarmComputeSandbox,
    validate_compute_source,
)
from lingpaw.core.compute.sandbox import _build_minimal_worker_env
from lingpaw.core.compute.worker_proc import dispatch_request
from lingpaw.core.memory import (
    ExternalMemoryProxyAdapter,
    LocalLayeredMemoryBackend,
    MemoryBackend,
)
from lingpaw.core.memory.sanitizer import sanitize_python_analyzer_source
from lingpaw.safety.stop_signal import StopSignal


def _is_pid_alive(pid: int) -> bool:
    """Return True if *pid* still corresponds to a running OS process."""
    if sys.platform == "win32":
        process_query_limited = 0x1000
        still_active = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(process_query_limited, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return int(exit_code.value) == still_active
        finally:
            kernel32.CloseHandle(handle)
    import os

    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _wait_pid_dead(pid: int, timeout_s: float = 1.0) -> bool:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.01)
    return not _is_pid_alive(pid)


# ---------------------------------------------------------------------------
# 1. Static AST whitelist policy tests
# ---------------------------------------------------------------------------


def test_ast_policy_allows_rich_pure_algorithms_and_all_allowlisted_modules() -> None:
    imports = "\n".join(f"import {mod}" for mod in sorted(ALLOWED_COMPUTE_MODULES))
    source = f"""
{imports}
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from functools import lru_cache

class Priority(IntEnum):
    LOW = 1
    HIGH = 2

@dataclass(order=True)
class Candidate:
    score: int
    label: str = field(compare=False)

class Node:
    def __init__(self, value: int) -> None:
        self.value = value
    def __repr__(self) -> str:
        return f"Node({{self.value}})"
    def __str__(self) -> str:
        return str(self.value)
    def __len__(self) -> int:
        return 1
    def __lt__(self, other: "Node") -> bool:
        return self.value < other.value
    def __eq__(self, other: object) -> bool:
        return isinstance(other, Node) and self.value == other.value
    def __hash__(self) -> int:
        return hash(self.value)

@lru_cache(maxsize=64)
def fib(n: int) -> int:
    return n if n <= 1 else fib(n - 1) + fib(n - 2)

def analyze(scene: dict, history: list) -> dict:
    nums = [x for x in scene.get("values", []) if isinstance(x, int)]
    total = sum(map(lambda v: v * 2, nums))
    edge = 2 ** 1000
    mod_pow = pow(2, 100000, 997)
    return {{"total": total, "fib10": fib(10), "mod_pow": mod_pow, "ok": edge > 0}}
"""
    verdict = validate_compute_source(source)
    assert verdict.ok, verdict.violations
    assert verdict.violations == ()
    assert len(verdict.sha256) == 64


@pytest.mark.parametrize(
    ("bad_source", "expected_fragment"),
    [
        ("import os\nx = os.getcwd()", "forbidden_import"),
        ("import sys\nx = sys.version", "forbidden_import"),
        ("import subprocess\nsubprocess.run(['echo'])", "forbidden_import"),
        ("import socket\nsocket.socket()", "forbidden_import"),
        ("import pathlib\npathlib.Path('.')", "forbidden_import"),
        ("import io\nio.StringIO()", "forbidden_import"),
        ("import ctypes\nctypes.CDLL('x')", "forbidden_import"),
        ("import importlib\nimportlib.import_module('os')", "forbidden_import"),
        ("import builtins\nbuiltins.open('a')", "forbidden_import"),
        ("import pickle\npickle.loads(b'')", "forbidden_import"),
        ("import shutil\nshutil.rmtree('.')", "forbidden_import"),
        ("from . import foo", "forbidden_relative_import"),
        ("from math import *", "forbidden_star_import"),
        ("from dataclasses import sys", "forbidden_import_symbol"),
        ("import dataclasses\nx = dataclasses.sys", "forbidden_module_attribute"),
        ("from typing import get_type_hints", "forbidden_import_symbol"),
        ("open('secret.txt')", "forbidden"),
        ("f = open\nf('secret.txt')", "forbidden_name"),
        ("exec('1+1')", "forbidden"),
        ("eval('1+1')", "forbidden"),
        ("compile('1+1', '', 'eval')", "forbidden"),
        ("__import__('os')", "forbidden"),
        ("globals()", "forbidden"),
        ("locals()", "forbidden"),
        ("vars()", "forbidden"),
        ("getattr(object, '__subclasses__')", "forbidden"),
        ("setattr(object, 'x', 1)", "forbidden"),
        ("delattr(object, 'x')", "forbidden"),
        ("breakpoint()", "forbidden"),
        ("input('>')", "forbidden"),
        ("x = ().__class__.__base__.__subclasses__()", "forbidden_dunder"),
        ("x = object.__subclasses__()", "forbidden_dunder"),
        ("def f(): pass\nx = f.__globals__", "forbidden_dunder"),
        ("g = (i for i in range(1))\nx = g.gi_frame.f_builtins", "forbidden_attribute"),
        ("x = '{0.__class__.__subclasses__}'.format(1)", "forbidden_format_call"),
        ("fmt = '{0.__traceback__.tb_frame.f_back.f_globals}'\nfmt.format(1)", "forbidden_format"),
        ("str.format('{0.__class__.__mro__}', 1)", "forbidden_format_call"),
        ("('{0.' + '__class__}').format(1)", "forbidden_format_call"),
        ("'{0.gi_frame.f_builtins}'.format(1)", "forbidden_format_call"),
        ("'{0[key]}'.format({})", "forbidden_format_call"),
        ("fn = '{}'.format\nfn(1)", "forbidden_attribute"),
        ("x = '{}'.format_map({})", "forbidden_attribute"),
        (
            "import operator\noperator.methodcaller('format', 1)('{0.__class__}')",
            "forbidden_attribute_accessor",
        ),
        (
            "import operator\noperator.attrgetter('__class__.__subclasses__')(1)",
            "forbidden_attribute_accessor",
        ),
        (
            "import operator\noperator.methodcaller('__subclasses__')(object)",
            "forbidden_attribute_accessor",
        ),
        ("M = type('M', (type,), {})", "forbidden_type_creation"),
        ("type('C', (object,), {'__' + 'del' + '__': lambda s: None})", "forbidden_type_creation"),
        ("from dataclasses import make_dataclass", "forbidden_import_symbol"),
        (
            "import dataclasses\ndataclasses.make_dataclass('C', [('x', int)])",
            "forbidden_attribute",
        ),
        ("from typing import ForwardRef", "forbidden_import_symbol"),
        ("class Evil(metaclass=type):\n    pass", "forbidden_metaclass"),
        ("class Evil:\n    def __del__(self): pass", "forbidden_dunder"),
        ("x = 2 ** 1001", "exponent_too_large"),
        ("x = 2 ** (+5000)", "exponent_too_large"),
        ("x = 2\nx **= 2000", "exponent_too_large"),
        ("x = pow(2, 1001)", "exponent_too_large"),
        ("x = pow(2, 1001, None)", "exponent_too_large"),
        ("x = pow(2, exp=1001)", "exponent_too_large"),
        ("x = pow(2, 1001, mod=None)", "exponent_too_large"),
        ("x = 1 << 5000", "shift_too_large"),
        ("def broken(:\n pass", "syntax_error"),
        ("x = 1\x00", "NUL byte"),
        ("x = 1\n" + ("# " + "a" * 100 + "\n") * 250, "source_too_large"),
    ],
)
def test_ast_policy_blocks_escape_vectors_and_bombs(
    bad_source: str, expected_fragment: str
) -> None:
    verdict = validate_compute_source(bad_source)
    assert not verdict.ok
    joined = " | ".join(verdict.violations)
    assert expected_fragment in joined, f"expected {expected_fragment!r} in {joined!r}"


def test_ast_policy_source_cap_exact_boundary() -> None:
    at_limit = "x = 1\n" + "#" * (MAX_COMPUTE_SOURCE_CHARS - 6)
    assert len(at_limit) == MAX_COMPUTE_SOURCE_CHARS
    assert validate_compute_source(at_limit).ok

    over_limit = at_limit + "#"
    verdict = validate_compute_source(over_limit)
    assert not verdict.ok
    assert any("source_too_large" in v for v in verdict.violations)


# ---------------------------------------------------------------------------
# 2. Worker defense-in-depth & WarmComputeSandbox tests
# ---------------------------------------------------------------------------


def test_worker_defense_in_depth_runtime_guards() -> None:
    # Module proxy strips hidden module refs & runtime attrgetter rejects dunders.
    resp_proxy = dispatch_request(
        {
            "id": 1,
            "mode": "calc",
            "code": "import operator\nattr = '__class__'\nresult = operator.attrgetter(attr)(1)",
        }
    )
    assert not resp_proxy["ok"]
    assert "PermissionError" in resp_proxy["error"]

    # Dynamic exponent bomb via pow() is rejected at runtime too.
    resp_pow = dispatch_request(
        {
            "id": 2,
            "mode": "calc",
            "code": "n = 2000\nresult = pow(2, n)",
        }
    )
    assert not resp_pow["ok"]
    assert "exceeds sandbox limit" in resp_pow["error"]

    # Runtime methodcaller("format", ...) is blocked even with a dynamic method string.
    resp_mc_fmt = dispatch_request(
        {
            "id": 20,
            "mode": "calc",
            "code": (
                "import operator\n"
                "m = 'for' + 'mat'\n"
                "result = operator.methodcaller(m, 1)('{0}')\n"
            ),
        }
    )
    assert not resp_mc_fmt["ok"]
    assert "PermissionError" in resp_mc_fmt["error"]

    # Runtime 3-arg type() via alias & metaclass access via type(int) are both blocked.
    resp_type3 = dispatch_request(
        {
            "id": 21,
            "mode": "calc",
            "code": "t = type\nresult = t('C', (object,), {})",
        }
    )
    assert not resp_type3["ok"]
    assert "TypeError" in resp_type3["error"]

    resp_meta = dispatch_request(
        {
            "id": 22,
            "mode": "calc",
            "code": "result = type(int)",
        }
    )
    assert not resp_meta["ok"]
    assert "PermissionError" in resp_meta["error"]

    # 1-arg type(instance) and safe literal "{:.2f}".format(val) still work!
    resp_safe = dispatch_request(
        {
            "id": 23,
            "mode": "calc",
            "code": "result = [type(42) is int, '{:.2f}'.format(3.14159)]",
        }
    )
    assert resp_safe["ok"], resp_safe
    assert resp_safe["result"] == [True, "3.14"]

    # Oversized exception messages are truncated so IPC lines never exceed max_line_bytes.
    resp_huge_exc = dispatch_request(
        {
            "id": 24,
            "mode": "calc",
            "code": "raise ValueError('A' * 600_000)",
        }
    )
    assert not resp_huge_exc["ok"]
    assert len(resp_huge_exc["error"]) <= 1_000
    assert len(json.dumps(resp_huge_exc)) < 8_192

    # Oversized JSON result (>16KB) is rejected cleanly.
    resp_big = dispatch_request(
        {
            "id": 3,
            "mode": "calc",
            "code": "result = {'blob': 'a' * 20000}",
        }
    )
    assert not resp_big["ok"]
    assert "result_too_large" in resp_big["error"]

    # Minimal worker environment never leaks API key env vars.
    env = _build_minimal_worker_env()
    assert "PYTHONUTF8" in env
    for forbidden_key in ("OPENAI_API_KEY", "GH_TOKEN", "DASHSCOPE_API_KEY", "MAGPIE_API_KEY"):
        assert forbidden_key not in env


async def test_warm_sandbox_calc_and_hot_skill_speed() -> None:
    sandbox = WarmComputeSandbox()
    try:
        assert await sandbox.warmup()
        initial_pid = sandbox.worker_pid
        assert initial_pid is not None
        assert sandbox.spawn_count == 1

        # Calc mode: last expression + SCENE/HISTORY + bounded stdout
        calc_expr = await sandbox.run_calc(
            "print('hello sandbox')\nsum(SCENE['nums']) + len(HISTORY)",
            scene={"nums": [3, 5, 7]},
            history=["turn1", "turn2"],
        )
        assert calc_expr.ok, calc_expr.error
        assert calc_expr.result == 17
        assert "hello sandbox" in calc_expr.stdout

        # Calc mode: explicit result variable with dataclass + heapq + class dunders
        calc_rich = await sandbox.run_calc(
            """
from dataclasses import dataclass
import heapq

@dataclass(order=True)
class Move:
    score: int
    idx: int

heap = [Move(-v, i) for i, v in enumerate(SCENE["scores"])]
heapq.heapify(heap)
best = heapq.heappop(heap)
result = {"best_idx": best.idx, "best_score": -best.score}
""",
            scene={"scores": [10, 42, 7, 35]},
        )
        assert calc_rich.ok, calc_rich.error
        assert calc_rich.result == {"best_idx": 1, "best_score": 42}

        # Skill analyzer mode: warm compilation cache + <50ms hot IPC speed
        analyzer_code = """
import collections

def analyze(scene, history):
    counts = collections.Counter(scene.get("tokens", []))
    top = counts.most_common(2)
    return {"top": top, "history_len": len(history)}
"""
        # Prime the compiled module cache once.
        prime = await sandbox.run_skill_analyzer(
            analyzer_code,
            scene={"tokens": ["a", "b", "a", "c", "a"]},
            history=[{"step": 1}],
        )
        assert prime.ok, prime.error
        assert prime.result == {"top": [["a", 3], ["b", 1]], "history_len": 1}

        warm_latencies_ms: list[float] = []
        for idx in range(10):
            t0 = time.perf_counter()
            res = await sandbox.run_skill_analyzer(
                analyzer_code,
                scene={"tokens": ["x", "y", "x", str(idx)]},
                history=[{"step": idx}],
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert res.ok, res.error
            assert res.result["top"][0] == ["x", 2]
            warm_latencies_ms.append(elapsed_ms)

        assert sandbox.worker_pid == initial_pid
        assert sandbox.spawn_count == 1
        assert max(warm_latencies_ms) < 50.0, f"warm latencies too slow: {warm_latencies_ms}"

        # Concurrent callers must be cleanly serialized over the single warm worker.
        concurrent_results = await asyncio.gather(
            *(
                sandbox.run_calc(f"SCENE['n'] * {idx}", scene={"n": idx + 1})
                for idx in range(1, 6)
            )
        )
        assert [r.result for r in concurrent_results] == [idx * (idx + 1) for idx in range(1, 6)]

        # Huge exception payload must stay bounded over real IPC without killing the worker.
        huge_exc = await sandbox.run_calc("raise ValueError('A' * 600_000)")
        assert not huge_exc.ok
        assert not huge_exc.timed_out
        assert len(huge_exc.error) <= 1_000
        assert sandbox.worker_pid == initial_pid
        assert sandbox.spawn_count == 1
    finally:
        await sandbox.aclose()


async def test_sandbox_150ms_infinite_loop_timeout_kill_and_clean_recovery() -> None:
    sandbox = WarmComputeSandbox()
    try:
        assert await sandbox.warmup()
        first_pid = sandbox.worker_pid
        assert first_pid is not None

        t0 = time.perf_counter()
        res = await sandbox.run_skill_analyzer(
            "def analyze(scene, history):\n    while True:\n        pass\n",
            scene={},
            history=[],
            timeout_s=0.15,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert not res.ok
        assert res.timed_out
        assert elapsed_ms < 1000.0
        assert _wait_pid_dead(first_pid, timeout_s=1.0), f"orphan worker pid {first_pid} survived"

        # Next call must transparently respawn a fresh healthy worker.
        recovered = await sandbox.run_calc("6 * 7", timeout_s=1.5)
        assert recovered.ok, recovered.error
        assert recovered.result == 42
        assert sandbox.spawn_count == 2
        assert sandbox.worker_pid is not None
        assert sandbox.worker_pid != first_pid
    finally:
        await sandbox.aclose()


async def test_sandbox_stop_signal_kills_in_under_50ms_with_zero_orphans() -> None:
    stop_signal = StopSignal()
    sandbox = WarmComputeSandbox(stop_signal=stop_signal)
    try:
        assert await sandbox.warmup()
        worker_pid = sandbox.worker_pid
        assert worker_pid is not None

        stop_fired_at: list[float] = []

        def trigger_soon() -> None:
            time.sleep(0.06)
            stop_fired_at.append(time.perf_counter())
            stop_signal.trigger_stop("ctrl_f12_test")

        trigger_thread = threading.Thread(target=trigger_soon, daemon=True)
        trigger_thread.start()

        res = await sandbox.run_calc("while True:\n    pass\n", timeout_s=5.0)
        returned_at = time.perf_counter()
        trigger_thread.join(timeout=1.0)

        assert stop_fired_at, "stop thread did not run"
        kill_latency_ms = (returned_at - stop_fired_at[0]) * 1000.0

        assert not res.ok
        assert res.stopped
        assert kill_latency_ms < 50.0, f"StopSignal kill took {kill_latency_ms:.2f}ms (>= 50ms)"
        assert _wait_pid_dead(worker_pid, timeout_s=0.5), f"orphan pid {worker_pid} remained"
    finally:
        await sandbox.aclose()


# ---------------------------------------------------------------------------
# 3. Memory analyzer storage & security invariants
# ---------------------------------------------------------------------------


def test_memory_analyzer_storage_secret_redaction_and_soul_invariants(tmp_path: Path) -> None:
    secret = "super-secret-token-xyz-987654"
    root = tmp_path / "memory"
    store = LocalLayeredMemoryBackend(root, secrets=[secret])
    try:
        assert isinstance(store, MemoryBackend)
        original_soul = (root / "SOUL.md").read_text(encoding="utf-8")

        # Secret redaction in analyzer.py MUST preserve valid Python syntax
        code_with_secrets = f"""
# Contact note: {secret}
def analyze(scene, history, api_key=None):
    header = "Bearer mytoken99999"
    leaked = "sk-abcdefgh12345678"
    custom = "{secret}"
    return {{"has_key": api_key is not None, "h": header, "l": leaked, "c": custom}}
"""
        sanitized = sanitize_python_analyzer_source(code_with_secrets, secrets=[secret])
        assert secret not in sanitized
        assert "mytoken99999" not in sanitized
        assert "sk-abcdefgh12345678" not in sanitized
        assert "api_key=None" in sanitized  # parameter default untouched
        assert validate_compute_source(sanitized).ok

        save_res = store.save_skill_analyzer(
            "grid-solver",
            code_with_secrets,
            window_hints=["Grid Board", "Puzzle Client"],
            enabled=True,
            last_test_ok=True,
            notes="Initial grid evaluator",
        )
        assert save_res.ok, save_res.message

        rec = store.load_skill_analyzer("grid-solver")
        assert rec is not None
        assert secret not in rec.code
        assert "api_key=None" in rec.code
        assert rec.metadata.enabled is True
        assert rec.metadata.last_test_ok is True
        assert rec.metadata.window_hints == ("Grid Board", "Puzzle Client")
        assert rec.metadata.code_sha256 == save_res.message

        listed = store.list_skill_analyzers()
        assert len(listed) == 1
        assert listed[0].slug == "grid-solver"

        # Direct write_doc to analyzer.py / analyzer.json MUST be blocked so writes
        # cannot bypass the self-test gate (read_doc stays allowed).
        bad_write = store.write_doc(
            "skills/grid-solver/analyzer.py", "def analyze(s, h): return {}"
        )
        assert not bad_write.ok
        assert bad_write.code == "use_skill_analyzer_save"

        bad_meta_write = store.write_doc(
            "skills/grid-solver/analyzer.json",
            '{"enabled": true, "last_test_ok": true}',
        )
        assert not bad_meta_write.ok
        assert bad_meta_write.code == "use_skill_analyzer_save"

        # Untested analyzer cannot be activated via write_doc bypass.
        untested_py = store.write_doc(
            "skills/untested/analyzer.py", "def analyze(s, h): return {}"
        )
        assert untested_py.code == "use_skill_analyzer_save"
        assert (
            store.write_doc(
                "skills/untested/analyzer.json",
                '{"enabled": true, "last_test_ok": true}',
            ).code
            == "use_skill_analyzer_save"
        )
        assert store.load_skill_analyzer("untested") is None

        # read_doc on saved analyzer.py / analyzer.json remains allowed.
        assert store.read_doc("skills/grid-solver/analyzer.py").ok
        assert store.read_doc("skills/grid-solver/analyzer.json").ok

        # save_skill_analyzer itself still enforces AST whitelist.
        assert store.save_skill_analyzer("grid-solver", "import os\n").code == (
            "ast_policy_rejected"
        )

        # SOUL.md and Windows path defenses stay completely intact
        assert store.write_doc("SOUL.md", "overwrite").code == "soul_readonly"
        assert store.save_skill_analyzer("con", "def analyze(s, h): return {}").code == (
            "invalid_slug"
        )
        assert store.write_doc("skills/grid-solver/analyzer.py::$DATA", "x=1").code == (
            "invalid_path"
        )
        assert (root / "SOUL.md").read_text(encoding="utf-8") == original_soul
    finally:
        store.close()

    proxy = ExternalMemoryProxyAdapter(base_url="http://127.0.0.1:9999")
    assert isinstance(proxy, MemoryBackend)
    with pytest.raises(NotImplementedError):
        proxy.save_skill_analyzer("demo", "def analyze(s, h): return {}")
    with pytest.raises(NotImplementedError):
        proxy.load_skill_analyzer("demo")
    with pytest.raises(NotImplementedError):
        proxy.list_skill_analyzers()
    proxy.close()


# ---------------------------------------------------------------------------
# 4. SkillAnalyzerRuntime: verify gate, hot-reload, and degradation tracking
# ---------------------------------------------------------------------------


async def test_skill_runtime_save_and_verify_blocks_failing_and_hot_reloads(
    tmp_path: Path,
) -> None:
    root = tmp_path / "memory"
    store = LocalLayeredMemoryBackend(root)
    sandbox = WarmComputeSandbox()
    runtime = SkillAnalyzerRuntime(store, sandbox)
    try:
        # 1. Failing self-tests MUST block saving to disk.
        buggy_code = """
def analyze(scene, history):
    return {"best": sum(scene.get("nums", []))}
"""
        fail_save = await runtime.save_and_verify(
            "score-helper",
            buggy_code,
            [
                "assert analyze({'nums': [1, 2]}, [])['best'] == 3",
                "assert analyze({'nums': [2, 3]}, [])['best'] == 999",
            ],
            window_hints=["Score Window"],
            notes="Should not save",
        )
        assert not fail_save.ok
        assert not fail_save.saved
        assert fail_save.selftest is not None
        assert fail_save.selftest.passed == 1
        assert fail_save.selftest.failed == 1
        assert len(fail_save.selftest.failures) == 1
        assert fail_save.selftest.failures[0].traceback_lines
        assert store.load_skill_analyzer("score-helper") is None
        assert not (root / "skills" / "score-helper" / "analyzer.py").exists()

        # 2. Passing self-tests persist and run via pre_run.
        good_code = """
def analyze(scene, history):
    nums = scene.get("nums", [])
    return {"version": 1, "best": max(nums) if nums else 0, "turns": len(history)}
"""
        ok_save = await runtime.save_and_verify(
            "score-helper",
            good_code,
            """
def test_basic():
    res = analyze({"nums": [3, 9, 4]}, [{"t": 1}])
    assert res["best"] == 9
    assert res["turns"] == 1

def test_empty():
    res = analyze({"nums": []}, [])
    assert res["best"] == 0
""",
            window_hints=["Score Window"],
            notes="Verified evaluator v1",
        )
        assert ok_save.ok, ok_save.error
        assert ok_save.saved
        assert ok_save.selftest is not None
        assert ok_save.selftest.passed == 2
        assert ok_save.selftest.failed == 0

        res1 = await runtime.pre_run(
            {"nums": [2, 8, 5]},
            [{"t": 1}, {"t": 2}],
            window_title="My Score Window - Round 3",
            goal="pick highest value",
        )
        assert res1.matched
        assert res1.ok, res1.error
        assert not res1.degraded
        assert res1.slug == "score-helper"
        assert res1.data == {"version": 1, "best": 8, "turns": 2}
        assert res1.prompt_block.startswith("[LOCAL_SKILL_ANALYSIS slug=score-helper")
        assert len(res1.prompt_block) <= DEFAULT_MAX_PROMPT_CHARS

        # Unrelated window/goal should NOT match.
        unmatched = await runtime.pre_run(
            {"nums": [1]},
            [],
            window_title="Completely Different App",
            goal="read emails",
        )
        assert not unmatched.matched

        # 3. Manual disk edit hot-reloads immediately without re-registering.
        analyzer_path = root / "skills" / "score-helper" / "analyzer.py"
        analyzer_path.write_text(
            "def analyze(scene, history):\n"
            "    nums = scene.get('nums', [])\n"
            "    return {'version': 2, 'best': min(nums) if nums else -1}\n",
            encoding="utf-8",
        )
        res2 = await runtime.pre_run(
            {"nums": [2, 8, 5]},
            [],
            window_title="My Score Window - Round 4",
            goal="pick value",
        )
        assert res2.matched
        assert res2.ok, res2.error
        assert res2.data == {"version": 2, "best": 2}

        # 4. Unsafe manual disk edit is blocked by AST re-validation on load!
        analyzer_path.write_text(
            "import os\ndef analyze(scene, history):\n    return {'cwd': os.getcwd()}\n",
            encoding="utf-8",
        )
        blocked = await runtime.pre_run(
            {"nums": [1]},
            [],
            window_title="My Score Window",
            goal="pick value",
        )
        assert blocked.matched
        assert not blocked.ok
        assert any("forbidden_import" in v for v in blocked.violations)
    finally:
        await sandbox.aclose()
        store.close()


async def test_skill_runtime_marks_degraded_after_repeated_errors_and_recovers(
    tmp_path: Path,
) -> None:
    root = tmp_path / "memory"
    store = LocalLayeredMemoryBackend(root)
    sandbox = WarmComputeSandbox()
    runtime = SkillAnalyzerRuntime(store, sandbox, degrade_threshold=2)
    try:
        # Save an analyzer that passes on valid input but crashes when "items" is missing.
        fragile_code = """
def analyze(scene, history):
    return {"top": scene["items"][0]}
"""
        saved = await runtime.save_and_verify(
            "fragile-helper",
            fragile_code,
            ["assert analyze({'items': ['A']}, []) == {'top': 'A'}"],
            window_hints=["Board App"],
        )
        assert saved.ok

        # Error #1 -> error reported, not yet degraded.
        err1 = await runtime.pre_run({"items": []}, [], window_title="Board App")
        assert err1.matched
        assert not err1.ok
        assert not err1.degraded
        assert err1.consecutive_errors == 1
        assert "IndexError" in err1.error
        assert "status=error" in err1.prompt_block

        # Error #2 -> degraded=True and prompt block exposes self-healing hint.
        err2 = await runtime.pre_run({"items": []}, [], window_title="Board App")
        assert err2.matched
        assert not err2.ok
        assert err2.degraded
        assert err2.consecutive_errors == 2
        assert runtime.is_degraded("fragile-helper")
        assert "status=degraded" in err2.prompt_block
        assert "skill_analyzer_save" in err2.prompt_block

        # Call #3 while degraded short-circuits without running sandbox (0ms).
        err3 = await runtime.pre_run({"items": ["X"]}, [], window_title="Board App")
        assert err3.matched
        assert not err3.ok
        assert err3.degraded
        assert err3.duration_ms == 0.0

        # Self-healing via save_and_verify immediately clears degraded status!
        fixed_code = """
def analyze(scene, history):
    items = scene.get("items") or []
    return {"top": items[0] if items else None}
"""
        healed = await runtime.save_and_verify(
            "fragile-helper",
            fixed_code,
            [
                "assert analyze({'items': ['A']}, []) == {'top': 'A'}",
                "assert analyze({'items': []}, []) == {'top': None}",
            ],
            window_hints=["Board App"],
        )
        assert healed.ok, healed.error
        assert not runtime.is_degraded("fragile-helper")

        ok_after = await runtime.pre_run({"items": []}, [], window_title="Board App")
        assert ok_after.matched
        assert ok_after.ok
        assert not ok_after.degraded
        assert ok_after.data == {"top": None}

        # Verify large analyzer output is cleanly bounded to <= 1200 chars in prompt_block.
        verbose_code = """
def analyze(scene, history):
    return {"candidates": [f"item_{i:03d}" for i in range(250)]}
"""
        saved_big = await runtime.save_and_verify(
            "fragile-helper",
            verbose_code,
            ["assert len(analyze({}, [])['candidates']) == 250"],
            window_hints=["Board App"],
        )
        assert saved_big.ok
        big_res = await runtime.pre_run({}, [], window_title="Board App")
        assert big_res.ok
        assert len(big_res.prompt_block) <= DEFAULT_MAX_PROMPT_CHARS
        assert json.loads(json.dumps(big_res.data))["candidates"][0] == "item_000"
    finally:
        await sandbox.aclose()
        store.close()


@pytest.mark.asyncio
async def test_compute_sandbox_handles_utf8_cjk_under_isolated_mode() -> None:
    """Isolated python -I worker must round-trip UTF-8 CJK text cleanly on Windows locales."""
    sandbox = WarmComputeSandbox()
    try:
        await sandbox.warmup()
        res = await sandbox.run_calc(
            'labels = [b["label"] for b in SCENE.get("buttons", [])]\n'
            'result = {"matched": "确认" in labels, "note": "中文状态正常"}',
            scene={"buttons": [{"id": "B1", "label": "确认"}, {"id": "B2", "label": "取消"}]},
        )
        assert res.ok, res.error
        assert res.result == {"matched": True, "note": "中文状态正常"}
    finally:
        await sandbox.aclose()
