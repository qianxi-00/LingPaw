"""Loopback-only FastAPI/WebSocket server for LingPaw Brain (plan §4.1, M1)."""

from __future__ import annotations

import contextlib
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, Final

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from lingpaw.config import LingPawSettings, get_settings
from lingpaw.logging_redaction import configure_logging
from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.models import MatchPhase, StateSnapshot, VerifyStatus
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

LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset(
    {"127.0.0.1", "::1", "::ffff:127.0.0.1", "testclient"}
)
DEFAULT_HEARTBEAT_INTERVAL_MS: Final[int] = 1000
MIN_SCHEMA_HEARTBEAT_TIMEOUT_MS: Final[int] = 200
MAX_SCHEMA_HEARTBEAT_TIMEOUT_MS: Final[int] = 30000
WS_CLOSE_AUTH_FAILED: Final[int] = 4401
WS_CLOSE_FORBIDDEN_ORIGIN: Final[int] = 4403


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


class BrainApp(FastAPI):
    """FastAPI application exposing typed M1 broadcast helpers for Brain <-> Stage sync."""

    hub: _BrainSessionHub

    async def broadcast_state(
        self,
        *,
        thought_pill: str | None = None,
        active_batch: str | None = None,
        takeover_mode: TakeoverMode | None = None,
        escape_hotkey: str | None = None,
    ) -> int:
        return await self.hub.broadcast_state(
            thought_pill=thought_pill,
            active_batch=active_batch,
            takeover_mode=takeover_mode,
            escape_hotkey=escape_hotkey,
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
        return await self.hub.broadcast_safety_alert(
            severity=severity,
            reason=reason,
            description=description,
            requires_manual_reset=requires_manual_reset,
            phase=phase,
        )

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
        return await self.hub.broadcast_action_event(
            match_id=match_id,
            action_id=action_id,
            action_name=action_name,
            verify_status=verify_status,
            cancel_reason=cancel_reason,
            session_counter=session_counter,
            six_clocks_entry=six_clocks_entry,
        )


def _is_loopback_client(websocket: WebSocket) -> bool:
    client = websocket.client
    if client is None or not client.host:
        return False
    return client.host in LOOPBACK_HOSTS


def _advertised_heartbeat_timeout_ms(runtime: BrainRuntime) -> int:
    raw_ms = round(runtime.heartbeat_watchdog.timeout_s * 1000.0)
    return max(MIN_SCHEMA_HEARTBEAT_TIMEOUT_MS, min(MAX_SCHEMA_HEARTBEAT_TIMEOUT_MS, raw_ms))


def create_brain_app(
    runtime: BrainRuntime,
    owner_token: str,
    *,
    six_clocks: SixClocksLogger | None = None,
    on_authorize: Callable[[str], None] | None = None,
    on_resume: Callable[[str], None] | None = None,
    manage_runtime_lifecycle: bool = False,
) -> BrainApp:
    """Create the loopback-only FastAPI + WebSocket Brain control plane application."""
    if not owner_token or not owner_token.strip():
        raise ValueError("owner_token must not be empty")

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if manage_runtime_lifecycle:
            await runtime.start()
        try:
            yield
        finally:
            if manage_runtime_lifecycle:
                await runtime.stop()

    app = BrainApp(title="LingPaw Brain", version="1.0", lifespan=_lifespan)
    hub = _BrainSessionHub(runtime, owner_token, six_clocks=six_clocks)
    app.hub = hub
    app.state.hub = hub
    app.state.runtime = runtime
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
                        runtime.authorize_single_match(match_label)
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
        secrets=[*settings.secret_values(), owner_token],
    )
    runtime = BrainRuntime(
        driver=_IdleNoopDriver(),
        snapshot_producer=_idle_snapshot_producer,
    )
    app = create_brain_app(
        runtime,
        owner_token,
        six_clocks=six_clocks,
        manage_runtime_lifecycle=True,
    )
    logger.info(
        "Starting LingPaw Brain WebSocket server on ws://%s:%d/v1/session",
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
    "main",
]
