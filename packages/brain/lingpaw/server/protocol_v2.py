"""Strict v2 control messages and an independently authenticated binary audio channel."""

from __future__ import annotations

import hmac
import json
import secrets
import struct
import time
from collections.abc import Mapping
from functools import lru_cache
from typing import Any, Final, Literal, NamedTuple

from jsonschema import Draft202012Validator

from lingpaw.config import REPO_ROOT
from lingpaw.core.safety import ConfirmRequest, ConfirmSource, NormalizedBox, TakeoverMode
from lingpaw.server.protocol import ProtocolValidationError, SafetySeverity, now_ts_ms

PROTOCOL_VERSION: Final = "2.0"
PROTOCOL_SCHEMA_PATH: Final = REPO_ROOT / "protocol" / "lingpaw-protocol.v2.json"
AUDIO_TOKEN_TTL_S: Final = 30.0
AUDIO_HEADER: Final = struct.Struct("!BIIH")
UPLINK_PCM: Final = 0x01
DOWNLINK_PCM: Final = 0x02
FLUSH_PLAYBACK: Final = 0x03
_AUDIO_FORMATS: Final = {UPLINK_PCM: (16000, 1), DOWNLINK_PCM: (24000, 1), FLUSH_PLAYBACK: (0, 0)}

Message = dict[str, Any]
Channel = Literal["/v2/control", "/v2/audio"]
EmbodimentLevel = Literal["L0", "L1", "L2", "L3"]
TaskStatus = Literal["pending", "running", "paused", "completed", "cancelled", "failed"]
VoiceState = Literal["off", "listening", "thinking", "speaking", "error"]


@lru_cache(maxsize=1)
def load_protocol_schema() -> dict[str, Any]:
    schema: dict[str, Any] = json.loads(PROTOCOL_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return schema


@lru_cache(maxsize=1)
def get_protocol_validator() -> Draft202012Validator:
    return Draft202012Validator(load_protocol_schema())


def validate_message(message: object, *, channel: Channel | None = None) -> Message:
    """Check the full envelope without including sensitive payloads in validation errors."""
    if not isinstance(message, Mapping):
        raise ProtocolValidationError("Expected a v2 JSON object")
    data = dict(message)
    if not get_protocol_validator().is_valid(data):
        raise ProtocolValidationError("Invalid v2 message or payload")
    expected_channel = "/v2/audio" if data["type"] == "audio_hello" else "/v2/control"
    if channel is not None and channel != expected_channel:
        raise ProtocolValidationError("Unexpected message on this channel")
    box = data["payload"].get("roi_norm_box")
    if box is not None:
        left, top, right, bottom = box
        if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
            raise ProtocolValidationError("Invalid normalized box")
    return data


def _sign(owner_token: str, text: str) -> str:
    if not owner_token.strip():
        raise ValueError("Missing owner secret")
    return hmac.digest(owner_token.encode(), text.encode(), "sha256").hex()


def _matches(expected: str, candidate: str) -> bool:
    return (
        isinstance(candidate, str)
        and candidate.isascii()
        and hmac.compare_digest(expected, candidate)
    )


def compute_hello_hmac(owner_token: str, client_nonce: str, ts_ms: int) -> str:
    return _sign(owner_token, f"v2:hello:{client_nonce}:{ts_ms}")


def verify_hello_hmac(owner_token: str, client_nonce: str, ts_ms: int, digest: str) -> bool:
    return bool(owner_token.strip()) and _matches(
        compute_hello_hmac(owner_token, client_nonce, ts_ms), digest
    )


def compute_hello_ack_hmac(
    owner_token: str, client_nonce: str, server_nonce: str, audio_session_token: str, ts_ms: int
) -> str:
    return _sign(
        owner_token, f"v2:hello_ack:{client_nonce}:{server_nonce}:{audio_session_token}:{ts_ms}"
    )


def verify_hello_ack_hmac(
    owner_token: str,
    client_nonce: str,
    server_nonce: str,
    audio_session_token: str,
    ts_ms: int,
    digest: str,
) -> bool:
    return bool(owner_token.strip()) and _matches(
        compute_hello_ack_hmac(owner_token, client_nonce, server_nonce, audio_session_token, ts_ms),
        digest,
    )


def compute_audio_hello_hmac(owner_token: str, audio_session_token: str, ts_ms: int) -> str:
    return _sign(owner_token, f"v2:audio_hello:{audio_session_token}:{ts_ms}")


def verify_audio_hello_hmac(
    owner_token: str, audio_session_token: str, ts_ms: int, digest: str
) -> bool:
    return bool(owner_token.strip()) and _matches(
        compute_audio_hello_hmac(owner_token, audio_session_token, ts_ms), digest
    )


def verify_audio_hello(
    owner_token: str,
    message: object,
    *,
    expected_token: str,
    issued_at_mono: float,
) -> bool:
    """Bind the first audio frame to a live control session using its local issue time."""
    try:
        hello = validate_message(message, channel="/v2/audio")
    except ProtocolValidationError:
        return False
    payload = hello["payload"]
    token = payload["audio_session_token"]
    return (
        0 <= time.monotonic() - issued_at_mono < AUDIO_TOKEN_TTL_S
        and _matches(token, expected_token)
        and verify_audio_hello_hmac(owner_token, token, hello["ts_ms"], payload["hmac_sha256"])
    )


class AudioHeader(NamedTuple):
    frame_type: int
    seq: int
    sample_rate_hz: int
    channels: int

    def validate(self) -> None:
        if not all(type(value) is int for value in self) or not 0 <= self.seq <= 0xFFFFFFFF:
            raise ProtocolValidationError("Invalid audio header integers")
        if _AUDIO_FORMATS.get(self.frame_type) != (self.sample_rate_hz, self.channels):
            raise ProtocolValidationError("Unknown audio frame type or mismatched PCM format")


def pack_audio_header(
    frame_type: int, seq: int, sample_rate_hz: int | None = None, channels: int | None = None
) -> bytes:
    """Encode a network-order !BIIH header. FLUSH_PLAYBACK carries zeros and no samples."""
    rate, count = _AUDIO_FORMATS.get(frame_type, (0, 0))
    header = AudioHeader(
        frame_type,
        seq,
        rate if sample_rate_hz is None else sample_rate_hz,
        count if channels is None else channels,
    )
    header.validate()
    return AUDIO_HEADER.pack(*header)


def unpack_audio_header(frame: bytes) -> AudioHeader:
    """Read a header alone or at the start of a complete PCM16 frame."""
    if len(frame) < AUDIO_HEADER.size:
        raise ProtocolValidationError("Truncated audio header")
    header = AudioHeader(*AUDIO_HEADER.unpack_from(frame))
    header.validate()
    payload_size = len(frame) - AUDIO_HEADER.size
    if payload_size % 2 or (header.frame_type == FLUSH_PLAYBACK and payload_size):
        raise ProtocolValidationError("Invalid PCM16 or flush payload length")
    return header


def _build(msg_type: str, seq: int, ts_ms: int | None, **payload: object) -> Message:
    return validate_message(
        {
            "version": PROTOCOL_VERSION,
            "type": msg_type,
            "seq": seq,
            "ts_ms": now_ts_ms() if ts_ms is None else ts_ms,
            "payload": payload,
        }
    )


def build_hello(
    owner_token: str,
    *,
    seq: int,
    client_nonce: str | None = None,
    client_version: str = "0.1.0",
    ts_ms: int | None = None,
) -> Message:
    timestamp = now_ts_ms() if ts_ms is None else ts_ms
    nonce = secrets.token_hex(16) if client_nonce is None else client_nonce
    return _build(
        "hello",
        seq,
        timestamp,
        client_nonce=nonce,
        client_version=client_version,
        hmac_sha256=compute_hello_hmac(owner_token, nonce, timestamp),
    )


def build_hello_ack(
    owner_token: str,
    *,
    seq: int,
    client_nonce: str,
    session_counter: int,
    server_nonce: str | None = None,
    audio_session_token: str | None = None,
    heartbeat_interval_ms: int = 1000,
    ts_ms: int | None = None,
) -> Message:
    timestamp = now_ts_ms() if ts_ms is None else ts_ms
    nonce = secrets.token_hex(16) if server_nonce is None else server_nonce
    token = secrets.token_urlsafe(32) if audio_session_token is None else audio_session_token
    return _build(
        "hello_ack",
        seq,
        timestamp,
        server_nonce=nonce,
        hmac_sha256=compute_hello_ack_hmac(owner_token, client_nonce, nonce, token, timestamp),
        audio_session_token=token,
        session_counter=session_counter,
        heartbeat_interval_ms=heartbeat_interval_ms,
        heartbeat_timeout_ms=2500,
    )


def build_audio_hello(
    owner_token: str, *, seq: int, audio_session_token: str, ts_ms: int | None = None
) -> Message:
    timestamp = now_ts_ms() if ts_ms is None else ts_ms
    return _build(
        "audio_hello",
        seq,
        timestamp,
        audio_session_token=audio_session_token,
        hmac_sha256=compute_audio_hello_hmac(owner_token, audio_session_token, timestamp),
    )


def build_heartbeat(*, seq: int, client_ts_ms: int, ts_ms: int | None = None) -> Message:
    return _build("heartbeat", seq, ts_ms, client_ts_ms=client_ts_ms)


def build_heartbeat_ack(
    *,
    seq: int,
    session_counter: int,
    phase: str,
    grant_active: bool,
    ts_ms: int | None = None,
) -> Message:
    return _build(
        "heartbeat_ack",
        seq,
        ts_ms,
        session_counter=session_counter,
        phase=phase,
        grant_active=grant_active,
    )


def build_emergency_stop(*, seq: int, reason: str, ts_ms: int | None = None) -> Message:
    return _build("emergency_stop", seq, ts_ms, reason=reason)


def build_resume_from_pause(*, seq: int, note: str = "", ts_ms: int | None = None) -> Message:
    return _build("resume_from_pause", seq, ts_ms, note=note)


def build_set_embodiment_level(
    *,
    seq: int,
    level: EmbodimentLevel,
    ts_ms: int | None = None,
) -> Message:
    return _build("set_embodiment_level", seq, ts_ms, level=level)


def build_switch_cartridge(*, seq: int, cartridge_id: str, ts_ms: int | None = None) -> Message:
    return _build("switch_cartridge", seq, ts_ms, cartridge_id=cartridge_id)


def build_grant_task_scope(
    *,
    seq: int,
    policy: Literal["window_allowlist", "workspace_scoped"],
    label: str,
    allowed_windows: tuple[str, ...] | None = None,
    workspace_path: str | None = None,
    ts_ms: int | None = None,
) -> Message:
    scope: dict[str, object] = {}
    if allowed_windows is not None:
        if isinstance(allowed_windows, str):
            raise ProtocolValidationError("Expected window titles, not a single string")
        scope["allowed_windows"] = list(allowed_windows)
    if workspace_path is not None:
        scope["workspace_path"] = workspace_path
        scope["os_sandbox_enforced"] = False
    return _build("grant_task_scope", seq, ts_ms, policy=policy, label=label, **scope)


def build_grant_single_match(*, seq: int, match_label: str, ts_ms: int | None = None) -> Message:
    return _build("grant_single_match", seq, ts_ms, match_label=match_label)


def build_confirm_request(
    *, seq: int, request: ConfirmRequest, ts_ms: int | None = None
) -> Message:
    return _build(
        "confirm_request",
        seq,
        ts_ms,
        confirm_id=request.confirm_id,
        cartridge_id=request.cartridge_id,
        action_summary=request.action_summary,
        risk_reason=request.risk_reason,
        roi_norm_box=list(request.roi_norm_box) if request.roi_norm_box is not None else None,
        expires_at_mono_ms=int(request.expires_at_mono * 1000),
    )


def build_confirm_decision(
    *,
    seq: int,
    confirm_id: str,
    approved: bool,
    source: ConfirmSource,
    ts_ms: int | None = None,
) -> Message:
    return _build(
        "confirm_decision",
        seq,
        ts_ms,
        confirm_id=confirm_id,
        approved=approved,
        source=source,
    )


def build_overlay_draw(
    *,
    seq: int,
    overlay_id: str,
    kind: Literal["box", "arrow", "label"],
    roi_norm_box: NormalizedBox,
    label: str = "",
    ts_ms: int | None = None,
) -> Message:
    return _build(
        "overlay_draw",
        seq,
        ts_ms,
        overlay_id=overlay_id,
        kind=kind,
        roi_norm_box=list(roi_norm_box),
        label=label,
    )


def build_overlay_clear(
    *,
    seq: int,
    overlay_id: str | None = None,
    ts_ms: int | None = None,
) -> Message:
    return _build("overlay_clear", seq, ts_ms, overlay_id=overlay_id)


def build_task_progress(
    *,
    seq: int,
    task_id: str,
    status: TaskStatus,
    summary: str,
    ts_ms: int | None = None,
) -> Message:
    return _build("task_progress", seq, ts_ms, task_id=task_id, status=status, summary=summary)


def build_voice_control(*, seq: int, enabled: bool, ts_ms: int | None = None) -> Message:
    return _build("voice_control", seq, ts_ms, enabled=enabled)


def build_voice_state(*, seq: int, state: VoiceState, ts_ms: int | None = None) -> Message:
    return _build("voice_state", seq, ts_ms, state=state)


def build_user_text_command(*, seq: int, text: str, ts_ms: int | None = None) -> Message:
    return _build("user_text_command", seq, ts_ms, text=text)


def build_state_update(
    *,
    seq: int,
    phase: str,
    session_counter: int,
    grant_active: bool,
    grant_id: str | None,
    is_stopped: bool,
    last_stop_reason: str | None,
    cartridge_id: str | None,
    embodiment_level: EmbodimentLevel,
    takeover_mode: TakeoverMode,
    escape_hotkey: str | None = None,
    thought_pill: str | None = None,
    active_batch: str | None = None,
    frame_id: int = 0,
    state_revision: int = 0,
    ts_ms: int | None = None,
) -> Message:
    return _build(
        "state_update",
        seq,
        ts_ms,
        phase=phase,
        session_counter=session_counter,
        grant_active=grant_active,
        grant_id=grant_id,
        is_stopped=is_stopped,
        last_stop_reason=last_stop_reason,
        cartridge_id=cartridge_id,
        embodiment_level=embodiment_level,
        takeover_mode=takeover_mode,
        escape_hotkey=escape_hotkey,
        thought_pill=thought_pill,
        active_batch=active_batch,
        frame_id=frame_id,
        state_revision=state_revision,
    )


def build_safety_alert(
    *,
    seq: int,
    severity: SafetySeverity,
    phase: str,
    reason: str,
    description: str,
    requires_manual_reset: bool,
    ts_ms: int | None = None,
) -> Message:
    return _build(
        "safety_alert",
        seq,
        ts_ms,
        severity=severity,
        phase=phase,
        reason=reason,
        description=description,
        requires_manual_reset=requires_manual_reset,
    )


def build_action_event(
    *,
    seq: int,
    task_id: str,
    action_id: str,
    action_name: str,
    verify_status: Literal["verified", "rejected", "uncertain", "cancelled"],
    session_counter: int,
    cancel_reason: str | None = None,
    ts_ms: int | None = None,
) -> Message:
    return _build(
        "action_event",
        seq,
        ts_ms,
        task_id=task_id,
        action_id=action_id,
        action_name=action_name,
        verify_status=verify_status,
        session_counter=session_counter,
        cancel_reason=cancel_reason,
    )


def build_error(*, seq: int, code: str, message: str, ts_ms: int | None = None) -> Message:
    return _build("error", seq, ts_ms, code=code, message=message)
