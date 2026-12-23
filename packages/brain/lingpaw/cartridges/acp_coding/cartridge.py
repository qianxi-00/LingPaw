"""Workspace-scoped coding tasks. The host owns grants and executable configuration."""

from __future__ import annotations

import asyncio
import inspect
from collections import Counter, deque
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from lingpaw.cartridges.base import (
    CartridgeEvent,
    CartridgeManifest,
    CartridgeToolDescriptor,
    EnvironmentCartridge,
    PreDispatchVerdict,
)
from lingpaw.safety.stop_signal import StopSignal

from .acp_bridge import AcpStdioBridge, CliReadOnlyFallbackBridge, CodingAgentBridge
from .models import (
    AcpTaskRecord,
    AcpTaskStatus,
    EventPolicy,
)
from .permission_gate import AcpPermissionGate, ConfirmCallback

_Tool = Callable[..., Coroutine[Any, Any, object]]
_DEFAULT_TOOL_SIGNATURE = (
    "spawn_task(prompt, workspace_path=None), get_task_status(task_id), "
    "cancel_task(task_id). Workspace path checks are not an OS sandbox."
)
_LIVE_STATUSES = frozenset(
    {
        AcpTaskStatus.STARTING.value,
        AcpTaskStatus.RUNNING.value,
        AcpTaskStatus.WAITING_PERMISSION.value,
    }
)
_ALL_STATUSES = frozenset(status.value for status in AcpTaskStatus)


class AcpCodingCartridge(EnvironmentCartridge):
    """One trusted workspace grant and stop epoch; never an OS filesystem sandbox."""

    def __init__(
        self,
        command: Sequence[str],
        workspace_path: Path,
        stop_signal: StopSignal,
        confirm: ConfirmCallback | None = None,
        *,
        cli_read_only: bool = False,
        permission_timeout_s: float = 60.0,
        wait_indefinitely_for_readonly: bool = True,
    ) -> None:
        if not workspace_path.is_absolute() or not workspace_path.is_dir():
            raise ValueError("An absolute, existing workspace is required")
        if not cli_read_only and confirm is None:
            raise ValueError("ACP requires an explicit confirmation callback")
        if isinstance(command, str) or not command:
            raise ValueError("Expected a configured executable and arguments")
        self._command = tuple(command)
        self._root = workspace_path.resolve(strict=True)
        self._stop = stop_signal
        self._epoch = stop_signal.session_counter
        self._confirm = confirm
        self._cli = cli_read_only
        self._timeout = permission_timeout_s
        self._wait_readonly = wait_indefinitely_for_readonly
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._records: dict[str, AcpTaskRecord] = {}
        self._active: dict[str, tuple[CodingAgentBridge, asyncio.Task[None]]] = {}
        self._events: deque[CartridgeEvent] = deque(maxlen=256)
        self._tools: dict[str, _Tool] = {
            "spawn_task": self.spawn_task,
            "get_task_status": self.get_task_status,
            "cancel_task": self.cancel_task,
        }

    @property
    def manifest(self) -> CartridgeManifest:
        signature = _DEFAULT_TOOL_SIGNATURE
        if self._cli:
            signature += " CLI: read-only analysis; no per-action approval."
        return CartridgeManifest(
            cartridge_id="acp_coding",
            display_name="ACP Coding",
            compact_tool_signature=signature,
            grant_policy="workspace_scoped",
        )

    @property
    def _stopped(self) -> bool:
        return self._closed or self._stop.is_stopped or self._stop.session_counter != self._epoch

    def _workspace(self, workspace_path: str | Path | None) -> Path:
        path = self._root if workspace_path is None else self._root / workspace_path
        path = path.resolve(strict=True)
        if not path.is_dir() or not path.is_relative_to(self._root):
            raise ValueError("Outside the authorized workspace")
        return path

    def pre_dispatch_guard(
        self,
        tool_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        latest_meta: Mapping[str, Any],
    ) -> PreDispatchVerdict:
        if self._stopped:
            return PreDispatchVerdict(allow=False, abort_reason="stopped", hard_stop=True)
        if tool_name not in self._tools:
            return PreDispatchVerdict(allow=False, abort_reason="unknown_tool")
        try:
            bound = inspect.signature(self._tools[tool_name]).bind(*args, **kwargs)
            if tool_name == "spawn_task":
                prompt = bound.arguments["prompt"]
                if not isinstance(prompt, str) or not prompt.strip():
                    raise ValueError("Missing prompt")
                self._workspace(bound.arguments.get("workspace_path"))
            elif tool_name == "cancel_task":
                record = self._records[bound.arguments["task_id"]]
                if not Path(record.workspace_path).resolve(strict=False).is_relative_to(self._root):
                    raise ValueError("Outside the authorized workspace")
            else:
                self._workspace(self._records[bound.arguments["task_id"]].workspace_path)
        except (KeyError, OSError, TypeError, ValueError, RuntimeError):
            return PreDispatchVerdict(allow=False, abort_reason="invalid_task_or_workspace")
        return PreDispatchVerdict(allow=True)

    def _handler(self, tool: _Tool) -> Callable[..., Any]:
        """A PTC worker receives a concurrent future; the Brain loop awaits directly."""
        def submit(*args: Any, **kwargs: Any) -> object:
            current = None
            with suppress(RuntimeError):
                current = asyncio.get_running_loop()
            if current is not None and (self._loop is None or current is self._loop):
                return tool(*args, **kwargs)
            if self._loop is None or not self._loop.is_running():
                raise RuntimeError("Bind cartridge to the Brain loop before PTC dispatch")
            return asyncio.run_coroutine_threadsafe(tool(*args, **kwargs), self._loop)

        return submit

    def get_ptc_toolbox(self) -> Mapping[str, CartridgeToolDescriptor]:
        if self._loop is None:
            with suppress(RuntimeError):
                self._loop = asyncio.get_running_loop()
        return {
            name: CartridgeToolDescriptor(
                name,
                self._handler(tool),
                "read_only" if name == "get_task_status" else "side_effect_mutating",
            )
            for name, tool in self._tools.items()
        }

    def _emit(
        self, record: AcpTaskRecord, kind: str, summary: str, policy: EventPolicy
    ) -> None:
        if kind == "permission_requested":
            record.status = AcpTaskStatus.WAITING_PERMISSION
        elif kind == "permission_approved":
            record.status = AcpTaskStatus.RUNNING
        self._events.append(record.record(kind, summary, policy))

    async def spawn_task(self, prompt: str, workspace_path: str | Path | None = None) -> str:
        self._loop = asyncio.get_running_loop()
        verdict = self.pre_dispatch_guard("spawn_task", (prompt, workspace_path), {}, {})
        if not verdict.allow:
            raise PermissionError(verdict.abort_reason)
        cwd = self._workspace(workspace_path)
        record = AcpTaskRecord(uuid4().hex, str(cwd))

        def emit(kind: str, summary: str, policy: EventPolicy) -> None:
            self._emit(record, kind, summary, policy)

        bridge: CodingAgentBridge
        if self._cli:
            bridge = CliReadOnlyFallbackBridge(self._command, cwd, self._stop, event_sink=emit)
        else:
            if self._confirm is None:
                raise PermissionError("Confirmation unavailable")
            gate = AcpPermissionGate(
                self._stop,
                self._confirm,
                timeout_s=self._timeout,
                wait_indefinitely_for_readonly=self._wait_readonly,
            )
            bridge = AcpStdioBridge(self._command, cwd, gate, event_sink=emit)
        self._records[record.task_id] = record
        self._active[record.task_id] = (
            bridge, asyncio.create_task(self._run(record, bridge, prompt))
        )
        return record.task_id

    async def _run(self, record: AcpTaskRecord, bridge: CodingAgentBridge, prompt: str) -> None:
        try:
            if self._stopped:
                raise asyncio.CancelledError
            await bridge.start()
            record.status = AcpTaskStatus.RUNNING
            self._emit(record, "task_started", "running", "silent_context")
            summary = await bridge.send_prompt(prompt)
            if self._stopped:
                raise asyncio.CancelledError
            record.status = AcpTaskStatus.COMPLETED
            self._emit(record, "task_completed", summary, "queued_bubble")
        except asyncio.CancelledError:
            record.status = AcpTaskStatus.CANCELLED
            self._emit(record, "task_cancelled", "cancelled", "hard_pause")
        except PermissionError as exc:
            record.status = AcpTaskStatus.DENIED
            self._emit(record, "task_denied", str(exc), "hard_pause")
        except Exception as exc:
            record.status = AcpTaskStatus.FAILED
            self._emit(record, "task_failed", type(exc).__name__, "queued_bubble")
        finally:
            try:
                await bridge.close()
            except Exception as exc:
                record.status = AcpTaskStatus.FAILED
                self._emit(record, "cleanup_failed", type(exc).__name__, "hard_pause")
            finally:
                self._active.pop(record.task_id, None)

    async def get_task_status(self, task_id: str) -> dict[str, object]:
        return self._records[task_id].snapshot()

    async def cancel_task(self, task_id: str) -> dict[str, object]:
        active = self._active.get(task_id)
        if active:
            bridge, runner = active
            await bridge.cancel()
            await runner
        return await self.get_task_status(task_id)

    async def close(self) -> None:
        self._closed = True
        results = await asyncio.gather(
            *(self.cancel_task(key) for key in tuple(self._active)), return_exceptions=True
        )
        if any(isinstance(result, BaseException) for result in results):
            raise RuntimeError("Coding task cleanup failed")

    async def capture_and_extract(self) -> tuple[bytes, dict[str, Any], list[CartridgeEvent]]:
        self._loop = asyncio.get_running_loop()
        events = list(self._events)
        self._events.clear()
        return b"", {
            "workspace_path": str(self._root),
            "os_sandbox_enforced": False,
            "read_only": self._cli,
            "per_action_approval": not self._cli,
            "tasks": {key: record.snapshot() for key, record in self._records.items()},
        }, events

    async def verify_and_summarize(
        self,
        before_meta: Mapping[str, Any],
        after_meta: Mapping[str, Any],
        raw_log: Sequence[Mapping[str, Any]],
    ) -> str:
        """Summarize observed lifecycle changes, never infer writes from an agent's prose."""
        before = before_meta.get("tasks", {})
        after = after_meta.get("tasks")
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            return "acp: uncertain"
        counts: Counter[str] = Counter()
        for task_id, snapshot in after.items():
            record = self._records.get(task_id)
            if record is None or not isinstance(snapshot, Mapping):
                return "acp: uncertain"
            status = snapshot.get("status")
            if (
                snapshot.get("task_id") != record.task_id
                or snapshot.get("workspace_path") != record.workspace_path
                or snapshot.get("os_sandbox_enforced") is not False
                or not isinstance(status, str)
                or status not in _ALL_STATUSES
            ):
                return "acp: uncertain"
            if record.snapshot() != snapshot and status not in _LIVE_STATUSES:
                return "acp: uncertain"
            if before.get(task_id) != snapshot:
                counts[status] += 1
        changes = " ".join(f"{status}={count}" for status, count in counts.items())
        return "acp: " + (changes or "unchanged")
