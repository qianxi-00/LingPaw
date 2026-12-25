"""Human-issued, session-bound task authorization. Path checks are not an OS sandbox."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from uuid import uuid4

from lingpaw.core.safety.runtime_bridge import TERMINAL_PHASES, StopSignal

GrantPolicy = Literal["single_match", "window_allowlist", "workspace_scoped"]


def _absolute_path(path: str | Path) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError("Workspace paths must be absolute")
    return candidate.resolve()


@dataclass(frozen=True, slots=True)
class TaskScopeGrant:
    grant_id: str
    policy: GrantPolicy
    label: str
    allowed_windows: tuple[str, ...]
    workspace_path: str | None
    issued_at_mono: float
    session_counter: int
    os_sandbox_enforced: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        if not self.label.strip():
            raise ValueError("A grant requires a nonblank label")
        if self.policy not in ("single_match", "window_allowlist", "workspace_scoped"):
            raise ValueError("Unknown grant policy")
        if not isinstance(self.allowed_windows, tuple) or any(
            not isinstance(title, str) or not title.strip() for title in self.allowed_windows
        ):
            raise ValueError("Expected a tuple of exact, nonblank window titles")
        if (self.policy == "window_allowlist") != bool(self.allowed_windows):
            raise ValueError("Only a window grant requires a nonempty allowlist")
        if (self.policy == "workspace_scoped") != (self.workspace_path is not None):
            raise ValueError("Only a workspace grant requires a workspace path")
        if self.workspace_path is not None:
            object.__setattr__(self, "workspace_path", str(_absolute_path(self.workspace_path)))

    def is_window_allowed(self, title: str) -> bool:
        return title in self.allowed_windows

    def is_workspace_path_allowed(self, path: str | Path) -> bool:
        if self.workspace_path is None:
            return False
        try:
            return _absolute_path(path).is_relative_to(self.workspace_path)
        except (OSError, RuntimeError, TypeError, ValueError):
            return False


class TaskScopeGrantManager:
    """One active grant. A stop or a new session invalidates even a cached grant ID."""

    def __init__(self, stop_signal: StopSignal) -> None:
        self._stop = stop_signal
        self._lock = threading.Lock()
        self._grant: TaskScopeGrant | None = None
        self._last_revoke_reason: str | None = None
        self._aux_windows: dict[str, set[tuple[int, int]]] = {}
        stop_signal.register_callback(self._on_stop)

    def _clear_if_stale_locked(self) -> TaskScopeGrant | None:
        if (
            self._grant is None
            or self._grant.session_counter != self._stop.session_counter
            or self._stop.is_stopped
        ):
            self._aux_windows.clear()
            return None
        return self._grant

    def issue(
        self,
        policy: GrantPolicy,
        label: str,
        *,
        allowed_windows: tuple[str, ...] = (),
        workspace_path: str | Path | None = None,
    ) -> TaskScopeGrant:
        session = self._stop.session_counter
        grant = TaskScopeGrant(
            grant_id=f"grant-{uuid4().hex}",
            policy=policy,
            label=label.strip(),
            allowed_windows=allowed_windows,
            workspace_path=str(workspace_path) if workspace_path is not None else None,
            issued_at_mono=time.monotonic(),
            session_counter=session,
        )
        with self._lock:
            if session != self._stop.session_counter or self._stop.is_stopped:
                raise InterruptedError("Cannot issue a grant for a stopped or stale session")
            self._grant = grant
            self._aux_windows.clear()
            self._last_revoke_reason = None
        return grant

    def current_grant(self) -> TaskScopeGrant | None:
        with self._lock:
            return self._clear_if_stale_locked()

    def attach_owned_auxiliary_window(self, grant_id: str, hwnd: int, pid: int) -> bool:
        """Bind a session-owned auxiliary window `(hwnd, pid)` to the active window grant."""
        if (
            type(hwnd) is not int
            or type(pid) is not int
            or hwnd <= 0
            or pid <= 0
        ):
            raise ValueError(f"hwnd and pid must be positive ints, got hwnd={hwnd!r}, pid={pid!r}")
        with self._lock:
            grant = self._clear_if_stale_locked()
            if (
                grant is None
                or grant.grant_id != grant_id
                or grant.policy != "window_allowlist"
            ):
                return False
            self._aux_windows.setdefault(grant_id, set()).add((hwnd, pid))
            return True

    def detach_owned_auxiliary_window(
        self, grant_id: str, hwnd: int, pid: int | None = None
    ) -> None:
        """Remove a previously attached auxiliary window from the active grant."""
        with self._lock:
            pairs = self._aux_windows.get(grant_id)
            if not pairs:
                return
            if pid is not None:
                pairs.discard((int(hwnd), int(pid)))
            else:
                pairs.difference_update({pair for pair in pairs if pair[0] == int(hwnd)})
            if not pairs:
                self._aux_windows.pop(grant_id, None)

    def list_auxiliary_windows(self, grant_id: str | None = None) -> tuple[tuple[int, int], ...]:
        """Return currently attached `(hwnd, pid)` auxiliary windows for the active grant."""
        with self._lock:
            grant = self._clear_if_stale_locked()
            if grant is None:
                return ()
            target_id = grant.grant_id if grant_id is None else grant_id
            if target_id != grant.grant_id:
                return ()
            return tuple(sorted(self._aux_windows.get(target_id, set())))

    def _is_aux_allowed_locked(
        self, grant: TaskScopeGrant, hwnd: int | None, pid: int | None
    ) -> bool:
        if type(hwnd) is not int or type(pid) is not int or hwnd <= 0 or pid <= 0:
            return False
        return (hwnd, pid) in self._aux_windows.get(grant.grant_id, set())

    def is_auxiliary_window_allowed(
        self,
        grant_id: str | None,
        *,
        hwnd: int | None,
        pid: int | None,
    ) -> bool:
        with self._lock:
            grant = self._clear_if_stale_locked()
            if grant is None or grant.grant_id != grant_id:
                return False
            return self._is_aux_allowed_locked(grant, hwnd, pid)

    def validate(
        self,
        grant_id: str | None,
        *,
        window_title: str | None = None,
        hwnd: int | None = None,
        pid: int | None = None,
        workspace_path: str | Path | None = None,
    ) -> bool:
        """Validate the ID and any requested scope, rechecking after filesystem I/O."""
        with self._lock:
            grant = self._clear_if_stale_locked()
            if grant is None or grant.grant_id != grant_id:
                return False
            if window_title is not None or hwnd is not None or pid is not None:
                title_ok = (
                    isinstance(window_title, str)
                    and bool(window_title)
                    and grant.is_window_allowed(window_title)
                )
                aux_ok = self._is_aux_allowed_locked(grant, hwnd, pid)
                if not (title_ok or aux_ok):
                    return False
        return (
            (workspace_path is None or grant.is_workspace_path_allowed(workspace_path))
            and grant is self.current_grant()
        )

    def is_window_allowed(
        self,
        title: str | None,
        *,
        hwnd: int | None = None,
        pid: int | None = None,
    ) -> bool:
        with self._lock:
            grant = self._clear_if_stale_locked()
            if grant is None:
                return False
            title_ok = isinstance(title, str) and bool(title) and grant.is_window_allowed(title)
            aux_ok = self._is_aux_allowed_locked(grant, hwnd, pid)
            return title_ok or aux_ok

    def is_workspace_path_allowed(self, path: str | Path) -> bool:
        grant = self.current_grant()
        return (
            grant is not None
            and grant.is_workspace_path_allowed(path)
            and grant is self.current_grant()
        )

    def revoke(self, reason: str) -> None:
        with self._lock:
            self._grant = None
            self._aux_windows.clear()
            self._last_revoke_reason = reason

    @property
    def last_revoke_reason(self) -> str | None:
        with self._lock:
            return self._last_revoke_reason

    def _on_stop(self, reason: str, session: int) -> None:
        with self._lock:
            if self._grant is not None and self._grant.session_counter < session:
                self._grant = None
                self._aux_windows.clear()
                self._last_revoke_reason = reason
            elif self._grant is None:
                self._aux_windows.clear()

    def on_phase_transition(self, phase: str) -> None:
        if phase in TERMINAL_PHASES:
            self.revoke(f"phase_transition:{phase}")
