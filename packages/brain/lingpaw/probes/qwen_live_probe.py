"""Wave 0.5B Qwen-Audio-Live protocol probe and ``/v2/audio`` binary codec.

Official Alibaba Cloud Model Studio ``qwen-audio-3.1-live`` wire facts encoded here
(see https://help.aliyun.com/en/model-studio/qwen-audio-live-websocket-access):

* Endpoint (Beijing): ``wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-3.1-live``
  (Singapore: ``.ap-southeast-1.maas.aliyuncs.com``); header ``Authorization: Bearer <API Key>``.
* Handshake: send ``session.update`` (omit ``session.transport``) and wait for ``session.updated``.
* Uplink: ``session.input_audio.append`` carrying Base64 PCM16LE 16 kHz mono frames.
* Downlink: ``session.output_audio.delta`` carrying Base64 PCM16LE 24 kHz mono frames.
* Transcripts: ``session.input_transcript.delta`` / ``session.output_transcript.delta``.
* Teardown: ``session.close`` -> ``session.closed``.

The official client-event list does not document ``response.cancel``; barge-in is driven by
the local ``/v2/audio`` ``FLUSH_PLAYBACK`` frame (instant queue drain) plus a
``response.cancel`` JSON event, whose ``error`` reply is tolerated in ``--live`` mode.

CLI::

    python -m lingpaw.probes.qwen_live_probe --mock   # in-process loopback WSS probe
    python -m lingpaw.probes.qwen_live_probe --live   # real workspace-scoped WSS probe

Exit codes: 0 = report.ok, 1 = probe failure, 2 = missing credentials or invalid config.
The JSON report never contains ``DASHSCOPE_API_KEY``; errors are scrubbed with
``lingpaw.logging_redaction.redact_text``.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import contextlib
import json
import logging
import math
import struct
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any, Final, Generic, TypeVar

import numpy as np
from pydantic import AliasChoices, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed, WebSocketException

from lingpaw.config import DEFAULT_ENV_FILE
from lingpaw.logging_redaction import SecretRedactingFilter, redact_text

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

AUDIO_FRAME_HEADER_STRUCT: Final[struct.Struct] = struct.Struct("!BIIH")
AUDIO_FRAME_HEADER_SIZE: Final[int] = AUDIO_FRAME_HEADER_STRUCT.size
MAX_UINT32: Final[int] = 0xFFFFFFFF
MAX_UINT16: Final[int] = 0xFFFF
MIN_PCM_SAMPLE_RATE_HZ: Final[int] = 8000
MAX_PCM_SAMPLE_RATE_HZ: Final[int] = 384000

QWEN_AUDIO_SERVICE_MODEL: Final[str] = "qwen-audio-3.1-live"
DEFAULT_SESSION_MODEL: Final[str] = "qwen-audio-3.1-live"
DEFAULT_QWEN_AUDIO_WSS_TEMPLATE: Final[str] = (
    "wss://{workspace_id}.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model={service_model}"
)
DEFAULT_UPLINK_SAMPLE_RATE_HZ: Final[int] = 16000
DEFAULT_DOWNLINK_SAMPLE_RATE_HZ: Final[int] = 24000
PLAYBACK_SAMPLE_RATE_HZ: Final[int] = 48000
DEFAULT_QUEUE_MAX_FRAMES: Final[int] = 64
BARGE_IN_FLUSH_BUDGET_MS: Final[float] = 5.0
BARGE_IN_AFTER_DELTAS: Final[int] = 3
MOCK_API_KEY: Final[str] = "mock-dashscope-api-key-not-a-secret"

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class QwenLiveProbeError(Exception):
    """Base error for the Wave 0.5B Qwen-Audio-Live probe."""


class AudioFrameError(QwenLiveProbeError):
    """Raised when a ``/v2/audio`` binary frame is malformed."""


class QwenProtocolError(QwenLiveProbeError):
    """Raised when a Qwen-Audio-Live JSON event violates the wire contract."""


class MissingCredentialsError(QwenLiveProbeError):
    """Raised when live probe credentials are absent; never contains secret values."""


# ---------------------------------------------------------------------------
# /v2/audio binary frame codec (plan §4.2)
# ---------------------------------------------------------------------------


class AudioFrameType(IntEnum):
    """Frame types for the physically split ``/v2/audio`` channel."""

    UPLINK_PCM = 0x01
    DOWNLINK_PCM = 0x02
    FLUSH_PLAYBACK = 0x03


@dataclass(frozen=True, slots=True)
class AudioFrame:
    """Decoded ``/v2/audio`` binary frame."""

    frame_type: AudioFrameType
    seq: int
    sample_rate_hz: int
    channels: int
    payload: bytes = b""


def _validate_frame_fields(
    frame_type: AudioFrameType,
    seq: int,
    sample_rate_hz: int,
    channels: int,
    payload: bytes,
) -> None:
    if not 0 <= seq <= MAX_UINT32:
        raise AudioFrameError(f"seq out of uint32 range: {seq}")
    if not 0 <= sample_rate_hz <= MAX_UINT32:
        raise AudioFrameError(f"sample_rate_hz out of uint32 range: {sample_rate_hz}")
    if not 0 <= channels <= MAX_UINT16:
        raise AudioFrameError(f"channels out of uint16 range: {channels}")
    if frame_type is AudioFrameType.FLUSH_PLAYBACK:
        if payload:
            raise AudioFrameError("FLUSH_PLAYBACK frame must have an empty payload")
        return
    if channels != 1:
        raise AudioFrameError(f"{frame_type.name} frame must be mono (channels=1), got {channels}")
    if not MIN_PCM_SAMPLE_RATE_HZ <= sample_rate_hz <= MAX_PCM_SAMPLE_RATE_HZ:
        raise AudioFrameError(
            f"{frame_type.name} sample_rate_hz out of range "
            f"[{MIN_PCM_SAMPLE_RATE_HZ}, {MAX_PCM_SAMPLE_RATE_HZ}]: {sample_rate_hz}"
        )
    if len(payload) % 2 != 0:
        raise AudioFrameError(
            f"{frame_type.name} PCM16 payload must have even length, got {len(payload)}"
        )


def encode_audio_frame(
    frame_type: AudioFrameType | int,
    seq: int,
    sample_rate_hz: int,
    channels: int,
    payload: bytes = b"",
) -> bytes:
    """Encode ``struct.pack("!BIIH", type, seq, rate, channels) + payload`` (11-byte header)."""
    try:
        resolved = AudioFrameType(frame_type)
    except ValueError as exc:
        raise AudioFrameError(f"unknown /v2/audio frame type: {frame_type!r}") from exc
    _validate_frame_fields(resolved, seq, sample_rate_hz, channels, payload)
    header = AUDIO_FRAME_HEADER_STRUCT.pack(int(resolved), seq, sample_rate_hz, channels)
    return header + payload


def decode_audio_frame(data: bytes | bytearray | memoryview) -> AudioFrame:
    """Decode and strictly validate a ``/v2/audio`` binary frame."""
    raw = bytes(data)
    if len(raw) < AUDIO_FRAME_HEADER_SIZE:
        raise AudioFrameError(
            f"truncated /v2/audio header: expected {AUDIO_FRAME_HEADER_SIZE} bytes, got {len(raw)}"
        )
    frame_type_raw, seq, sample_rate_hz, channels = AUDIO_FRAME_HEADER_STRUCT.unpack_from(raw, 0)
    try:
        frame_type = AudioFrameType(frame_type_raw)
    except ValueError as exc:
        raise AudioFrameError(f"unknown /v2/audio frame type: 0x{frame_type_raw:02x}") from exc
    payload = raw[AUDIO_FRAME_HEADER_SIZE:]
    _validate_frame_fields(frame_type, seq, sample_rate_hz, channels, payload)
    return AudioFrame(
        frame_type=frame_type,
        seq=seq,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        payload=payload,
    )


def encode_uplink_pcm_frame(
    seq: int,
    pcm16: bytes,
    sample_rate_hz: int = DEFAULT_UPLINK_SAMPLE_RATE_HZ,
) -> bytes:
    """Encode a 16 kHz mono PCM16 uplink frame (``0x01``)."""
    return encode_audio_frame(AudioFrameType.UPLINK_PCM, seq, sample_rate_hz, 1, pcm16)


def encode_downlink_pcm_frame(
    seq: int,
    pcm16: bytes,
    sample_rate_hz: int = DEFAULT_DOWNLINK_SAMPLE_RATE_HZ,
) -> bytes:
    """Encode a 24 kHz mono PCM16 downlink frame (``0x02``)."""
    return encode_audio_frame(AudioFrameType.DOWNLINK_PCM, seq, sample_rate_hz, 1, pcm16)


def encode_flush_playback_frame(seq: int) -> bytes:
    """Encode an empty-payload ``FLUSH_PLAYBACK`` frame (``0x03``)."""
    return encode_audio_frame(AudioFrameType.FLUSH_PLAYBACK, seq, 0, 0, b"")


# ---------------------------------------------------------------------------
# PCM16 mono resampler
# ---------------------------------------------------------------------------


def target_sample_count(sample_count: int, src_rate: int, dst_rate: int) -> int:
    """Exact output sample count for a resample (round-half-up, minimum 1 for non-empty)."""
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError(f"sample rates must be positive: src_rate={src_rate}, dst_rate={dst_rate}")
    if sample_count < 0:
        raise ValueError(f"sample_count must be non-negative: {sample_count}")
    if sample_count == 0:
        return 0
    return max(1, (sample_count * dst_rate + src_rate // 2) // src_rate)


def resample_pcm16_mono(pcm_bytes: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Resample mono PCM16LE audio with linear interpolation, clipping safely to int16.

    Handles ``16000 <-> 24000`` and ``24000 <-> 48000``; the output sample count is
    ``target_sample_count(...)`` so aligned frame sizes (e.g. 20 ms) stay exact.
    """
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError(f"sample rates must be positive: src_rate={src_rate}, dst_rate={dst_rate}")
    if len(pcm_bytes) % 2 != 0:
        raise ValueError(f"PCM16 payload must have even byte length, got {len(pcm_bytes)}")
    if not pcm_bytes:
        return b""
    if src_rate == dst_rate:
        return bytes(pcm_bytes)

    src = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float64)
    src_len = int(src.shape[0])
    out_len = target_sample_count(src_len, src_rate, dst_rate)
    positions = np.arange(out_len, dtype=np.float64) * (float(src_rate) / float(dst_rate))
    lower = np.floor(positions).astype(np.int64)
    np.clip(lower, 0, src_len - 1, out=lower)
    upper = np.minimum(lower + 1, src_len - 1)
    frac = positions - lower
    interpolated = src[lower] * (1.0 - frac) + src[upper] * frac
    quantized = np.clip(np.rint(interpolated), -32768.0, 32767.0).astype("<i2")
    return quantized.tobytes()


# ---------------------------------------------------------------------------
# Bounded audio queue (drop-oldest backpressure + instant flush)
# ---------------------------------------------------------------------------


class BoundedAudioQueue(Generic[T]):
    """Bounded FIFO for downlink audio frames.

    On overflow the oldest stale frame is dropped (``dropped_frames`` counts it).
    ``flush()`` drains the queue synchronously in O(1) for barge-in (< 5 ms budget).
    """

    def __init__(self, max_frames: int = DEFAULT_QUEUE_MAX_FRAMES) -> None:
        if max_frames < 1:
            raise ValueError(f"max_frames must be >= 1, got {max_frames}")
        self._max_frames = max_frames
        self._items: deque[T] = deque()
        self._available = asyncio.Event()
        self._dropped_frames = 0
        self._flushed_frames = 0
        self._enqueued_frames = 0
        self._dequeued_frames = 0

    @property
    def max_frames(self) -> int:
        return self._max_frames

    @property
    def dropped_frames(self) -> int:
        return self._dropped_frames

    @property
    def flushed_frames(self) -> int:
        return self._flushed_frames

    @property
    def enqueued_frames(self) -> int:
        return self._enqueued_frames

    @property
    def dequeued_frames(self) -> int:
        return self._dequeued_frames

    def __len__(self) -> int:
        return len(self._items)

    def qsize(self) -> int:
        return len(self._items)

    def empty(self) -> bool:
        return not self._items

    def put_nowait(self, item: T) -> int:
        """Append ``item``; drop the oldest frame on overflow. Returns dropped count (0 or 1)."""
        dropped = 0
        if len(self._items) >= self._max_frames:
            self._items.popleft()
            self._dropped_frames += 1
            dropped = 1
        self._items.append(item)
        self._enqueued_frames += 1
        self._available.set()
        return dropped

    async def put(self, item: T) -> int:
        return self.put_nowait(item)

    def get_nowait(self) -> T:
        if not self._items:
            raise asyncio.QueueEmpty
        item = self._items.popleft()
        self._dequeued_frames += 1
        if not self._items:
            self._available.clear()
        return item

    async def get(self) -> T:
        while True:
            if self._items:
                return self.get_nowait()
            self._available.clear()
            await self._available.wait()

    def flush(self) -> int:
        """Synchronously drop all buffered frames; returns the number of frames dropped."""
        count = len(self._items)
        if count:
            self._items.clear()
            self._flushed_frames += count
        self._available.clear()
        return count


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class QwenLiveProbeConfig(BaseSettings):
    """Environment-backed configuration for the Qwen-Audio-Live probe.

    Env vars: ``DASHSCOPE_API_KEY`` (``SecretStr``), ``DASHSCOPE_WORKSPACE_ID``, optional
    ``QWEN_AUDIO_WSS_URL`` (template supporting ``{workspace_id}``, ``{model}``,
    ``{service_model}``, ``{session_model}``), optional ``QWEN_AUDIO_SESSION_MODEL``.
    """

    model_config = SettingsConfigDict(
        env_file=DEFAULT_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
        frozen=True,
    )

    api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("DASHSCOPE_API_KEY", "api_key"),
    )
    workspace_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("DASHSCOPE_WORKSPACE_ID", "workspace_id"),
    )
    wss_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("QWEN_AUDIO_WSS_URL", "wss_url"),
    )
    session_model: str = Field(
        default=DEFAULT_SESSION_MODEL,
        validation_alias=AliasChoices("QWEN_AUDIO_SESSION_MODEL", "session_model"),
    )
    uplink_sample_rate_hz: int = Field(
        default=DEFAULT_UPLINK_SAMPLE_RATE_HZ, ge=MIN_PCM_SAMPLE_RATE_HZ, le=48000
    )
    downlink_sample_rate_hz: int = Field(
        default=DEFAULT_DOWNLINK_SAMPLE_RATE_HZ, ge=MIN_PCM_SAMPLE_RATE_HZ, le=48000
    )

    @field_validator("api_key", mode="before")
    @classmethod
    def _blank_secret_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("workspace_id", "wss_url", mode="before")
    @classmethod
    def _blank_str_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("session_model")
    @classmethod
    def _require_session_model(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("QWEN_AUDIO_SESSION_MODEL must not be empty")
        return stripped

    def api_key_value(self) -> str | None:
        if self.api_key is None:
            return None
        value = self.api_key.get_secret_value().strip()
        return value or None

    def secret_values(self) -> tuple[str, ...]:
        value = self.api_key_value()
        return (value,) if value else ()

    def wss_url_template(self) -> str:
        return (self.wss_url or "").strip() or DEFAULT_QWEN_AUDIO_WSS_TEMPLATE

    def resolved_wss_url(self) -> str:
        """Expand the workspace-scoped WSS URL template (never includes the API key)."""
        template = self.wss_url_template()
        workspace_id = (self.workspace_id or "").strip()
        if "{workspace_id}" in template and not workspace_id:
            raise MissingCredentialsError(
                "missing required Qwen-Audio-Live credential: DASHSCOPE_WORKSPACE_ID"
            )
        try:
            return template.format(
                workspace_id=workspace_id,
                model=QWEN_AUDIO_SERVICE_MODEL,
                service_model=QWEN_AUDIO_SERVICE_MODEL,
                session_model=self.session_model,
            )
        except (KeyError, IndexError, ValueError) as exc:
            raise QwenLiveProbeError(
                f"invalid QWEN_AUDIO_WSS_URL template: unsupported placeholder {exc}"
            ) from exc

    def missing_credential_names(self) -> list[str]:
        """Names (never values) of the required env vars that are missing."""
        missing: list[str] = []
        if self.api_key_value() is None:
            missing.append("DASHSCOPE_API_KEY")
        if "{workspace_id}" in self.wss_url_template() and not (self.workspace_id or "").strip():
            missing.append("DASHSCOPE_WORKSPACE_ID")
        return missing

    def require_live_credentials(self) -> None:
        missing = self.missing_credential_names()
        if missing:
            raise MissingCredentialsError(
                "missing required Qwen-Audio-Live credentials: "
                + ", ".join(missing)
                + " (set them in the environment or repo-root .env; never commit real keys)"
            )

    def describe(self) -> dict[str, Any]:
        """Secret-free summary suitable for logs and reports."""
        return {
            "session_model": self.session_model,
            "uplink_sample_rate_hz": self.uplink_sample_rate_hz,
            "downlink_sample_rate_hz": self.downlink_sample_rate_hz,
            "wss_url_configured": self.wss_url is not None,
            "api_key_configured": self.api_key_value() is not None,
            "workspace_id_configured": bool((self.workspace_id or "").strip()),
        }


def configure_probe_logging(config: QwenLiveProbeConfig) -> SecretRedactingFilter:
    """Attach the repo's ``SecretRedactingFilter`` to probe and websockets loggers."""
    redactor = SecretRedactingFilter(config.secret_values())
    for name in (
        "lingpaw.probes.qwen_live_probe",
        "websockets",
        "websockets.client",
        "websockets.server",
    ):
        target = logging.getLogger(name)
        for existing in list(target.filters):
            if isinstance(existing, SecretRedactingFilter):
                target.removeFilter(existing)
        target.addFilter(redactor)
    return redactor


# ---------------------------------------------------------------------------
# Client JSON event builders
# ---------------------------------------------------------------------------


def _new_event_id(prefix: str) -> str:
    return f"evt_{prefix}_{uuid.uuid4().hex[:12]}"


def build_session_update(
    config: QwenLiveProbeConfig,
    *,
    event_id: str | None = None,
    instructions: str | None = None,
    voice: str = "zhixia",
    modalities: Sequence[str] = ("text", "audio"),
    turn_detection_type: str = "server_vad",
    vad_threshold: float = 0.5,
    vad_prefix_padding_ms: int = 300,
    vad_silence_duration_ms: int = 500,
    vad_create_response: bool = True,
    vad_interrupt_response: bool = True,
    tools: Sequence[Mapping[str, Any]] | None = None,
    delegation_type: str = "client",
) -> dict[str, Any]:
    """Build the official ``session.update`` event (PCM16 in 16 kHz / out 24 kHz)."""
    turn_detection: dict[str, Any] = {
        "type": turn_detection_type,
        "input_audio_format": "pcm",
        "output_audio_format": "pcm",
    }
    if turn_detection_type == "server_vad":
        turn_detection.update(
            {
                "threshold": vad_threshold,
                "prefix_padding_ms": vad_prefix_padding_ms,
                "silence_duration_ms": vad_silence_duration_ms,
                "create_response": vad_create_response,
                "interrupt_response": vad_interrupt_response,
            }
        )
    session: dict[str, Any] = {
        "model": config.session_model,
        "modalities": list(modalities),
        "voice": voice,
        "turn_detection": turn_detection,
        "delegation": {"type": delegation_type},
    }
    if instructions is not None:
        session["instructions"] = instructions
    if tools:
        session["tools"] = [dict(tool) for tool in tools]
    return {
        "type": "session.update",
        "event_id": event_id or _new_event_id("session_update"),
        "session": session,
    }


def build_input_audio_append(
    pcm16_bytes: bytes,
    *,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Build ``session.input_audio.append`` with Base64 16 kHz mono PCM16LE audio."""
    if not pcm16_bytes:
        raise ValueError("pcm16_bytes must not be empty")
    if len(pcm16_bytes) % 2 != 0:
        raise ValueError(f"pcm16_bytes must have even length, got {len(pcm16_bytes)}")
    return {
        "type": "session.input_audio.append",
        "event_id": event_id or _new_event_id("audio_append"),
        "audio": base64.b64encode(pcm16_bytes).decode("ascii"),
    }


def build_response_cancel(*, event_id: str | None = None) -> dict[str, Any]:
    """Build the barge-in ``response.cancel`` event.

    Note: the official Qwen-Audio-Live client-event list does not document
    ``response.cancel``; server-side interruption is driven by VAD
    ``interrupt_response``. The probe sends this event together with the local
    ``FLUSH_PLAYBACK`` frame and tolerates an ``error`` reply in ``--live`` mode.
    """
    return {"type": "response.cancel", "event_id": event_id or _new_event_id("cancel")}


def build_session_close(*, event_id: str | None = None) -> dict[str, Any]:
    """Build ``session.close``; the server answers with ``session.closed``."""
    return {"type": "session.close", "event_id": event_id or _new_event_id("close")}


# ---------------------------------------------------------------------------
# Server JSON event parser
# ---------------------------------------------------------------------------


class ServerEventKind(StrEnum):
    SESSION_CREATED = "session.created"
    SESSION_UPDATED = "session.updated"
    SPEECH_STARTED = "input_audio_buffer.speech_started"
    SPEECH_STOPPED = "input_audio_buffer.speech_stopped"
    OUTPUT_AUDIO_DELTA = "session.output_audio.delta"
    INPUT_TRANSCRIPT_DELTA = "session.input_transcript.delta"
    OUTPUT_TRANSCRIPT_DELTA = "session.output_transcript.delta"
    RESPONSE_DONE = "response.done"
    ERROR = "error"
    SESSION_CLOSED = "session.closed"
    UNKNOWN = "unknown"


_EVENT_KINDS: Final[dict[str, ServerEventKind]] = {
    kind.value: kind for kind in ServerEventKind if kind is not ServerEventKind.UNKNOWN
}


@dataclass(frozen=True, slots=True)
class ServerEvent:
    """Parsed Qwen-Audio-Live server event."""

    event_type: str
    kind: ServerEventKind
    event_id: str | None = None
    session_id: str | None = None
    session_model: str | None = None
    audio_pcm16: bytes | None = None
    delta_text: str | None = None
    start_ms: float | None = None
    end_ms: float | None = None
    error_code: str | None = None
    error_message: str | None = None
    response_status: str | None = None
    close_reason: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


def _require_str_field(payload: Mapping[str, Any], key: str, event_type: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise QwenProtocolError(f"{event_type}: missing or invalid string field '{key}'")
    return value


def _optional_str_field(payload: Mapping[str, Any], key: str, event_type: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise QwenProtocolError(f"{event_type}: field '{key}' must be a string")
    return value


def _optional_number_field(payload: Mapping[str, Any], key: str, event_type: str) -> float | None:
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QwenProtocolError(f"{event_type}: field '{key}' must be a number")
    return float(value)


def parse_server_event(raw_json: str | bytes | bytearray | memoryview) -> ServerEvent:
    """Parse and strictly validate one Qwen-Audio-Live server JSON event."""
    if isinstance(raw_json, str):
        text = raw_json
    elif isinstance(raw_json, (bytes, bytearray, memoryview)):
        try:
            text = bytes(raw_json).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise QwenProtocolError(f"server event is not valid UTF-8: {exc}") from exc
    else:
        raise QwenProtocolError(
            f"server event must be str or bytes, got {type(raw_json).__name__}"
        )
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise QwenProtocolError(f"server event is not valid JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise QwenProtocolError(
            f"server event must be a JSON object, got {type(parsed).__name__}"
        )
    payload: dict[str, Any] = parsed
    event_type = _require_str_field(payload, "type", "server event")
    event_id = _optional_str_field(payload, "event_id", event_type)
    kind = _EVENT_KINDS.get(event_type, ServerEventKind.UNKNOWN)
    raw: dict[str, Any] = dict(payload)

    if kind in (ServerEventKind.SESSION_CREATED, ServerEventKind.SESSION_UPDATED):
        session = payload.get("session")
        if not isinstance(session, dict):
            raise QwenProtocolError(f"{event_type}: missing object field 'session'")
        session_dict: dict[str, Any] = session
        return ServerEvent(
            event_type=event_type,
            kind=kind,
            event_id=event_id,
            session_id=_optional_str_field(session_dict, "id", event_type),
            session_model=_optional_str_field(session_dict, "model", event_type),
            raw=raw,
        )

    if kind in (ServerEventKind.SPEECH_STARTED, ServerEventKind.SPEECH_STOPPED):
        start_ms = _optional_number_field(payload, "audio_start_ms", event_type)
        if start_ms is None:
            start_ms = _optional_number_field(payload, "start_ms", event_type)
        end_ms = _optional_number_field(payload, "audio_end_ms", event_type)
        if end_ms is None:
            end_ms = _optional_number_field(payload, "end_ms", event_type)
        return ServerEvent(
            event_type=event_type,
            kind=kind,
            event_id=event_id,
            start_ms=start_ms,
            end_ms=end_ms,
            raw=raw,
        )

    if kind is ServerEventKind.OUTPUT_AUDIO_DELTA:
        delta_b64 = _require_str_field(payload, "delta", event_type)
        try:
            audio = base64.b64decode(delta_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise QwenProtocolError(f"{event_type}: 'delta' is not valid base64: {exc}") from exc
        if len(audio) % 2 != 0:
            raise QwenProtocolError(
                f"{event_type}: decoded PCM16 payload must have even length, got {len(audio)}"
            )
        return ServerEvent(
            event_type=event_type,
            kind=kind,
            event_id=event_id,
            audio_pcm16=audio,
            start_ms=_optional_number_field(payload, "start_ms", event_type),
            end_ms=_optional_number_field(payload, "end_ms", event_type),
            raw=raw,
        )

    if kind in (ServerEventKind.INPUT_TRANSCRIPT_DELTA, ServerEventKind.OUTPUT_TRANSCRIPT_DELTA):
        delta = _require_str_field(payload, "delta", event_type)
        return ServerEvent(
            event_type=event_type,
            kind=kind,
            event_id=event_id,
            delta_text=delta,
            start_ms=_optional_number_field(payload, "start_ms", event_type),
            end_ms=_optional_number_field(payload, "end_ms", event_type),
            raw=raw,
        )

    if kind is ServerEventKind.RESPONSE_DONE:
        response_status: str | None = None
        response = payload.get("response")
        if response is not None:
            if not isinstance(response, dict):
                raise QwenProtocolError(f"{event_type}: field 'response' must be an object")
            response_dict: dict[str, Any] = response
            response_status = _optional_str_field(response_dict, "status", event_type)
        return ServerEvent(
            event_type=event_type,
            kind=kind,
            event_id=event_id,
            response_status=response_status,
            raw=raw,
        )

    if kind is ServerEventKind.ERROR:
        error = payload.get("error")
        if not isinstance(error, dict):
            raise QwenProtocolError(f"{event_type}: missing object field 'error'")
        error_dict: dict[str, Any] = error
        return ServerEvent(
            event_type=event_type,
            kind=kind,
            event_id=event_id,
            error_code=_require_str_field(error_dict, "code", event_type),
            error_message=_require_str_field(error_dict, "message", event_type),
            raw=raw,
        )

    if kind is ServerEventKind.SESSION_CLOSED:
        close_reason = _optional_str_field(payload, "reason", event_type)
        session_id: str | None = None
        session_model: str | None = None
        session = payload.get("session")
        if isinstance(session, dict):
            session_dict = session
            session_id = _optional_str_field(session_dict, "id", event_type)
            session_model = _optional_str_field(session_dict, "model", event_type)
        return ServerEvent(
            event_type=event_type,
            kind=kind,
            event_id=event_id,
            session_id=session_id,
            session_model=session_model,
            close_reason=close_reason,
            raw=raw,
        )

    return ServerEvent(
        event_type=event_type,
        kind=ServerEventKind.UNKNOWN,
        event_id=event_id,
        raw=raw,
    )


# ---------------------------------------------------------------------------
# Latency statistics and report
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LatencyStats:
    samples: int
    min_ms: float
    p50_ms: float
    p95_ms: float
    max_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "samples": self.samples,
            "min_ms": round(self.min_ms, 3),
            "p50_ms": round(self.p50_ms, 3),
            "p95_ms": round(self.p95_ms, 3),
            "max_ms": round(self.max_ms, 3),
        }


def _percentile(ordered: Sequence[float], percentile: float) -> float:
    if not ordered:
        return 0.0
    rank = max(1, math.ceil(percentile / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def summarize_latencies_ms(samples: Sequence[float]) -> LatencyStats:
    """Nearest-rank min / P50 / P95 / max summary over latency samples in milliseconds."""
    if not samples:
        return LatencyStats(samples=0, min_ms=0.0, p50_ms=0.0, p95_ms=0.0, max_ms=0.0)
    ordered = sorted(float(value) for value in samples)
    return LatencyStats(
        samples=len(ordered),
        min_ms=ordered[0],
        p50_ms=_percentile(ordered, 50.0),
        p95_ms=_percentile(ordered, 95.0),
        max_ms=ordered[-1],
    )


@dataclass(slots=True)
class ProbeReport:
    """Secret-free JSON-serializable outcome of one probe run."""

    mode: str
    ok: bool
    wss_url: str
    session_model: str
    uplink_sample_rate_hz: int
    downlink_sample_rate_hz: int
    turns_requested: int
    turns_completed: int
    barge_ins_requested: int
    barge_ins_completed: int
    uplink_frames_sent: int
    uplink_pcm_bytes_sent: int
    downlink_frames_received: int
    downlink_pcm_bytes_received: int
    resampled_input_bytes: int
    resampled_output_bytes: int
    late_frames_after_barge_in: int
    transcript_deltas: int
    error_events: int
    tolerated_cancel_errors: int
    speech_started_events: int
    speech_stopped_events: int
    queue_max_frames: int
    queue_dropped_frames: int
    queue_flushed_frames: int
    first_audio_latency_ms: LatencyStats
    barge_in_latency_ms: LatencyStats
    queue_flush_latency_ms: LatencyStats
    checks: dict[str, bool]
    error: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "ok": self.ok,
            "protocol": {
                "handshake": "session.update -> session.updated",
                "wss_url": self.wss_url,
                "session_model": self.session_model,
                "uplink": {
                    "format": "pcm_s16le",
                    "sample_rate_hz": self.uplink_sample_rate_hz,
                    "channels": 1,
                },
                "downlink": {
                    "format": "pcm_s16le",
                    "sample_rate_hz": self.downlink_sample_rate_hz,
                    "channels": 1,
                },
                "v2_audio_header_bytes": AUDIO_FRAME_HEADER_SIZE,
                "barge_in": "local /v2/audio FLUSH_PLAYBACK frame + response.cancel JSON event",
            },
            "turns": {
                "requested": self.turns_requested,
                "completed": self.turns_completed,
            },
            "barge_ins": {
                "requested": self.barge_ins_requested,
                "completed": self.barge_ins_completed,
                "late_frames_ignored": self.late_frames_after_barge_in,
            },
            "uplink": {
                "frames_sent": self.uplink_frames_sent,
                "pcm_bytes_sent": self.uplink_pcm_bytes_sent,
            },
            "downlink": {
                "frames_received": self.downlink_frames_received,
                "pcm_bytes_received": self.downlink_pcm_bytes_received,
                "resampled_24k_to_48k_input_bytes": self.resampled_input_bytes,
                "resampled_24k_to_48k_output_bytes": self.resampled_output_bytes,
            },
            "latency_ms": {
                "first_audio": self.first_audio_latency_ms.to_dict(),
                "barge_in_total": self.barge_in_latency_ms.to_dict(),
                "queue_flush": self.queue_flush_latency_ms.to_dict(),
            },
            "queue": {
                "max_frames": self.queue_max_frames,
                "dropped_frames": self.queue_dropped_frames,
                "flushed_frames": self.queue_flushed_frames,
            },
            "events": {
                "transcript_deltas": self.transcript_deltas,
                "speech_started": self.speech_started_events,
                "speech_stopped": self.speech_stopped_events,
                "errors": self.error_events,
                "tolerated_cancel_errors": self.tolerated_cancel_errors,
            },
            "checks": dict(self.checks),
            "error": self.error,
            "notes": list(self.notes),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Synthetic PCM16 helpers
# ---------------------------------------------------------------------------


def _synthetic_pcm16(
    sample_rate_hz: int,
    duration_ms: float,
    freq_hz: float,
    *,
    amplitude: float = 0.4,
    phase_offset_rad: float = 0.0,
) -> bytes:
    sample_count = max(1, int(round(sample_rate_hz * duration_ms / 1000.0)))
    timeline = np.arange(sample_count, dtype=np.float64) / float(sample_rate_hz)
    wave = np.sin(2.0 * np.pi * freq_hz * timeline + phase_offset_rad) * (amplitude * 32767.0)
    return np.clip(np.rint(wave), -32768.0, 32767.0).astype("<i2").tobytes()


def _synthetic_speech_frames(sample_rate_hz: int, turn_index: int) -> list[bytes]:
    """8 x 20 ms non-silent PCM16 frames (160 ms) with a per-turn tone."""
    freq_hz = 320.0 + 40.0 * (turn_index % 8)
    return [
        _synthetic_pcm16(sample_rate_hz, 20.0, freq_hz, phase_offset_rad=0.37 * frame_index)
        for frame_index in range(8)
    ]


def _silence_frame_pcm16(sample_rate_hz: int, duration_ms: float = 20.0) -> bytes:
    sample_count = max(1, int(round(sample_rate_hz * duration_ms / 1000.0)))
    return b"\x00\x00" * sample_count


# ---------------------------------------------------------------------------
# In-process loopback mock Qwen-Audio-Live server
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class MockQwenServerConfig:
    expected_api_key: str | None = None
    output_chunk_count: int = 12
    output_chunk_ms: float = 20.0
    chunk_delay_seconds: float = 0.002
    response_tone_hz: float = 660.0
    response_amplitude: float = 0.3


class MockQwenAudioLiveServer:
    """Loopback mock of the official Qwen-Audio-Live WebSocket protocol (no network)."""

    def __init__(self, config: MockQwenServerConfig | None = None) -> None:
        self.config = config or MockQwenServerConfig()
        self.connections = 0
        self.session_updates: list[dict[str, Any]] = []
        self.appends_received = 0
        self.turns_served = 0
        self.cancels_received = 0
        self.errors_sent = 0
        self.session_closes_received = 0
        self._tone_cache: dict[int, bytes] = {}

    @staticmethod
    def _validate_session_update(session_obj: object) -> str | None:
        if not isinstance(session_obj, dict):
            return "session.update requires a 'session' object"
        session: dict[str, Any] = session_obj
        model = session.get("model")
        if not isinstance(model, str) or not model:
            return "session.model must be a non-empty string"
        turn_detection = session.get("turn_detection")
        if not isinstance(turn_detection, dict):
            return "session.turn_detection must be an object"
        turn_dict: dict[str, Any] = turn_detection
        if (
            turn_dict.get("input_audio_format") != "pcm"
            or turn_dict.get("output_audio_format") != "pcm"
        ):
            return "turn_detection must declare pcm input_audio_format and output_audio_format"
        delegation = session.get("delegation")
        if not isinstance(delegation, dict) or delegation.get("type") not in (
            "client",
            "responses",
        ):
            return "session.delegation.type must be 'client' or 'responses'"
        return None

    def _tone_bytes(self, turn_index: int) -> bytes:
        cached = self._tone_cache.get(turn_index)
        if cached is not None:
            return cached
        chunk_count = max(1, self.config.output_chunk_count)
        tone = _synthetic_pcm16(
            DEFAULT_DOWNLINK_SAMPLE_RATE_HZ,
            chunk_count * self.config.output_chunk_ms,
            self.config.response_tone_hz,
            amplitude=self.config.response_amplitude,
            phase_offset_rad=0.11 * turn_index,
        )
        self._tone_cache[turn_index] = tone
        return tone

    async def handle_connection(self, websocket: ServerConnection) -> None:
        self.connections += 1
        connection_index = self.connections
        request = websocket.request
        if request is None:
            return
        if self.config.expected_api_key is not None:
            expected_header = f"Bearer {self.config.expected_api_key}"
            if request.headers.get("Authorization") != expected_header:
                await websocket.close(code=4401, reason="invalid api key")
                return

        send_lock = asyncio.Lock()
        session_id = f"sess_mock_{connection_index}"
        session_config: dict[str, Any] = {}
        session_ready = False
        in_speech = False
        turn_counter = 0
        active_cancel: asyncio.Event | None = None
        active_task: asyncio.Task[None] | None = None

        async def send(payload: dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send(json.dumps(payload, separators=(",", ":")))

        async def send_error(code: str, message: str, *, event_id: str | None = None) -> None:
            self.errors_sent += 1
            error_obj: dict[str, Any] = {
                "type": "invalid_request_error",
                "code": code,
                "message": message,
            }
            if event_id is not None:
                error_obj["event_id"] = event_id
            await send(
                {
                    "type": "error",
                    "event_id": f"evt_err_{self.errors_sent}",
                    "error": error_obj,
                }
            )

        await send(
            {
                "type": "session.created",
                "event_id": "evt_created",
                "session": {
                    "id": session_id,
                    "object": "realtime.session",
                    "model": DEFAULT_SESSION_MODEL,
                    "modalities": ["text", "audio"],
                    "turn_detection": {"type": "server_vad"},
                    "input_audio_transcription": {"model": "mock-asr"},
                    "model_inference": True,
                },
            }
        )

        try:
            async for raw_message in websocket:
                if isinstance(raw_message, bytes):
                    raw_text = raw_message.decode("utf-8", errors="replace")
                else:
                    raw_text = raw_message
                try:
                    decoded = json.loads(raw_text)
                except json.JSONDecodeError:
                    await send_error("invalid_json", "message is not valid JSON")
                    continue
                if not isinstance(decoded, dict):
                    await send_error("invalid_json", "event must be a JSON object")
                    continue
                payload: dict[str, Any] = decoded
                event_type = payload.get("type")
                raw_event_id = payload.get("event_id")
                event_id = raw_event_id if isinstance(raw_event_id, str) else None

                if event_type == "session.update":
                    session_obj = payload.get("session")
                    validation_error = self._validate_session_update(session_obj)
                    if validation_error is not None or not isinstance(session_obj, dict):
                        await send_error(
                            "invalid_session_configuration",
                            validation_error or "invalid session",
                            event_id=event_id,
                        )
                        continue
                    session_config = dict(session_obj)
                    self.session_updates.append(session_config)
                    session_ready = True
                    await send(
                        {
                            "type": "session.updated",
                            "event_id": f"evt_updated_{len(self.session_updates)}",
                            "session": {
                                "id": session_id,
                                "object": "realtime.session",
                                "model": session_config["model"],
                                "modalities": session_config.get("modalities", ["text", "audio"]),
                                "delegation": session_config.get(
                                    "delegation", {"type": "client"}
                                ),
                            },
                        }
                    )
                elif event_type == "session.input_audio.append":
                    if not session_ready:
                        await send_error(
                            "invalid_event_state",
                            "session.update must be confirmed before appending audio",
                            event_id=event_id,
                        )
                        continue
                    audio_b64 = payload.get("audio")
                    if not isinstance(audio_b64, str):
                        await send_error(
                            "invalid_request_error",
                            "audio must be a base64 string",
                            event_id=event_id,
                        )
                        continue
                    try:
                        pcm = base64.b64decode(audio_b64, validate=True)
                    except (binascii.Error, ValueError):
                        await send_error(
                            "invalid_request_error",
                            "audio is not valid base64",
                            event_id=event_id,
                        )
                        continue
                    if len(pcm) % 2 != 0:
                        await send_error(
                            "invalid_request_error",
                            "audio PCM16 length must be even",
                            event_id=event_id,
                        )
                        continue
                    self.appends_received += 1
                    has_speech = any(byte != 0 for byte in pcm)
                    if has_speech and not in_speech:
                        in_speech = True
                        await send(
                            {
                                "type": "input_audio_buffer.speech_started",
                                "event_id": f"evt_speech_started_{self.appends_received}",
                                "audio_start_ms": 0,
                            }
                        )
                    elif not has_speech and in_speech:
                        in_speech = False
                        turn_counter += 1
                        self.turns_served += 1
                        await send(
                            {
                                "type": "input_audio_buffer.speech_stopped",
                                "event_id": f"evt_speech_stopped_{self.appends_received}",
                                "audio_end_ms": turn_counter * 200,
                            }
                        )
                        await send(
                            {
                                "type": "session.input_transcript.delta",
                                "event_id": f"evt_in_transcript_{turn_counter}",
                                "delta": f"mock input transcript for turn {turn_counter}",
                                "start_ms": 0,
                                "end_ms": 200,
                            }
                        )
                        if (
                            active_task is not None
                            and not active_task.done()
                            and active_cancel is not None
                        ):
                            active_cancel.set()
                        cancel_event = asyncio.Event()
                        active_cancel = cancel_event
                        active_task = asyncio.create_task(
                            self._stream_response(send, session_id, turn_counter, cancel_event)
                        )
                elif event_type == "response.cancel":
                    self.cancels_received += 1
                    if active_cancel is not None:
                        active_cancel.set()
                    if active_task is None or active_task.done():
                        await send(
                            {
                                "type": "response.done",
                                "event_id": f"evt_response_done_cancel_{self.cancels_received}",
                                "response": {"id": "resp_none", "status": "cancelled"},
                            }
                        )
                elif event_type == "session.close":
                    self.session_closes_received += 1
                    if active_cancel is not None:
                        active_cancel.set()
                    await send(
                        {
                            "type": "session.closed",
                            "event_id": "evt_closed",
                            "reason": "close_requested",
                            "session": {
                                "id": session_id,
                                "object": "realtime.session",
                                "status": "active",
                                "model": session_config.get("model", DEFAULT_SESSION_MODEL),
                            },
                            "usage": {"seconds": 1.0},
                        }
                    )
                    break
                else:
                    await send_error(
                        "unsupported_event",
                        f"unsupported event type: {event_type!r}",
                        event_id=event_id,
                    )
        except ConnectionClosed:
            pass
        finally:
            if active_cancel is not None:
                active_cancel.set()
            if active_task is not None and not active_task.done():
                active_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await active_task

    async def _stream_response(
        self,
        send: Callable[[dict[str, Any]], Awaitable[None]],
        session_id: str,
        turn_index: int,
        cancel_event: asyncio.Event,
    ) -> None:
        tone = self._tone_bytes(turn_index)
        chunk_ms = self.config.output_chunk_ms
        chunk_samples = int(round(DEFAULT_DOWNLINK_SAMPLE_RATE_HZ * chunk_ms / 1000))
        chunk_bytes = max(2, chunk_samples * 2)
        chunk_count = max(1, self.config.output_chunk_count)
        await send(
            {
                "type": "session.output_transcript.delta",
                "event_id": f"evt_out_transcript_{turn_index}",
                "delta": f"mock reply transcript for turn {turn_index}",
                "start_ms": 0,
                "end_ms": 0,
            }
        )
        for chunk_index in range(chunk_count):
            if cancel_event.is_set():
                break
            start = chunk_index * chunk_bytes
            chunk = tone[start : start + chunk_bytes]
            await send(
                {
                    "type": "session.output_audio.delta",
                    "event_id": f"evt_out_audio_{turn_index}_{chunk_index}",
                    "delta": base64.b64encode(chunk).decode("ascii"),
                    "start_ms": chunk_index * self.config.output_chunk_ms,
                    "end_ms": (chunk_index + 1) * self.config.output_chunk_ms,
                }
            )
            if self.config.chunk_delay_seconds > 0:
                await asyncio.sleep(self.config.chunk_delay_seconds)
        status = "cancelled" if cancel_event.is_set() else "completed"
        await send(
            {
                "type": "response.done",
                "event_id": f"evt_response_done_{turn_index}",
                "response": {"id": f"resp_{session_id}_{turn_index}", "status": status},
            }
        )


@contextlib.asynccontextmanager
async def running_mock_qwen_server(
    config: MockQwenServerConfig | None = None,
) -> AsyncIterator[tuple[str, MockQwenAudioLiveServer]]:
    """Start the loopback mock server on an ephemeral 127.0.0.1 port; yields ``(url, state)``."""
    state = MockQwenAudioLiveServer(config)
    async with serve(state.handle_connection, "127.0.0.1", 0, ping_interval=None) as ws_server:
        sockets = ws_server.sockets
        port = int(sockets[0].getsockname()[1])
        url = f"ws://127.0.0.1:{port}/api-ws/v1/live?model={QWEN_AUDIO_SERVICE_MODEL}"
        yield url, state


# ---------------------------------------------------------------------------
# Probe session runner
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _SessionStats:
    turns_completed: int = 0
    barge_ins_completed: int = 0
    uplink_frames_sent: int = 0
    uplink_pcm_bytes_sent: int = 0
    downlink_frames_received: int = 0
    downlink_pcm_bytes_received: int = 0
    resampled_input_bytes: int = 0
    resampled_output_bytes: int = 0
    resampled_expected_bytes: int = 0
    resample_length_mismatches: int = 0
    late_frames_after_barge_in: int = 0
    transcript_deltas: int = 0
    error_events: int = 0
    tolerated_cancel_errors: int = 0
    speech_started_events: int = 0
    speech_stopped_events: int = 0
    flushed_frames_total: int = 0
    first_audio_latency_samples: list[float] = field(default_factory=list)
    barge_in_latency_samples: list[float] = field(default_factory=list)
    queue_flush_latency_samples: list[float] = field(default_factory=list)


async def _send_json(websocket: ClientConnection, payload: Mapping[str, Any]) -> None:
    await websocket.send(json.dumps(payload, separators=(",", ":")))


async def _playback_consumer(
    queue: BoundedAudioQueue[bytes],
    drain_gate: asyncio.Event,
    stats: _SessionStats,
    *,
    src_rate_hz: int,
    dst_rate_hz: int,
) -> None:
    """Drain the bounded queue and resample 24 kHz downlink audio to 48 kHz playback."""
    while True:
        await drain_gate.wait()
        pcm = await queue.get()
        resampled = resample_pcm16_mono(pcm, src_rate_hz, dst_rate_hz)
        expected_bytes = target_sample_count(len(pcm) // 2, src_rate_hz, dst_rate_hz) * 2
        stats.resampled_input_bytes += len(pcm)
        stats.resampled_output_bytes += len(resampled)
        stats.resampled_expected_bytes += expected_bytes
        if len(resampled) != expected_bytes:
            stats.resample_length_mismatches += 1


async def _recv_event(
    websocket: ClientConnection,
    *,
    timeout_seconds: float,
    idle_seconds: float | None,
    got_audio: bool,
    last_activity: float,
) -> ServerEvent | None:
    effective_timeout = timeout_seconds
    if idle_seconds is not None and got_audio:
        remaining = idle_seconds - (time.perf_counter() - last_activity)
        if remaining <= 0:
            return None
        effective_timeout = min(effective_timeout, remaining)
    try:
        message = await asyncio.wait_for(websocket.recv(), timeout=effective_timeout)
    except TimeoutError:
        if idle_seconds is not None and got_audio:
            return None
        raise QwenProtocolError(
            f"timed out after {effective_timeout:.2f}s waiting for a server event"
        ) from None
    except ConnectionClosed as exc:
        raise QwenProtocolError(f"websocket closed unexpectedly: {exc}") from None
    return parse_server_event(message)


async def _await_event_kind(websocket: ClientConnection, expected: ServerEventKind) -> ServerEvent:
    while True:
        try:
            message = await websocket.recv()
        except ConnectionClosed as exc:
            raise QwenProtocolError(f"websocket closed during handshake: {exc}") from None
        event = parse_server_event(message)
        if event.kind is expected:
            return event
        if event.kind is ServerEventKind.ERROR:
            raise QwenProtocolError(f"server error {event.error_code}: {event.error_message}")
        if event.kind is ServerEventKind.SESSION_CLOSED:
            raise QwenProtocolError(f"session closed during handshake: {event.close_reason}")


async def _perform_handshake(
    websocket: ClientConnection,
    config: QwenLiveProbeConfig,
    *,
    timeout_seconds: float,
) -> tuple[str | None, str | None]:
    try:
        async with asyncio.timeout(timeout_seconds):
            created_event = await _await_event_kind(websocket, ServerEventKind.SESSION_CREATED)
            await _send_json(websocket, build_session_update(config))
            updated_event = await _await_event_kind(websocket, ServerEventKind.SESSION_UPDATED)
    except TimeoutError:
        raise QwenProtocolError(f"handshake timed out after {timeout_seconds:.2f}s") from None
    return created_event.session_id, updated_event.session_id


class _ProbeSession:
    """Drives turns, barge-ins, /v2/audio roundtrips, and 24 kHz -> 48 kHz resampling."""

    def __init__(
        self,
        websocket: ClientConnection,
        config: QwenLiveProbeConfig,
        *,
        mode: str,
        idle_turn_end_seconds: float | None,
        turn_timeout_seconds: float,
    ) -> None:
        self.websocket = websocket
        self.config = config
        self.mode = mode
        self.idle_turn_end_seconds = idle_turn_end_seconds
        self.turn_timeout_seconds = turn_timeout_seconds
        self.queue: BoundedAudioQueue[bytes] = BoundedAudioQueue(
            max_frames=DEFAULT_QUEUE_MAX_FRAMES
        )
        self.drain_gate = asyncio.Event()
        self.drain_gate.set()
        self.stats = _SessionStats()
        self._seq = 0
        self._consumer_task: asyncio.Task[None] | None = None

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    def start_consumer(self) -> None:
        self._consumer_task = asyncio.create_task(
            _playback_consumer(
                self.queue,
                self.drain_gate,
                self.stats,
                src_rate_hz=self.config.downlink_sample_rate_hz,
                dst_rate_hz=PLAYBACK_SAMPLE_RATE_HZ,
            )
        )

    async def stop_consumer(self) -> None:
        self.drain_gate.set()
        task = self._consumer_task
        self._consumer_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def run_turn(self, turn_index: int, *, barge_in: bool) -> None:
        if barge_in:
            self.drain_gate.clear()
        try:
            async with asyncio.timeout(self.turn_timeout_seconds):
                last_uplink_at = await self._send_uplink_utterance(turn_index)
                await self._receive_turn(
                    turn_index,
                    barge_in=barge_in,
                    last_uplink_at=last_uplink_at,
                )
            self.stats.turns_completed += 1
        finally:
            self.drain_gate.set()

    async def _send_uplink_utterance(self, turn_index: int) -> float:
        stats = self.stats
        uplink_rate = self.config.uplink_sample_rate_hz
        frames = _synthetic_speech_frames(uplink_rate, turn_index)
        frames.append(_silence_frame_pcm16(uplink_rate))
        last_sent_at = time.perf_counter()
        for pcm in frames:
            seq = self._next_seq()
            encoded = encode_uplink_pcm_frame(seq, pcm, sample_rate_hz=uplink_rate)
            decoded = decode_audio_frame(encoded)
            if decoded.frame_type is not AudioFrameType.UPLINK_PCM or decoded.payload != pcm:
                raise AudioFrameError("/v2/audio UPLINK_PCM roundtrip mismatch")
            await _send_json(self.websocket, build_input_audio_append(decoded.payload))
            stats.uplink_frames_sent += 1
            stats.uplink_pcm_bytes_sent += len(pcm)
            last_sent_at = time.perf_counter()
        return last_sent_at

    async def _receive_turn(
        self, turn_index: int, *, barge_in: bool, last_uplink_at: float
    ) -> None:
        stats = self.stats
        got_audio = False
        barge_in_done = False
        deltas_received = 0
        last_activity = time.perf_counter()
        while True:
            event = await _recv_event(
                self.websocket,
                timeout_seconds=self.turn_timeout_seconds,
                idle_seconds=self.idle_turn_end_seconds,
                got_audio=got_audio,
                last_activity=last_activity,
            )
            if event is None:
                break
            now = time.perf_counter()
            if event.kind is ServerEventKind.OUTPUT_AUDIO_DELTA:
                if event.audio_pcm16 is None:
                    raise QwenProtocolError(
                        "session.output_audio.delta parsed without audio payload"
                    )
                if barge_in_done:
                    stats.late_frames_after_barge_in += 1
                    continue
                if not got_audio:
                    got_audio = True
                    stats.first_audio_latency_samples.append((now - last_uplink_at) * 1000.0)
                self._enqueue_downlink(event.audio_pcm16)
                last_activity = now
                deltas_received += 1
                if barge_in and deltas_received >= BARGE_IN_AFTER_DELTAS:
                    barge_in_done = True
                    await self._trigger_barge_in()
            elif event.kind is ServerEventKind.RESPONSE_DONE:
                break
            elif event.kind is ServerEventKind.ERROR:
                stats.error_events += 1
                if barge_in_done and self.mode == "live":
                    stats.tolerated_cancel_errors += 1
                    continue
                raise QwenProtocolError(f"server error {event.error_code}: {event.error_message}")
            elif event.kind in (
                ServerEventKind.INPUT_TRANSCRIPT_DELTA,
                ServerEventKind.OUTPUT_TRANSCRIPT_DELTA,
            ):
                stats.transcript_deltas += 1
                last_activity = now
            elif event.kind is ServerEventKind.SPEECH_STARTED:
                stats.speech_started_events += 1
            elif event.kind is ServerEventKind.SPEECH_STOPPED:
                stats.speech_stopped_events += 1
            elif event.kind is ServerEventKind.SESSION_CLOSED:
                raise QwenProtocolError(
                    f"session closed unexpectedly during turn {turn_index}: {event.close_reason}"
                )

    def _enqueue_downlink(self, pcm24k: bytes) -> None:
        stats = self.stats
        seq = self._next_seq()
        encoded = encode_downlink_pcm_frame(
            seq, pcm24k, sample_rate_hz=self.config.downlink_sample_rate_hz
        )
        decoded = decode_audio_frame(encoded)
        if decoded.frame_type is not AudioFrameType.DOWNLINK_PCM or decoded.payload != pcm24k:
            raise AudioFrameError("/v2/audio DOWNLINK_PCM roundtrip mismatch")
        if decoded.sample_rate_hz != self.config.downlink_sample_rate_hz or decoded.channels != 1:
            raise AudioFrameError("/v2/audio DOWNLINK_PCM header mismatch")
        self.queue.put_nowait(decoded.payload)
        stats.downlink_frames_received += 1
        stats.downlink_pcm_bytes_received += len(decoded.payload)

    async def _trigger_barge_in(self) -> None:
        stats = self.stats
        t0 = time.perf_counter()
        await _send_json(self.websocket, build_response_cancel())
        flush_seq = self._next_seq()
        flush_encoded = encode_flush_playback_frame(flush_seq)
        flush_decoded = decode_audio_frame(flush_encoded)
        if (
            flush_decoded.frame_type is not AudioFrameType.FLUSH_PLAYBACK
            or flush_decoded.payload != b""
        ):
            raise AudioFrameError("/v2/audio FLUSH_PLAYBACK roundtrip mismatch")
        t_flush_start = time.perf_counter()
        flushed = self.queue.flush()
        t_flush_end = time.perf_counter()
        t1 = time.perf_counter()
        stats.queue_flush_latency_samples.append((t_flush_end - t_flush_start) * 1000.0)
        stats.barge_in_latency_samples.append((t1 - t0) * 1000.0)
        stats.flushed_frames_total += flushed
        stats.barge_ins_completed += 1
        self.drain_gate.set()


async def _close_session(websocket: ClientConnection) -> None:
    with contextlib.suppress(ConnectionClosed):
        await _send_json(websocket, build_session_close())
        try:
            async with asyncio.timeout(2.0):
                while True:
                    message = await websocket.recv()
                    event = parse_server_event(message)
                    if event.kind is ServerEventKind.SESSION_CLOSED:
                        break
        except TimeoutError:
            pass


def _build_checks(stats: _SessionStats, *, turns: int, barge_ins: int) -> dict[str, bool]:
    return {
        "handshake_ok": True,
        "turns_completed": stats.turns_completed == turns,
        "barge_ins_completed": stats.barge_ins_completed == barge_ins,
        "downlink_24k_decoded": (
            stats.downlink_frames_received > 0
            and stats.downlink_pcm_bytes_received > 0
            and stats.downlink_pcm_bytes_received % 2 == 0
        ),
        "resample_24k_to_48k_ok": (
            stats.resampled_input_bytes > 0
            and stats.resampled_output_bytes == stats.resampled_expected_bytes
            and stats.resample_length_mismatches == 0
        ),
        "queue_flush_under_5ms": all(
            value < BARGE_IN_FLUSH_BUDGET_MS for value in stats.queue_flush_latency_samples
        ),
        "barge_in_flushed_buffered_audio": barge_ins == 0 or stats.flushed_frames_total > 0,
        "no_fatal_protocol_errors": stats.error_events == stats.tolerated_cancel_errors,
        "transcripts_received": stats.transcript_deltas > 0,
    }


def _build_report(
    *,
    mode: str,
    config: QwenLiveProbeConfig,
    wss_url: str,
    turns_requested: int,
    barge_ins_requested: int,
    stats: _SessionStats,
    queue: BoundedAudioQueue[bytes] | None,
    checks: dict[str, bool],
    notes: list[str],
    error: str | None,
) -> ProbeReport:
    secrets = config.secret_values()
    return ProbeReport(
        mode=mode,
        ok=error is None and all(checks.values()),
        wss_url=redact_text(wss_url, secrets),
        session_model=config.session_model,
        uplink_sample_rate_hz=config.uplink_sample_rate_hz,
        downlink_sample_rate_hz=config.downlink_sample_rate_hz,
        turns_requested=turns_requested,
        turns_completed=stats.turns_completed,
        barge_ins_requested=barge_ins_requested,
        barge_ins_completed=stats.barge_ins_completed,
        uplink_frames_sent=stats.uplink_frames_sent,
        uplink_pcm_bytes_sent=stats.uplink_pcm_bytes_sent,
        downlink_frames_received=stats.downlink_frames_received,
        downlink_pcm_bytes_received=stats.downlink_pcm_bytes_received,
        resampled_input_bytes=stats.resampled_input_bytes,
        resampled_output_bytes=stats.resampled_output_bytes,
        late_frames_after_barge_in=stats.late_frames_after_barge_in,
        transcript_deltas=stats.transcript_deltas,
        error_events=stats.error_events,
        tolerated_cancel_errors=stats.tolerated_cancel_errors,
        speech_started_events=stats.speech_started_events,
        speech_stopped_events=stats.speech_stopped_events,
        queue_max_frames=queue.max_frames if queue is not None else DEFAULT_QUEUE_MAX_FRAMES,
        queue_dropped_frames=queue.dropped_frames if queue is not None else 0,
        queue_flushed_frames=(
            queue.flushed_frames if queue is not None else stats.flushed_frames_total
        ),
        first_audio_latency_ms=summarize_latencies_ms(stats.first_audio_latency_samples),
        barge_in_latency_ms=summarize_latencies_ms(stats.barge_in_latency_samples),
        queue_flush_latency_ms=summarize_latencies_ms(stats.queue_flush_latency_samples),
        checks=checks,
        error=error,
        notes=notes,
    )


async def _run_probe_session(
    *,
    mode: str,
    config: QwenLiveProbeConfig,
    wss_url: str,
    turns: int,
    barge_in_turns: set[int],
    headers: Mapping[str, str],
    turn_timeout_seconds: float,
    idle_turn_end_seconds: float | None,
) -> ProbeReport:
    if turns < 1:
        raise ValueError("turns must be >= 1")
    secrets = config.secret_values()
    notes: list[str] = []
    stats = _SessionStats()
    queue: BoundedAudioQueue[bytes] | None = None
    barge_ins = len(barge_in_turns)
    try:
        async with connect(
            wss_url,
            additional_headers=dict(headers),
            proxy=None,
            open_timeout=min(turn_timeout_seconds, 15.0),
            max_size=16 * 1024 * 1024,
        ) as websocket:
            created_session_id, updated_session_id = await _perform_handshake(
                websocket, config, timeout_seconds=turn_timeout_seconds
            )
            session = _ProbeSession(
                websocket,
                config,
                mode=mode,
                idle_turn_end_seconds=idle_turn_end_seconds,
                turn_timeout_seconds=turn_timeout_seconds,
            )
            stats = session.stats
            queue = session.queue
            session.start_consumer()
            try:
                for turn_index in range(turns):
                    await session.run_turn(turn_index, barge_in=turn_index in barge_in_turns)
            finally:
                await session.stop_consumer()
            await _close_session(websocket)
        checks = _build_checks(stats, turns=turns, barge_ins=barge_ins)
        notes.append(
            f"handshake session.created id={created_session_id}; "
            f"session.updated id={updated_session_id}"
        )
        notes.append(
            "first_audio latency = last uplink append -> first 24kHz output_audio.delta; "
            "queue_flush latency = synchronous BoundedAudioQueue.flush() during barge-in"
        )
        return _build_report(
            mode=mode,
            config=config,
            wss_url=wss_url,
            turns_requested=turns,
            barge_ins_requested=barge_ins,
            stats=stats,
            queue=queue,
            checks=checks,
            notes=notes,
            error=None,
        )
    except (QwenLiveProbeError, WebSocketException, OSError, TimeoutError, ValueError) as exc:
        message = redact_text(f"{type(exc).__name__}: {exc}", secrets)
        notes.append(f"probe failed before completing all turns: {type(exc).__name__}")
        return _build_report(
            mode=mode,
            config=config,
            wss_url=wss_url,
            turns_requested=turns,
            barge_ins_requested=barge_ins,
            stats=stats,
            queue=queue,
            checks={"session_completed": False},
            notes=notes,
            error=message,
        )


def choose_barge_in_turns(turns: int, barge_ins: int) -> set[int]:
    """Spread ``barge_ins`` barge-in turns evenly across ``turns`` (0-based indices)."""
    if turns < 1:
        raise ValueError("turns must be >= 1")
    if barge_ins < 0 or barge_ins > turns:
        raise ValueError(f"barge_ins must be within [0, {turns}], got {barge_ins}")
    if barge_ins == 0:
        return set()
    return {(index + 1) * turns // (barge_ins + 1) for index in range(barge_ins)}


def build_auth_headers(config: QwenLiveProbeConfig) -> dict[str, str]:
    """Build the ``Authorization: Bearer`` header; raises without echoing the key."""
    api_key = config.api_key_value()
    if api_key is None:
        raise MissingCredentialsError(
            "missing required Qwen-Audio-Live credential: DASHSCOPE_API_KEY"
        )
    return {"Authorization": f"Bearer {api_key}"}


async def run_mock_probe(
    *,
    turns: int = 10,
    barge_ins: int = 3,
    mock_config: MockQwenServerConfig | None = None,
    turn_timeout_seconds: float = 10.0,
) -> ProbeReport:
    """Run the full probe against an in-process loopback mock Qwen-Audio-Live server."""
    barge_in_turns = choose_barge_in_turns(turns, barge_ins)
    resolved_mock = mock_config if mock_config is not None else MockQwenServerConfig()
    if resolved_mock.expected_api_key is None:
        resolved_mock.expected_api_key = MOCK_API_KEY
    async with running_mock_qwen_server(resolved_mock) as (url, server_state):
        config = QwenLiveProbeConfig(
            api_key=SecretStr(MOCK_API_KEY),
            workspace_id="mock-workspace",
            wss_url=url,
            session_model=DEFAULT_SESSION_MODEL,
            uplink_sample_rate_hz=DEFAULT_UPLINK_SAMPLE_RATE_HZ,
            downlink_sample_rate_hz=DEFAULT_DOWNLINK_SAMPLE_RATE_HZ,
        )
        report = await _run_probe_session(
            mode="mock",
            config=config,
            wss_url=url,
            turns=turns,
            barge_in_turns=barge_in_turns,
            headers=build_auth_headers(config),
            turn_timeout_seconds=turn_timeout_seconds,
            idle_turn_end_seconds=None,
        )
        report.notes.append(
            f"mock server: connections={server_state.connections}, "
            f"session_updates={len(server_state.session_updates)}, "
            f"appends={server_state.appends_received}, turns_served={server_state.turns_served}, "
            f"cancels={server_state.cancels_received}, errors_sent={server_state.errors_sent}, "
            f"session_closes={server_state.session_closes_received}"
        )
        return report


async def run_live_probe(
    config: QwenLiveProbeConfig | None = None,
    *,
    turns: int = 10,
    barge_ins: int = 3,
    turn_timeout_seconds: float = 30.0,
    idle_turn_end_seconds: float | None = 1.0,
) -> ProbeReport:
    """Run the probe against the real workspace-scoped Qwen-Audio-Live WSS endpoint."""
    resolved = config if config is not None else QwenLiveProbeConfig()
    resolved.require_live_credentials()
    wss_url = resolved.resolved_wss_url()
    barge_in_turns = choose_barge_in_turns(turns, barge_ins)
    return await _run_probe_session(
        mode="live",
        config=resolved,
        wss_url=wss_url,
        turns=turns,
        barge_in_turns=barge_in_turns,
        headers=build_auth_headers(resolved),
        turn_timeout_seconds=turn_timeout_seconds,
        idle_turn_end_seconds=idle_turn_end_seconds,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lingpaw.probes.qwen_live_probe",
        description=(
            "Wave 0.5B Qwen-Audio-Live protocol probe: session.update handshake, "
            "16kHz uplink / 24kHz downlink PCM16 events, resampling, and barge-in flush."
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--mock",
        action="store_true",
        help="run against the in-process loopback mock WSS server",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="run against the real DashScope Qwen-Audio-Live WSS endpoint",
    )
    parser.add_argument("--turns", type=int, default=10, help="conversation turns (default: 10)")
    parser.add_argument(
        "--barge-ins",
        type=int,
        default=3,
        help="mid-stream barge-in interruptions (default: 3)",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=None,
        help="per-turn timeout override in seconds",
    )
    return parser


def _print_error_report(mode: str, message: str) -> None:
    payload = {"mode": mode, "ok": False, "error": message}
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    turns = int(args.turns)
    barge_ins = int(args.barge_ins)
    if turns < 1 or barge_ins < 0 or barge_ins > turns:
        parser.error("--turns must be >= 1 and 0 <= --barge-ins <= --turns")

    if args.mock:
        timeout_mock = float(args.timeout_seconds) if args.timeout_seconds is not None else 10.0
        report = asyncio.run(
            run_mock_probe(turns=turns, barge_ins=barge_ins, turn_timeout_seconds=timeout_mock)
        )
        print(report.to_json())
        return 0 if report.ok else 1

    timeout_live = float(args.timeout_seconds) if args.timeout_seconds is not None else 30.0
    try:
        config = QwenLiveProbeConfig()
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors(include_url=False, include_input=False)
        )
        _print_error_report("live", f"invalid Qwen-Audio-Live configuration: {details}")
        return 2
    configure_probe_logging(config)
    try:
        report = asyncio.run(
            run_live_probe(
                config,
                turns=turns,
                barge_ins=barge_ins,
                turn_timeout_seconds=timeout_live,
            )
        )
    except MissingCredentialsError as exc:
        _print_error_report("live", redact_text(str(exc), config.secret_values()))
        return 2
    except QwenLiveProbeError as exc:
        _print_error_report("live", redact_text(str(exc), config.secret_values()))
        return 1
    print(report.to_json())
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
