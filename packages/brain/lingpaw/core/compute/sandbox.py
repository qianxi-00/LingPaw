"""Persistent Win32JobObject-managed compute sandbox with <50ms StopSignal termination."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Final

from lingpaw.core.compute.ast_policy import compute_source_sha256, validate_compute_source
from lingpaw.core.runtime.win32_job import Win32JobObject
from lingpaw.safety.stop_signal import StopSignal

logger = logging.getLogger(__name__)

DEFAULT_CALC_TIMEOUT_S: Final[float] = 1.5
DEFAULT_SKILL_TIMEOUT_S: Final[float] = 0.15
DEFAULT_SELFTEST_TIMEOUT_S: Final[float] = 1.5
DEFAULT_STARTUP_TIMEOUT_S: Final[float] = 5.0
DEFAULT_MEMORY_LIMIT_BYTES: Final[int] = 256 * 1024 * 1024
DEFAULT_MAX_LINE_BYTES: Final[int] = 512 * 1024

_SAFE_ENV_KEYS: Final[tuple[str, ...]] = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "PATH",
)

if sys.platform == "win32":
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: Final[int] = 0x00002000
    _JOB_OBJECT_LIMIT_JOB_MEMORY: Final[int] = 0x00000200
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION: Final[int] = 9

    class _JobBasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JobExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobBasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL


def _apply_job_memory_limit(job: Win32JobObject, memory_limit_bytes: int) -> None:
    """Apply an optional JobMemoryLimit while preserving KILL_ON_JOB_CLOSE on Windows."""
    if sys.platform != "win32" or memory_limit_bytes <= 0:
        return
    handle = getattr(job, "_handle", None)
    if not isinstance(handle, int):
        return
    limits = _JobExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = (
        _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_JOB_MEMORY
    )
    limits.JobMemoryLimit = int(memory_limit_bytes)
    ok = _kernel32.SetInformationJobObject(
        handle,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
    )
    if not ok:
        logger.debug(
            "Could not apply JobMemoryLimit=%d; keeping KILL_ON_JOB_CLOSE",
            memory_limit_bytes,
        )


def _build_minimal_worker_env() -> dict[str, str]:
    """Build a secret-free minimal environment for the isolated compute worker."""
    env: dict[str, str] = {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


@dataclass(frozen=True, slots=True)
class ComputeExecResult:
    """Structured result for ``run_calc`` or ``run_skill_analyzer``."""

    ok: bool
    result: Any = None
    stdout: str = ""
    error: str = ""
    violations: tuple[str, ...] = ()
    traceback_lines: tuple[str, ...] = ()
    timed_out: bool = False
    stopped: bool = False
    duration_ms: float = 0.0
    code_sha256: str = ""


@dataclass(frozen=True, slots=True)
class SelftestFailure:
    """Single assertion or exception failure from ``run_skill_selftest``."""

    test_index: int
    test_name: str
    error_type: str
    message: str
    traceback_lines: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SelftestResult:
    """Aggregated pass/fail verdict from ``run_skill_selftest``."""

    ok: bool
    passed: int = 0
    failed: int = 0
    total: int = 0
    failures: tuple[SelftestFailure, ...] = ()
    stdout: str = ""
    error: str = ""
    violations: tuple[str, ...] = ()
    timed_out: bool = False
    stopped: bool = False
    duration_ms: float = 0.0
    code_sha256: str = ""


class WarmComputeSandbox:
    """Persistent isolated Python worker supervised by :class:`Win32JobObject`.

    Guarantees:
    - Static AST pre-check before IPC plus worker-side AST re-validation.
    - Isolated ``python -I -m lingpaw.core.compute.worker_proc`` with scrubbed builtins
      and secret-free environment.
    - Serialized execution via ``asyncio.Lock`` with automatic kill & respawn on timeout,
      crash, or broken pipe.
    - ``StopSignal`` callback terminates the Win32 JobObject and cancels in-flight RPCs
      in ``<50ms`` with zero orphan processes.
    """

    def __init__(
        self,
        *,
        stop_signal: StopSignal | None = None,
        memory_limit_bytes: int = DEFAULT_MEMORY_LIMIT_BYTES,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        startup_timeout_s: float = DEFAULT_STARTUP_TIMEOUT_S,
        python_executable: str | None = None,
    ) -> None:
        self._stop_signal = stop_signal
        self._memory_limit_bytes = max(0, int(memory_limit_bytes))
        self._max_line_bytes = max(64 * 1024, int(max_line_bytes))
        self._startup_timeout_s = max(0.5, float(startup_timeout_s))
        self._python_executable = python_executable or sys.executable

        self._lock = asyncio.Lock()
        self._state_lock = threading.Lock()
        self._job: Win32JobObject | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._active_loop: asyncio.AbstractEventLoop | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._next_id = 0
        self._spawn_count = 0
        self._closed = False

        if self._stop_signal is not None:
            self._stop_signal.register_callback(self._on_stop_signal)

    @property
    def spawn_count(self) -> int:
        return self._spawn_count

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def worker_pid(self) -> int | None:
        proc = self._process
        if proc is None or proc.returncode is not None:
            return None
        return proc.pid

    def _is_stopped(self) -> bool:
        return self._stop_signal is not None and self._stop_signal.is_stopped

    def _on_stop_signal(self, _reason: str, _session: int) -> None:
        """Thread-safe emergency stop callback: terminate JobObject & cancel in-flight task."""
        with self._state_lock:
            job = self._job
            self._job = None
            loop = self._active_loop
            task = self._active_task

        if job is not None:
            with suppress(OSError):
                job.terminate()
            with suppress(OSError):
                job.close()

        if loop is not None and task is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    def _terminate_job_sync(self) -> None:
        with self._state_lock:
            job = self._job
            self._job = None
        if job is not None:
            with suppress(OSError):
                job.terminate()
            with suppress(OSError):
                job.close()

    async def _kill_worker_locked(self) -> None:
        self._terminate_job_sync()
        proc = self._process
        self._process = None
        if proc is None:
            return
        if proc.stdin is not None:
            with suppress(Exception):
                proc.stdin.close()
        if proc.returncode is None:
            with suppress(ProcessLookupError, OSError):
                proc.kill()
            with suppress(TimeoutError, Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)

    def _abort_if_stopped_before_resume(self) -> None:
        if self._is_stopped() or self._closed:
            raise asyncio.CancelledError("Stopped before compute worker resume")

    async def _send_and_read_locked(self, payload: dict[str, Any]) -> dict[str, Any]:
        proc = self._process
        if proc is None or proc.stdin is None or proc.stdout is None or proc.returncode is not None:
            raise EOFError("compute worker pipe is closed")

        self._next_id += 1
        req_id = self._next_id
        frame = dict(payload)
        frame["id"] = req_id

        encoded = (json.dumps(frame, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        proc.stdin.write(encoded)
        await proc.stdin.drain()

        raw_line = await proc.stdout.readline()
        if not raw_line:
            raise EOFError("compute worker exited before replying")
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            raise EOFError("compute worker returned empty line")
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("compute worker returned non-object JSON")
        if parsed.get("id") != req_id:
            raise ValueError(
                f"compute worker id mismatch: expected {req_id}, got {parsed.get('id')!r}"
            )
        return parsed

    async def _ensure_started_locked(self) -> None:
        if self.is_running:
            return
        await self._kill_worker_locked()
        if self._is_stopped() or self._closed:
            raise asyncio.CancelledError("Compute sandbox stopped or closed")

        cmd = [self._python_executable, "-I", "-m", "lingpaw.core.compute.worker_proc"]
        job = Win32JobObject()
        _apply_job_memory_limit(job, self._memory_limit_bytes)
        with self._state_lock:
            self._job = job

        try:
            proc = await job.spawn(
                cmd,
                before_resume=self._abort_if_stopped_before_resume,
                limit=self._max_line_bytes,
                create_no_window=True,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=_build_minimal_worker_env(),
            )
            self._process = proc
            self._spawn_count += 1
            pong = await self._send_and_read_locked({"mode": "ping"})
            if not pong.get("ok"):
                raise RuntimeError(f"compute worker ping failed: {pong}")
        except BaseException:
            await self._kill_worker_locked()
            raise

    async def _run_tracked_locked(
        self,
        coro: Any,
        *,
        timeout_s: float,
    ) -> Any:
        loop = asyncio.get_running_loop()
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        with self._state_lock:
            self._active_loop = loop
            self._active_task = task
        try:
            return await asyncio.wait_for(task, timeout=timeout_s)
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            with self._state_lock:
                if self._active_task is task:
                    self._active_task = None
                    self._active_loop = None

    async def _request_locked(
        self,
        payload: dict[str, Any],
        *,
        timeout_s: float,
    ) -> tuple[dict[str, Any] | None, str, bool, bool]:
        """Return ``(response_dict, error_message, timed_out, stopped)``."""
        if self._closed:
            return None, "sandbox_closed", False, False
        if self._is_stopped():
            await self._kill_worker_locked()
            return None, "stopped", False, True

        effective_timeout = max(0.02, float(timeout_s))

        for attempt in range(2):
            was_running = self.is_running
            try:
                if not was_running:
                    await self._run_tracked_locked(
                        self._ensure_started_locked(),
                        timeout_s=self._startup_timeout_s,
                    )
                resp = await self._run_tracked_locked(
                    self._send_and_read_locked(payload),
                    timeout_s=effective_timeout,
                )
                return resp, "", False, False
            except asyncio.CancelledError:
                await self._kill_worker_locked()
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    raise
                return None, "stopped", False, True
            except TimeoutError:
                await self._kill_worker_locked()
                if self._is_stopped():
                    return None, "stopped", False, True
                return None, f"compute_timeout after {effective_timeout:.3f}s", True, False
            except (BrokenPipeError, ConnectionResetError, EOFError) as exc:
                await self._kill_worker_locked()
                if self._is_stopped():
                    return None, "stopped", False, True
                # If the worker was already warm and broke immediately (stale pipe), respawn once.
                if was_running and attempt == 0 and isinstance(
                    exc, (BrokenPipeError, ConnectionResetError)
                ):
                    continue
                return None, f"worker_crashed: {exc}", False, False
            except (OSError, ValueError, RuntimeError) as exc:
                await self._kill_worker_locked()
                if self._is_stopped():
                    return None, "stopped", False, True
                return None, f"worker_error: {exc}", False, False

        return None, "worker_unavailable", False, False

    async def warmup(self, *, timeout_s: float | None = None) -> bool:
        """Pre-spawn the persistent compute worker and verify ping readiness."""
        if self._closed or self._is_stopped():
            return False
        async with self._lock:
            if self._closed or self._is_stopped():
                return False
            try:
                await self._run_tracked_locked(
                    self._ensure_started_locked(),
                    timeout_s=timeout_s if timeout_s is not None else self._startup_timeout_s,
                )
                return True
            except (asyncio.CancelledError, TimeoutError, OSError, RuntimeError, ValueError):
                await self._kill_worker_locked()
                return False

    async def run_calc(
        self,
        code: str,
        scene: Mapping[str, Any] | None = None,
        history: Sequence[Any] | None = None,
        timeout_s: float = DEFAULT_CALC_TIMEOUT_S,
    ) -> ComputeExecResult:
        """Execute a pure-computation snippet with ``SCENE`` and ``HISTORY`` bound."""
        t0 = time.perf_counter()
        verdict = validate_compute_source(code)
        if not verdict.ok:
            return ComputeExecResult(
                ok=False,
                error="ast_policy_rejected",
                violations=verdict.violations,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                code_sha256=verdict.sha256,
            )

        payload: dict[str, Any] = {
            "mode": "calc",
            "code": code,
            "code_sha256": verdict.sha256,
            "scene": dict(scene) if scene is not None else {},
            "history": list(history) if history is not None else [],
        }

        async with self._lock:
            t_exec = time.perf_counter()
            resp, err, timed_out, stopped = await self._request_locked(payload, timeout_s=timeout_s)
            elapsed_ms = round((time.perf_counter() - t_exec) * 1000.0, 3)

        if resp is None:
            return ComputeExecResult(
                ok=False,
                error=err,
                timed_out=timed_out,
                stopped=stopped,
                duration_ms=elapsed_ms,
                code_sha256=verdict.sha256,
            )

        return ComputeExecResult(
            ok=bool(resp.get("ok", False)),
            result=resp.get("result"),
            stdout=str(resp.get("stdout") or ""),
            error=str(resp.get("error") or ""),
            violations=tuple(str(v) for v in resp.get("violations") or ()),
            traceback_lines=tuple(str(line) for line in resp.get("traceback_lines") or ()),
            duration_ms=elapsed_ms,
            code_sha256=str(resp.get("code_sha256") or verdict.sha256),
        )

    async def run_skill_analyzer(
        self,
        code: str,
        scene: Mapping[str, Any] | None = None,
        history: Sequence[Any] | None = None,
        timeout_s: float = DEFAULT_SKILL_TIMEOUT_S,
    ) -> ComputeExecResult:
        """Invoke ``analyze(scene, history)`` on a cached compiled skill analyzer."""
        t0 = time.perf_counter()
        verdict = validate_compute_source(code)
        if not verdict.ok:
            return ComputeExecResult(
                ok=False,
                error="ast_policy_rejected",
                violations=verdict.violations,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                code_sha256=verdict.sha256,
            )

        payload: dict[str, Any] = {
            "mode": "skill",
            "code": code,
            "code_sha256": verdict.sha256,
            "scene": dict(scene) if scene is not None else {},
            "history": list(history) if history is not None else [],
        }

        async with self._lock:
            t_exec = time.perf_counter()
            resp, err, timed_out, stopped = await self._request_locked(payload, timeout_s=timeout_s)
            elapsed_ms = round((time.perf_counter() - t_exec) * 1000.0, 3)

        if resp is None:
            return ComputeExecResult(
                ok=False,
                error=err,
                timed_out=timed_out,
                stopped=stopped,
                duration_ms=elapsed_ms,
                code_sha256=verdict.sha256,
            )

        return ComputeExecResult(
            ok=bool(resp.get("ok", False)),
            result=resp.get("result"),
            stdout=str(resp.get("stdout") or ""),
            error=str(resp.get("error") or ""),
            violations=tuple(str(v) for v in resp.get("violations") or ()),
            traceback_lines=tuple(str(line) for line in resp.get("traceback_lines") or ()),
            duration_ms=elapsed_ms,
            code_sha256=str(resp.get("code_sha256") or verdict.sha256),
        )

    async def run_skill_selftest(
        self,
        code: str,
        tests: str | Sequence[str],
        timeout_s: float = DEFAULT_SELFTEST_TIMEOUT_S,
    ) -> SelftestResult:
        """Run self-test assertions against a skill analyzer in the isolated worker."""
        t0 = time.perf_counter()
        verdict = validate_compute_source(code)
        if not verdict.ok:
            return SelftestResult(
                ok=False,
                error="ast_policy_rejected",
                violations=verdict.violations,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                code_sha256=verdict.sha256,
            )

        normalized_tests: str | list[str]
        if isinstance(tests, str):
            normalized_tests = tests
            test_snippets = [tests]
        else:
            normalized_tests = list(tests)
            test_snippets = normalized_tests

        if not test_snippets or all(not str(t).strip() for t in test_snippets):
            return SelftestResult(
                ok=False,
                error="at least one self-test is required",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                code_sha256=verdict.sha256,
            )

        for snippet in test_snippets:
            if not isinstance(snippet, str):
                return SelftestResult(
                    ok=False,
                    error="test snippet must be a string",
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    code_sha256=verdict.sha256,
                )
            tv = validate_compute_source(snippet)
            if not tv.ok:
                return SelftestResult(
                    ok=False,
                    error="test_ast_policy_rejected",
                    violations=tv.violations,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    code_sha256=verdict.sha256,
                )

        payload: dict[str, Any] = {
            "mode": "selftest",
            "code": code,
            "code_sha256": verdict.sha256,
            "tests": normalized_tests,
        }

        async with self._lock:
            t_exec = time.perf_counter()
            resp, err, timed_out, stopped = await self._request_locked(payload, timeout_s=timeout_s)
            elapsed_ms = round((time.perf_counter() - t_exec) * 1000.0, 3)

        if resp is None:
            return SelftestResult(
                ok=False,
                error=err,
                timed_out=timed_out,
                stopped=stopped,
                duration_ms=elapsed_ms,
                code_sha256=verdict.sha256,
            )

        parsed_failures: list[SelftestFailure] = []
        for item in resp.get("failures") or ():
            if isinstance(item, dict):
                parsed_failures.append(
                    SelftestFailure(
                        test_index=int(item.get("test_index", -1)),
                        test_name=str(item.get("test_name") or "test"),
                        error_type=str(item.get("error_type") or "Exception"),
                        message=str(item.get("message") or ""),
                        traceback_lines=tuple(
                            str(line) for line in item.get("traceback_lines") or ()
                        ),
                    )
                )

        return SelftestResult(
            ok=bool(resp.get("ok", False)),
            passed=int(resp.get("passed", 0)),
            failed=int(resp.get("failed", 0)),
            total=int(resp.get("total", 0)),
            failures=tuple(parsed_failures),
            stdout=str(resp.get("stdout") or ""),
            error=str(resp.get("error") or ""),
            violations=tuple(str(v) for v in resp.get("violations") or ()),
            duration_ms=elapsed_ms,
            code_sha256=str(resp.get("code_sha256") or compute_source_sha256(code)),
        )

    async def aclose(self) -> None:
        """Unregister StopSignal callback and terminate/reap the worker cleanly."""
        self._closed = True
        if self._stop_signal is not None:
            self._stop_signal.unregister_callback(self._on_stop_signal)
        with self._state_lock:
            loop = self._active_loop
            task = self._active_task
        if loop is not None and task is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
        self._terminate_job_sync()
        async with self._lock:
            await self._kill_worker_locked()


__all__ = [
    "ComputeExecResult",
    "DEFAULT_CALC_TIMEOUT_S",
    "DEFAULT_MAX_LINE_BYTES",
    "DEFAULT_MEMORY_LIMIT_BYTES",
    "DEFAULT_SELFTEST_TIMEOUT_S",
    "DEFAULT_SKILL_TIMEOUT_S",
    "DEFAULT_STARTUP_TIMEOUT_S",
    "SelftestFailure",
    "SelftestResult",
    "WarmComputeSandbox",
]
