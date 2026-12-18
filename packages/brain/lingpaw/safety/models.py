"""Shared M0-B safety domain models, protocols, and single-match grant manager."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Protocol, TypeAlias, runtime_checkable


class MatchPhase(StrEnum):
    """Observation-driven match lifecycle phases (plan §3.3)."""

    IDLE = "idle"
    AUTHORIZED = "authorized"
    LOBBY = "lobby"
    QUEUE_SEARCHING = "queue_searching"
    QUEUE_ACCEPT = "queue_accept"
    LOADING = "loading"
    ENCOUNTER_OR_PORTAL = "encounter_or_portal"
    CAROUSEL = "carousel"
    AUGMENT_OR_ANVIL = "augment_or_anvil"
    PVE_PREP = "pve_prep"
    PVP_PREP = "pvp_prep"
    COMBAT = "combat"
    END_SCREEN = "end_screen"
    KNOWN_POPUP = "known_popup"
    DISCONNECTED = "disconnected"
    PAUSED_UNKNOWN = "paused_unknown"
    STOPPED = "stopped"
    HARD_STOPPED = "hard_stopped"


class VerifyStatus(StrEnum):
    """Four-state action feedback verification outcomes (plan §3.2 B)."""

    VERIFIED = "verified"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"
    CANCELLED = "cancelled"


class ActionKind(StrEnum):
    """Supported low-level semantic touch gesture kinds."""

    TAP = "tap"
    DRAG = "drag"
    WAIT = "wait"


@dataclass(frozen=True)
class TargetSignature:
    """Deterministic identity of the UI target verified right before dispatch."""

    label: str
    slot_index: int | None = None
    expected_text: str | None = None
    expected_cost: int | None = None
    token: str | None = None


@dataclass(frozen=True)
class SemanticAction:
    """Validated semantic touch action executed by the single-consumer executor."""

    kind: ActionKind
    name: str
    x: int
    y: int
    end_x: int | None = None
    end_y: int | None = None
    contact: int = 1
    drag_steps: int = 8
    step_delay_s: float = 0.012
    is_resource_or_irreversible: bool = False
    hold_ms: float = 0.0
    pickup_hold_ms: float = 0.0
    drop_hover_ms: float = 0.0
    wait_ms: float = 0.0
    batch_step_index: int = 0

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("SemanticAction.name must not be blank")
        if self.contact < 1:
            raise ValueError("SemanticAction.contact must be >= 1 (1-based)")
        if self.drag_steps < 1:
            raise ValueError("SemanticAction.drag_steps must be >= 1")
        if self.step_delay_s < 0.0:
            raise ValueError("SemanticAction.step_delay_s must be >= 0.0")
        if self.hold_ms < 0.0:
            raise ValueError("SemanticAction.hold_ms must be >= 0.0")
        if self.pickup_hold_ms < 0.0:
            raise ValueError("SemanticAction.pickup_hold_ms must be >= 0.0")
        if self.drop_hover_ms < 0.0:
            raise ValueError("SemanticAction.drop_hover_ms must be >= 0.0")
        if self.wait_ms < 0.0:
            raise ValueError("SemanticAction.wait_ms must be >= 0.0")
        if self.batch_step_index < 0:
            raise ValueError("SemanticAction.batch_step_index must be >= 0")
        if self.kind is ActionKind.DRAG and (self.end_x is None or self.end_y is None):
            raise ValueError("DRAG actions must specify both end_x and end_y")


@dataclass(frozen=True)
class ActionEnvelope:
    """Versioned, time-bounded action dispatch envelope (plan §4.2 B, R04)."""

    action_id: str
    action: SemanticAction
    expected_session: int
    frame_id: int
    state_revision: int
    expected_phase: MatchPhase
    expires_at_monotonic: float
    target_identity: TargetSignature
    grant_id: str | None = None


@dataclass(frozen=True)
class StateSnapshot:
    """Immutable perception snapshot used for pre-dispatch re-verification."""

    frame_id: int
    state_revision: int
    phase: MatchPhase
    captured_at_monotonic: float
    target_signatures: dict[str, TargetSignature] = field(default_factory=dict)

    def matches_target(self, sig: TargetSignature) -> bool:
        """Return True iff the snapshot contains an exact match for `sig`."""
        if self.target_signatures.get(sig.label) == sig:
            return True
        return sig in self.target_signatures.values()


@dataclass(frozen=True)
class GrantToken:
    """Immutable token representing human authorization for a single match."""

    grant_id: str
    issued_at_monotonic: float
    match_label: str = "standard_match"


SingleMatchGrant: TypeAlias = GrantToken


class SingleMatchGrantManager:
    """Thread-safe holder enforcing single-match authorization boundaries (plan §2, R07)."""

    AUTO_REVOKE_PHASES: Final[frozenset[MatchPhase]] = frozenset(
        {
            MatchPhase.END_SCREEN,
            MatchPhase.IDLE,
            MatchPhase.STOPPED,
            MatchPhase.HARD_STOPPED,
        }
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._grant: GrantToken | None = None
        self._last_revoke_reason: str | None = None
        self._last_revoked_at_monotonic: float | None = None

    def issue_grant(self, match_label: str = "standard_match") -> GrantToken:
        """Issue a fresh single-match token, replacing any previous grant."""
        cleaned = match_label.strip()
        if not cleaned:
            raise ValueError("match_label must not be blank")
        token = GrantToken(
            grant_id=f"grant-{uuid.uuid4().hex}",
            issued_at_monotonic=time.monotonic(),
            match_label=cleaned,
        )
        with self._lock:
            self._grant = token
            self._last_revoke_reason = None
            self._last_revoked_at_monotonic = None
        return token

    def current_grant(self) -> GrantToken | None:
        """Return the currently active grant token, or None if unauthorized."""
        with self._lock:
            return self._grant

    def is_valid(self, grant_id: str | None) -> bool:
        """Return True iff `grant_id` matches the currently active grant."""
        if not grant_id:
            return False
        with self._lock:
            return self._grant is not None and self._grant.grant_id == grant_id

    def revoke(self, reason: str) -> None:
        """Immediately revoke any active grant and record the reason."""
        now = time.monotonic()
        with self._lock:
            self._grant = None
            self._last_revoke_reason = reason
            self._last_revoked_at_monotonic = now

    def on_phase_transition(self, new_phase: MatchPhase) -> None:
        """Automatically revoke an active grant when entering terminal/stopped phases."""
        if new_phase not in self.AUTO_REVOKE_PHASES:
            return
        now = time.monotonic()
        with self._lock:
            if self._grant is not None:
                self._grant = None
                self._last_revoke_reason = f"phase_transition:{new_phase.value}"
                self._last_revoked_at_monotonic = now

    @property
    def last_revoke_reason(self) -> str | None:
        with self._lock:
            return self._last_revoke_reason

    @property
    def last_revoked_at_monotonic(self) -> float | None:
        with self._lock:
            return self._last_revoked_at_monotonic


class DriverIoError(RuntimeError):
    """Raised when an emulator driver touch I/O call fails."""


@runtime_checkable
class EmulatorDriver(Protocol):
    """Minimal touch-write interface required by IdempotentTouchGuard."""

    def raw_touch_down(self, contact: int, x: int, y: int) -> int: ...

    def raw_touch_up(self, contact: int) -> int: ...


@runtime_checkable
class PerceptionProvider(Protocol):
    """Minimal perception snapshot provider used for pre-dispatch re-verification."""

    def get_latest_snapshot(self) -> StateSnapshot: ...

    def capture_fresh_snapshot(self) -> StateSnapshot: ...


__all__ = [
    "ActionEnvelope",
    "ActionKind",
    "DriverIoError",
    "EmulatorDriver",
    "GrantToken",
    "MatchPhase",
    "PerceptionProvider",
    "SemanticAction",
    "SingleMatchGrant",
    "SingleMatchGrantManager",
    "StateSnapshot",
    "TargetSignature",
    "VerifyStatus",
]
