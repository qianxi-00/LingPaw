"""Win32 process-tree ownership. A job is not a filesystem sandbox."""

from __future__ import annotations

import asyncio
import ctypes
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from ctypes import wintypes
from pathlib import Path

if sys.platform == "win32":
    _CREATE_SUSPENDED = 0x00000004
    _CREATE_NO_WINDOW = 0x08000000
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _TH32CS_SNAPTHREAD = 0x00000004
    _THREAD_SUSPEND_RESUME = 0x0002
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    class _BasicLimits(ctypes.Structure):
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

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    _api = ctypes.WinDLL("kernel32", use_last_error=True)
    _api.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _api.CreateJobObjectW.restype = wintypes.HANDLE
    _api.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD
    ]
    _api.SetInformationJobObject.restype = wintypes.BOOL
    _api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _api.OpenProcess.restype = wintypes.HANDLE
    _api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _api.AssignProcessToJobObject.restype = wintypes.BOOL
    _api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _api.TerminateJobObject.restype = wintypes.BOOL
    _api.CloseHandle.argtypes = [wintypes.HANDLE]
    _api.CloseHandle.restype = wintypes.BOOL
    _api.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _api.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for _enumerate in (_api.Thread32First, _api.Thread32Next):
        _enumerate.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)]
        _enumerate.restype = wintypes.BOOL
    _api.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _api.OpenThread.restype = wintypes.HANDLE
    _api.ResumeThread.argtypes = [wintypes.HANDLE]
    _api.ResumeThread.restype = wintypes.DWORD

    def _check(result: object) -> None:
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())

    def _resume(pid: int) -> None:
        """subprocess closes the primary thread handle; reopen it before first execution."""
        snapshot = _api.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
        if snapshot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = _ThreadEntry(dwSize=ctypes.sizeof(_ThreadEntry))
            _check(_api.Thread32First(snapshot, ctypes.byref(entry)))
            while entry.th32OwnerProcessID != pid:
                _check(_api.Thread32Next(snapshot, ctypes.byref(entry)))
            thread = _api.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
            _check(thread)
            try:
                if _api.ResumeThread(thread) != 1:
                    raise OSError("Could not resume the suspended agent thread")
            finally:
                _api.CloseHandle(thread)
        finally:
            _api.CloseHandle(snapshot)


class Win32JobObject:
    """One non-inheritable job per agent. Job operations are no-ops off Windows."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if sys.platform == "win32":
            self._handle = _api.CreateJobObjectW(None, None)
            _check(self._handle)
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            try:
                _check(
                    _api.SetInformationJobObject(
                        self._handle,
                        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                        ctypes.byref(limits),
                        ctypes.sizeof(limits),
                    )
                )
            except OSError:
                self.close()
                raise

    def assign(self, pid: int) -> None:
        if sys.platform == "win32":
            process = _api.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
            _check(process)
            try:
                _check(_api.AssignProcessToJobObject(self._handle, process))
            finally:
                _api.CloseHandle(process)

    async def spawn(
        self, command: Sequence[str], cwd: Path, before_resume: Callable[[], None] | None = None
    ) -> asyncio.subprocess.Process:
        """Never run an agent, even briefly, outside its job on Windows."""
        flags = _CREATE_SUSPENDED | _CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            creationflags=flags,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=1024 * 1024,
        )
        try:
            self.assign(process.pid)
            if before_resume is not None:
                before_resume()
            if sys.platform == "win32":
                _resume(process.pid)
        except BaseException:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise
        return process

    def terminate(self) -> None:
        if sys.platform == "win32" and self._handle is not None:
            _check(_api.TerminateJobObject(self._handle, 1))

    def close(self) -> None:
        if sys.platform == "win32" and self._handle is not None:
            handle = self._handle
            try:
                _check(_api.CloseHandle(handle))
            finally:
                self._handle = None
