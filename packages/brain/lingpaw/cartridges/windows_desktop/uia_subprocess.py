"""Killable UIA subprocess client bound to a Win32 Job Object (R-V3-03)."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from typing import IO, Any

from .models import ClientRect, UiaActionResult, UiaControl, UiaQueryResult
from .uia_worker_proc import MAX_CONTROLS, MAX_DEPTH

DEFAULT_MAX_IN_FLIGHT = 8
DEFAULT_SOFT_TIMEOUT_MS = 250.0
DEFAULT_HARD_TIMEOUT_MS = 600.0
DEFAULT_DEGRADE_CACHE_S = 30.0
DEFAULT_MAX_CONSECUTIVE_SOFT_TIMEOUTS = 2

_CREATE_SUSPENDED = 0x00000004
_CREATE_NO_WINDOW = 0x08000000
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 0x00000001
_JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ_WRITE = 0x00000003
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.c_uint32),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p),
        ("lpTitle", ctypes.c_wchar_p),
        ("dwX", ctypes.c_uint32),
        ("dwY", ctypes.c_uint32),
        ("dwXSize", ctypes.c_uint32),
        ("dwYSize", ctypes.c_uint32),
        ("dwXCountChars", ctypes.c_uint32),
        ("dwYCountChars", ctypes.c_uint32),
        ("dwFillAttribute", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("wShowWindow", ctypes.c_uint16),
        ("cbReserved2", ctypes.c_uint16),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_uint32),
        ("dwThreadId", ctypes.c_uint32),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


@dataclass
class ManagedWorkerProcess:
    """Handle bundle for a single spawned UIA worker process (Win32 Job Object or POSIX)."""

    pid: int
    stdin: IO[str]
    stdout: IO[str]
    stderr: IO[str] | None = None
    _job_handle: int = 0
    _process_handle: int = 0
    _popen: subprocess.Popen[str] | None = None
    _terminated: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def terminate_hard(self) -> float:
        """Hard-kill the process (and its Job Object tree) and return kill elapsed ms."""
        started = time.monotonic()
        with self._lock:
            if self._terminated:
                return 0.0
            self._terminated = True
            if sys.platform == "win32" and (self._job_handle or self._process_handle):
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                k32.TerminateJobObject.restype = ctypes.c_int
                k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                k32.TerminateProcess.restype = ctypes.c_int
                k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                k32.WaitForSingleObject.restype = ctypes.c_uint32
                k32.CloseHandle.argtypes = [ctypes.c_void_p]
                k32.CloseHandle.restype = ctypes.c_int
                if self._job_handle:
                    k32.TerminateJobObject(ctypes.c_void_p(self._job_handle), 1)
                if self._process_handle:
                    k32.TerminateProcess(ctypes.c_void_p(self._process_handle), 1)
                    k32.WaitForSingleObject(ctypes.c_void_p(self._process_handle), 500)
                if self._process_handle:
                    k32.CloseHandle(ctypes.c_void_p(self._process_handle))
                    self._process_handle = 0
                if self._job_handle:
                    k32.CloseHandle(ctypes.c_void_p(self._job_handle))
                    self._job_handle = 0
            elif self._popen is not None:
                try:
                    self._popen.kill()
                    self._popen.wait(timeout=1.0)
                except Exception:
                    pass
            for stream in (self.stdin, self.stdout, self.stderr):
                if stream is not None:
                    with contextlib.suppress(Exception):
                        stream.close()
        return (time.monotonic() - started) * 1000.0


def spawn_job_bound_worker(command: Sequence[str]) -> ManagedWorkerProcess:
    """Spawn worker via CREATE_SUSPENDED -> AssignProcessToJobObject -> ResumeThread on Windows."""
    if sys.platform != "win32":
        proc = subprocess.Popen(
            list(command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        assert proc.stdin is not None and proc.stdout is not None
        return ManagedWorkerProcess(
            pid=proc.pid,
            stdin=proc.stdin,
            stdout=proc.stdout,
            _popen=proc,
        )

    import msvcrt

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    k32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    k32.SetInformationJobObject.restype = ctypes.c_int
    k32.CreatePipe.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        ctypes.c_uint32,
    ]
    k32.CreatePipe.restype = ctypes.c_int
    k32.SetHandleInformation.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
    k32.SetHandleInformation.restype = ctypes.c_int
    k32.CreateProcessW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    k32.CreateProcessW.restype = ctypes.c_int
    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.AssignProcessToJobObject.restype = ctypes.c_int
    k32.ResumeThread.argtypes = [ctypes.c_void_p]
    k32.ResumeThread.restype = ctypes.c_uint32
    k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.TerminateJobObject.restype = ctypes.c_int
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.TerminateProcess.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p

    job_handle = int(k32.CreateJobObjectW(None, None) or 0)
    if not job_handle:
        raise OSError(f"CreateJobObjectW failed: {ctypes.get_last_error()}")

    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(
        ctypes.c_void_p(job_handle),
        _JOB_OBJECT_EXTENDED_LIMIT_INFO,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        err = ctypes.get_last_error()
        k32.CloseHandle(ctypes.c_void_p(job_handle))
        raise OSError(f"SetInformationJobObject failed: {err}")

    sa = _SECURITY_ATTRIBUTES(
        nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
        lpSecurityDescriptor=None,
        bInheritHandle=1,
    )
    stdin_r, stdin_w = ctypes.c_void_p(), ctypes.c_void_p()
    stdout_r, stdout_w = ctypes.c_void_p(), ctypes.c_void_p()

    raw_handles: list[int] = []
    opened_fds: list[int] = []
    opened_files: list[IO[str]] = []
    proc_handle = 0
    try:
        for r_ref, w_ref in ((stdin_r, stdin_w), (stdout_r, stdout_w)):
            if not k32.CreatePipe(ctypes.byref(r_ref), ctypes.byref(w_ref), ctypes.byref(sa), 0):
                raise OSError(f"CreatePipe failed: {ctypes.get_last_error()}")
            raw_handles.extend((int(r_ref.value or 0), int(w_ref.value or 0)))

        # Redirect child stderr to NUL (matching POSIX DEVNULL) to prevent undrained pipe deadlock.
        nul_handle = int(
            k32.CreateFileW(
                "NUL",
                _GENERIC_WRITE,
                _FILE_SHARE_READ_WRITE,
                ctypes.byref(sa),
                _OPEN_EXISTING,
                0,
                None,
            )
            or 0
        )
        if not nul_handle or nul_handle == _INVALID_HANDLE_VALUE:
            raise OSError(f"CreateFileW(NUL) failed: {ctypes.get_last_error()}")
        raw_handles.append(nul_handle)

        # Parent-side ends must NOT be inherited by child.
        for parent_h in (stdin_w, stdout_r):
            k32.SetHandleInformation(parent_h, _HANDLE_FLAG_INHERIT, 0)

        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.dwFlags = _STARTF_USESTDHANDLES
        si.hStdInput = stdin_r.value
        si.hStdOutput = stdout_w.value
        si.hStdError = ctypes.c_void_p(nul_handle)
        pi = _PROCESS_INFORMATION()

        cmdline = subprocess.list2cmdline(list(command))
        cmdline_buf = ctypes.create_unicode_buffer(cmdline)
        ok = k32.CreateProcessW(
            None,
            cmdline_buf,
            None,
            None,
            1,  # bInheritHandles=True
            _CREATE_SUSPENDED | _CREATE_NO_WINDOW,
            None,
            None,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            raise OSError(f"CreateProcessW failed: {ctypes.get_last_error()}")

        proc_handle = int(pi.hProcess or 0)
        thread_handle = int(pi.hThread or 0)
        try:
            if not k32.AssignProcessToJobObject(
                ctypes.c_void_p(job_handle), ctypes.c_void_p(proc_handle)
            ):
                err = ctypes.get_last_error()
                k32.TerminateProcess(ctypes.c_void_p(proc_handle), 1)
                raise OSError(f"AssignProcessToJobObject failed: {err}")
            if k32.ResumeThread(ctypes.c_void_p(thread_handle)) == 0xFFFFFFFF:
                err = ctypes.get_last_error()
                k32.TerminateProcess(ctypes.c_void_p(proc_handle), 1)
                raise OSError(f"ResumeThread failed: {err}")
        finally:
            if thread_handle:
                k32.CloseHandle(ctypes.c_void_p(thread_handle))

        # Close child ends in parent immediately so EOF propagates on worker exit.
        for child_h in (int(stdin_r.value or 0), int(stdout_w.value or 0), nul_handle):
            if child_h:
                k32.CloseHandle(ctypes.c_void_p(child_h))
                if child_h in raw_handles:
                    raw_handles.remove(child_h)

        # Transfer ownership of parent ends to Python file objects via CRT fds.
        stdin_w_val = int(stdin_w.value or 0)
        stdin_fd = msvcrt.open_osfhandle(stdin_w_val, 0)
        raw_handles.remove(stdin_w_val)
        opened_fds.append(stdin_fd)

        stdout_r_val = int(stdout_r.value or 0)
        stdout_fd = msvcrt.open_osfhandle(stdout_r_val, os.O_RDONLY)
        raw_handles.remove(stdout_r_val)
        opened_fds.append(stdout_fd)

        stdin_file = os.fdopen(stdin_fd, "w", encoding="utf-8", newline="\n", buffering=1)
        opened_fds.remove(stdin_fd)
        opened_files.append(stdin_file)

        stdout_file = os.fdopen(stdout_fd, "r", encoding="utf-8", errors="replace", buffering=1)
        opened_fds.remove(stdout_fd)
        opened_files.append(stdout_file)

        return ManagedWorkerProcess(
            pid=int(pi.dwProcessId),
            stdin=stdin_file,
            stdout=stdout_file,
            stderr=None,
            _job_handle=job_handle,
            _process_handle=proc_handle,
        )
    except Exception:
        for file_obj in opened_files:
            with contextlib.suppress(Exception):
                file_obj.close()
        for fd in opened_fds:
            with contextlib.suppress(Exception):
                os.close(fd)
        for h_val in raw_handles:
            if h_val:
                k32.CloseHandle(ctypes.c_void_p(h_val))
        if proc_handle:
            k32.TerminateProcess(ctypes.c_void_p(proc_handle), 1)
            k32.CloseHandle(ctypes.c_void_p(proc_handle))
        k32.TerminateJobObject(ctypes.c_void_p(job_handle), 1)
        k32.CloseHandle(ctypes.c_void_p(job_handle))
        raise


@dataclass
class _InFlightRequest:
    req_id: str
    generation: int
    future: Future[dict[str, Any]]
    timed_out: bool = False
    hard_timer: threading.Timer | None = None


class UiaSubprocessClient:
    """Host supervisor for the killable UIA worker subprocess.

    Invariants (Wave 0.5A / R-V3-03):
    - `max_in_flight=8`: excess requests fail fast with `worker_overloaded`.
    - `_write_lock` (stdin write/flush) is strictly decoupled from `_state_lock` (timeout/restart).
    - Late/stale replies NEVER reset `_consecutive_soft_timeouts`.
    - Soft timeout (`250ms`) returns `degraded_visual_only=True` immediately + `30s` HWND cache.
    - Hard timeout (`600ms`) or 2 consecutive soft timeouts triggers non-blocking async hard kill
      and respawn.
    - Non-PMv2 worker responses are refused (`degraded_visual_only=True, controls=()`).
    """

    def __init__(
        self,
        *,
        worker_command: Sequence[str] | None = None,
        spawner: Callable[[Sequence[str]], ManagedWorkerProcess] = spawn_job_bound_worker,
        max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
        soft_timeout_ms: float = DEFAULT_SOFT_TIMEOUT_MS,
        hard_timeout_ms: float = DEFAULT_HARD_TIMEOUT_MS,
        degrade_cache_s: float = DEFAULT_DEGRADE_CACHE_S,
        max_consecutive_soft_timeouts: int = DEFAULT_MAX_CONSECUTIVE_SOFT_TIMEOUTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_in_flight < 1:
            raise ValueError("max_in_flight must be >= 1")
        if soft_timeout_ms <= 0 or hard_timeout_ms < soft_timeout_ms:
            raise ValueError("Expected 0 < soft_timeout_ms <= hard_timeout_ms")
        self._command: tuple[str, ...] = (
            tuple(worker_command)
            if worker_command is not None
            else (
                sys.executable,
                "-u",
                "-m",
                "lingpaw.cartridges.windows_desktop.uia_worker_proc",
            )
        )
        self._spawner = spawner
        self._max_in_flight = max_in_flight
        self._soft_timeout_s = soft_timeout_ms / 1000.0
        self._hard_timeout_s = hard_timeout_ms / 1000.0
        self._degrade_cache_s = degrade_cache_s
        self._max_consecutive_soft = max_consecutive_soft_timeouts
        self._clock = clock

        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._process: ManagedWorkerProcess | None = None
        self._reader_thread: threading.Thread | None = None
        self._generation = 0
        self._pending: dict[str, _InFlightRequest] = {}
        self._degraded_until: dict[int, float] = {}
        self._consecutive_soft_timeouts = 0
        self._spawned_pids: set[int] = set()
        self._kill_count = 0
        self._last_kill_ms = 0.0
        self._closed = False

    @property
    def spawned_pids(self) -> frozenset[int]:
        with self._state_lock:
            return frozenset(self._spawned_pids)

    @property
    def kill_count(self) -> int:
        with self._state_lock:
            return self._kill_count

    @property
    def last_kill_ms(self) -> float:
        with self._state_lock:
            return self._last_kill_ms

    @property
    def consecutive_soft_timeouts(self) -> int:
        with self._state_lock:
            return self._consecutive_soft_timeouts

    @property
    def current_pid(self) -> int | None:
        with self._state_lock:
            return self._process.pid if self._process is not None else None

    def is_hwnd_degraded(self, hwnd: int) -> bool:
        now = self._clock()
        with self._state_lock:
            expires = self._degraded_until.get(hwnd)
            if expires is None:
                return False
            if now >= expires:
                del self._degraded_until[hwnd]
                return False
            return True

    def clear_degraded_cache(self, hwnd: int | None = None) -> None:
        with self._state_lock:
            if hwnd is None:
                self._degraded_until.clear()
            else:
                self._degraded_until.pop(hwnd, None)

    def _ensure_started_locked(self) -> tuple[ManagedWorkerProcess, int]:
        if self._closed:
            raise RuntimeError("UiaSubprocessClient is closed")
        if self._process is None:
            proc = self._spawner(self._command)
            self._generation += 1
            gen = self._generation
            self._process = proc
            self._spawned_pids.add(proc.pid)
            self._consecutive_soft_timeouts = 0
            reader = threading.Thread(
                target=self._reader_loop,
                args=(proc, gen),
                name=f"lingpaw-uia-reader-{gen}",
                daemon=True,
            )
            self._reader_thread = reader
            reader.start()
        return self._process, self._generation

    def _reader_loop(self, proc: ManagedWorkerProcess, generation: int) -> None:
        while True:
            try:
                line = proc.stdout.readline()
            except Exception:
                break
            if not line:
                break
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            req_id = str(msg.get("req_id", ""))
            with self._state_lock:
                entry = self._pending.pop(req_id, None)
                if entry is None:
                    continue
                if entry.hard_timer is not None:
                    entry.hard_timer.cancel()
                    entry.hard_timer = None
                # Stale/late replies NEVER reset _consecutive_soft_timeouts.
                if (
                    not entry.timed_out
                    and entry.generation == self._generation
                    and generation == self._generation
                ):
                    self._consecutive_soft_timeouts = 0
                    if not entry.future.done():
                        entry.future.set_result(msg)

        # Pipe closed: fail any remaining pending futures from this generation.
        with self._state_lock:
            if self._process is proc and self._generation == generation:
                self._process = None
            stale = [
                key for key, item in self._pending.items() if item.generation == generation
            ]
            for key in stale:
                item = self._pending.pop(key)
                if item.hard_timer is not None:
                    item.hard_timer.cancel()
                    item.hard_timer = None
                if not item.future.done():
                    item.future.set_exception(ConnectionError("uia_worker_exited"))

    def _trigger_async_hard_kill(self, expected_generation: int, *, respawn: bool = True) -> None:
        """Detach stuck worker immediately under state lock, kill + optional respawn off-thread."""
        with self._state_lock:
            if self._generation != expected_generation or self._process is None:
                return
            proc = self._process
            self._process = None
            self._generation += 1
            self._consecutive_soft_timeouts = 0
            to_fail = [
                key
                for key, item in self._pending.items()
                if item.generation == expected_generation
            ]
            for key in to_fail:
                item = self._pending.pop(key)
                if item.hard_timer is not None:
                    item.hard_timer.cancel()
                    item.hard_timer = None
                if not item.future.done():
                    item.future.set_exception(TimeoutError("uia_worker_hard_killed"))

        def _killer() -> None:
            kill_ms = proc.terminate_hard()
            with self._state_lock:
                self._kill_count += 1
                self._last_kill_ms = kill_ms
                if respawn and not self._closed and self._process is None:
                    with contextlib.suppress(Exception):
                        self._ensure_started_locked()

        threading.Thread(
            target=_killer, name=f"lingpaw-uia-kill-{expected_generation}", daemon=True
        ).start()

    def _on_hard_timeout(self, req_id: str, generation: int) -> None:
        should_kill = False
        with self._state_lock:
            entry = self._pending.get(req_id)
            if (
                entry is not None
                and entry.generation == generation
                and self._generation == generation
            ):
                should_kill = True
        if should_kill:
            self._trigger_async_hard_kill(generation, respawn=True)

    def _send_request(
        self,
        payload: dict[str, Any],
        *,
        hwnd: int | None = None,
        timeout_s: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, bool]:
        """Send one request with decoupled write/state locks and soft/hard timeout handling.

        Returns `(response_dict_or_none, error_code, worker_restarted)`.
        """
        req_id = uuid.uuid4().hex
        wire = json.dumps({**payload, "req_id": req_id}, ensure_ascii=False) + "\n"

        with self._state_lock:
            if len(self._pending) >= self._max_in_flight:
                return None, "worker_overloaded", False
            try:
                proc, gen = self._ensure_started_locked()
            except Exception as exc:
                return None, f"worker_spawn_failed:{exc}", False
            entry = _InFlightRequest(req_id=req_id, generation=gen, future=Future())
            self._pending[req_id] = entry

        # NEVER hold _state_lock while writing/flushing to stdin pipe!
        try:
            with self._write_lock:
                proc.stdin.write(wire)
                proc.stdin.flush()
        except Exception:
            with self._state_lock:
                self._pending.pop(req_id, None)
            self._trigger_async_hard_kill(gen, respawn=True)
            return None, "worker_write_failed", True

        wait_s = self._soft_timeout_s if timeout_s is None else timeout_s
        try:
            response = entry.future.result(timeout=wait_s)
            return response, "", False
        except FutureTimeoutError:
            restarted = False
            with self._state_lock:
                current = self._pending.get(req_id)
                if current is not None and current.generation == gen:
                    current.timed_out = True
                    if hwnd is not None:
                        self._degraded_until[hwnd] = self._clock() + self._degrade_cache_s
                    self._consecutive_soft_timeouts += 1
                    if self._consecutive_soft_timeouts >= self._max_consecutive_soft:
                        restarted = True
                    else:
                        remaining = max(0.001, self._hard_timeout_s - self._soft_timeout_s)
                        timer = threading.Timer(
                            remaining, self._on_hard_timeout, args=(req_id, gen)
                        )
                        timer.daemon = True
                        current.hard_timer = timer
                        timer.start()
            if restarted:
                self._trigger_async_hard_kill(gen, respawn=True)
            return None, "uia_soft_timeout", restarted
        except Exception as exc:
            return None, str(exc) or "uia_worker_error", False

    def ping(self, *, timeout_ms: float = 2000.0) -> dict[str, Any]:
        resp, err, _ = self._send_request({"op": "ping"}, timeout_s=timeout_ms / 1000.0)
        if resp is None:
            return {"ok": False, "error": err, "per_monitor_v2": False}
        return resp

    def scan_controls(
        self,
        hwnd: int,
        *,
        client_rect: ClientRect | None = None,
        max_depth: int = MAX_DEPTH,
        max_controls: int = MAX_CONTROLS,
        bypass_cache: bool = False,
    ) -> UiaQueryResult:
        """Query interactive UIA controls with 250ms soft timeout and 30s degradation cache."""
        started = self._clock()
        if not bypass_cache and self.is_hwnd_degraded(hwnd):
            return UiaQueryResult(
                hwnd=hwnd,
                controls=(),
                degraded_visual_only=True,
                error="hwnd_degraded_cached",
                elapsed_ms=round((self._clock() - started) * 1000.0, 2),
                from_degraded_cache=True,
            )

        req: dict[str, Any] = {
            "op": "scan",
            "hwnd": int(hwnd),
            "max_depth": min(max_depth, MAX_DEPTH),
            "max_controls": min(max_controls, MAX_CONTROLS),
        }
        if client_rect is not None:
            req["client_rect"] = list(client_rect)

        resp, err, restarted = self._send_request(req, hwnd=hwnd)
        elapsed_ms = round((self._clock() - started) * 1000.0, 2)
        if resp is None:
            return UiaQueryResult(
                hwnd=hwnd,
                controls=(),
                degraded_visual_only=True,
                error=err,
                elapsed_ms=elapsed_ms,
                worker_restarted=restarted,
            )

        pmv2 = bool(resp.get("per_monitor_v2", False))
        if not pmv2 or resp.get("error") == "dpi_awareness_not_pmv2":
            return UiaQueryResult(
                hwnd=hwnd,
                controls=(),
                degraded_visual_only=True,
                error="dpi_awareness_not_pmv2",
                elapsed_ms=elapsed_ms,
                per_monitor_v2=False,
            )

        if not resp.get("ok") or resp.get("degraded_visual_only"):
            return UiaQueryResult(
                hwnd=hwnd,
                controls=(),
                degraded_visual_only=True,
                error=str(resp.get("error") or "uia_scan_failed"),
                elapsed_ms=elapsed_ms,
                per_monitor_v2=True,
            )

        raw_controls = resp.get("controls", ())
        parsed: list[UiaControl] = []
        if isinstance(raw_controls, list):
            for item in raw_controls[:MAX_CONTROLS]:
                if not isinstance(item, dict):
                    continue
                xy = item.get("norm_xy")
                box = item.get("norm_box")
                if (
                    not isinstance(xy, list)
                    or len(xy) != 2
                    or not isinstance(box, list)
                    or len(box) != 4
                ):
                    continue
                parsed.append(
                    UiaControl(
                        aid=str(item.get("aid", "")),
                        name=str(item.get("name", "")),
                        role=str(item.get("role", "")),
                        norm_xy=(int(xy[0]), int(xy[1])),
                        norm_box=(int(box[0]), int(box[1]), int(box[2]), int(box[3])),
                        patterns=tuple(str(p) for p in item.get("patterns", ())),
                        is_password=bool(item.get("is_password", False)),
                    )
                )
        return UiaQueryResult(
            hwnd=hwnd,
            controls=tuple(parsed),
            degraded_visual_only=False,
            error="",
            elapsed_ms=elapsed_ms,
            per_monitor_v2=True,
        )

    def invoke(self, hwnd: int, aid: str, *, name: str = "") -> UiaActionResult:
        return self._run_action("invoke", hwnd, aid=aid, name=name)

    def set_value(self, hwnd: int, aid: str, value: str, *, name: str = "") -> UiaActionResult:
        return self._run_action("set_value", hwnd, aid=aid, name=name, value=value)

    def get_text(self, hwnd: int, aid: str, *, name: str = "") -> UiaActionResult:
        return self._run_action("get_text", hwnd, aid=aid, name=name)

    def _run_action(self, op: str, hwnd: int, **extra: Any) -> UiaActionResult:
        started = self._clock()
        resp, err, _ = self._send_request({"op": op, "hwnd": int(hwnd), **extra}, hwnd=hwnd)
        elapsed_ms = round((self._clock() - started) * 1000.0, 2)
        if resp is None:
            return UiaActionResult(
                ok=False,
                action=op,
                aid=str(extra.get("aid", "")),
                error=err,
                degraded_visual_only=True,
                elapsed_ms=elapsed_ms,
            )
        if not bool(resp.get("per_monitor_v2", False)):
            return UiaActionResult(
                ok=False,
                action=op,
                aid=str(extra.get("aid", "")),
                error="dpi_awareness_not_pmv2",
                degraded_visual_only=True,
                elapsed_ms=elapsed_ms,
            )
        return UiaActionResult(
            ok=bool(resp.get("ok", False)),
            action=op,
            aid=str(resp.get("aid", extra.get("aid", ""))),
            error=str(resp.get("error", "")),
            degraded_visual_only=bool(resp.get("degraded_visual_only", False)),
            value=str(resp.get("value", "")),
            elapsed_ms=elapsed_ms,
        )

    def close(self) -> None:
        """Hard-terminate active worker and cancel all pending timers with zero orphans."""
        with self._state_lock:
            self._closed = True
            proc = self._process
            self._process = None
            self._generation += 1
            for item in self._pending.values():
                if item.hard_timer is not None:
                    item.hard_timer.cancel()
                    item.hard_timer = None
                if not item.future.done():
                    item.future.set_exception(ConnectionError("uia_client_closed"))
            self._pending.clear()
        if proc is not None:
            kill_ms = proc.terminate_hard()
            with self._state_lock:
                self._kill_count += 1
                self._last_kill_ms = kill_ms


__all__ = [
    "DEFAULT_DEGRADE_CACHE_S",
    "DEFAULT_HARD_TIMEOUT_MS",
    "DEFAULT_MAX_CONSECUTIVE_SOFT_TIMEOUTS",
    "DEFAULT_MAX_IN_FLIGHT",
    "DEFAULT_SOFT_TIMEOUT_MS",
    "ManagedWorkerProcess",
    "UiaSubprocessClient",
    "spawn_job_bound_worker",
]
