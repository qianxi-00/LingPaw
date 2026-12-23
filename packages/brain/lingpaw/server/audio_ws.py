"""Loopback-only binary audio WebSocket channel (`/v2/audio`) for LingPaw Brain (v3)."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import json
import secrets
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final

from fastapi import WebSocket, WebSocketDisconnect

from lingpaw.server import protocol_v2 as v2
from lingpaw.server.protocol import ProtocolValidationError

LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset(
    {"127.0.0.1", "::1", "::ffff:127.0.0.1", "testclient"}
)
WS_CLOSE_AUTH_FAILED: Final[int] = 4401
WS_CLOSE_FORBIDDEN_ORIGIN: Final[int] = 4403
WS_CLOSE_CONTROL_DISCONNECTED: Final[int] = 1001
WS_CLOSE_UNSUPPORTED_DATA: Final[int] = 1003
WS_CLOSE_POLICY_VIOLATION: Final[int] = 1008


@dataclass(frozen=True, slots=True)
class AudioUplinkFrame:
    """Validated 16 kHz mono PCM16 uplink frame received over `/v2/audio`."""

    audio_session_id: str
    control_session_id: str
    seq: int
    sample_rate_hz: int
    channels: int
    pcm_bytes: bytes


AudioUplinkCallback = Callable[[AudioUplinkFrame], Awaitable[None] | None]
AudioErrorCallback = Callable[[str, str, str], Awaitable[object] | object]


@dataclass(slots=True)
class _AudioTokenTicket:
    token: str
    control_session_id: str
    issued_at_mono: float


@dataclass(slots=True)
class _AudioClient:
    session_id: str
    control_session_id: str
    websocket: WebSocket
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def is_loopback_client(websocket: WebSocket) -> bool:
    """Return True only when the peer address is strictly loopback or TestClient."""
    client = websocket.client
    if client is None or not client.host:
        return False
    return client.host in LOOPBACK_HOSTS


class AudioSessionHub:
    """Manages control-bound audio session tokens and active `/v2/audio` binary streams."""

    def __init__(
        self,
        owner_token: str,
        *,
        on_uplink_pcm: AudioUplinkCallback | None = None,
        on_audio_error: AudioErrorCallback | None = None,
    ) -> None:
        if not owner_token or not owner_token.strip():
            raise ValueError("owner_token must not be empty")
        self._owner_token = owner_token
        self._on_uplink_pcm = on_uplink_pcm
        self._on_audio_error = on_audio_error
        self._lock = threading.Lock()
        self._tickets: dict[str, _AudioTokenTicket] = {}
        self._clients: dict[str, _AudioClient] = {}
        self._downlink_seq: int = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._background_tasks: set[asyncio.Task[int]] = set()

    def set_error_callback(self, callback: AudioErrorCallback | None) -> None:
        self._on_audio_error = callback

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop

    def _prune_expired_tickets_locked(self, now_mono: float) -> None:
        for control_id, ticket in list(self._tickets.items()):
            age = now_mono - ticket.issued_at_mono
            if age < 0 or age >= v2.AUDIO_TOKEN_TTL_S:
                del self._tickets[control_id]

    def _next_downlink_seq(self) -> int:
        with self._lock:
            seq = self._downlink_seq
            self._downlink_seq = (self._downlink_seq + 1) & 0xFFFFFFFF
            return seq

    @property
    def active_session_count(self) -> int:
        with self._lock:
            return len(self._clients)

    @property
    def pending_token_count(self) -> int:
        with self._lock:
            return len(self._tickets)

    def issue_token(
        self,
        control_session_id: str,
        *,
        issued_at_mono: float | None = None,
    ) -> str:
        """Mint a fresh audio handshake token bound to one active `/v2/control` session."""
        token = secrets.token_urlsafe(32)
        ticket = _AudioTokenTicket(
            token=token,
            control_session_id=control_session_id,
            issued_at_mono=time.monotonic() if issued_at_mono is None else issued_at_mono,
        )
        with self._lock:
            self._prune_expired_tickets_locked(time.monotonic())
            self._tickets[control_session_id] = ticket
        return token

    def invalidate_control_token(self, control_session_id: str) -> None:
        """Immediately revoke any unconsumed audio token for a control session."""
        with self._lock:
            self._tickets.pop(control_session_id, None)

    def invalidate_all_tokens(self) -> None:
        """Immediately revoke all unconsumed audio tokens (e.g., on emergency stop)."""
        with self._lock:
            self._tickets.clear()

    def authenticate_and_bind(
        self,
        websocket: WebSocket,
        hello_message: object,
    ) -> _AudioClient | None:
        """Validate `audio_hello` against active control tokens and bind the audio socket."""
        try:
            validated = v2.validate_message(hello_message, channel="/v2/audio")
        except ProtocolValidationError:
            return None

        candidate_token: str = validated["payload"]["audio_session_token"]
        now_mono = time.monotonic()
        with self._lock:
            self._prune_expired_tickets_locked(now_mono)
            matched_control_id: str | None = None
            matched_ticket: _AudioTokenTicket | None = None
            for control_id, ticket in list(self._tickets.items()):
                if hmac.compare_digest(ticket.token, candidate_token):
                    matched_control_id = control_id
                    matched_ticket = ticket
            if matched_control_id is None or matched_ticket is None:
                return None
            if not v2.verify_audio_hello(
                self._owner_token,
                validated,
                expected_token=matched_ticket.token,
                issued_at_mono=matched_ticket.issued_at_mono,
            ):
                if time.monotonic() - matched_ticket.issued_at_mono >= v2.AUDIO_TOKEN_TTL_S:
                    self._tickets.pop(matched_control_id, None)
                return None
            # Single-use handshake ticket: consume on successful bind.
            del self._tickets[matched_control_id]
            session_id = f"aud-{secrets.token_hex(8)}"
            client = _AudioClient(
                session_id=session_id,
                control_session_id=matched_control_id,
                websocket=websocket,
            )
            self._clients[session_id] = client
            return client

    def unregister(self, session_id: str) -> None:
        with self._lock:
            self._clients.pop(session_id, None)

    def _matching_clients(self, control_session_id: str | None = None) -> list[_AudioClient]:
        with self._lock:
            if control_session_id is None:
                return list(self._clients.values())
            return [
                client
                for client in self._clients.values()
                if client.control_session_id == control_session_id
            ]

    async def _send_binary(self, payload: bytes, *, control_session_id: str | None = None) -> int:
        sent = 0
        dead: list[str] = []
        for client in self._matching_clients(control_session_id):
            try:
                async with client.send_lock:
                    await client.websocket.send_bytes(payload)
                sent += 1
            except Exception:
                dead.append(client.session_id)
        for session_id in dead:
            self.unregister(session_id)
        return sent

    async def send_downlink_pcm(
        self,
        pcm_bytes: bytes,
        *,
        control_session_id: str | None = None,
        sample_rate_hz: int = 24000,
        channels: int = 1,
    ) -> int:
        """Send one validated 24 kHz mono PCM16 downlink frame to connected `/v2/audio` clients."""
        if len(pcm_bytes) % 2 != 0:
            raise ProtocolValidationError("Downlink PCM16 payload must have an even byte length")
        header = v2.pack_audio_header(
            v2.DOWNLINK_PCM,
            self._next_downlink_seq(),
            sample_rate_hz,
            channels,
        )
        return await self._send_binary(header + pcm_bytes, control_session_id=control_session_id)

    async def flush_playback(self, *, control_session_id: str | None = None) -> int:
        """Emit `0x03 FLUSH_PLAYBACK` (11-byte header, zero payload) to stop client playback."""
        header = v2.pack_audio_header(v2.FLUSH_PLAYBACK, self._next_downlink_seq())
        return await self._send_binary(header, control_session_id=control_session_id)

    def schedule_flush_playback(self, *, control_session_id: str | None = None) -> None:
        """Thread-safely schedule `0x03 FLUSH_PLAYBACK` onto the bound asyncio event loop."""
        with self._lock:
            loop = self._loop
            has_clients = bool(self._clients)
        if not has_clients or loop is None or loop.is_closed():
            return

        def _spawn() -> None:
            task = loop.create_task(self.flush_playback(control_session_id=control_session_id))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is loop:
            _spawn()
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_spawn)

    async def notify_control_error(
        self,
        control_session_id: str,
        code: str,
        message: str,
    ) -> None:
        if self._on_audio_error is None:
            return
        with contextlib.suppress(Exception):
            result = self._on_audio_error(control_session_id, code, message)
            if inspect.isawaitable(result):
                await result

    async def close_control_sessions(
        self,
        control_session_id: str,
        *,
        code: int = WS_CLOSE_CONTROL_DISCONNECTED,
        reason: str = "control_disconnected",
    ) -> int:
        """Close all `/v2/audio` sockets bound to a disconnected `/v2/control` session."""
        self.invalidate_control_token(control_session_id)
        clients = self._matching_clients(control_session_id)
        closed = 0
        for client in clients:
            self.unregister(client.session_id)
            with contextlib.suppress(Exception):
                async with client.send_lock:
                    await client.websocket.close(code=code, reason=reason)
                closed += 1
        return closed

    async def dispatch_uplink(self, frame: AudioUplinkFrame) -> None:
        if self._on_uplink_pcm is None:
            return
        result = self._on_uplink_pcm(frame)
        if inspect.isawaitable(result):
            await result


async def _close_audio_client(client: _AudioClient, *, code: int, reason: str) -> None:
    with contextlib.suppress(Exception):
        async with client.send_lock:
            await client.websocket.close(code=code, reason=reason)


async def handle_audio_websocket(websocket: WebSocket, audio_hub: AudioSessionHub) -> None:
    """Handle one `/v2/audio` WebSocket lifecycle (loopback -> `audio_hello` -> binary PCM).

    Per protocol v2.0, `/v2/audio` NEVER emits JSON `error` text frames. Pre-auth failures
    close directly with 4403/4401 + reason; post-auth protocol violations close with 1003/1008
    and optionally route a structured `error` frame to the paired `/v2/control` session.
    """
    audio_hub.bind_event_loop(asyncio.get_running_loop())

    if not is_loopback_client(websocket):
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_FORBIDDEN_ORIGIN, reason="loopback_only")
        return

    await websocket.accept()
    client: _AudioClient | None = None

    try:
        first_event = await websocket.receive()
        if first_event.get("type") == "websocket.disconnect":
            return

        raw_hello = first_event.get("text")
        if not isinstance(raw_hello, str):
            await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="invalid_handshake")
            return

        try:
            parsed_hello = json.loads(raw_hello)
            v2.validate_message(parsed_hello, channel="/v2/audio")
        except (json.JSONDecodeError, ProtocolValidationError):
            await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="invalid_handshake")
            return

        client = audio_hub.authenticate_and_bind(websocket, parsed_hello)
        if client is None:
            await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="auth_failed")
            return

        while True:
            event = await websocket.receive()
            if event.get("type") == "websocket.disconnect":
                break

            raw_bytes = event.get("bytes")
            if not isinstance(raw_bytes, bytes):
                await audio_hub.notify_control_error(
                    client.control_session_id,
                    "binary_frame_required",
                    "Only binary !BIIH audio frames are permitted after audio_hello",
                )
                await _close_audio_client(
                    client,
                    code=WS_CLOSE_UNSUPPORTED_DATA,
                    reason="binary_frame_required",
                )
                break

            try:
                header = v2.unpack_audio_header(raw_bytes)
            except ProtocolValidationError as exc:
                await audio_hub.notify_control_error(
                    client.control_session_id,
                    "invalid_audio_frame",
                    str(exc),
                )
                await _close_audio_client(
                    client,
                    code=WS_CLOSE_POLICY_VIOLATION,
                    reason="invalid_audio_frame",
                )
                break

            if header.frame_type == v2.UPLINK_PCM:
                pcm_payload = raw_bytes[v2.AUDIO_HEADER.size :]
                await audio_hub.dispatch_uplink(
                    AudioUplinkFrame(
                        audio_session_id=client.session_id,
                        control_session_id=client.control_session_id,
                        seq=header.seq,
                        sample_rate_hz=header.sample_rate_hz,
                        channels=header.channels,
                        pcm_bytes=pcm_payload,
                    )
                )
            elif header.frame_type == v2.FLUSH_PLAYBACK:
                # Client-initiated playback flush acknowledgement (no-op on uplink).
                pass
            else:
                await audio_hub.notify_control_error(
                    client.control_session_id,
                    "unexpected_audio_frame",
                    "Client may not send DOWNLINK_PCM frames on /v2/audio",
                )
                await _close_audio_client(
                    client,
                    code=WS_CLOSE_POLICY_VIOLATION,
                    reason="unexpected_audio_frame",
                )
                break

            # Yield to the asyncio scheduler so bursty PCM traffic never starves /v2/control.
            await asyncio.sleep(0)
    except WebSocketDisconnect:
        pass
    finally:
        if client is not None:
            audio_hub.unregister(client.session_id)


__all__ = [
    "AudioErrorCallback",
    "AudioSessionHub",
    "AudioUplinkCallback",
    "AudioUplinkFrame",
    "LOOPBACK_HOSTS",
    "WS_CLOSE_AUTH_FAILED",
    "WS_CLOSE_CONTROL_DISCONNECTED",
    "WS_CLOSE_FORBIDDEN_ORIGIN",
    "WS_CLOSE_POLICY_VIOLATION",
    "WS_CLOSE_UNSUPPORTED_DATA",
    "handle_audio_websocket",
    "is_loopback_client",
]
