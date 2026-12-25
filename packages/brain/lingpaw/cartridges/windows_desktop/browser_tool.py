"""Session-isolated Edge/Chrome research browser bound to Win32JobObject & aux grant (P0-4)."""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from lingpaw.core.runtime.win32_job import Win32JobObject
from lingpaw.core.safety.grants import TaskScopeGrantManager
from lingpaw.safety.stop_signal import StopSignal

logger = logging.getLogger(__name__)

_DEFAULT_PROFILES_ROOT = Path.home() / ".lingpaw" / "browser-profiles"
_CREATE_SUSPENDED = 0x00000004
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_COMMAND_LINE_INFORMATION = 60
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_STATUS_BUFFER_TOO_SMALL = 0xC0000023
_STATUS_BUFFER_OVERFLOW = 0x80000005
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002

_DISALLOWED_URL_SCHEMES: frozenset[str] = frozenset(
    {"file", "javascript", "data", "vbscript", "chrome", "edge", "ms-settings", "blob"}
)
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")


class JobObjectLike(Protocol):
    """Minimal JobObject interface matching ``lingpaw.core.runtime.win32_job.Win32JobObject``."""

    def assign(self, pid: int) -> None: ...
    def terminate(self) -> None: ...
    def close(self) -> None: ...


class SpawnedProcessLike(Protocol):
    @property
    def pid(self) -> int: ...
    def poll(self) -> int | None: ...


@dataclass(frozen=True, slots=True)
class IsolatedBrowserSession:
    """Metadata describing an active session-scoped isolated browser window."""

    session_id: str
    grant_id: str
    profile_dir: Path
    executable: Path
    hwnd: int
    pid: int
    url: str
    launched_at_mono: float


def normalize_browser_target(url_or_query: str) -> str:
    """Normalize a URL or search query into a safe ``https://``/``http://`` target URL."""
    raw = url_or_query.strip() if isinstance(url_or_query, str) else ""
    if not raw:
        raise ValueError("url_or_query must not be blank")
    if any(ord(ch) < 0x20 for ch in raw):
        raise ValueError("url_or_query contains control characters")

    match = _SCHEME_RE.match(raw)
    if match is not None:
        scheme = match.group(1).lower()
        if scheme in ("http", "https"):
            parsed = urllib.parse.urlparse(raw)
            if not parsed.netloc:
                raise ValueError(f"URL missing host: {raw!r}")
            return raw
        if scheme in _DISALLOWED_URL_SCHEMES or scheme != "about":
            raise ValueError(f"Disallowed browser URL scheme: {scheme!r}")
        if raw.lower() != "about:blank":
            raise ValueError(f"Disallowed about: URL: {raw!r}")
        return "about:blank"

    encoded = urllib.parse.quote_plus(raw)
    return f"https://www.bing.com/search?q={encoded}"


def discover_browser_executable() -> Path | None:
    """Locate Microsoft Edge or Google Chrome on Windows (zero bundled binaries)."""
    candidates: list[Path] = []
    for exe_name in ("msedge", "msedge.exe", "chrome", "chrome.exe"):
        found = shutil.which(exe_name)
        if found:
            candidates.append(Path(found))

    program_files = [
        os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
        os.environ.get("PROGRAMFILES", r"C:\Program Files"),
        os.environ.get("LOCALAPPDATA", ""),
    ]
    rel_paths = (
        Path("Microsoft") / "Edge" / "Application" / "msedge.exe",
        Path("Google") / "Chrome" / "Application" / "chrome.exe",
    )
    for base in program_files:
        if not base:
            continue
        for rel in rel_paths:
            candidates.append(Path(base) / rel)

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def cmdline_uses_profile_dir(cmdline: str | None, profile_dir: Path) -> bool:
    """Verify ``cmdline`` explicitly carries ``--user-data-dir=<profile_dir>`` (exact boundary)."""
    if not cmdline:
        return False
    norm_expected = os.path.normcase(os.path.normpath(str(profile_dir.resolve())))
    # Match --user-data-dir="path" or --user-data-dir=path up to quote/whitespace/end.
    pattern = re.compile(r'--user-data-dir=(?:"([^"]+)"|(\S+))', re.IGNORECASE)
    for match in pattern.finditer(cmdline):
        raw_val = match.group(1) if match.group(1) is not None else match.group(2)
        if not raw_val:
            continue
        candidate = os.path.normcase(os.path.normpath(raw_val))
        if candidate == norm_expected:
            return True
    return False


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


def read_process_cmdline_win32(pid: int) -> str | None:
    """Read a live Windows process command line via ``NtQueryInformationProcess(60)``."""
    if sys.platform != "win32" or pid <= 0:
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE,
        wintypes.ULONG,
        wintypes.LPVOID,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        buf_size = 4096
        for _ in range(2):
            buf = (ctypes.c_ubyte * buf_size)()
            ret_len = wintypes.ULONG(0)
            status = int(
                ntdll.NtQueryInformationProcess(
                    handle,
                    _PROCESS_COMMAND_LINE_INFORMATION,
                    ctypes.byref(buf),
                    buf_size,
                    ctypes.byref(ret_len),
                )
            ) & 0xFFFFFFFF
            if status == 0:
                us = _UNICODE_STRING.from_buffer(buf)
                char_count = int(us.Length) // 2
                if char_count <= 0 or not us.Buffer:
                    return ""
                return ctypes.wstring_at(int(us.Buffer), char_count)
            if status in (
                _STATUS_INFO_LENGTH_MISMATCH,
                _STATUS_BUFFER_TOO_SMALL,
                _STATUS_BUFFER_OVERFLOW,
            ) and ret_len.value > buf_size:
                buf_size = int(ret_len.value) + 64
                continue
            return None
        return None
    finally:
        k32.CloseHandle(handle)


def _resume_suspended_pid_win32(pid: int) -> None:
    if sys.platform != "win32":
        return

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

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)]
    k32.Thread32First.restype = wintypes.BOOL
    k32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)]
    k32.Thread32Next.restype = wintypes.BOOL
    k32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenThread.restype = wintypes.HANDLE
    k32.ResumeThread.argtypes = [wintypes.HANDLE]
    k32.ResumeThread.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    snapshot = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = _ThreadEntry(dwSize=ctypes.sizeof(_ThreadEntry))
        if not k32.Thread32First(snapshot, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        while entry.th32OwnerProcessID != pid:
            if not k32.Thread32Next(snapshot, ctypes.byref(entry)):
                raise ctypes.WinError(ctypes.get_last_error())
        thread = k32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
        if not thread:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if k32.ResumeThread(thread) != 1:
                raise OSError("Failed to resume suspended isolated browser main thread")
        finally:
            k32.CloseHandle(thread)
    finally:
        k32.CloseHandle(snapshot)


def _find_isolated_browser_window_win32(
    launched_pid: int,
    profile_dir: Path,
    cmdline_reader: Callable[[int], str | None],
) -> tuple[int, int] | None:
    if sys.platform != "win32":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    matches: list[tuple[int, int]] = []
    cmdline_cache: dict[int, str | None] = {}

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        if (rect.right - rect.left) <= 0 or (rect.bottom - rect.top) <= 0:
            return True
        pid_val = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        if pid <= 0:
            return True
        if pid not in cmdline_cache:
            cmdline_cache[pid] = cmdline_reader(pid)
        if cmdline_uses_profile_dir(cmdline_cache[pid], profile_dir):
            matches.append((int(hwnd), pid))
            if pid == launched_pid:
                return False
        return True

    user32.EnumWindows(enum_proc_type(_callback), 0)
    if not matches:
        return None
    for hwnd, pid in matches:
        if pid == launched_pid:
            return (hwnd, pid)
    return matches[0]


def _remove_dir_best_effort(path: Path) -> None:
    if not path.exists():
        return
    for attempt in range(5):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        if attempt < 4:
            time.sleep(0.02)


class IsolatedBrowserController:
    """Launch and tear down per-session isolated Edge/Chrome windows under ``Win32JobObject``.

    Safety guarantees (v4.0 P0-4, P0-5):
    - Creates a fresh ephemeral ``~/.lingpaw/browser-profiles/session-<id>/`` profile per session
      (zero personal cookies, passwords, or logged-in accounts).
    - Assigns the launched browser process to a ``Win32JobObject`` (``KILL_ON_JOB_CLOSE``).
    - Verifies both window PID and process command line contains ``--user-data-dir=<session_dir>``
      before calling ``grant_manager.attach_owned_auxiliary_window(grant_id, hwnd, pid)``.
    - Registers a ``StopSignal`` callback so emergency stop terminates the JobObject and deletes
      the ephemeral profile directory in ``< 50ms``.
    """

    def __init__(
        self,
        *,
        stop_signal: StopSignal,
        grant_manager: TaskScopeGrantManager,
        profiles_root: Path | None = None,
        allow_research_browser: bool = True,
        browser_executable: Path | None = None,
        job_factory: Callable[[], JobObjectLike] | None = None,
        process_spawner: Callable[[Sequence[str]], SpawnedProcessLike] | None = None,
        window_finder: Callable[[int, Path], tuple[int, int] | None] | None = None,
        cmdline_reader: Callable[[int], str | None] | None = None,
        window_wait_timeout_s: float = 8.0,
        poll_interval_s: float = 0.05,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stop = stop_signal
        self._grants = grant_manager
        self._profiles_root = (
            profiles_root.resolve() if profiles_root is not None else _DEFAULT_PROFILES_ROOT
        )
        self._allow_research_browser = bool(allow_research_browser)
        self._browser_executable = browser_executable
        self._job_factory: Callable[[], JobObjectLike] = (
            job_factory if job_factory is not None else Win32JobObject
        )
        self._process_spawner = process_spawner
        self._cmdline_reader = (
            cmdline_reader if cmdline_reader is not None else read_process_cmdline_win32
        )
        self._window_finder = window_finder
        self._window_wait_timeout_s = max(0.05, float(window_wait_timeout_s))
        self._poll_interval_s = max(0.005, float(poll_interval_s))
        self._clock = clock

        self._lock = threading.RLock()
        self._job: JobObjectLike | None = None
        self._session: IsolatedBrowserSession | None = None
        self._closed_permanently = False
        self._stop.register_callback(self._on_stop)

    @property
    def active_session(self) -> IsolatedBrowserSession | None:
        with self._lock:
            return self._session

    @property
    def allow_research_browser(self) -> bool:
        return self._allow_research_browser

    def _on_stop(self, _reason: str, _session: int) -> None:
        self._close_impl(nonblocking_rmtree=True)

    def _default_spawn_in_job(
        self, command: Sequence[str], job: JobObjectLike
    ) -> SpawnedProcessLike:
        if self._process_spawner is not None:
            proc = self._process_spawner(command)
            job.assign(int(proc.pid))
            return proc

        flags = _CREATE_SUSPENDED if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        try:
            job.assign(int(proc.pid))
            if sys.platform == "win32":
                _resume_suspended_pid_win32(int(proc.pid))
        except BaseException:
            with contextlib.suppress(Exception):
                proc.kill()
            raise
        return proc

    def _find_window(self, launched_pid: int, profile_dir: Path) -> tuple[int, int] | None:
        if self._window_finder is not None:
            return self._window_finder(launched_pid, profile_dir)
        return _find_isolated_browser_window_win32(
            launched_pid, profile_dir, self._cmdline_reader
        )

    def _cleanup_resources(
        self,
        *,
        job: JobObjectLike | None,
        profile_dir: Path | None,
        grant_id: str | None = None,
        hwnd: int | None = None,
        pid: int | None = None,
        nonblocking_rmtree: bool = False,
    ) -> None:
        if grant_id is not None and hwnd is not None and hwnd > 0:
            with contextlib.suppress(Exception):
                self._grants.detach_owned_auxiliary_window(grant_id, hwnd, pid)
        if job is not None:
            with contextlib.suppress(Exception):
                job.terminate()
            with contextlib.suppress(Exception):
                job.close()
        if profile_dir is not None:
            if nonblocking_rmtree:
                shutil.rmtree(profile_dir, ignore_errors=True)
                if profile_dir.exists():
                    threading.Thread(
                        target=_remove_dir_best_effort,
                        args=(profile_dir,),
                        name="lingpaw-browser-profile-cleanup",
                        daemon=True,
                    ).start()
            else:
                _remove_dir_best_effort(profile_dir)

    def open(self, url_or_query: str, *, grant_id: str) -> IsolatedBrowserSession:
        """Launch an ephemeral isolated browser bound to ``grant_id`` and attach ``(hwnd, pid)``."""
        if not self._allow_research_browser:
            raise PermissionError("Isolated research browser is disabled for this session")
        if self._stop.is_stopped:
            raise InterruptedError("Cannot open isolated browser after stop")
        grant = self._grants.current_grant()
        if grant is None or grant.grant_id != grant_id or grant.policy != "window_allowlist":
            raise PermissionError("Active window_allowlist grant required to open browser")

        target_url = normalize_browser_target(url_or_query)
        executable = self._browser_executable or discover_browser_executable()
        if executable is None:
            raise FileNotFoundError("No supported browser executable (Edge/Chrome) found")

        with self._lock:
            if self._session is not None:
                self.close()

            short_grant = re.sub(r"[^a-zA-Z0-9_-]", "", grant_id)[-8:] or "session"
            session_id = f"session-{short_grant}-{uuid4().hex[:8]}"
            profile_dir = (self._profiles_root / session_id).resolve()
            profile_dir.mkdir(parents=True, exist_ok=True)

            command = [
                str(executable),
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--new-window",
                target_url,
            ]
            job = self._job_factory()
            try:
                proc = self._default_spawn_in_job(command, job)
                launched_pid = int(proc.pid)
                self._job = job
            except BaseException:
                self._cleanup_resources(job=job, profile_dir=profile_dir)
                raise

        try:
            deadline = self._clock() + self._window_wait_timeout_s
            found: tuple[int, int] | None = None
            while True:
                if self._stop.is_stopped:
                    raise InterruptedError("Isolated browser launch aborted by stop")
                found = self._find_window(launched_pid, profile_dir)
                if found is not None:
                    break
                if self._clock() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for isolated browser window (pid={launched_pid})"
                    )
                if self._stop.event.wait(self._poll_interval_s):
                    raise InterruptedError("Isolated browser launch aborted by stop")

            hwnd, win_pid = int(found[0]), int(found[1])
            if hwnd <= 0 or win_pid <= 0:
                raise RuntimeError(f"Invalid isolated browser window identity: {found!r}")

            cmdline = self._cmdline_reader(win_pid)
            if not cmdline_uses_profile_dir(cmdline, profile_dir):
                raise PermissionError(
                    "Browser window process command line does not match session profile dir; "
                    "refusing auxiliary grant attachment"
                )

            with self._lock:
                if self._stop.is_stopped or self._job is not job:
                    raise InterruptedError("Isolated browser launch aborted by stop")
                if not self._grants.attach_owned_auxiliary_window(grant_id, hwnd, win_pid):
                    raise PermissionError("Failed to attach auxiliary window to active grant")

                session = IsolatedBrowserSession(
                    session_id=session_id,
                    grant_id=grant_id,
                    profile_dir=profile_dir,
                    executable=executable,
                    hwnd=hwnd,
                    pid=win_pid,
                    url=target_url,
                    launched_at_mono=self._clock(),
                )
                self._session = session
                return session
        except BaseException:
            with self._lock:
                if self._job is job:
                    self._job = None
            self._cleanup_resources(job=job, profile_dir=profile_dir)
            raise

    def _close_impl(self, *, nonblocking_rmtree: bool) -> None:
        with self._lock:
            job = self._job
            session = self._session
            self._job = None
            self._session = None

        self._cleanup_resources(
            job=job,
            profile_dir=session.profile_dir if session is not None else None,
            grant_id=session.grant_id if session is not None else None,
            hwnd=session.hwnd if session is not None else None,
            pid=session.pid if session is not None else None,
            nonblocking_rmtree=nonblocking_rmtree,
        )

    def close(self) -> None:
        """Terminate JobObject, detach auxiliary window, and delete ephemeral profile dir."""
        self._close_impl(nonblocking_rmtree=False)

    def shutdown(self) -> None:
        """Close active session and unregister the ``StopSignal`` callback."""
        if not self._closed_permanently:
            self._closed_permanently = True
            self._stop.unregister_callback(self._on_stop)
        self.close()


__all__ = [
    "IsolatedBrowserController",
    "IsolatedBrowserSession",
    "JobObjectLike",
    "SpawnedProcessLike",
    "cmdline_uses_profile_dir",
    "discover_browser_executable",
    "normalize_browser_target",
    "read_process_cmdline_win32",
]
