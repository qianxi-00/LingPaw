"""Loopback-only FastAPI/WebSocket server for LingPaw Brain (plan §4.1, M1)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import secrets
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any, Final, Literal

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from lingpaw.cartridges.base import EnvironmentCartridge
from lingpaw.config import LingPawSettings, get_settings
from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime
from lingpaw.core.runtime.v3_bootstrap import (
    AgentBusyError,
    V3RuntimeBundle,
    build_v3_runtime,
)
from lingpaw.core.safety import (
    ConfirmGate,
    ConfirmRequest,
    ConfirmSource,
    ConfirmStatus,
    NormalizedBox,
    TaskScopeGrant,
    TaskScopeGrantManager,
)
from lingpaw.logging_redaction import configure_logging
from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.models import MatchPhase, StateSnapshot, VerifyStatus
from lingpaw.server import protocol_v2 as v2
from lingpaw.server.audio_ws import (
    LOOPBACK_HOSTS,
    WS_CLOSE_AUTH_FAILED,
    WS_CLOSE_FORBIDDEN_ORIGIN,
    AudioSessionHub,
    AudioUplinkCallback,
    handle_audio_websocket,
    is_loopback_client,
)
from lingpaw.server.protocol import (
    ProtocolValidationError,
    SafetySeverity,
    TakeoverMode,
    build_action_event,
    build_error,
    build_heartbeat_ack,
    build_hello_ack,
    build_safety_alert,
    build_state_update,
    validate_message,
    verify_hello_hmac,
)
from lingpaw.server.six_clocks import SixClocksEntry, SixClocksLogger

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_INTERVAL_MS: Final[int] = 1000
MIN_SCHEMA_HEARTBEAT_TIMEOUT_MS: Final[int] = 200
MAX_SCHEMA_HEARTBEAT_TIMEOUT_MS: Final[int] = 30000

V2VerifyStatus = Literal["verified", "rejected", "uncertain", "cancelled"]
OverlayKind = Literal["box", "arrow", "label"]


async def _maybe_await(result: Awaitable[None] | None) -> None:
    if inspect.isawaitable(result):
        await result


def _clamp_optional(value: str | None, max_len: int) -> str | None:
    if value is None:
        return None
    return value[:max_len]


def _safe_v2_error(seq: int, code: str, message: str) -> dict[str, Any]:
    safe_code = (code.strip() or "protocol_error")[:64]
    safe_message = (message.strip() or "Protocol error")[:400]
    return v2.build_error(seq=seq, code=safe_code, message=safe_message)


def _as_v2_verify_status(verify_status: VerifyStatus | str) -> V2VerifyStatus:
    raw = verify_status.value if isinstance(verify_status, VerifyStatus) else str(verify_status)
    if raw == "verified":
        return "verified"
    if raw == "rejected":
        return "rejected"
    if raw == "uncertain":
        return "uncertain"
    if raw == "cancelled":
        return "cancelled"
    raise ProtocolValidationError(f"Unsupported verify_status '{raw}'")


class _BrainSessionHub:
    """Tracks authenticated Stage WebSocket clients and broadcasts Brain protocol messages."""

    def __init__(
        self,
        runtime: BrainRuntime,
        owner_token: str,
        *,
        six_clocks: SixClocksLogger | None = None,
    ) -> None:
        self.runtime = runtime
        self.owner_token = owner_token
        self.six_clocks = six_clocks
        self._clients: set[WebSocket] = set()
        self._seq: int = 0

    def next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    @property
    def active_client_count(self) -> int:
        return len(self._clients)

    def register(self, websocket: WebSocket) -> None:
        self._clients.add(websocket)

    def unregister(self, websocket: WebSocket) -> None:
        self._clients.discard(websocket)

    def build_current_state_message(
        self,
        *,
        thought_pill: str | None = None,
        active_batch: str | None = None,
        takeover_mode: TakeoverMode | None = None,
        escape_hotkey: str | None = None,
    ) -> dict[str, Any]:
        grant = self.runtime.grant_manager.current_grant()
        snap = self.runtime.visual_pool.get_latest_snapshot()
        eff_pill = self.runtime.thought_pill if thought_pill is None else thought_pill
        eff_batch = self.runtime.active_batch if active_batch is None else active_batch
        eff_mode = self.runtime.takeover_mode if takeover_mode is None else takeover_mode
        eff_hotkey = self.runtime.escape_hotkey if escape_hotkey is None else escape_hotkey
        if eff_hotkey is None and eff_mode == "manual" and self.runtime.is_running:
            eff_hotkey = ""
        return build_state_update(
            seq=self.next_seq(),
            phase=self.runtime.current_phase.value,
            session_counter=self.runtime.stop_signal.session_counter,
            grant_active=grant is not None,
            grant_id=grant.grant_id if grant is not None else None,
            is_stopped=self.runtime.stop_signal.is_stopped,
            last_stop_reason=self.runtime.stop_signal.last_reason,
            frame_id=snap.frame_id,
            state_revision=snap.state_revision,
            thought_pill=eff_pill,
            active_batch=eff_batch,
            takeover_mode=eff_mode,
            escape_hotkey=eff_hotkey,
        )

    async def send_json(self, websocket: WebSocket, message: dict[str, Any]) -> None:
        validated = validate_message(message)
        await websocket.send_text(json.dumps(validated, ensure_ascii=False, separators=(",", ":")))

    async def broadcast(self, message: dict[str, Any]) -> int:
        """Broadcast a validated message to all authenticated clients, pruning dead sockets."""
        validated = validate_message(message)
        encoded = json.dumps(validated, ensure_ascii=False, separators=(",", ":"))
        sent = 0
        dead: list[WebSocket] = []
        for client in list(self._clients):
            try:
                await client.send_text(encoded)
                sent += 1
            except Exception:
                dead.append(client)
        for client in dead:
            self._clients.discard(client)
        return sent

    async def broadcast_state(
        self,
        *,
        thought_pill: str | None = None,
        active_batch: str | None = None,
        takeover_mode: TakeoverMode | None = None,
        escape_hotkey: str | None = None,
    ) -> int:
        """Broadcast an authoritative `state_update` snapshot to all authenticated clients."""
        return await self.broadcast(
            self.build_current_state_message(
                thought_pill=thought_pill,
                active_batch=active_batch,
                takeover_mode=takeover_mode,
                escape_hotkey=escape_hotkey,
            )
        )

    async def broadcast_safety_alert(
        self,
        *,
        severity: SafetySeverity,
        reason: str,
        description: str,
        requires_manual_reset: bool,
        phase: str | None = None,
    ) -> int:
        """Broadcast a `safety_alert` (`paused_unknown` or `hard_stopped`) to all Stage clients."""
        effective_phase = self.runtime.current_phase.value if phase is None else phase
        msg = build_safety_alert(
            seq=self.next_seq(),
            severity=severity,
            phase=effective_phase,
            reason=reason,
            description=description,
            requires_manual_reset=requires_manual_reset,
        )
        return await self.broadcast(msg)

    async def broadcast_action_event(
        self,
        *,
        match_id: str,
        action_id: str,
        action_name: str,
        verify_status: VerifyStatus | str,
        cancel_reason: str | None = None,
        session_counter: int | None = None,
        six_clocks_entry: SixClocksEntry | None = None,
    ) -> int:
        """Broadcast an `action_event` and optionally persist its `SixClocksEntry` JSONL line."""
        status_str = (
            verify_status.value if isinstance(verify_status, VerifyStatus) else str(verify_status)
        )
        counter = (
            self.runtime.stop_signal.session_counter if session_counter is None else session_counter
        )
        if six_clocks_entry is not None and self.six_clocks is not None:
            self.six_clocks.append(six_clocks_entry)
        msg = build_action_event(
            seq=self.next_seq(),
            match_id=match_id,
            action_id=action_id,
            action_name=action_name,
            verify_status=status_str,
            cancel_reason=cancel_reason,
            session_counter=counter,
        )
        return await self.broadcast(msg)


class _V2ControlHub:
    """Tracks authenticated `/v2/control` clients and bridges v2 protocol to runtime/safety."""

    def __init__(
        self,
        runtime: BrainRuntime,
        owner_token: str,
        audio_hub: AudioSessionHub,
        *,
        core_runtime: CoreSafetyRuntime | None = None,
        six_clocks: SixClocksLogger | None = None,
        initial_cartridge_id: str | None = None,
        initial_embodiment_level: v2.EmbodimentLevel = "L0",
    ) -> None:
        self.runtime = runtime
        self.core_runtime = core_runtime
        self.owner_token = owner_token
        self.audio_hub = audio_hub
        self.six_clocks = six_clocks
        self._clients: set[WebSocket] = set()
        self._clients_by_session: dict[str, WebSocket] = {}
        self._seq: int = 0
        self._pill_epoch: int = 0
        self._flush_local = threading.local()
        self.cartridge_id: str | None = initial_cartridge_id
        self.embodiment_level: v2.EmbodimentLevel = initial_embodiment_level
        self.voice_enabled: bool = False
        self.voice_state: v2.VoiceState = "off"

        if core_runtime is not None:
            self.confirm_gate = core_runtime.confirm_gate
            self.task_grant_manager = core_runtime.grant_manager
            self._stop_signal = core_runtime.stop_signal
        else:
            self.confirm_gate = ConfirmGate(runtime.stop_signal)
            self.task_grant_manager = TaskScopeGrantManager(runtime.stop_signal)
            self._stop_signal = runtime.stop_signal

    def next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    @property
    def pill_epoch(self) -> int:
        return self._pill_epoch

    def bump_pill_epoch(self) -> int:
        self._pill_epoch += 1
        return self._pill_epoch

    @property
    def active_client_count(self) -> int:
        return len(self._clients)

    @property
    def suppress_callback_flush(self) -> bool:
        return bool(getattr(self._flush_local, "suppress", False))

    def register(self, websocket: WebSocket, control_session_id: str) -> None:
        self._clients.add(websocket)
        self._clients_by_session[control_session_id] = websocket

    def unregister(self, websocket: WebSocket, control_session_id: str) -> None:
        self._clients.discard(websocket)
        if self._clients_by_session.get(control_session_id) is websocket:
            del self._clients_by_session[control_session_id]

    async def send_error_to_session(
        self,
        control_session_id: str,
        code: str,
        message: str,
    ) -> bool:
        websocket = self._clients_by_session.get(control_session_id)
        if websocket is None:
            return False
        try:
            await self.send_json(websocket, _safe_v2_error(self.next_seq(), code, message))
            return True
        except Exception:
            self.unregister(websocket, control_session_id)
            return False

    def current_grant_id(self) -> str | None:
        if self.core_runtime is not None:
            core_grant = self.core_runtime.grant_manager.current_grant()
            return core_grant.grant_id if core_grant is not None else None
        task_grant = self.task_grant_manager.current_grant()
        if task_grant is not None:
            return task_grant.grant_id
        match_grant = self.runtime.grant_manager.current_grant()
        return match_grant.grant_id if match_grant is not None else None

    def current_phase(self) -> str:
        if self._stop_signal.is_stopped:
            if self.runtime.current_phase in (MatchPhase.STOPPED, MatchPhase.HARD_STOPPED):
                return self.runtime.current_phase.value
            return MatchPhase.STOPPED.value
        if self.runtime.current_phase is MatchPhase.PAUSED_UNKNOWN:
            return MatchPhase.PAUSED_UNKNOWN.value
        if self.runtime.current_phase in (MatchPhase.STOPPED, MatchPhase.HARD_STOPPED):
            return (
                MatchPhase.AUTHORIZED.value
                if self.current_grant_id() is not None
                else self.runtime.current_phase.value
            )
        if self.current_grant_id() is not None and self.runtime.current_phase is MatchPhase.IDLE:
            return MatchPhase.AUTHORIZED.value
        if (
            self.runtime.current_phase is MatchPhase.AUTHORIZED
            and self.current_grant_id() is None
            and self.runtime.grant_manager.current_grant() is None
        ):
            return MatchPhase.IDLE.value
        return self.runtime.current_phase.value

    def has_active_core_or_task_session(self) -> bool:
        if self.core_runtime is not None:
            return (
                self.core_runtime.grant_manager.current_grant() is not None
                or self.core_runtime.heartbeat_watchdog.is_armed
                or self.core_runtime.strict_guard_armed
                or (
                    self.core_runtime.input_guard.is_armed
                    and self.core_runtime.input_guard is not self.runtime.input_guard
                )
            )
        return self.task_grant_manager.current_grant() is not None

    def has_active_runtime_session(self) -> bool:
        return (
            self.runtime.grant_manager.current_grant() is not None
            or self.runtime.heartbeat_watchdog.is_armed
            or (
                self.runtime.input_guard.is_armed
                and (
                    self.core_runtime is None
                    or self.runtime.input_guard is not self.core_runtime.input_guard
                )
            )
        )

    def has_active_session(self) -> bool:
        return (
            self.has_active_core_or_task_session()
            or self.has_active_runtime_session()
            or self.runtime.input_guard.is_armed
        )

    def record_heartbeat(self) -> None:
        self.runtime.record_heartbeat()
        if self.core_runtime is not None:
            self.core_runtime.record_heartbeat()

    def trigger_emergency_stop(
        self,
        reason: str,
        *,
        emit_flush_in_callback: bool = True,
    ) -> int:
        self.audio_hub.invalidate_all_tokens()
        prev_suppress = self.suppress_callback_flush
        if not emit_flush_in_callback:
            self._flush_local.suppress = True
        try:
            session = self.runtime.trigger_emergency_stop(reason)
            if (
                self.core_runtime is not None
                and self.core_runtime.stop_signal is not self.runtime.stop_signal
            ):
                session = self.core_runtime.trigger_emergency_stop(reason)
            return session
        finally:
            self._flush_local.suppress = prev_suppress

    def trigger_core_only_emergency_stop(self, reason: str) -> int:
        self.audio_hub.invalidate_all_tokens()
        if self.core_runtime is not None:
            return self.core_runtime.trigger_emergency_stop(reason)
        return self.runtime.trigger_emergency_stop(reason)

    def authorize_task_scope(
        self,
        policy: Literal["window_allowlist", "workspace_scoped"],
        label: str,
        *,
        allowed_windows: tuple[str, ...] = (),
        workspace_path: str | None = None,
    ) -> TaskScopeGrant:
        if self.core_runtime is not None:
            grant = self.core_runtime.authorize(
                policy,
                label,
                allowed_windows=allowed_windows,
                workspace_path=workspace_path,
            )
            if self.runtime.current_phase in (
                MatchPhase.IDLE,
                MatchPhase.STOPPED,
                MatchPhase.HARD_STOPPED,
            ):
                self.runtime.on_phase_observed(MatchPhase.AUTHORIZED)
            self.bump_pill_epoch()
            return grant
        if self.runtime.grant_manager.current_grant() is not None:
            self.runtime.grant_manager.revoke("grant_replaced")
        self.runtime.stop_signal.reset_for_new_session()
        grant = self.task_grant_manager.issue(
            policy,
            label,
            allowed_windows=allowed_windows,
            workspace_path=workspace_path,
        )
        self.runtime.on_phase_observed(MatchPhase.AUTHORIZED)
        self.runtime.heartbeat_watchdog.arm()
        self.runtime.input_guard.arm()
        self.bump_pill_epoch()
        return grant

    def authorize_single_match(self, match_label: str) -> str:
        if self.core_runtime is not None:
            grant = self.core_runtime.authorize("single_match", match_label)
            if self.runtime.current_phase in (
                MatchPhase.IDLE,
                MatchPhase.STOPPED,
                MatchPhase.HARD_STOPPED,
            ):
                self.runtime.on_phase_observed(MatchPhase.AUTHORIZED)
            self.bump_pill_epoch()
            return grant.grant_id
        token = self.runtime.authorize_single_match(match_label)
        self.bump_pill_epoch()
        return token.grant_id

    def build_current_state_message(
        self,
        *,
        thought_pill: str | None = None,
        active_batch: str | None = None,
        takeover_mode: TakeoverMode | None = None,
        escape_hotkey: str | None = None,
        cartridge_id: str | None = None,
        embodiment_level: v2.EmbodimentLevel | None = None,
    ) -> dict[str, Any]:
        snap = self.runtime.visual_pool.get_latest_snapshot()
        grant_id = self.current_grant_id()
        eff_pill = self.runtime.thought_pill if thought_pill is None else thought_pill
        eff_batch = self.runtime.active_batch if active_batch is None else active_batch
        eff_cartridge = self.cartridge_id if cartridge_id is None else cartridge_id
        if takeover_mode is not None:
            eff_mode = takeover_mode
        elif self.core_runtime is not None:
            eff_mode = self.core_runtime.physical_leases.effective_mode
        else:
            eff_mode = self.runtime.takeover_mode

        if escape_hotkey is not None:
            eff_hotkey: str | None = escape_hotkey
        elif self.core_runtime is not None:
            eff_hotkey = self.core_runtime.input_guard.active_escape_hotkey
        else:
            eff_hotkey = self.runtime.escape_hotkey

        return v2.build_state_update(
            seq=self.next_seq(),
            phase=self.current_phase(),
            session_counter=self._stop_signal.session_counter,
            grant_active=grant_id is not None,
            grant_id=_clamp_optional(grant_id, 128),
            is_stopped=self._stop_signal.is_stopped,
            last_stop_reason=_clamp_optional(self._stop_signal.last_reason, 200),
            cartridge_id=_clamp_optional(eff_cartridge, 128),
            embodiment_level=(
                self.embodiment_level if embodiment_level is None else embodiment_level
            ),
            takeover_mode=eff_mode,
            escape_hotkey=_clamp_optional(eff_hotkey, 32),
            thought_pill=_clamp_optional(eff_pill, 80),
            active_batch=_clamp_optional(eff_batch, 64),
            frame_id=snap.frame_id,
            state_revision=snap.state_revision,
        )

    async def send_json(self, websocket: WebSocket, message: dict[str, Any]) -> None:
        validated = v2.validate_message(message, channel="/v2/control")
        await websocket.send_text(json.dumps(validated, ensure_ascii=False, separators=(",", ":")))

    async def broadcast(self, message: dict[str, Any]) -> int:
        if not self._clients:
            return 0
        validated = v2.validate_message(message, channel="/v2/control")
        encoded = json.dumps(validated, ensure_ascii=False, separators=(",", ":"))
        sent = 0
        dead: list[WebSocket] = []
        for client in list(self._clients):
            try:
                await client.send_text(encoded)
                sent += 1
            except Exception:
                dead.append(client)
        for client in dead:
            self._clients.discard(client)
        return sent

    async def broadcast_state(
        self,
        *,
        thought_pill: str | None = None,
        active_batch: str | None = None,
        takeover_mode: TakeoverMode | None = None,
        escape_hotkey: str | None = None,
        cartridge_id: str | None = None,
        embodiment_level: v2.EmbodimentLevel | None = None,
    ) -> int:
        if not self._clients:
            return 0
        return await self.broadcast(
            self.build_current_state_message(
                thought_pill=thought_pill,
                active_batch=active_batch,
                takeover_mode=takeover_mode,
                escape_hotkey=escape_hotkey,
                cartridge_id=cartridge_id,
                embodiment_level=embodiment_level,
            )
        )

    async def broadcast_safety_alert(
        self,
        *,
        severity: SafetySeverity,
        reason: str,
        description: str,
        requires_manual_reset: bool,
        phase: str | None = None,
    ) -> int:
        if not self._clients:
            return 0
        effective_phase = self.current_phase() if phase is None else phase
        return await self.broadcast(
            v2.build_safety_alert(
                seq=self.next_seq(),
                severity=severity,
                phase=effective_phase,
                reason=reason,
                description=description,
                requires_manual_reset=requires_manual_reset,
            )
        )

    async def broadcast_confirm_request(self, request: ConfirmRequest) -> int:
        return await self.broadcast(
            v2.build_confirm_request(seq=self.next_seq(), request=request)
        )

    async def broadcast_overlay_draw(
        self,
        *,
        overlay_id: str,
        kind: OverlayKind,
        roi_norm_box: NormalizedBox,
        label: str = "",
    ) -> int:
        return await self.broadcast(
            v2.build_overlay_draw(
                seq=self.next_seq(),
                overlay_id=overlay_id,
                kind=kind,
                roi_norm_box=roi_norm_box,
                label=label,
            )
        )

    async def broadcast_overlay_clear(self, *, overlay_id: str | None = None) -> int:
        return await self.broadcast(
            v2.build_overlay_clear(seq=self.next_seq(), overlay_id=overlay_id)
        )

    async def broadcast_task_progress(
        self,
        *,
        task_id: str,
        status: v2.TaskStatus,
        summary: str,
    ) -> int:
        return await self.broadcast(
            v2.build_task_progress(
                seq=self.next_seq(),
                task_id=task_id,
                status=status,
                summary=summary,
            )
        )

    async def broadcast_voice_state(self, *, state: v2.VoiceState) -> int:
        self.voice_state = state
        return await self.broadcast(
            v2.build_voice_state(seq=self.next_seq(), state=state)
        )

    async def broadcast_action_event(
        self,
        *,
        task_id: str,
        action_id: str,
        action_name: str,
        verify_status: VerifyStatus | str,
        cancel_reason: str | None = None,
        session_counter: int | None = None,
    ) -> int:
        if not self._clients:
            return 0
        counter = (
            self._stop_signal.session_counter if session_counter is None else session_counter
        )
        return await self.broadcast(
            v2.build_action_event(
                seq=self.next_seq(),
                task_id=task_id,
                action_id=action_id,
                action_name=action_name,
                verify_status=_as_v2_verify_status(verify_status),
                cancel_reason=cancel_reason,
                session_counter=counter,
            )
        )


class BrainApp(FastAPI):
    """FastAPI application exposing typed v1/v2 broadcast helpers for Brain <-> Stage sync."""

    hub: _BrainSessionHub
    v2_hub: _V2ControlHub
    audio_hub: AudioSessionHub
    confirm_gate: ConfirmGate
    task_grant_manager: TaskScopeGrantManager
    v3_bundle: V3RuntimeBundle | None = None

    async def broadcast_state(
        self,
        *,
        thought_pill: str | None = None,
        active_batch: str | None = None,
        takeover_mode: TakeoverMode | None = None,
        escape_hotkey: str | None = None,
    ) -> int:
        v1_sent = await self.hub.broadcast_state(
            thought_pill=thought_pill,
            active_batch=active_batch,
            takeover_mode=takeover_mode,
            escape_hotkey=escape_hotkey,
        )
        v2_sent = await self.v2_hub.broadcast_state(
            thought_pill=thought_pill,
            active_batch=active_batch,
            takeover_mode=takeover_mode,
            escape_hotkey=escape_hotkey,
        )
        return v1_sent + v2_sent

    async def broadcast_v2_state(
        self,
        *,
        thought_pill: str | None = None,
        active_batch: str | None = None,
        takeover_mode: TakeoverMode | None = None,
        escape_hotkey: str | None = None,
        cartridge_id: str | None = None,
        embodiment_level: v2.EmbodimentLevel | None = None,
    ) -> int:
        return await self.v2_hub.broadcast_state(
            thought_pill=thought_pill,
            active_batch=active_batch,
            takeover_mode=takeover_mode,
            escape_hotkey=escape_hotkey,
            cartridge_id=cartridge_id,
            embodiment_level=embodiment_level,
        )

    async def broadcast_safety_alert(
        self,
        *,
        severity: SafetySeverity,
        reason: str,
        description: str,
        requires_manual_reset: bool,
        phase: str | None = None,
    ) -> int:
        v1_sent = await self.hub.broadcast_safety_alert(
            severity=severity,
            reason=reason,
            description=description,
            requires_manual_reset=requires_manual_reset,
            phase=phase,
        )
        v2_sent = await self.v2_hub.broadcast_safety_alert(
            severity=severity,
            reason=reason,
            description=description,
            requires_manual_reset=requires_manual_reset,
            phase=phase,
        )
        return v1_sent + v2_sent

    async def broadcast_action_event(
        self,
        *,
        match_id: str,
        action_id: str,
        action_name: str,
        verify_status: VerifyStatus | str,
        cancel_reason: str | None = None,
        session_counter: int | None = None,
        six_clocks_entry: SixClocksEntry | None = None,
    ) -> int:
        v1_sent = await self.hub.broadcast_action_event(
            match_id=match_id,
            action_id=action_id,
            action_name=action_name,
            verify_status=verify_status,
            cancel_reason=cancel_reason,
            session_counter=session_counter,
            six_clocks_entry=six_clocks_entry,
        )
        v2_sent = await self.v2_hub.broadcast_action_event(
            task_id=match_id,
            action_id=action_id,
            action_name=action_name,
            verify_status=verify_status,
            cancel_reason=cancel_reason,
            session_counter=session_counter,
        )
        return v1_sent + v2_sent

    async def broadcast_confirm_request(self, request: ConfirmRequest) -> int:
        return await self.v2_hub.broadcast_confirm_request(request)

    async def broadcast_overlay_draw(
        self,
        *,
        overlay_id: str,
        kind: OverlayKind,
        roi_norm_box: NormalizedBox,
        label: str = "",
    ) -> int:
        return await self.v2_hub.broadcast_overlay_draw(
            overlay_id=overlay_id,
            kind=kind,
            roi_norm_box=roi_norm_box,
            label=label,
        )

    async def broadcast_overlay_clear(self, *, overlay_id: str | None = None) -> int:
        return await self.v2_hub.broadcast_overlay_clear(overlay_id=overlay_id)

    async def broadcast_task_progress(
        self,
        *,
        task_id: str,
        status: v2.TaskStatus,
        summary: str,
    ) -> int:
        return await self.v2_hub.broadcast_task_progress(
            task_id=task_id,
            status=status,
            summary=summary,
        )

    async def broadcast_voice_state(self, *, state: v2.VoiceState) -> int:
        return await self.v2_hub.broadcast_voice_state(state=state)

    async def send_audio_downlink(
        self,
        pcm_bytes: bytes,
        *,
        control_session_id: str | None = None,
        sample_rate_hz: int = 24000,
        channels: int = 1,
    ) -> int:
        return await self.audio_hub.send_downlink_pcm(
            pcm_bytes,
            control_session_id=control_session_id,
            sample_rate_hz=sample_rate_hz,
            channels=channels,
        )

    async def flush_audio_playback(self, *, control_session_id: str | None = None) -> int:
        return await self.audio_hub.flush_playback(control_session_id=control_session_id)


def _is_loopback_client(websocket: WebSocket) -> bool:
    return is_loopback_client(websocket)


def _advertised_heartbeat_timeout_ms(runtime: BrainRuntime) -> int:
    raw_ms = round(runtime.heartbeat_watchdog.timeout_s * 1000.0)
    return max(MIN_SCHEMA_HEARTBEAT_TIMEOUT_MS, min(MAX_SCHEMA_HEARTBEAT_TIMEOUT_MS, raw_ms))


def _forbidden_confirm_source_error(parsed: object) -> str | None:
    if not isinstance(parsed, dict) or parsed.get("type") != "confirm_decision":
        return None
    payload = parsed.get("payload")
    if not isinstance(payload, dict):
        return None
    source = payload.get("source")
    if source not in ("ui_click", "physical_key"):
        return (
            "Voice or unsupported confirm_decision source is forbidden; "
            "only ui_click or physical_key is allowed"
        )
    return None


def create_brain_app(
    runtime: BrainRuntime,
    owner_token: str,
    *,
    six_clocks: SixClocksLogger | None = None,
    on_authorize: Callable[[str], None] | None = None,
    on_resume: Callable[[str], None] | None = None,
    manage_runtime_lifecycle: bool = False,
    core_runtime: CoreSafetyRuntime | None = None,
    v3_bundle: V3RuntimeBundle | None = None,
    on_uplink_pcm: AudioUplinkCallback | None = None,
    on_embodiment_level: Callable[[v2.EmbodimentLevel], Awaitable[None] | None] | None = None,
    on_switch_cartridge: Callable[[str], Awaitable[None] | None] | None = None,
    on_grant_task_scope: Callable[[TaskScopeGrant], Awaitable[None] | None] | None = None,
    on_confirm_decision: (
        Callable[[str, bool, ConfirmSource, ConfirmStatus], Awaitable[None] | None] | None
    ) = None,
    on_user_text_command: Callable[[str], Awaitable[None] | None] | None = None,
    on_voice_control: Callable[[bool], Awaitable[None] | None] | None = None,
    on_emergency_stop: Callable[[str], Awaitable[None] | None] | None = None,
    initial_cartridge_id: str | None = None,
    initial_embodiment_level: v2.EmbodimentLevel = "L0",
) -> BrainApp:
    """Create the loopback-only FastAPI + WebSocket Brain control and audio application."""
    if not owner_token or not owner_token.strip():
        raise ValueError("owner_token must not be empty")

    effective_core_runtime = (
        core_runtime
        if core_runtime is not None
        else (v3_bundle.core_runtime if v3_bundle is not None else None)
    )
    effective_initial_cartridge = initial_cartridge_id
    if (
        effective_initial_cartridge is None
        and v3_bundle is not None
        and v3_bundle.registry.active is not None
    ):
        effective_initial_cartridge = v3_bundle.registry.active.manifest.cartridge_id

    uplink_callback: AudioUplinkCallback | None = on_uplink_pcm
    if v3_bundle is not None:
        bundle_ref = v3_bundle
        user_uplink = on_uplink_pcm

        async def _dispatch_uplink_with_bundle(frame: Any) -> None:
            await bundle_ref.on_uplink_pcm(frame)
            if user_uplink is not None:
                await _maybe_await(user_uplink(frame))

        uplink_callback = _dispatch_uplink_with_bundle

    hub = _BrainSessionHub(runtime, owner_token, six_clocks=six_clocks)
    audio_hub = AudioSessionHub(owner_token, on_uplink_pcm=uplink_callback)
    if v3_bundle is not None:
        v3_bundle.bind_audio_hub(audio_hub)
    v2_hub = _V2ControlHub(
        runtime,
        owner_token,
        audio_hub,
        core_runtime=effective_core_runtime,
        six_clocks=six_clocks,
        initial_cartridge_id=effective_initial_cartridge,
        initial_embodiment_level=initial_embodiment_level,
    )
    if v3_bundle is not None:

        async def _bridge_thought_pill(pill: str) -> None:
            clamped = pill[:80]
            v2_hub.bump_pill_epoch()
            runtime.set_live_status(thought_pill=clamped, active_batch=runtime.active_batch)
            await v2_hub.broadcast_state(thought_pill=clamped)

        def _is_same_or_stopped_session(task_session: int | None) -> tuple[bool, bool]:
            cur_session = v2_hub._stop_signal.session_counter
            exact = task_session is None or cur_session == task_session
            stopped_after = (
                task_session is not None
                and v2_hub._stop_signal.is_stopped
                and task_session < cur_session
            )
            return exact, (exact or stopped_after)

        def _another_task_active(task_id: str | None) -> bool:
            if task_id is None:
                return False
            active_id = v3_bundle.active_runner_task_id
            return active_id is not None and active_id != task_id

        def _sync_terminal_cleanup(
            task_session: int | None,
            *,
            task_id: str | None = None,
        ) -> None:
            if _another_task_active(task_id):
                return
            exact, clear_pill = _is_same_or_stopped_session(task_session)
            if clear_pill:
                runtime.set_live_status(thought_pill="", active_batch=runtime.active_batch)
            if not exact:
                return
            v2_hub.confirm_gate.cancel_all()
            if (
                v2_hub.current_grant_id() is None
                and runtime.grant_manager.current_grant() is None
                and runtime.current_phase is MatchPhase.AUTHORIZED
            ):
                runtime.on_phase_observed(MatchPhase.IDLE)

        async def _bridge_task_progress_terminal(
            task_id: str,
            status: str,
            summary: str,
            task_session: int | None,
        ) -> None:
            valid_status: v2.TaskStatus = (
                status  # type: ignore[assignment]
                if status in ("pending", "running", "paused", "completed", "failed", "cancelled")
                else "running"
            )
            is_terminal = valid_status in ("completed", "failed", "cancelled", "paused")
            _, pre_clear_pill = _is_same_or_stopped_session(task_session)
            pre_another_task = _another_task_active(task_id)
            pre_epoch = v2_hub.pill_epoch
            pre_grant_id = v2_hub.current_grant_id()
            if is_terminal and not pre_another_task:
                _sync_terminal_cleanup(task_session, task_id=task_id)
            await v2_hub.broadcast_task_progress(
                task_id=task_id[:128],
                status=valid_status,
                summary=summary[:512],
            )
            if is_terminal and pre_clear_pill and not pre_another_task:
                _, post_clear_pill = _is_same_or_stopped_session(task_session)
                if (
                    post_clear_pill
                    and v2_hub.pill_epoch == pre_epoch
                    and v2_hub.current_grant_id() == pre_grant_id
                    and not _another_task_active(task_id)
                    and runtime.thought_pill == ""
                ):
                    await v2_hub.broadcast_state()

        async def _bridge_task_progress(task_id: str, status: str, summary: str) -> None:
            await _bridge_task_progress_terminal(task_id, status, summary, None)

        async def _bridge_action_event(
            task_id: str,
            action_id: str,
            action_name: str,
            verify_status: str,
            cancel_reason: str | None,
        ) -> None:
            await v2_hub.broadcast_action_event(
                task_id=task_id[:128],
                action_id=action_id[:128],
                action_name=action_name[:128],
                verify_status=verify_status,
                cancel_reason=cancel_reason[:120] if cancel_reason is not None else None,
            )

        v3_bundle.bind_stage_callbacks(
            on_thought_pill=_bridge_thought_pill,
            on_task_progress=_bridge_task_progress,
            on_task_progress_terminal=_bridge_task_progress_terminal,
            on_terminal_cleanup=_sync_terminal_cleanup,
            on_action_event=_bridge_action_event,
        )
    audio_hub.set_error_callback(v2_hub.send_error_to_session)
    event_loop_ref: list[asyncio.AbstractEventLoop | None] = [None]

    def _schedule_voice_interrupt() -> None:
        if v3_bundle is None or v3_bundle.voice_adapter is None:
            return
        adapter = v3_bundle.voice_adapter
        loop = event_loop_ref[0]
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (loop is None or running is loop):
            adapter.interrupt_playback()
        elif loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(adapter.interrupt_playback)

    def _invalidate_audio_on_stop(_reason: str, _session: int) -> None:
        audio_hub.invalidate_all_tokens()
        if not v2_hub.suppress_callback_flush:
            audio_hub.schedule_flush_playback()
            _schedule_voice_interrupt()

    def _register_stop_callbacks() -> None:
        runtime.stop_signal.register_callback(_invalidate_audio_on_stop)
        if (
            effective_core_runtime is not None
            and effective_core_runtime.stop_signal is not runtime.stop_signal
        ):
            effective_core_runtime.stop_signal.register_callback(_invalidate_audio_on_stop)

    def _unregister_stop_callbacks() -> None:
        runtime.stop_signal.unregister_callback(_invalidate_audio_on_stop)
        if (
            effective_core_runtime is not None
            and effective_core_runtime.stop_signal is not runtime.stop_signal
        ):
            effective_core_runtime.stop_signal.unregister_callback(_invalidate_audio_on_stop)

    _register_stop_callbacks()

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        running_loop = asyncio.get_running_loop()
        event_loop_ref[0] = running_loop
        audio_hub.bind_event_loop(running_loop)
        _register_stop_callbacks()
        runtime_started = False
        core_started = False
        try:
            if manage_runtime_lifecycle:
                await runtime.start()
                runtime_started = True
                if effective_core_runtime is not None:
                    await effective_core_runtime.start()
                    core_started = True
            yield
        finally:
            try:
                try:
                    if v3_bundle is not None:
                        v3_bundle.stop_active_task("server_shutdown")
                        runner_task = v3_bundle.active_runner_task
                        if runner_task is not None and not runner_task.done():
                            gather_fut = asyncio.gather(runner_task, return_exceptions=True)
                            try:
                                await asyncio.wait_for(asyncio.shield(gather_fut), timeout=5.0)
                            except TimeoutError:
                                logger.warning(
                                    "Timed out waiting for active runner task during shutdown"
                                )
                        await v3_bundle.cancel_pending_emit_tasks()
                        if manage_runtime_lifecycle:
                            if v3_bundle.orchestrator is not None:
                                await v3_bundle.orchestrator.close()
                            elif v3_bundle.voice_adapter is not None:
                                await v3_bundle.voice_adapter.close()
                finally:
                    if manage_runtime_lifecycle:
                        try:
                            if core_started and effective_core_runtime is not None:
                                await effective_core_runtime.stop()
                        finally:
                            if runtime_started:
                                await runtime.stop()
            finally:
                _unregister_stop_callbacks()

    app = BrainApp(title="LingPaw Brain", version="2.0", lifespan=_lifespan)

    app.hub = hub
    app.v2_hub = v2_hub
    app.audio_hub = audio_hub
    app.confirm_gate = v2_hub.confirm_gate
    app.task_grant_manager = v2_hub.task_grant_manager
    app.v3_bundle = v3_bundle
    app.state.hub = hub
    app.state.v2_hub = v2_hub
    app.state.audio_hub = audio_hub
    app.state.runtime = runtime
    app.state.core_runtime = effective_core_runtime
    app.state.v3_bundle = v3_bundle
    app.state.six_clocks = six_clocks

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "phase": runtime.current_phase.value,
            "session_counter": runtime.stop_signal.session_counter,
        }

    @app.websocket("/v1/session")
    async def session_ws(websocket: WebSocket) -> None:
        if not _is_loopback_client(websocket):
            await websocket.accept()
            await hub.send_json(
                websocket,
                build_error(
                    seq=hub.next_seq(),
                    code="forbidden_host",
                    message="Only loopback WebSocket connections are permitted",
                ),
            )
            await websocket.close(code=WS_CLOSE_FORBIDDEN_ORIGIN, reason="loopback_only")
            return

        await websocket.accept()
        authenticated = False

        try:
            # 1. Strict first-message mutual HMAC-SHA256 handshake
            raw_hello = await websocket.receive_text()
            try:
                parsed_hello = json.loads(raw_hello)
                hello_msg = validate_message(parsed_hello)
            except (json.JSONDecodeError, ProtocolValidationError) as exc:
                await hub.send_json(
                    websocket,
                    build_error(
                        seq=hub.next_seq(),
                        code="invalid_handshake",
                        message=str(exc),
                    ),
                )
                await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="invalid_handshake")
                return

            if hello_msg["type"] != "hello":
                await hub.send_json(
                    websocket,
                    build_error(
                        seq=hub.next_seq(),
                        code="auth_required",
                        message="First message must be a valid 'hello' handshake",
                    ),
                )
                await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="auth_required")
                return

            payload = hello_msg["payload"]
            client_nonce: str = payload["client_nonce"]
            if not verify_hello_hmac(
                owner_token,
                client_nonce,
                hello_msg["ts_ms"],
                payload["hmac_sha256"],
            ):
                await hub.send_json(
                    websocket,
                    build_error(
                        seq=hub.next_seq(),
                        code="auth_failed",
                        message="Invalid HMAC-SHA256 handshake digest",
                    ),
                )
                await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="auth_failed")
                return

            authenticated = True
            hub.register(websocket)
            runtime.record_heartbeat()

            ack = build_hello_ack(
                owner_token,
                seq=hub.next_seq(),
                client_nonce=client_nonce,
                session_counter=runtime.stop_signal.session_counter,
                heartbeat_interval_ms=DEFAULT_HEARTBEAT_INTERVAL_MS,
                heartbeat_timeout_ms=_advertised_heartbeat_timeout_ms(runtime),
            )
            await hub.send_json(websocket, ack)
            await hub.send_json(websocket, hub.build_current_state_message())

            # 2. Authenticated control message loop
            while True:
                raw_text = await websocket.receive_text()
                try:
                    parsed = json.loads(raw_text)
                    msg = validate_message(parsed)
                except (json.JSONDecodeError, ProtocolValidationError) as exc:
                    await hub.send_json(
                        websocket,
                        build_error(
                            seq=hub.next_seq(),
                            code="invalid_message",
                            message=str(exc),
                        ),
                    )
                    continue

                msg_type: str = msg["type"]
                msg_payload: dict[str, Any] = msg["payload"]

                if msg_type == "heartbeat":
                    runtime.record_heartbeat()
                    await hub.send_json(
                        websocket,
                        build_heartbeat_ack(
                            seq=hub.next_seq(),
                            session_counter=runtime.stop_signal.session_counter,
                            phase=runtime.current_phase.value,
                            grant_active=runtime.grant_manager.current_grant() is not None,
                        ),
                    )
                elif msg_type == "grant_single_match":
                    match_label: str = msg_payload["match_label"]
                    try:
                        if not match_label.strip():
                            raise ValueError("match_label must not be blank")
                        if effective_core_runtime is not None:
                            effective_core_runtime.settle_active_session("v1_grant_replaced")
                        runtime.authorize_single_match(match_label)
                        v2_hub.bump_pill_epoch()
                    except ValueError as exc:
                        await hub.send_json(
                            websocket,
                            build_error(
                                seq=hub.next_seq(),
                                code="invalid_grant",
                                message=str(exc),
                            ),
                        )
                        continue
                    if on_authorize is not None:
                        on_authorize(match_label)
                    await hub.broadcast_state()
                elif msg_type == "emergency_stop":
                    reason: str = msg_payload["reason"]
                    runtime.trigger_emergency_stop(reason)
                    await hub.broadcast_state()
                elif msg_type == "resume_from_pause":
                    note: str = msg_payload["note"]
                    if runtime.current_phase is MatchPhase.PAUSED_UNKNOWN:
                        if on_resume is not None:
                            on_resume(note)
                        await hub.broadcast_state()
                    else:
                        await hub.send_json(
                            websocket,
                            build_error(
                                seq=hub.next_seq(),
                                code="not_paused",
                                message=(
                                    f"Cannot resume from phase '{runtime.current_phase.value}'"
                                ),
                            ),
                        )
                else:
                    await hub.send_json(
                        websocket,
                        build_error(
                            seq=hub.next_seq(),
                            code="unexpected_message_type",
                            message=f"Client may not send message type '{msg_type}'",
                        ),
                    )
        except WebSocketDisconnect:
            pass
        finally:
            if authenticated:
                hub.unregister(websocket)
                # M1 Exit Gate: immediate fail-safe stop when Stage disconnects while armed/granted.
                has_active_session = (
                    runtime.grant_manager.current_grant() is not None
                    or runtime.heartbeat_watchdog.is_armed
                    or runtime.input_guard.is_armed
                )
                if has_active_session and hub.active_client_count == 0:
                    runtime.trigger_emergency_stop("ws_disconnected")

    @app.websocket("/v2/control")
    async def control_v2_ws(websocket: WebSocket) -> None:
        running_loop = asyncio.get_running_loop()
        event_loop_ref[0] = running_loop
        audio_hub.bind_event_loop(running_loop)

        if not _is_loopback_client(websocket):
            await websocket.accept()
            await v2_hub.send_json(
                websocket,
                _safe_v2_error(
                    v2_hub.next_seq(),
                    "forbidden_host",
                    "Only loopback WebSocket connections are permitted",
                ),
            )
            await websocket.close(code=WS_CLOSE_FORBIDDEN_ORIGIN, reason="loopback_only")
            return

        await websocket.accept()
        authenticated = False
        control_session_id = f"ctl-{secrets.token_hex(8)}"

        try:
            first_event = await websocket.receive()
            if first_event.get("type") == "websocket.disconnect":
                return

            raw_hello = first_event.get("text")
            if not isinstance(raw_hello, str):
                await v2_hub.send_json(
                    websocket,
                    _safe_v2_error(
                        v2_hub.next_seq(),
                        "invalid_handshake",
                        "First /v2/control frame must be a JSON hello message",
                    ),
                )
                await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="invalid_handshake")
                return

            try:
                parsed_hello = json.loads(raw_hello)
                hello_msg = v2.validate_message(parsed_hello, channel="/v2/control")
            except (json.JSONDecodeError, ProtocolValidationError) as exc:
                await v2_hub.send_json(
                    websocket,
                    _safe_v2_error(
                        v2_hub.next_seq(),
                        "invalid_handshake",
                        str(exc),
                    ),
                )
                await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="invalid_handshake")
                return

            if hello_msg["type"] != "hello":
                await v2_hub.send_json(
                    websocket,
                    _safe_v2_error(
                        v2_hub.next_seq(),
                        "auth_required",
                        "First message must be a valid v2 'hello' handshake",
                    ),
                )
                await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="auth_required")
                return

            payload = hello_msg["payload"]
            client_nonce: str = payload["client_nonce"]
            if not v2.verify_hello_hmac(
                owner_token,
                client_nonce,
                hello_msg["ts_ms"],
                payload["hmac_sha256"],
            ):
                await v2_hub.send_json(
                    websocket,
                    _safe_v2_error(
                        v2_hub.next_seq(),
                        "auth_failed",
                        "Invalid HMAC-SHA256 handshake digest",
                    ),
                )
                await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="auth_failed")
                return

            authenticated = True
            v2_hub.register(websocket, control_session_id)
            v2_hub.record_heartbeat()
            audio_session_token = audio_hub.issue_token(control_session_id)

            ack = v2.build_hello_ack(
                owner_token,
                seq=v2_hub.next_seq(),
                client_nonce=client_nonce,
                session_counter=v2_hub._stop_signal.session_counter,
                audio_session_token=audio_session_token,
                heartbeat_interval_ms=DEFAULT_HEARTBEAT_INTERVAL_MS,
            )
            await v2_hub.send_json(websocket, ack)
            await v2_hub.send_json(websocket, v2_hub.build_current_state_message())

            while True:
                event = await websocket.receive()
                if event.get("type") == "websocket.disconnect":
                    break

                raw_text = event.get("text")
                if not isinstance(raw_text, str):
                    await v2_hub.send_json(
                        websocket,
                        _safe_v2_error(
                            v2_hub.next_seq(),
                            "text_frame_required",
                            "Binary frames are not permitted on /v2/control; use /v2/audio",
                        ),
                    )
                    continue

                try:
                    parsed = json.loads(raw_text)
                except json.JSONDecodeError as exc:
                    await v2_hub.send_json(
                        websocket,
                        _safe_v2_error(
                            v2_hub.next_seq(),
                            "invalid_message",
                            str(exc),
                        ),
                    )
                    continue

                forbidden_source_msg = _forbidden_confirm_source_error(parsed)
                if forbidden_source_msg is not None:
                    await v2_hub.send_json(
                        websocket,
                        _safe_v2_error(
                            v2_hub.next_seq(),
                            "invalid_confirm_source",
                            forbidden_source_msg,
                        ),
                    )
                    continue

                try:
                    msg = v2.validate_message(parsed, channel="/v2/control")
                except ProtocolValidationError as exc:
                    await v2_hub.send_json(
                        websocket,
                        _safe_v2_error(
                            v2_hub.next_seq(),
                            "invalid_message",
                            str(exc),
                        ),
                    )
                    continue

                msg_type: str = msg["type"]
                msg_payload: dict[str, Any] = msg["payload"]

                if msg_type == "heartbeat":
                    v2_hub.record_heartbeat()
                    await v2_hub.send_json(
                        websocket,
                        v2.build_heartbeat_ack(
                            seq=v2_hub.next_seq(),
                            session_counter=v2_hub._stop_signal.session_counter,
                            phase=v2_hub.current_phase(),
                            grant_active=v2_hub.current_grant_id() is not None,
                        ),
                    )
                elif msg_type == "emergency_stop":
                    reason: str = msg_payload["reason"]
                    v2_hub.trigger_emergency_stop(reason, emit_flush_in_callback=False)
                    if v3_bundle is not None:
                        v3_bundle.stop_active_task(reason)
                        if v3_bundle.voice_adapter is not None:
                            v3_bundle.voice_adapter.interrupt_playback()
                    await asyncio.gather(
                        app.broadcast_state(),
                        audio_hub.flush_playback(),
                    )
                    if on_emergency_stop is not None:
                        await _maybe_await(on_emergency_stop(reason))
                elif msg_type == "resume_from_pause":
                    note: str = msg_payload["note"]
                    if v2_hub.current_phase() == MatchPhase.PAUSED_UNKNOWN.value:
                        if on_resume is not None:
                            on_resume(note)
                        await app.broadcast_state()
                    else:
                        await v2_hub.send_json(
                            websocket,
                            _safe_v2_error(
                                v2_hub.next_seq(),
                                "not_paused",
                                f"Cannot resume from phase '{v2_hub.current_phase()}'",
                            ),
                        )
                elif msg_type == "set_embodiment_level":
                    level: v2.EmbodimentLevel = msg_payload["level"]
                    v2_hub.embodiment_level = level
                    if on_embodiment_level is not None:
                        await _maybe_await(on_embodiment_level(level))
                    await v2_hub.broadcast_state()
                elif msg_type == "switch_cartridge":
                    cartridge_id: str = msg_payload["cartridge_id"]
                    if v3_bundle is not None:
                        try:
                            v3_bundle.switch_cartridge(cartridge_id)
                        except KeyError:
                            await v2_hub.send_json(
                                websocket,
                                _safe_v2_error(
                                    v2_hub.next_seq(),
                                    "unknown_cartridge",
                                    f"Cartridge '{cartridge_id}' is not registered",
                                ),
                            )
                            continue
                    v2_hub.cartridge_id = cartridge_id
                    if on_switch_cartridge is not None:
                        await _maybe_await(on_switch_cartridge(cartridge_id))
                    await v2_hub.broadcast_state()
                elif msg_type == "grant_task_scope":
                    policy: Literal["window_allowlist", "workspace_scoped"] = msg_payload[
                        "policy"
                    ]
                    label: str = msg_payload["label"]
                    allowed_windows = tuple(msg_payload.get("allowed_windows", ()))
                    workspace_path: str | None = msg_payload.get("workspace_path")
                    try:
                        grant = v2_hub.authorize_task_scope(
                            policy,
                            label,
                            allowed_windows=allowed_windows,
                            workspace_path=workspace_path,
                        )
                    except (ValueError, RuntimeError, InterruptedError) as exc:
                        await v2_hub.send_json(
                            websocket,
                            _safe_v2_error(
                                v2_hub.next_seq(),
                                "invalid_grant",
                                str(exc),
                            ),
                        )
                        continue
                    if on_grant_task_scope is not None:
                        await _maybe_await(on_grant_task_scope(grant))
                    await v2_hub.broadcast_state()
                elif msg_type == "grant_single_match":
                    match_label: str = msg_payload["match_label"]
                    try:
                        v2_hub.authorize_single_match(match_label)
                    except (ValueError, RuntimeError, InterruptedError) as exc:
                        await v2_hub.send_json(
                            websocket,
                            _safe_v2_error(
                                v2_hub.next_seq(),
                                "invalid_grant",
                                str(exc),
                            ),
                        )
                        continue
                    if on_authorize is not None:
                        on_authorize(match_label)
                    await app.broadcast_state()
                elif msg_type == "confirm_decision":
                    confirm_id: str = msg_payload["confirm_id"]
                    approved: bool = msg_payload["approved"]
                    source: ConfirmSource = msg_payload["source"]
                    try:
                        decision_status = v2_hub.confirm_gate.decide(
                            confirm_id,
                            approved=approved,
                            source=source,
                        )
                    except ValueError as exc:
                        await v2_hub.send_json(
                            websocket,
                            _safe_v2_error(
                                v2_hub.next_seq(),
                                "invalid_confirm_source",
                                str(exc),
                            ),
                        )
                        continue
                    if on_confirm_decision is not None:
                        await _maybe_await(
                            on_confirm_decision(confirm_id, approved, source, decision_status)
                        )
                    if decision_status in ("approved", "denied"):
                        await v2_hub.broadcast_state()
                    else:
                        await v2_hub.send_json(
                            websocket,
                            _safe_v2_error(
                                v2_hub.next_seq(),
                                f"confirm_{decision_status}",
                                f"Confirmation '{confirm_id}' ended as '{decision_status}'",
                            ),
                        )
                elif msg_type == "user_text_command":
                    text: str = msg_payload["text"]
                    if v3_bundle is not None:
                        try:
                            enqueued_task_id = await v3_bundle.user_text_command(text)
                        except AgentBusyError as exc:
                            await v2_hub.send_json(
                                websocket,
                                _safe_v2_error(v2_hub.next_seq(), "agent_busy", str(exc)),
                            )
                            continue
                        if enqueued_task_id is not None:
                            v2_hub.bump_pill_epoch()
                    if on_user_text_command is not None:
                        await _maybe_await(on_user_text_command(text))
                elif msg_type == "voice_control":
                    enabled: bool = msg_payload["enabled"]
                    v2_hub.voice_enabled = enabled
                    next_voice_state: v2.VoiceState = "listening" if enabled else "off"
                    if v3_bundle is not None:
                        await v3_bundle.voice_control(enabled, flush_audio=False)
                    if on_voice_control is not None:
                        await _maybe_await(on_voice_control(enabled))
                    if not enabled:
                        await audio_hub.flush_playback(control_session_id=control_session_id)
                    await v2_hub.broadcast_voice_state(state=next_voice_state)
                else:
                    await v2_hub.send_json(
                        websocket,
                        _safe_v2_error(
                            v2_hub.next_seq(),
                            "unexpected_message_type",
                            f"Client may not send message type '{msg_type}'",
                        ),
                    )
        except WebSocketDisconnect:
            pass
        finally:
            if authenticated:
                v2_hub.unregister(websocket, control_session_id)
                audio_hub.invalidate_control_token(control_session_id)
                if v2_hub.active_client_count == 0:
                    if hub.active_client_count == 0 and v2_hub.has_active_session():
                        v2_hub.trigger_emergency_stop("ws_disconnected")
                    elif v2_hub.has_active_core_or_task_session():
                        # /v1/session cannot heartbeat or control CoreSafetyRuntime/TaskScopeGrant.
                        v2_hub.trigger_core_only_emergency_stop("ws_disconnected")
                await audio_hub.close_control_sessions(control_session_id)

    @app.websocket("/v2/audio")
    async def audio_v2_ws(websocket: WebSocket) -> None:
        await handle_audio_websocket(websocket, audio_hub)

    return app


class _IdleNoopDriver:
    """Safe idle driver for standalone M1 control-plane startup before emulator binding."""

    def raw_touch_down(self, contact: int, x: int, y: int) -> int:
        return 0

    def raw_touch_up(self, contact: int) -> int:
        return 0


def _idle_snapshot_producer(frame_id: int, state_revision: int) -> StateSnapshot:
    return StateSnapshot(
        frame_id=frame_id,
        state_revision=state_revision,
        phase=MatchPhase.IDLE,
        captured_at_monotonic=time.monotonic(),
    )


def _resolve_owner_token(settings: LingPawSettings) -> str:
    if settings.lingpaw_owner_token is not None:
        raw = settings.lingpaw_owner_token.get_secret_value().strip()
        if raw:
            return raw
    return secrets.token_hex(32)


def create_v3_app(
    owner_token: str,
    *,
    v3_bundle: V3RuntimeBundle | None = None,
    runtime: BrainRuntime | None = None,
    cartridges: Sequence[EnvironmentCartridge] = (),
    initial_cartridge_id: str | None = None,
    six_clocks: SixClocksLogger | None = None,
    manage_runtime_lifecycle: bool = False,
    on_uplink_pcm: AudioUplinkCallback | None = None,
    on_embodiment_level: Callable[[v2.EmbodimentLevel], Awaitable[None] | None] | None = None,
    on_switch_cartridge: Callable[[str], Awaitable[None] | None] | None = None,
    on_grant_task_scope: Callable[[TaskScopeGrant], Awaitable[None] | None] | None = None,
    on_confirm_decision: (
        Callable[[str, bool, ConfirmSource, ConfirmStatus], Awaitable[None] | None] | None
    ) = None,
    on_user_text_command: Callable[[str], Awaitable[None] | None] | None = None,
    on_voice_control: Callable[[bool], Awaitable[None] | None] | None = None,
    on_emergency_stop: Callable[[str], Awaitable[None] | None] | None = None,
    initial_embodiment_level: v2.EmbodimentLevel = "L0",
) -> BrainApp:
    """Create a loopback v3 BrainApp wired with V3RuntimeBundle and default idle BrainRuntime."""
    effective_bundle = (
        v3_bundle
        if v3_bundle is not None
        else build_v3_runtime(
            cartridges=cartridges,
            initial_cartridge_id=initial_cartridge_id,
        )
    )
    effective_runtime = (
        runtime
        if runtime is not None
        else BrainRuntime(
            driver=_IdleNoopDriver(),
            snapshot_producer=_idle_snapshot_producer,
            takeover_mode=effective_bundle.core_runtime.takeover_mode,
            stop_signal=effective_bundle.core_runtime.stop_signal,
            input_guard=effective_bundle.core_runtime.input_guard,
        )
    )
    return create_brain_app(
        effective_runtime,
        owner_token,
        six_clocks=six_clocks,
        manage_runtime_lifecycle=manage_runtime_lifecycle,
        v3_bundle=effective_bundle,
        on_uplink_pcm=on_uplink_pcm,
        on_embodiment_level=on_embodiment_level,
        on_switch_cartridge=on_switch_cartridge,
        on_grant_task_scope=on_grant_task_scope,
        on_confirm_decision=on_confirm_decision,
        on_user_text_command=on_user_text_command,
        on_voice_control=on_voice_control,
        on_emergency_stop=on_emergency_stop,
        initial_cartridge_id=initial_cartridge_id,
        initial_embodiment_level=initial_embodiment_level,
    )


def main() -> None:
    """CLI entrypoint: `python -m lingpaw.server.ws_server` bound strictly to loopback."""
    settings = get_settings()
    owner_token = _resolve_owner_token(settings)
    configure_logging(settings)

    if settings.brain_host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError(
            f"Refusing non-loopback brain_host='{settings.brain_host}'; use 127.0.0.1 or ::1"
        )

    six_clocks = SixClocksLogger(
        runs_dir=settings.resolved_runs_dir(),
        secrets=[*settings.all_secrets(), owner_token],
    )
    from lingpaw.cartridges.windows_desktop.live_runner import LiveGeneralAgentRunner

    bundle = build_v3_runtime(
        takeover_mode=settings.desktop_default_takeover_mode,
        escape_hotkey=settings.escape_hotkey,
        secrets=(*settings.all_secrets(), owner_token),
    )
    bundle.attach_general_agent_runner(
        LiveGeneralAgentRunner(
            settings=settings,
            core_runtime=bundle.core_runtime,
        )
    )
    app = create_v3_app(
        owner_token,
        v3_bundle=bundle,
        six_clocks=six_clocks,
        manage_runtime_lifecycle=True,
    )
    logger.info(
        "Starting LingPaw Brain WebSocket server on ws://%s:%d "
        "(/v1/session, /v2/control, /v2/audio)",
        settings.brain_host,
        settings.brain_port,
    )
    uvicorn.run(
        app,
        host=settings.brain_host,
        port=settings.brain_port,
        log_level=settings.lingpaw_log_level.lower(),
    )


if __name__ == "__main__":
    # Avoid Proactor/Selector quirks if called directly
    with contextlib.suppress(KeyboardInterrupt):
        main()


__all__ = [
    "BrainApp",
    "DEFAULT_HEARTBEAT_INTERVAL_MS",
    "LOOPBACK_HOSTS",
    "WS_CLOSE_AUTH_FAILED",
    "WS_CLOSE_FORBIDDEN_ORIGIN",
    "create_brain_app",
    "create_v3_app",
    "main",
]
