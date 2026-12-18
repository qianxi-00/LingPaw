"""Strict JSON Schema validator, HMAC-SHA256 helpers, and builders for LingPaw v1 protocol."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Literal

from jsonschema import Draft202012Validator

from lingpaw.config import REPO_ROOT

PROTOCOL_VERSION: Final[str] = "1.0"
PROTOCOL_SCHEMA_PATH: Final[Path] = REPO_ROOT / "protocol" / "lingpaw-protocol.v1.json"

SafetySeverity = Literal["paused_unknown", "hard_stopped"]
TakeoverMode = Literal["manual", "strict"]


class ProtocolValidationError(ValueError):
    """Raised when an incoming or outgoing WebSocket message violates the v1 schema."""


def now_ts_ms() -> int:
    """Return current Unix wall-clock timestamp in non-negative milliseconds."""
    return max(0, int(time.time() * 1000))


@lru_cache(maxsize=1)
def load_protocol_schema() -> dict[str, Any]:
    """Load and cache the canonical Brain <-> Stage JSON Schema from disk."""
    raw = PROTOCOL_SCHEMA_PATH.read_text(encoding="utf-8")
    schema: Any = json.loads(raw)
    if not isinstance(schema, dict):
        raise ProtocolValidationError(
            f"Protocol schema must be a JSON object: {PROTOCOL_SCHEMA_PATH}"
        )
    Draft202012Validator.check_schema(schema)
    return schema


@lru_cache(maxsize=1)
def get_protocol_validator() -> Draft202012Validator:
    """Return the cached JSON Schema Draft 2020-12 validator."""
    return Draft202012Validator(load_protocol_schema())


def validate_message(message: Any) -> dict[str, Any]:
    """Validate a decoded JSON message strictly against `lingpaw-protocol.v1.json`."""
    if not isinstance(message, Mapping):
        raise ProtocolValidationError("Protocol message must be a JSON object")

    data = dict(message)
    validator = get_protocol_validator()
    errors = sorted(validator.iter_errors(data), key=lambda err: list(err.absolute_path))
    if errors:
        first = errors[0]
        path = ".".join(str(part) for part in first.absolute_path) or "<root>"
        raise ProtocolValidationError(f"Schema violation at {path}: {first.message}")
    return data


def compute_hello_hmac(owner_token: str, client_nonce: str, ts_ms: int) -> str:
    """Compute lowercase hex HMAC-SHA256 for `hello`: `hello:{client_nonce}:{ts_ms}`."""
    msg = f"hello:{client_nonce}:{ts_ms}".encode()
    return hmac.new(owner_token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_hello_hmac(owner_token: str, client_nonce: str, ts_ms: int, digest: str) -> bool:
    """Constant-time verification of a `hello` HMAC-SHA256 digest."""
    if not owner_token or not isinstance(digest, str):
        return False
    expected = compute_hello_hmac(owner_token, client_nonce, ts_ms)
    return hmac.compare_digest(expected, digest)


def compute_hello_ack_hmac(
    owner_token: str,
    client_nonce: str,
    server_nonce: str,
    ts_ms: int,
) -> str:
    """Compute lowercase hex HMAC-SHA256 for `hello_ack`: `hello_ack:{c}:{s}:{ts_ms}`."""
    msg = f"hello_ack:{client_nonce}:{server_nonce}:{ts_ms}".encode()
    return hmac.new(owner_token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_hello_ack_hmac(
    owner_token: str,
    client_nonce: str,
    server_nonce: str,
    ts_ms: int,
    digest: str,
) -> bool:
    """Constant-time verification of a `hello_ack` HMAC-SHA256 digest."""
    if not owner_token or not isinstance(digest, str):
        return False
    expected = compute_hello_ack_hmac(owner_token, client_nonce, server_nonce, ts_ms)
    return hmac.compare_digest(expected, digest)


def _build_envelope(
    msg_type: str,
    payload: dict[str, Any],
    *,
    seq: int,
    ts_ms: int | None = None,
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "version": PROTOCOL_VERSION,
        "type": msg_type,
        "seq": seq,
        "ts_ms": now_ts_ms() if ts_ms is None else ts_ms,
        "payload": payload,
    }
    return validate_message(envelope)


def build_hello(
    owner_token: str,
    *,
    seq: int,
    client_nonce: str | None = None,
    client_version: str = "0.1.0",
    ts_ms: int | None = None,
) -> dict[str, Any]:
    """Build a signed Stage -> Brain `hello` message."""
    effective_ts = now_ts_ms() if ts_ms is None else ts_ms
    nonce = secrets.token_hex(16) if client_nonce is None else client_nonce
    digest = compute_hello_hmac(owner_token, nonce, effective_ts)
    return _build_envelope(
        "hello",
        {
            "client_nonce": nonce,
            "client_version": client_version,
            "hmac_sha256": digest,
        },
        seq=seq,
        ts_ms=effective_ts,
    )


def build_hello_ack(
    owner_token: str,
    *,
    seq: int,
    client_nonce: str,
    session_counter: int,
    server_nonce: str | None = None,
    heartbeat_interval_ms: int = 1000,
    heartbeat_timeout_ms: int = 2500,
    ts_ms: int | None = None,
) -> dict[str, Any]:
    """Build a mutually signed Brain -> Stage `hello_ack` message."""
    effective_ts = now_ts_ms() if ts_ms is None else ts_ms
    nonce = secrets.token_hex(16) if server_nonce is None else server_nonce
    digest = compute_hello_ack_hmac(owner_token, client_nonce, nonce, effective_ts)
    return _build_envelope(
        "hello_ack",
        {
            "server_nonce": nonce,
            "hmac_sha256": digest,
            "session_counter": session_counter,
            "heartbeat_interval_ms": heartbeat_interval_ms,
            "heartbeat_timeout_ms": heartbeat_timeout_ms,
        },
        seq=seq,
        ts_ms=effective_ts,
    )


def build_heartbeat_ack(
    *,
    seq: int,
    session_counter: int,
    phase: str,
    grant_active: bool,
    ts_ms: int | None = None,
) -> dict[str, Any]:
    """Build a Brain -> Stage `heartbeat_ack` message."""
    return _build_envelope(
        "heartbeat_ack",
        {
            "session_counter": session_counter,
            "phase": phase,
            "grant_active": grant_active,
        },
        seq=seq,
        ts_ms=ts_ms,
    )


def build_state_update(
    *,
    seq: int,
    phase: str,
    session_counter: int,
    grant_active: bool,
    grant_id: str | None,
    is_stopped: bool,
    last_stop_reason: str | None,
    frame_id: int,
    state_revision: int,
    thought_pill: str | None = None,
    active_batch: str | None = None,
    takeover_mode: TakeoverMode | None = None,
    escape_hotkey: str | None = None,
    ts_ms: int | None = None,
) -> dict[str, Any]:
    """Build a Brain -> Stage `state_update` message."""
    safe_reason = last_stop_reason[:200] if last_stop_reason is not None else None
    safe_grant_id = grant_id[:128] if grant_id is not None else None
    payload: dict[str, Any] = {
        "phase": phase[:64],
        "session_counter": session_counter,
        "grant_active": grant_active,
        "grant_id": safe_grant_id,
        "is_stopped": is_stopped,
        "last_stop_reason": safe_reason,
        "frame_id": frame_id,
        "state_revision": state_revision,
        "thought_pill": thought_pill[:80] if thought_pill is not None else None,
        "active_batch": active_batch[:64] if active_batch is not None else None,
    }
    if takeover_mode is not None:
        payload["takeover_mode"] = takeover_mode
    if escape_hotkey is not None:
        payload["escape_hotkey"] = escape_hotkey[:32]
    return _build_envelope(
        "state_update",
        payload,
        seq=seq,
        ts_ms=ts_ms,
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
) -> dict[str, Any]:
    """Build a Brain -> Stage `safety_alert` message."""
    return _build_envelope(
        "safety_alert",
        {
            "severity": severity,
            "phase": phase[:64],
            "reason": reason[:120],
            "description": description[:400],
            "requires_manual_reset": requires_manual_reset,
        },
        seq=seq,
        ts_ms=ts_ms,
    )


def build_action_event(
    *,
    seq: int,
    match_id: str,
    action_id: str,
    action_name: str,
    verify_status: str,
    cancel_reason: str | None,
    session_counter: int,
    ts_ms: int | None = None,
) -> dict[str, Any]:
    """Build a Brain -> Stage `action_event` message."""
    safe_cancel = cancel_reason[:120] if cancel_reason is not None else None
    return _build_envelope(
        "action_event",
        {
            "match_id": match_id[:128],
            "action_id": action_id[:128],
            "action_name": action_name[:128],
            "verify_status": verify_status,
            "cancel_reason": safe_cancel,
            "session_counter": session_counter,
        },
        seq=seq,
        ts_ms=ts_ms,
    )


def build_error(
    *,
    seq: int,
    code: str,
    message: str,
    ts_ms: int | None = None,
) -> dict[str, Any]:
    """Build a Brain -> Stage `error` message."""
    safe_code = (code.strip() or "protocol_error")[:64]
    safe_msg = (message.strip() or "Protocol error")[:400]
    return _build_envelope(
        "error",
        {
            "code": safe_code,
            "message": safe_msg,
        },
        seq=seq,
        ts_ms=ts_ms,
    )


__all__ = [
    "PROTOCOL_SCHEMA_PATH",
    "PROTOCOL_VERSION",
    "ProtocolValidationError",
    "SafetySeverity",
    "TakeoverMode",
    "build_action_event",
    "build_error",
    "build_heartbeat_ack",
    "build_hello",
    "build_hello_ack",
    "build_safety_alert",
    "build_state_update",
    "compute_hello_ack_hmac",
    "compute_hello_hmac",
    "get_protocol_validator",
    "load_protocol_schema",
    "now_ts_ms",
    "validate_message",
    "verify_hello_ack_hmac",
    "verify_hello_hmac",
]
