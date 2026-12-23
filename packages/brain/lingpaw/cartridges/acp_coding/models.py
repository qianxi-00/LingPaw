"""ACP task state and event records."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from lingpaw.cartridges.base import CartridgeEvent
from lingpaw.logging_redaction import redact_text

SUPPORTED_ACP_PROTOCOL_VERSIONS = ("1", "2025-01", "2")
PermissionActionKind = Literal["read_only", "write_or_exec", "irreversible"]
PermissionOutcome = Literal["approved", "denied", "timed_out_denied", "cancelled"]
EventPolicy = Literal["silent_context", "queued_bubble", "hard_pause"]
EventSink = Callable[[str, str, EventPolicy], None]


def compact(text: str) -> str:
    return " ".join(redact_text(text).split())[:240]


@dataclass(frozen=True, slots=True)
class AcpCapabilities:
    load_session: bool = False
    prompt_capabilities: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AcpInitializeResult:
    protocol_version: str
    capabilities: AcpCapabilities


class AcpTaskStatus(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    WAITING_PERMISSION = "waiting_permission"
    COMPLETED = "completed"
    DENIED = "denied"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class PermissionRequest:
    request_id: str | int
    session_id: str
    action_kind: PermissionActionKind
    action_summary: str
    confirm_id: str = field(default_factory=lambda: str(uuid4()), init=False)
    expires_at_mono_ms: int | None = None

    def confirm_request(self) -> dict[str, object]:
        """Control v2 payload. A read-only wait has no automatic expiry."""
        return {
            "confirm_id": self.confirm_id,
            "cartridge_id": "acp_coding",
            "expires_at_mono_ms": self.expires_at_mono_ms or (2**53 - 1),
            "action_summary": compact(self.action_summary),
            "risk_reason": f"{self.action_kind}; workspace policy only, not an OS sandbox",
            "roi_norm_box": None,
        }


@dataclass(slots=True)
class AcpTaskRecord:
    """Workspace scoping is an application check, not OS filesystem isolation."""

    task_id: str
    workspace_path: str
    os_sandbox_enforced: bool = field(default=False, init=False)
    status: AcpTaskStatus = AcpTaskStatus.STARTING
    summary: str = ""
    events: deque[CartridgeEvent] = field(default_factory=lambda: deque(maxlen=64))

    def record(self, kind: str, summary: str, policy: EventPolicy) -> CartridgeEvent:
        self.summary = compact(summary)
        event = CartridgeEvent(
            event_id=uuid4().hex,
            cartridge_id="acp_coding",
            timestamp_mono=time.monotonic(),
            event_type=kind,
            summary_text=f"{self.task_id}: {self.summary}",
            policy=policy,
        )
        self.events.append(event)
        return event

    def snapshot(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "workspace_path": self.workspace_path,
            "os_sandbox_enforced": self.os_sandbox_enforced,
            "status": self.status.value,
            "summary": self.summary,
        }
