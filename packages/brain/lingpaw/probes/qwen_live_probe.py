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
the local ``/v2/audio`` ``FLUSH_PLAYBACK`` frame first (synchronous buffer drain measured from
the trigger point) and only then by a ``response.cancel`` compatibility event. Only the explicit
``--live --probe-cancel-support`` mode tolerates an unsupported-event error with the exact
cancel request ID. Even then, success requires ``response.done`` with status ``cancelled``.

Wire audio is fixed at 16 kHz uplink / 24 kHz downlink; ``uplink_sample_rate_hz`` and
``downlink_sample_rate_hz`` are local client rates that are resampled at the boundary when
they differ from the wire contract. ``--live`` pads each synthetic utterance with trailing
silence longer than the configured VAD silence duration and paces 20 ms frames in real time;
pass ``--input-pcm`` to send a real mono PCM16 recording instead. ``session.model`` defaults
to an official frontend model (``qwen-audio-3.1-realtime-flash``) distinct from the service
route ``?model=qwen-audio-3.1-live``.

CLI::

    python -m lingpaw.probes.qwen_live_probe --mock   # in-process loopback WSS probe
    python -m lingpaw.probes.qwen_live_probe --live   # real workspace-scoped WSS probe

Exit codes: 0 = report.ok, 1 = probe failure, 2 = missing credentials or invalid config.
Reports scrub configured secrets before storage and again at serialization via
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
import os
import struct
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any, Final, Generic, Literal, TypeVar, cast
from urllib.parse import urlsplit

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
QWEN_AUDIO_REALTIME_FLASH_MODEL: Final[str] = "qwen-audio-3.1-realtime-flash"
QWEN_AUDIO_REALTIME_PREVIEW_MODEL: Final[str] = "qwen-audio-4.0-realtime-preview"
OFFICIAL_SESSION_MODELS: Final[frozenset[str]] = frozenset(
    {QWEN_AUDIO_REALTIME_FLASH_MODEL, QWEN_AUDIO_REALTIME_PREVIEW_MODEL}
)
DEFAULT_SESSION_MODEL: Final[str] = QWEN_AUDIO_REALTIME_FLASH_MODEL
DEFAULT_QWEN_REALTIME_WSS_TEMPLATE: Final[str] = (
    "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={session_model}"
)
DEFAULT_QWEN_AUDIO_WSS_TEMPLATE: Final[str] = (
    "wss://{workspace_id}.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model={service_model}"
)
WireDialect = Literal["realtime", "live"]
_REALTIME_SESSION_INSTRUCTIONS: Final[str] = (
    "你是语音测试助手。如果用户让你只读出指定句子，请只原样读出指定句子。"
    "如果用户向你打招呼，请用一两句简短自然的中文回答。"
    "如果用户让你从一数到二十，请用缓慢清晰的语速逐个数字数完。"
)
_REALTIME_NORMAL_SEED_PROMPT: Final[str] = "请只读出这三个字：你好呀"
_REALTIME_BARGE_IN_SEED_PROMPT: Final[str] = (
    "请只读出下面这句话，不要加任何其他字：请你慢慢从一数到二十"
)


def detect_wire_dialect(wss_url: str) -> WireDialect:
    """Detect whether a Qwen Audio WebSocket URL speaks ``/realtime`` or ``/live``."""
    path = urlsplit(wss_url).path.rstrip("/")
    return "realtime" if path.endswith("/realtime") or "/realtime/" in path else "live"
WIRE_UPLINK_SAMPLE_RATE_HZ: Final[int] = 16000
WIRE_DOWNLINK_SAMPLE_RATE_HZ: Final[int] = 24000
DEFAULT_UPLINK_SAMPLE_RATE_HZ: Final[int] = WIRE_UPLINK_SAMPLE_RATE_HZ
DEFAULT_DOWNLINK_SAMPLE_RATE_HZ: Final[int] = WIRE_DOWNLINK_SAMPLE_RATE_HZ
DOWNLINK_WIRE_RATE_TOLERANCE: Final[float] = 0.10
FRAME_DURATION_MS: Final[float] = 20.0
DEFAULT_VAD_SILENCE_DURATION_MS: Final[int] = 500
VAD_SILENCE_MARGIN_MS: Final[int] = 200
LIVE_FRAME_PACING_SECONDS: Final[float] = FRAME_DURATION_MS / 1000.0
PLAYBACK_SAMPLE_RATE_HZ: Final[int] = 48000
DEFAULT_QUEUE_MAX_FRAMES: Final[int] = 64
BARGE_IN_FLUSH_BUDGET_MS: Final[float] = 5.0
BARGE_IN_AFTER_DELTAS: Final[int] = 3
MAX_STRAY_FRAMES_AFTER_BARGE_IN: Final[int] = 2
TOLERATED_CANCEL_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "unsupported_event",
        "unsupported_event_type",
        "unknown_event",
        "unknown_event_type",
        "invalid_event_type",
        "unrecognized_event",
        "unrecognized_event_type",
    }
)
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


def next_frame_seq(seq: int) -> int:
    """Return the next ``/v2/audio`` sequence number, wrapping modulo ``2**32``."""
    return (seq + 1) & MAX_UINT32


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
    ``flush()`` drains the queue synchronously without yielding to the event loop
    (``deque.clear()`` is O(n) in the bounded size, microseconds at the default 64 frames)
    so barge-in can clear buffered playback before any network await.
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
    ``{service_model}``, ``{session_model}``), optional ``QWEN_AUDIO_SESSION_MODEL``
    (official frontend models: ``qwen-audio-3.1-realtime-flash`` or
    ``qwen-audio-4.0-realtime-preview``).

    ``uplink_sample_rate_hz`` / ``downlink_sample_rate_hz`` are local client rates. The wire
    contract is fixed at 16 kHz uplink and 24 kHz downlink; the probe resamples at the
    boundary when a local rate differs from the wire rate.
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
        explicit = (self.wss_url or "").strip()
        if explicit:
            return explicit
        if (self.workspace_id or "").strip():
            return DEFAULT_QWEN_AUDIO_WSS_TEMPLATE
        return DEFAULT_QWEN_REALTIME_WSS_TEMPLATE

    def wire_dialect(self) -> WireDialect:
        return detect_wire_dialect(self.wss_url_template())

    def resolved_wss_url(self) -> str:
        """Expand the configured WSS URL template (never includes the API key)."""
        template = self.wss_url_template()
        workspace_id = (self.workspace_id or "").strip()
        if "{workspace_id}" in template and not workspace_id:
            raise MissingCredentialsError(
                "missing required Qwen-Audio-Live credential: DASHSCOPE_WORKSPACE_ID"
            )
        default_model = (
            self.session_model
            if detect_wire_dialect(template) == "realtime"
            else QWEN_AUDIO_SERVICE_MODEL
        )
        try:
            return template.format(
                workspace_id=workspace_id,
                model=default_model,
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
            "wire_dialect": self.wire_dialect(),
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
    vad_silence_duration_ms: int = DEFAULT_VAD_SILENCE_DURATION_MS,
    vad_create_response: bool = True,
    vad_interrupt_response: bool = True,
    tools: Sequence[Mapping[str, Any]] | None = None,
    delegation_type: str = "client",
    dialect: WireDialect | None = None,
) -> dict[str, Any]:
    """Build ``session.update`` for either ``/realtime`` or workspace-scoped ``/live``.

    In ``live`` dialect, ``config.session_model`` must be an official frontend model
    (``qwen-audio-3.1-realtime-flash`` with ``server_vad``, or
    ``qwen-audio-4.0-realtime-preview`` with ``duplex``). In ``realtime`` dialect, the
    model is selected by the WSS query string and ``session.update`` omits ``model`` and
    ``transport`` while declaring ``pcm16`` input/output formats.
    """
    resolved_dialect = dialect if dialect is not None else config.wire_dialect()
    if resolved_dialect == "realtime":
        rt_turn_detection: dict[str, Any] = {"type": turn_detection_type}
        if turn_detection_type == "server_vad":
            rt_turn_detection.update(
                {
                    "threshold": vad_threshold,
                    "silence_duration_ms": vad_silence_duration_ms,
                }
            )
        rt_session: dict[str, Any] = {
            "modalities": list(modalities),
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "turn_detection": rt_turn_detection,
        }
        if instructions is not None:
            rt_session["instructions"] = instructions
        if tools:
            rt_session["tools"] = [dict(tool) for tool in tools]
        return {
            "type": "session.update",
            "event_id": event_id or _new_event_id("session_update"),
            "session": rt_session,
        }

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
    dialect: WireDialect = "live",
) -> dict[str, Any]:
    """Build uplink PCM16 append event (realtime or live dialect)."""
    if not pcm16_bytes:
        raise ValueError("pcm16_bytes must not be empty")
    if len(pcm16_bytes) % 2 != 0:
        raise ValueError(f"pcm16_bytes must have even length, got {len(pcm16_bytes)}")
    event_type = (
        "input_audio_buffer.append" if dialect == "realtime" else "session.input_audio.append"
    )
    return {
        "type": event_type,
        "event_id": event_id or _new_event_id("audio_append"),
        "audio": base64.b64encode(pcm16_bytes).decode("ascii"),
    }


def build_conversation_item_create(
    text: str,
    *,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Build ``conversation.item.create`` for a realtime user text prompt."""
    return {
        "type": "conversation.item.create",
        "event_id": event_id or _new_event_id("item_create"),
        "item": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        },
    }


def build_response_create(*, event_id: str | None = None) -> dict[str, Any]:
    """Build ``response.create`` to trigger generation on ``/api-ws/v1/realtime``."""
    return {"type": "response.create", "event_id": event_id or _new_event_id("response_create")}


def build_response_cancel(*, event_id: str | None = None) -> dict[str, Any]:
    """Build the barge-in ``response.cancel`` event.

    Note: the official Qwen-Audio-Live client-event list does not document
    ``response.cancel``; server-side interruption is driven by VAD
    ``interrupt_response``. The probe sends this event together with the local
    ``FLUSH_PLAYBACK`` frame and requires explicit server cancellation confirmation.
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
    INPUT_TRANSCRIPT_COMPLETED = "conversation.item.input_audio_transcription.completed"
    OUTPUT_TRANSCRIPT_DELTA = "session.output_transcript.delta"
    OUTPUT_TRANSCRIPT_DONE = "response.audio_transcript.done"
    RESPONSE_DONE = "response.done"
    ERROR = "error"
    SESSION_CLOSED = "session.closed"
    UNKNOWN = "unknown"


_EVENT_KINDS: Final[dict[str, ServerEventKind]] = {
    **{kind.value: kind for kind in ServerEventKind if kind is not ServerEventKind.UNKNOWN},
    "response.audio.delta": ServerEventKind.OUTPUT_AUDIO_DELTA,
    "response.audio_transcript.delta": ServerEventKind.OUTPUT_TRANSCRIPT_DELTA,
    "conversation.item.input_audio_transcription.delta": ServerEventKind.INPUT_TRANSCRIPT_DELTA,
}


@dataclass(frozen=True, slots=True)
class ServerEvent:
    """Parsed Qwen-Audio realtime/live server event."""

    event_type: str
    kind: ServerEventKind
    event_id: str | None = None
    session_id: str | None = None
    session_model: str | None = None
    output_audio_format: str | None = None
    audio_pcm16: bytes | None = None
    delta_text: str | None = None
    start_ms: float | None = None
    end_ms: float | None = None
    error_code: str | None = None
    error_message: str | None = None
    error_event_id: str | None = None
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
            output_audio_format=_optional_str_field(
                session_dict, "output_audio_format", event_type
            ),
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
        raw_delta = payload.get("delta")
        if isinstance(raw_delta, str):
            delta = raw_delta
        elif event_type == "conversation.item.input_audio_transcription.delta" and (
            isinstance(payload.get("text"), str) or isinstance(payload.get("stash"), str)
        ):
            text_part = payload.get("text") if isinstance(payload.get("text"), str) else ""
            stash_part = payload.get("stash") if isinstance(payload.get("stash"), str) else ""
            delta = f"{text_part}{stash_part}"
        else:
            raise QwenProtocolError(f"{event_type}: missing or invalid string field 'delta'")
        return ServerEvent(
            event_type=event_type,
            kind=kind,
            event_id=event_id,
            delta_text=delta,
            start_ms=_optional_number_field(payload, "start_ms", event_type),
            end_ms=_optional_number_field(payload, "end_ms", event_type),
            raw=raw,
        )

    if kind in (
        ServerEventKind.INPUT_TRANSCRIPT_COMPLETED,
        ServerEventKind.OUTPUT_TRANSCRIPT_DONE,
    ):
        transcript = _optional_str_field(payload, "transcript", event_type)
        return ServerEvent(
            event_type=event_type,
            kind=kind,
            event_id=event_id,
            delta_text=transcript,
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
            error_event_id=_optional_str_field(error_dict, "event_id", event_type),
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


def _scrub_report_value(value: Any, secrets: Sequence[str]) -> Any:
    """Recursively scrub configured secret literals and key patterns from report strings."""
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, dict):
        return {str(key): _scrub_report_value(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_report_value(item, secrets) for item in value]
    return value


@dataclass(slots=True)
class ProbeReport:
    """JSON-serializable outcome of one probe run; ``to_dict``/``to_json`` scrub secrets."""

    mode: str
    ok: bool
    wss_url: str
    service_model: str
    requested_session_model: str
    effective_session_model: str | None
    session_id: str | None
    uplink_local_sample_rate_hz: int
    uplink_wire_sample_rate_hz: int
    downlink_local_sample_rate_hz: int
    downlink_wire_sample_rate_hz: int
    turns_requested: int
    turns_completed: int
    turns_failed: int
    barge_ins_requested: int
    barge_ins_completed: int
    uplink_frames_sent: int
    uplink_local_pcm_bytes_sent: int
    uplink_wire_pcm_bytes_sent: int
    downlink_frames_received: int
    downlink_wire_pcm_bytes_received: int
    downlink_wire_rate_validated_frames: int
    playback_resample_input_bytes: int
    playback_resample_output_bytes: int
    late_frames_after_barge_in: int
    input_transcript_deltas: int
    output_transcript_deltas: int
    error_events: int
    tolerated_cancel_errors: int
    speech_started_events: int
    speech_stopped_events: int
    queue_max_frames: int
    queue_dropped_frames: int
    queue_flushed_frames: int
    first_audio_latency_ms: LatencyStats
    barge_in_flush_latency_ms: LatencyStats
    barge_in_cancel_send_latency_ms: LatencyStats
    barge_in_total_latency_ms: LatencyStats
    checks: dict[str, bool]
    turn_failures: list[str] = field(default_factory=list)
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    dialect: WireDialect = "live"
    redaction_secrets: tuple[SecretStr, ...] = field(default_factory=tuple, repr=False)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": self.mode,
            "ok": self.ok,
            "protocol": {
                "dialect": self.dialect,
                "handshake": "session.update -> session.updated",
                "wss_url": self.wss_url,
                "service_model": self.service_model,
                "session_model": self.effective_session_model or self.requested_session_model,
                "requested_session_model": self.requested_session_model,
                "effective_session_model": self.effective_session_model,
                "session_id": self.session_id,
                "uplink": {
                    "wire_format": "pcm_s16le",
                    "wire_sample_rate_hz": self.uplink_wire_sample_rate_hz,
                    "local_sample_rate_hz": self.uplink_local_sample_rate_hz,
                    "channels": 1,
                    "resampled_to_wire": (
                        self.uplink_local_sample_rate_hz != self.uplink_wire_sample_rate_hz
                    ),
                },
                "downlink": {
                    "wire_format": "pcm_s16le",
                    "wire_sample_rate_hz": self.downlink_wire_sample_rate_hz,
                    "local_sample_rate_hz": self.downlink_local_sample_rate_hz,
                    "channels": 1,
                    "resampled_from_wire": (
                        self.downlink_local_sample_rate_hz != self.downlink_wire_sample_rate_hz
                    ),
                },
                "v2_audio_header_bytes": AUDIO_FRAME_HEADER_SIZE,
                "barge_in": (
                    "local /v2/audio FLUSH_PLAYBACK frame first, then native response.cancel"
                    if self.dialect == "realtime"
                    else (
                        "local /v2/audio FLUSH_PLAYBACK frame first, then response.cancel "
                        "compatibility event"
                    )
                ),
            },
            "turns": {
                "requested": self.turns_requested,
                "completed": self.turns_completed,
                "failed": self.turns_failed,
            },
            "barge_ins": {
                "requested": self.barge_ins_requested,
                "completed": self.barge_ins_completed,
                "late_frames_ignored": self.late_frames_after_barge_in,
            },
            "uplink": {
                "frames_sent": self.uplink_frames_sent,
                "local_pcm_bytes_sent": self.uplink_local_pcm_bytes_sent,
                "wire_pcm_bytes_sent": self.uplink_wire_pcm_bytes_sent,
            },
            "downlink": {
                "frames_received": self.downlink_frames_received,
                "wire_pcm_bytes_received": self.downlink_wire_pcm_bytes_received,
                "wire_rate_validated_frames": self.downlink_wire_rate_validated_frames,
                "playback_resample_input_bytes": self.playback_resample_input_bytes,
                "playback_resample_output_bytes": self.playback_resample_output_bytes,
            },
            "latency_ms": {
                "first_audio": self.first_audio_latency_ms.to_dict(),
                "barge_in_flush": self.barge_in_flush_latency_ms.to_dict(),
                "barge_in_cancel_send": self.barge_in_cancel_send_latency_ms.to_dict(),
                "barge_in_total": self.barge_in_total_latency_ms.to_dict(),
            },
            "queue": {
                "max_frames": self.queue_max_frames,
                "dropped_frames": self.queue_dropped_frames,
                "flushed_frames": self.queue_flushed_frames,
            },
            "events": {
                "input_transcript_deltas": self.input_transcript_deltas,
                "output_transcript_deltas": self.output_transcript_deltas,
                "speech_started": self.speech_started_events,
                "speech_stopped": self.speech_stopped_events,
                "errors": self.error_events,
                "tolerated_cancel_errors": self.tolerated_cancel_errors,
            },
            "failures": list(self.turn_failures),
            "checks": dict(self.checks),
            "error": self.error,
            "notes": list(self.notes),
        }
        secrets = tuple(secret.get_secret_value() for secret in self.redaction_secrets)
        return cast(dict[str, Any], _scrub_report_value(payload, secrets))

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Synthetic PCM16 helpers
# ---------------------------------------------------------------------------


def _synthetic_tone_pcm16(
    sample_count: int,
    sample_rate_hz: int,
    freq_hz: float,
    *,
    amplitude: float = 0.4,
    phase_offset_rad: float = 0.0,
) -> bytes:
    count = max(1, sample_count)
    timeline = np.arange(count, dtype=np.float64) / float(sample_rate_hz)
    wave = np.sin(2.0 * np.pi * freq_hz * timeline + phase_offset_rad) * (amplitude * 32767.0)
    return np.clip(np.rint(wave), -32768.0, 32767.0).astype("<i2").tobytes()


def _synthetic_pcm16(
    sample_rate_hz: int,
    duration_ms: float,
    freq_hz: float,
    *,
    amplitude: float = 0.4,
    phase_offset_rad: float = 0.0,
) -> bytes:
    sample_count = max(1, int(round(sample_rate_hz * duration_ms / 1000.0)))
    return _synthetic_tone_pcm16(
        sample_count,
        sample_rate_hz,
        freq_hz,
        amplitude=amplitude,
        phase_offset_rad=phase_offset_rad,
    )


def _synthetic_speech_frames(sample_rate_hz: int, turn_index: int) -> list[bytes]:
    """8 x 20 ms non-silent PCM16 frames (160 ms) with a per-turn tone (mock codec probe)."""
    freq_hz = 320.0 + 40.0 * (turn_index % 8)
    return [
        _synthetic_pcm16(
            sample_rate_hz,
            FRAME_DURATION_MS,
            freq_hz,
            phase_offset_rad=0.37 * frame_index,
        )
        for frame_index in range(8)
    ]


def _silence_frame_pcm16(sample_rate_hz: int, duration_ms: float = FRAME_DURATION_MS) -> bytes:
    sample_count = max(1, int(round(sample_rate_hz * duration_ms / 1000.0)))
    return b"\x00\x00" * sample_count


def _silence_frames_pcm16(sample_rate_hz: int, total_ms: float) -> list[bytes]:
    """Return 20 ms silence frames whose summed duration is at least ``total_ms``."""
    if total_ms <= 0:
        return []
    frame_count = max(1, math.ceil(total_ms / FRAME_DURATION_MS))
    return [_silence_frame_pcm16(sample_rate_hz) for _ in range(frame_count)]


def trailing_silence_ms(vad_silence_duration_ms: int) -> int:
    """Trailing silence strictly exceeds the configured VAD silence duration."""
    return max(0, int(vad_silence_duration_ms)) + VAD_SILENCE_MARGIN_MS


def _split_pcm16_frames(
    data: bytes,
    sample_rate_hz: int,
    frame_ms: float = FRAME_DURATION_MS,
) -> list[bytes]:
    """Split raw mono PCM16LE bytes into fixed-duration frames."""
    if not data:
        raise ValueError("PCM16 payload must not be empty")
    if len(data) % 2 != 0:
        raise ValueError(f"PCM16 payload must have even byte length, got {len(data)}")
    frame_bytes = max(2, int(round(sample_rate_hz * frame_ms / 1000.0)) * 2)
    return [data[offset : offset + frame_bytes] for offset in range(0, len(data), frame_bytes)]


def _trim_pcm16_silence(
    pcm16: bytes,
    sample_rate_hz: int,
    *,
    threshold: int = 200,
    pad_ms: float = 40.0,
) -> bytes:
    """Trim leading/trailing near-silence from captured PCM16 speech while preserving padding."""
    if len(pcm16) < 2 or len(pcm16) % 2 != 0:
        return pcm16
    samples = np.frombuffer(pcm16, dtype="<i2")
    active = np.flatnonzero(np.abs(samples.astype(np.int32)) >= threshold)
    if active.size == 0:
        return pcm16
    pad = max(0, int(round(sample_rate_hz * pad_ms / 1000.0)))
    start = max(0, int(active[0]) - pad)
    end = min(int(samples.shape[0]), int(active[-1]) + 1 + pad)
    return samples[start:end].tobytes()


def _load_pcm16_frames(
    path: Path,
    sample_rate_hz: int,
    frame_ms: float = FRAME_DURATION_MS,
) -> list[bytes]:
    """Load a raw mono PCM16LE recording and split it into fixed-duration frames."""
    data = path.read_bytes()
    if not data:
        raise ValueError(f"input PCM file is empty: {path}")
    if len(data) % 2 != 0:
        raise ValueError(f"input PCM16 file must have even byte length: {path}")
    return _split_pcm16_frames(data, sample_rate_hz, frame_ms)


def _implied_wire_sample_rate(
    pcm16: bytes,
    start_ms: float | None,
    end_ms: float | None,
) -> float | None:
    """Infer the sample rate of a downlink delta from its session-timeline timestamps."""
    if start_ms is None or end_ms is None:
        return None
    duration_ms = end_ms - start_ms
    if duration_ms <= 0:
        return None
    sample_count = len(pcm16) // 2
    return sample_count / (duration_ms / 1000.0)


# ---------------------------------------------------------------------------
# In-process loopback mock Qwen-Audio-Live server
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class MockQwenServerConfig:
    dialect: WireDialect = "live"
    expected_api_key: str | None = None
    allowed_session_models: frozenset[str] = OFFICIAL_SESSION_MODELS
    output_chunk_count: int = 12
    output_chunk_ms: float = 20.0
    output_chunk_samples: int | None = None
    chunk_delay_seconds: float = 0.002
    response_tone_hz: float = 660.0
    response_amplitude: float = 0.3
    emit_delta_timing: bool = True
    failed_turn_indices: frozenset[int] = frozenset()
    empty_audio_turn_indices: frozenset[int] = frozenset()
    cancel_error_code: str | None = None
    cancel_error_event_id: str | None = None
    cancel_error_message: str = "response.cancel is not supported by this mock"
    omit_cancel_error_event_id: bool = False
    emit_response_done: bool = True
    honor_cancel: bool = True
    stray_chunks_after_cancel: int = 0
    echo_auth_in_session_id: bool = False


class MockQwenAudioLiveServer:
    """Loopback mock of the official Qwen-Audio-Live WebSocket protocol (no network).

    Enforces the official frontend ``session.model`` allow-list, VAD ``silence_duration_ms``
    from the handshake (accumulating silence before ``speech_stopped``), and records append
    lengths so tests can assert the 16 kHz wire framing.
    """

    def __init__(self, config: MockQwenServerConfig | None = None) -> None:
        self.config = config or MockQwenServerConfig()
        self.connections = 0
        self.session_updates: list[dict[str, Any]] = []
        self.appends_received = 0
        self.append_lengths: list[int] = []
        self.turns_served = 0
        self.cancels_received = 0
        self.appends_at_cancel = 0
        self.last_speech_frame_at = 0.0
        self.first_audio_sent_at = 0.0
        self.errors_sent = 0
        self.session_closes_received = 0
        self._tone_cache: dict[int, bytes] = {}

    def _validate_session_update(self, session_obj: object) -> str | None:
        if not isinstance(session_obj, dict):
            return "session.update requires a 'session' object"
        session: dict[str, Any] = session_obj
        if self.config.dialect == "realtime":
            if "model" in session or "transport" in session:
                return "realtime session.update must not include 'model' or 'transport'"
            if (
                session.get("input_audio_format") != "pcm16"
                or session.get("output_audio_format") != "pcm16"
            ):
                return "realtime session.update must declare pcm16 input/output audio formats"
            turn_detection = session.get("turn_detection")
            if not isinstance(turn_detection, dict):
                return "session.turn_detection must be an object"
            silence_ms = turn_detection.get("silence_duration_ms", DEFAULT_VAD_SILENCE_DURATION_MS)
            if isinstance(silence_ms, bool) or not isinstance(silence_ms, (int, float)):
                return "turn_detection.silence_duration_ms must be a number"
            if silence_ms <= 0:
                return "turn_detection.silence_duration_ms must be positive"
            return None
        model = session.get("model")
        if not isinstance(model, str) or not model:
            return "session.model must be a non-empty string"
        if model not in self.config.allowed_session_models:
            allowed = ", ".join(sorted(self.config.allowed_session_models))
            return f"session.model {model!r} is not an official frontend model ({allowed})"
        turn_detection = session.get("turn_detection")
        if not isinstance(turn_detection, dict):
            return "session.turn_detection must be an object"
        turn_dict: dict[str, Any] = turn_detection
        if (
            turn_dict.get("input_audio_format") != "pcm"
            or turn_dict.get("output_audio_format") != "pcm"
        ):
            return "turn_detection must declare pcm input_audio_format and output_audio_format"
        if turn_dict.get("type") == "duplex" and model != QWEN_AUDIO_REALTIME_PREVIEW_MODEL:
            return f"duplex turn_detection requires {QWEN_AUDIO_REALTIME_PREVIEW_MODEL}"
        silence_ms = turn_dict.get("silence_duration_ms", DEFAULT_VAD_SILENCE_DURATION_MS)
        if isinstance(silence_ms, bool) or not isinstance(silence_ms, (int, float)):
            return "turn_detection.silence_duration_ms must be a number"
        if silence_ms <= 0:
            return "turn_detection.silence_duration_ms must be positive"
        delegation = session.get("delegation")
        if not isinstance(delegation, dict) or delegation.get("type") not in (
            "client",
            "responses",
        ):
            return "session.delegation.type must be 'client' or 'responses'"
        return None

    def _chunk_samples(self) -> int:
        if self.config.output_chunk_samples is not None:
            return max(1, self.config.output_chunk_samples)
        return max(
            1,
            int(round(WIRE_DOWNLINK_SAMPLE_RATE_HZ * self.config.output_chunk_ms / 1000.0)),
        )

    def _tone_bytes(self, turn_index: int) -> bytes:
        cached = self._tone_cache.get(turn_index)
        if cached is not None:
            return cached
        chunk_count = max(1, self.config.output_chunk_count)
        tone = _synthetic_tone_pcm16(
            chunk_count * self._chunk_samples(),
            WIRE_DOWNLINK_SAMPLE_RATE_HZ,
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
        auth_header = request.headers.get("Authorization")
        if self.config.expected_api_key is not None:
            expected_header = f"Bearer {self.config.expected_api_key}"
            if auth_header != expected_header:
                await websocket.close(code=4401, reason="invalid api key")
                return

        send_lock = asyncio.Lock()
        session_id = (
            auth_header
            if self.config.echo_auth_in_session_id and auth_header
            else f"sess_mock_{connection_index}"
        )
        session_config: dict[str, Any] = {}
        session_ready = False
        in_speech = False
        vad_silence_ms = float(DEFAULT_VAD_SILENCE_DURATION_MS)
        silence_ms_accumulated = 0.0
        turn_counter = 0
        active_cancel: asyncio.Event | None = None
        active_task: asyncio.Task[None] | None = None

        async def send(payload: dict[str, Any]) -> None:
            if not self.config.emit_response_done and payload["type"] == "response.done":
                return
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

        is_realtime = self.config.dialect == "realtime"
        created_session: dict[str, Any] = {
            "id": session_id,
            "object": "realtime.session",
            "model": DEFAULT_SESSION_MODEL,
            "modalities": ["text", "audio"],
            "turn_detection": {"type": "server_vad"},
            "input_audio_transcription": {"model": "fun-asr" if is_realtime else "mock-asr"},
        }
        if is_realtime:
            created_session.update(
                voice="longanqian_v3.1",
                input_audio_format="pcm16",
                output_audio_format="pcm16",
            )
        else:
            created_session["model_inference"] = True
        await send(
            {
                "type": "session.created",
                "event_id": "evt_created",
                "session": created_session,
            }
        )

        expected_append_event = (
            "input_audio_buffer.append" if is_realtime else "session.input_audio.append"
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
                    turn_detection = session_config.get("turn_detection", {})
                    if isinstance(turn_detection, dict):
                        configured_silence = turn_detection.get(
                            "silence_duration_ms", DEFAULT_VAD_SILENCE_DURATION_MS
                        )
                        if isinstance(configured_silence, (int, float)):
                            vad_silence_ms = float(configured_silence)
                    self.session_updates.append(session_config)
                    session_ready = True
                    updated_session: dict[str, Any] = {
                        "id": session_id,
                        "object": "realtime.session",
                        "model": session_config.get("model", DEFAULT_SESSION_MODEL),
                        "modalities": session_config.get("modalities", ["text", "audio"]),
                    }
                    if is_realtime:
                        updated_session.update(
                            input_audio_format=session_config.get("input_audio_format", "pcm16"),
                            output_audio_format=session_config.get("output_audio_format", "pcm16"),
                        )
                    else:
                        updated_session["delegation"] = session_config.get(
                            "delegation", {"type": "client"}
                        )
                    await send(
                        {
                            "type": "session.updated",
                            "event_id": f"evt_updated_{len(self.session_updates)}",
                            "session": updated_session,
                        }
                    )
                elif event_type == expected_append_event:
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
                    self.append_lengths.append(len(pcm))
                    frame_ms = (len(pcm) / 2) / float(WIRE_UPLINK_SAMPLE_RATE_HZ) * 1000.0
                    has_speech = any(byte != 0 for byte in pcm)
                    if has_speech:
                        self.last_speech_frame_at = time.perf_counter()
                        silence_ms_accumulated = 0.0
                        if not in_speech:
                            in_speech = True
                            await send(
                                {
                                    "type": "input_audio_buffer.speech_started",
                                    "event_id": f"evt_speech_started_{self.appends_received}",
                                    "audio_start_ms": 0,
                                }
                            )
                    elif in_speech:
                        silence_ms_accumulated += frame_ms
                        if silence_ms_accumulated >= vad_silence_ms:
                            in_speech = False
                            turn_counter += 1
                            self.turns_served += 1
                            await send(
                                {
                                    "type": "input_audio_buffer.speech_stopped",
                                    "event_id": f"evt_speech_stopped_{self.appends_received}",
                                    "audio_end_ms": int(round(silence_ms_accumulated)),
                                }
                            )
                            if is_realtime:
                                await send(
                                    {
                                        "type": "input_audio_buffer.committed",
                                        "event_id": f"evt_committed_{turn_counter}",
                                        "item_id": f"item_{turn_counter}",
                                    }
                                )
                                await send(
                                    {
                                        "type": "conversation.item.input_audio_transcription.delta",
                                        "event_id": f"evt_in_delta_{turn_counter}",
                                        "delta": f"mock input {turn_counter}",
                                    }
                                )
                                in_completed = ServerEventKind.INPUT_TRANSCRIPT_COMPLETED.value
                                in_text = f"mock input transcript for turn {turn_counter}"
                                await send(
                                    {
                                        "type": in_completed,
                                        "event_id": f"evt_in_done_{turn_counter}",
                                        "transcript": in_text,
                                    }
                                )
                            else:
                                await send(
                                    {
                                        "type": "session.input_transcript.delta",
                                        "event_id": f"evt_in_transcript_{turn_counter}",
                                        "delta": f"mock input transcript for turn {turn_counter}",
                                        "start_ms": 0,
                                        "end_ms": int(round(silence_ms_accumulated)),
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
                                self._stream_response(
                                    send, session_id, turn_counter, cancel_event
                                )
                            )
                elif is_realtime and event_type == "conversation.item.create":
                    if not session_ready:
                        await send_error(
                            "invalid_event_state",
                            "session.update must be confirmed before creating items",
                            event_id=event_id,
                        )
                        continue
                    await send(
                        {
                            "type": "conversation.item.created",
                            "event_id": f"evt_item_created_{self.turns_served + 1}",
                            "item": payload.get("item", {}),
                        }
                    )
                elif is_realtime and event_type == "response.create":
                    if not session_ready:
                        await send_error(
                            "invalid_event_state",
                            "session.update must be confirmed before response.create",
                            event_id=event_id,
                        )
                        continue
                    turn_counter += 1
                    cancel_event = asyncio.Event()
                    active_cancel = cancel_event
                    active_task = asyncio.create_task(
                        self._stream_response(
                            send, session_id, turn_counter, cancel_event, seed=True
                        )
                    )
                elif event_type == "response.cancel":
                    self.cancels_received += 1
                    self.appends_at_cancel = self.appends_received
                    if self.config.cancel_error_code is not None:
                        cancel_error_event_id = (
                            self.config.cancel_error_event_id
                            if self.config.cancel_error_event_id is not None
                            else event_id
                        )
                        if self.config.omit_cancel_error_event_id:
                            cancel_error_event_id = None
                        await send_error(
                            self.config.cancel_error_code,
                            self.config.cancel_error_message,
                            event_id=cancel_error_event_id,
                        )
                    if self.config.honor_cancel:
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

    def _delta_payload(
        self,
        event_id: str,
        chunk: bytes,
        chunk_index: int,
    ) -> dict[str, Any]:
        is_realtime = self.config.dialect == "realtime"
        payload: dict[str, Any] = {
            "type": "response.audio.delta" if is_realtime else "session.output_audio.delta",
            "event_id": event_id,
            "delta": base64.b64encode(chunk).decode("ascii"),
        }
        if not is_realtime and self.config.emit_delta_timing:
            chunk_ms = self.config.output_chunk_ms
            payload["start_ms"] = chunk_index * chunk_ms
            payload["end_ms"] = (chunk_index + 1) * chunk_ms
        return payload

    async def _stream_response(
        self,
        send: Callable[[dict[str, Any]], Awaitable[None]],
        session_id: str,
        turn_index: int,
        cancel_event: asyncio.Event,
        *,
        seed: bool = False,
    ) -> None:
        is_realtime = self.config.dialect == "realtime"
        chunk_bytes = self._chunk_samples() * 2
        chunk_count = max(1, self.config.output_chunk_count)
        if not seed and turn_index in self.config.failed_turn_indices:
            await send(
                {
                    "type": "response.done",
                    "event_id": f"evt_response_done_{turn_index}",
                    "response": {"id": f"resp_{session_id}_{turn_index}", "status": "failed"},
                }
            )
            return
        transcript_text = f"mock reply transcript for turn {turn_index}"
        if is_realtime:
            await send(
                {
                    "type": "response.audio_transcript.delta",
                    "event_id": f"evt_out_transcript_{turn_index}",
                    "delta": transcript_text,
                }
            )
        else:
            await send(
                {
                    "type": "session.output_transcript.delta",
                    "event_id": f"evt_out_transcript_{turn_index}",
                    "delta": transcript_text,
                    "start_ms": 0,
                    "end_ms": 0,
                }
            )
        if not seed and turn_index in self.config.empty_audio_turn_indices:
            await send(
                {
                    "type": "response.done",
                    "event_id": f"evt_response_done_{turn_index}",
                    "response": {"id": f"resp_{session_id}_{turn_index}", "status": "completed"},
                }
            )
            return
        tone = self._tone_bytes(turn_index)
        for chunk_index in range(chunk_count):
            if cancel_event.is_set():
                break
            start = chunk_index * chunk_bytes
            chunk = tone[start : start + chunk_bytes]
            if chunk_index == 0:
                self.first_audio_sent_at = time.perf_counter()
            await send(
                self._delta_payload(
                    f"evt_out_audio_{turn_index}_{chunk_index}",
                    chunk,
                    chunk_index,
                )
            )
            if self.config.chunk_delay_seconds > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        cancel_event.wait(), timeout=self.config.chunk_delay_seconds
                    )
        if cancel_event.is_set():
            for stray_index in range(self.config.stray_chunks_after_cancel):
                start = stray_index * chunk_bytes
                chunk = tone[start : start + chunk_bytes] or tone[:chunk_bytes]
                await send(
                    self._delta_payload(
                        f"evt_stray_{turn_index}_{stray_index}",
                        chunk,
                        chunk_count + stray_index,
                    )
                )
        elif is_realtime:
            await send(
                {
                    "type": "response.audio.done",
                    "event_id": f"evt_out_audio_done_{turn_index}",
                }
            )
            await send(
                {
                    "type": "response.audio_transcript.done",
                    "event_id": f"evt_out_transcript_done_{turn_index}",
                    "transcript": transcript_text,
                }
            )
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
        if state.config.dialect == "realtime":
            url = f"ws://127.0.0.1:{port}/api-ws/v1/realtime?model={DEFAULT_SESSION_MODEL}"
        else:
            url = f"ws://127.0.0.1:{port}/api-ws/v1/live?model={QWEN_AUDIO_SERVICE_MODEL}"
        yield url, state


# ---------------------------------------------------------------------------
# Probe session runner
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _SessionStats:
    turns_completed: int = 0
    turns_failed: int = 0
    barge_ins_completed: int = 0
    uplink_frames_sent: int = 0
    uplink_local_pcm_bytes_sent: int = 0
    uplink_wire_pcm_bytes_sent: int = 0
    uplink_wire_expected_bytes: int = 0
    uplink_wire_rate_mismatches: int = 0
    downlink_frames_received: int = 0
    downlink_wire_pcm_bytes: int = 0
    downlink_wire_frames_validated: int = 0
    downlink_wire_rate_mismatches: int = 0
    playback_input_bytes: int = 0
    playback_output_bytes: int = 0
    playback_expected_bytes: int = 0
    playback_length_mismatches: int = 0
    late_frames_after_barge_in: int = 0
    input_transcript_deltas: int = 0
    output_transcript_deltas: int = 0
    error_events: int = 0
    tolerated_cancel_errors: int = 0
    fatal_error_events: int = 0
    speech_started_events: int = 0
    speech_stopped_events: int = 0
    flushed_frames_total: int = 0
    first_audio_latency_samples: list[float] = field(default_factory=list)
    barge_in_flush_latency_samples: list[float] = field(default_factory=list)
    barge_in_cancel_send_latency_samples: list[float] = field(default_factory=list)
    barge_in_total_latency_samples: list[float] = field(default_factory=list)
    turn_failures: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _TurnOutcome:
    turn_index: int
    barge_in: bool
    ok: bool = False
    failure_reason: str | None = None
    first_audio_at: float | None = None
    audio_frames: int = 0
    audio_bytes: int = 0
    output_transcript_deltas: int = 0
    response_status: str | None = None
    barge_in_triggered: bool = False
    barge_in_flushed_frames: int = 0
    stray_frames_after_barge_in: int = 0
    barge_in_confirmed: bool = False


@dataclass(frozen=True, slots=True)
class _HandshakeInfo:
    created_session_id: str | None
    updated_session_id: str | None
    effective_session_model: str | None
    output_audio_format: str | None = None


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
    """Drain the bounded queue and resample wire 24 kHz downlink audio to the local rate."""
    while True:
        await drain_gate.wait()
        pcm = await queue.get()
        resampled = resample_pcm16_mono(pcm, src_rate_hz, dst_rate_hz)
        expected_bytes = target_sample_count(len(pcm) // 2, src_rate_hz, dst_rate_hz) * 2
        stats.playback_input_bytes += len(pcm)
        stats.playback_output_bytes += len(resampled)
        stats.playback_expected_bytes += expected_bytes
        if len(resampled) != expected_bytes:
            stats.playback_length_mismatches += 1


async def _recv_event(
    websocket: ClientConnection,
    *,
    timeout_seconds: float,
    idle_seconds: float | None,
    got_audio: bool,
    last_activity: float,
) -> tuple[ServerEvent, float] | None:
    effective_timeout = timeout_seconds
    if idle_seconds is not None and got_audio:
        remaining = idle_seconds - (time.perf_counter() - last_activity)
        if remaining <= 0:
            return None
        effective_timeout = min(effective_timeout, remaining)
    try:
        async with asyncio.timeout(effective_timeout):
            message = await websocket.recv()
            received_at = time.perf_counter()
    except TimeoutError:
        if idle_seconds is not None and got_audio:
            return None
        raise QwenProtocolError(
            f"timed out after {effective_timeout:.2f}s waiting for a server event"
        ) from None
    except ConnectionClosed as exc:
        raise QwenProtocolError(f"websocket closed unexpectedly: {exc}") from None
    return parse_server_event(message), received_at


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
    dialect: WireDialect,
    vad_silence_duration_ms: int,
    timeout_seconds: float,
) -> _HandshakeInfo:
    try:
        async with asyncio.timeout(timeout_seconds):
            created_event = await _await_event_kind(websocket, ServerEventKind.SESSION_CREATED)
            await _send_json(
                websocket,
                build_session_update(
                    config,
                    vad_silence_duration_ms=vad_silence_duration_ms,
                    instructions=_REALTIME_SESSION_INSTRUCTIONS if dialect == "realtime" else None,
                    dialect=dialect,
                ),
            )
            updated_event = await _await_event_kind(websocket, ServerEventKind.SESSION_UPDATED)
    except TimeoutError:
        raise QwenProtocolError(f"handshake timed out after {timeout_seconds:.2f}s") from None
    return _HandshakeInfo(
        created_session_id=created_event.session_id,
        updated_session_id=updated_event.session_id,
        effective_session_model=updated_event.session_model or created_event.session_model,
        output_audio_format=(
            updated_event.output_audio_format or created_event.output_audio_format
        ),
    )


class _ProbeSession:
    """Drives turns, barge-ins, /v2/audio roundtrips, wire validation, and playback resampling."""

    def __init__(
        self,
        websocket: ClientConnection,
        config: QwenLiveProbeConfig,
        *,
        mode: str,
        idle_turn_end_seconds: float | None,
        turn_timeout_seconds: float,
        vad_silence_duration_ms: int = DEFAULT_VAD_SILENCE_DURATION_MS,
        frame_pacing_seconds: float = 0.0,
        input_frames: Sequence[bytes] | None = None,
        barge_in_input_frames: Sequence[bytes] | None = None,
        probe_cancel_support: bool = False,
        dialect: WireDialect = "live",
        handshake_output_audio_format: str | None = None,
    ) -> None:
        self.websocket = websocket
        self.config = config
        self.mode = mode
        self.dialect = dialect
        self.handshake_output_audio_format = handshake_output_audio_format
        self.idle_turn_end_seconds = idle_turn_end_seconds
        self.turn_timeout_seconds = turn_timeout_seconds
        self.vad_silence_duration_ms = vad_silence_duration_ms
        self.frame_pacing_seconds = frame_pacing_seconds
        self.input_frames = list(input_frames) if input_frames else None
        self.barge_in_input_frames = (
            list(barge_in_input_frames) if barge_in_input_frames else None
        )
        self.probe_cancel_support = probe_cancel_support
        self.queue: BoundedAudioQueue[bytes] = BoundedAudioQueue(
            max_frames=DEFAULT_QUEUE_MAX_FRAMES
        )
        self.drain_gate = asyncio.Event()
        self.drain_gate.set()
        self.stats = _SessionStats()
        self._seq = 0
        self._generation = 0
        self._active_cancel_event_id: str | None = None
        self._consumer_task: asyncio.Task[None] | None = None

    async def _capture_seed_speech(self, prompt: str) -> list[bytes]:
        """Request one realtime TTS response and convert 24 kHz audio to local uplink frames."""
        chunks: list[bytes] = []
        async with asyncio.timeout(self.turn_timeout_seconds):
            await _send_json(self.websocket, build_conversation_item_create(prompt))
            await _send_json(self.websocket, build_response_create())
            while True:
                message = await self.websocket.recv()
                event = parse_server_event(message)
                if event.kind is ServerEventKind.OUTPUT_AUDIO_DELTA and event.audio_pcm16:
                    chunks.append(event.audio_pcm16)
                elif event.kind is ServerEventKind.RESPONSE_DONE:
                    if event.response_status == "failed":
                        raise QwenProtocolError("realtime warmup seed response failed")
                    break
                elif event.kind is ServerEventKind.ERROR:
                    raise QwenProtocolError(
                        f"realtime warmup seed error {event.error_code}: {event.error_message}"
                    )
                elif event.kind is ServerEventKind.SESSION_CLOSED:
                    raise QwenProtocolError(
                        f"session closed during realtime warmup seed: {event.close_reason}"
                    )
        raw_24k = b"".join(chunks)
        if not raw_24k:
            raise QwenProtocolError("realtime warmup seed produced no audio")
        trimmed_24k = _trim_pcm16_silence(raw_24k, WIRE_DOWNLINK_SAMPLE_RATE_HZ)
        local_rate = self.config.uplink_sample_rate_hz
        resampled = resample_pcm16_mono(trimmed_24k, WIRE_DOWNLINK_SAMPLE_RATE_HZ, local_rate)
        return _split_pcm16_frames(resampled, local_rate)

    async def seed_realtime_speech(self, *, need_barge_in_seed: bool) -> None:
        """Warmup TTS speech seed so live realtime turns send real Chinese voice waveforms."""
        self.input_frames = await self._capture_seed_speech(_REALTIME_NORMAL_SEED_PROMPT)
        if need_barge_in_seed:
            self.barge_in_input_frames = await self._capture_seed_speech(
                _REALTIME_BARGE_IN_SEED_PROMPT
            )

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq = next_frame_seq(seq)
        return seq

    def start_consumer(self) -> None:
        self._consumer_task = asyncio.create_task(
            _playback_consumer(
                self.queue,
                self.drain_gate,
                self.stats,
                src_rate_hz=WIRE_DOWNLINK_SAMPLE_RATE_HZ,
                dst_rate_hz=self.config.downlink_sample_rate_hz,
            )
        )

    async def stop_consumer(self) -> None:
        self.drain_gate.set()
        # Let the consumer drain frames already queued (it runs without yielding while the
        # queue is non-empty) before cancelling it.
        await asyncio.sleep(0)
        task = self._consumer_task
        self._consumer_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def run_turn(self, turn_index: int, *, barge_in: bool) -> _TurnOutcome:
        outcome = _TurnOutcome(turn_index=turn_index, barge_in=barge_in)
        self._active_cancel_event_id = None
        try:
            async with asyncio.timeout(self.turn_timeout_seconds):
                receiver = asyncio.create_task(self._receive_turn(outcome))
                sender = asyncio.create_task(
                    self._send_uplink_utterance(turn_index, barge_in=barge_in)
                )
                try:
                    _, speech_end_at = await asyncio.gather(receiver, sender)
                except BaseException:
                    receiver.cancel()
                    sender.cancel()
                    await asyncio.gather(receiver, sender, return_exceptions=True)
                    raise
            if outcome.first_audio_at is not None:
                latency_ms = max(0.0, outcome.first_audio_at - speech_end_at) * 1000.0
                self.stats.first_audio_latency_samples.append(latency_ms)
            self._finalize_turn_outcome(outcome)
            if outcome.ok:
                self.stats.turns_completed += 1
                if outcome.barge_in_confirmed:
                    self.stats.barge_ins_completed += 1
        except (QwenLiveProbeError, WebSocketException, OSError, ValueError) as exc:
            self._record_turn_failure(outcome, f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self.drain_gate.set()
        return outcome

    def _utterance_frames(self, turn_index: int, *, barge_in: bool = False) -> list[bytes]:
        if barge_in and self.barge_in_input_frames is not None:
            return list(self.barge_in_input_frames)
        if self.input_frames is not None:
            return list(self.input_frames)
        return _synthetic_speech_frames(self.config.uplink_sample_rate_hz, turn_index)

    async def _send_uplink_utterance(self, turn_index: int, *, barge_in: bool = False) -> float:
        stats = self.stats
        local_rate = self.config.uplink_sample_rate_hz
        frames = self._utterance_frames(turn_index, barge_in=barge_in)
        frames.extend(
            _silence_frames_pcm16(local_rate, trailing_silence_ms(self.vad_silence_duration_ms))
        )
        next_frame_at = speech_end_at = time.perf_counter()
        for index, local_pcm in enumerate(frames):
            seq = self._next_seq()
            encoded = encode_uplink_pcm_frame(seq, local_pcm, sample_rate_hz=local_rate)
            decoded = decode_audio_frame(encoded)
            if (
                decoded.frame_type is not AudioFrameType.UPLINK_PCM
                or decoded.payload != local_pcm
                or decoded.sample_rate_hz != local_rate
            ):
                raise AudioFrameError("/v2/audio UPLINK_PCM roundtrip mismatch")
            wire_pcm = (
                local_pcm
                if local_rate == WIRE_UPLINK_SAMPLE_RATE_HZ
                else resample_pcm16_mono(local_pcm, local_rate, WIRE_UPLINK_SAMPLE_RATE_HZ)
            )
            expected_wire_bytes = (
                target_sample_count(len(local_pcm) // 2, local_rate, WIRE_UPLINK_SAMPLE_RATE_HZ) * 2
            )
            stats.uplink_wire_expected_bytes += expected_wire_bytes
            if len(wire_pcm) != expected_wire_bytes:
                stats.uplink_wire_rate_mismatches += 1
                raise AudioFrameError(
                    f"uplink wire resample mismatch: {len(wire_pcm)} != {expected_wire_bytes}"
                )
            if any(local_pcm):
                speech_end_at = time.perf_counter()
            await _send_json(
                self.websocket,
                build_input_audio_append(wire_pcm, dialect=self.dialect),
            )
            stats.uplink_frames_sent += 1
            stats.uplink_local_pcm_bytes_sent += len(local_pcm)
            stats.uplink_wire_pcm_bytes_sent += len(wire_pcm)
            if self.frame_pacing_seconds > 0 and index < len(frames) - 1:
                now = time.perf_counter()
                next_frame_at = max(now, next_frame_at + self.frame_pacing_seconds)
                await asyncio.sleep(next_frame_at - now)
        return speech_end_at

    async def _receive_turn(self, outcome: _TurnOutcome) -> None:
        stats = self.stats
        deltas_received = 0
        last_activity = time.perf_counter()
        while True:
            received = await _recv_event(
                self.websocket,
                timeout_seconds=self.turn_timeout_seconds,
                idle_seconds=self.idle_turn_end_seconds,
                got_audio=outcome.first_audio_at is not None,
                last_activity=last_activity,
            )
            if received is None:
                break
            event, now = received
            if event.kind is ServerEventKind.OUTPUT_AUDIO_DELTA:
                if event.audio_pcm16 is None:
                    raise QwenProtocolError(
                        "session.output_audio.delta parsed without audio payload"
                    )
                if outcome.barge_in_triggered:
                    outcome.stray_frames_after_barge_in += 1
                    stats.late_frames_after_barge_in += 1
                    continue
                if outcome.first_audio_at is None:
                    outcome.first_audio_at = now
                    if outcome.barge_in:
                        self.drain_gate.clear()
                pcm_bytes = self._accept_downlink(event)
                outcome.audio_frames += 1
                outcome.audio_bytes += pcm_bytes
                last_activity = now
                deltas_received += 1
                if outcome.barge_in and deltas_received >= BARGE_IN_AFTER_DELTAS:
                    outcome.barge_in_triggered = True
                    outcome.barge_in_flushed_frames = await self._trigger_barge_in()
            elif event.kind is ServerEventKind.RESPONSE_DONE:
                outcome.response_status = event.response_status
                break
            elif event.kind is ServerEventKind.ERROR:
                stats.error_events += 1
                if self._is_tolerated_cancel_error(event):
                    stats.tolerated_cancel_errors += 1
                    continue
                stats.fatal_error_events += 1
                raise QwenProtocolError(f"server error {event.error_code}: {event.error_message}")
            elif event.kind in (
                ServerEventKind.INPUT_TRANSCRIPT_DELTA,
                ServerEventKind.INPUT_TRANSCRIPT_COMPLETED,
            ):
                stats.input_transcript_deltas += 1
                last_activity = now
            elif event.kind is ServerEventKind.OUTPUT_TRANSCRIPT_DELTA:
                stats.output_transcript_deltas += 1
                outcome.output_transcript_deltas += 1
                last_activity = now
            elif event.kind is ServerEventKind.OUTPUT_TRANSCRIPT_DONE:
                if outcome.output_transcript_deltas == 0:
                    stats.output_transcript_deltas += 1
                    outcome.output_transcript_deltas += 1
                last_activity = now
            elif event.kind is ServerEventKind.SPEECH_STARTED:
                stats.speech_started_events += 1
            elif event.kind is ServerEventKind.SPEECH_STOPPED:
                stats.speech_stopped_events += 1
            elif event.kind is ServerEventKind.SESSION_CLOSED:
                raise QwenProtocolError(
                    f"session closed unexpectedly during turn {outcome.turn_index}: "
                    f"{event.close_reason}"
                )

    def _is_tolerated_cancel_error(self, event: ServerEvent) -> bool:
        if self.mode != "live" or not self.probe_cancel_support:
            return False
        if event.error_code not in TOLERATED_CANCEL_ERROR_CODES:
            return False
        cancel_id = self._active_cancel_event_id
        return cancel_id is not None and event.error_event_id == cancel_id

    def _accept_downlink(self, event: ServerEvent) -> int:
        stats = self.stats
        if event.audio_pcm16 is None:
            raise QwenProtocolError("session.output_audio.delta parsed without audio payload")
        pcm = event.audio_pcm16
        if not pcm or len(pcm) % 2 != 0:
            raise QwenProtocolError(
                "session.output_audio.delta payload must be non-empty even-length PCM16"
            )
        implied_rate = _implied_wire_sample_rate(pcm, event.start_ms, event.end_ms)
        if implied_rate is not None:
            low = WIRE_DOWNLINK_SAMPLE_RATE_HZ * (1.0 - DOWNLINK_WIRE_RATE_TOLERANCE)
            high = WIRE_DOWNLINK_SAMPLE_RATE_HZ * (1.0 + DOWNLINK_WIRE_RATE_TOLERANCE)
            if not low <= implied_rate <= high:
                stats.downlink_wire_rate_mismatches += 1
                raise QwenProtocolError(
                    "session.output_audio.delta wire rate validation failed: implied "
                    f"{implied_rate:.0f} Hz, expected {WIRE_DOWNLINK_SAMPLE_RATE_HZ} Hz"
                )
        elif self.dialect == "realtime":
            if self.handshake_output_audio_format not in ("pcm16", None):
                stats.downlink_wire_rate_mismatches += 1
                raise QwenProtocolError(
                    "realtime output_audio_format validation failed: "
                    f"got {self.handshake_output_audio_format!r}, expected 'pcm16'"
                )
            if self.handshake_output_audio_format != "pcm16":
                stats.downlink_wire_rate_mismatches += 1
                raise QwenProtocolError(
                    "realtime session did not confirm output_audio_format='pcm16' "
                    f"for {WIRE_DOWNLINK_SAMPLE_RATE_HZ} Hz wire validation"
                )
        else:
            raise QwenProtocolError(
                "session.output_audio.delta is missing start_ms/end_ms; cannot validate "
                f"the {WIRE_DOWNLINK_SAMPLE_RATE_HZ} Hz wire sample rate"
            )
        stats.downlink_wire_frames_validated += 1
        seq = self._next_seq()
        encoded = encode_downlink_pcm_frame(
            seq, pcm, sample_rate_hz=WIRE_DOWNLINK_SAMPLE_RATE_HZ
        )
        decoded = decode_audio_frame(encoded)
        if (
            decoded.frame_type is not AudioFrameType.DOWNLINK_PCM
            or decoded.payload != pcm
            or decoded.sample_rate_hz != WIRE_DOWNLINK_SAMPLE_RATE_HZ
            or decoded.channels != 1
        ):
            raise AudioFrameError("/v2/audio DOWNLINK_PCM roundtrip mismatch")
        self.queue.put_nowait(decoded.payload)
        stats.downlink_frames_received += 1
        stats.downlink_wire_pcm_bytes += len(decoded.payload)
        return len(decoded.payload)

    async def _trigger_barge_in(self) -> int:
        stats = self.stats
        t_trigger = time.perf_counter()
        # 1) Invalidate the old playback generation and drain buffered audio synchronously,
        #    before any network await can delay the local flush.
        self._generation += 1
        flushed = self.queue.flush()
        flush_seq = self._next_seq()
        flush_encoded = encode_flush_playback_frame(flush_seq)
        flush_decoded = decode_audio_frame(flush_encoded)
        if (
            flush_decoded.frame_type is not AudioFrameType.FLUSH_PLAYBACK
            or flush_decoded.payload != b""
        ):
            raise AudioFrameError("/v2/audio FLUSH_PLAYBACK roundtrip mismatch")
        t_flushed = time.perf_counter()
        stats.barge_in_flush_latency_samples.append((t_flushed - t_trigger) * 1000.0)
        stats.flushed_frames_total += flushed
        self.drain_gate.set()
        # 2) Only afterwards send the best-effort server-side cancel compatibility event.
        cancel_event = build_response_cancel()
        raw_cancel_id = cancel_event.get("event_id")
        self._active_cancel_event_id = raw_cancel_id if isinstance(raw_cancel_id, str) else None
        t_send_start = time.perf_counter()
        await _send_json(self.websocket, cancel_event)
        t_sent = time.perf_counter()
        stats.barge_in_cancel_send_latency_samples.append((t_sent - t_send_start) * 1000.0)
        stats.barge_in_total_latency_samples.append((t_sent - t_trigger) * 1000.0)
        return flushed

    def _finalize_turn_outcome(self, outcome: _TurnOutcome) -> None:
        if outcome.barge_in:
            if not outcome.barge_in_triggered:
                outcome.ok = False
                outcome.failure_reason = "barge-in not triggered before response ended"
            elif outcome.response_status is None:
                outcome.ok = False
                outcome.failure_reason = "response ended without cancel confirmation"
            elif outcome.response_status != "cancelled":
                outcome.ok = False
                outcome.failure_reason = (
                    f"server did not cancel response (status={outcome.response_status})"
                )
            elif outcome.stray_frames_after_barge_in > MAX_STRAY_FRAMES_AFTER_BARGE_IN:
                outcome.ok = False
                outcome.failure_reason = (
                    f"too many stray frames after cancel: {outcome.stray_frames_after_barge_in}"
                )
            elif outcome.audio_frames < 1:
                outcome.ok = False
                outcome.failure_reason = "no downlink audio before barge-in"
            else:
                outcome.ok = True
                outcome.barge_in_confirmed = True
        elif outcome.response_status == "failed":
            outcome.ok = False
            outcome.failure_reason = "response.done status=failed"
        elif outcome.response_status == "cancelled":
            outcome.ok = False
            outcome.failure_reason = "response cancelled without barge-in"
        elif outcome.response_status not in ("completed", None):
            outcome.ok = False
            outcome.failure_reason = f"unexpected response status={outcome.response_status}"
        elif self.mode == "mock" and outcome.response_status != "completed":
            outcome.ok = False
            outcome.failure_reason = "missing response.done status=completed"
        elif outcome.audio_frames < 1 or outcome.audio_bytes <= 0:
            outcome.ok = False
            outcome.failure_reason = "no downlink audio received"
        elif outcome.output_transcript_deltas < 1:
            outcome.ok = False
            outcome.failure_reason = "no output transcript delta received"
        else:
            outcome.ok = True
        if outcome.failure_reason is not None:
            self._record_turn_failure(outcome, outcome.failure_reason)

    def _record_turn_failure(self, outcome: _TurnOutcome, reason: str) -> None:
        outcome.failure_reason = redact_text(reason, self.config.secret_values())
        self.stats.turns_failed += 1
        self.stats.turn_failures.append(f"turn {outcome.turn_index + 1}: {outcome.failure_reason}")


async def _close_session(
    websocket: ClientConnection,
    *,
    dialect: WireDialect = "live",
) -> None:
    if dialect == "realtime":
        return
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
        "turns_completed": stats.turns_completed == turns and stats.turns_failed == 0,
        "barge_ins_completed": stats.barge_ins_completed == barge_ins,
        "first_audio_latency_sampled_per_turn": (
            len(stats.first_audio_latency_samples) == turns
        ),
        "uplink_wire_16k_ok": (
            stats.uplink_frames_sent > 0
            and stats.uplink_wire_pcm_bytes_sent == stats.uplink_wire_expected_bytes
            and stats.uplink_wire_rate_mismatches == 0
        ),
        "downlink_wire_24k_ok": (
            stats.downlink_frames_received > 0
            and stats.downlink_wire_frames_validated == stats.downlink_frames_received
            and stats.downlink_wire_rate_mismatches == 0
            and stats.downlink_wire_pcm_bytes > 0
            and stats.downlink_wire_pcm_bytes % 2 == 0
        ),
        "playback_resample_ok": (
            stats.playback_input_bytes > 0
            and stats.playback_output_bytes == stats.playback_expected_bytes
            and stats.playback_length_mismatches == 0
        ),
        "queue_flush_under_5ms": (
            len(stats.barge_in_flush_latency_samples) == barge_ins
            and all(
                value < BARGE_IN_FLUSH_BUDGET_MS
                for value in stats.barge_in_flush_latency_samples
            )
        ),
        "barge_in_flushed_buffered_audio": barge_ins == 0 or stats.flushed_frames_total > 0,
        "no_fatal_protocol_errors": (
            stats.fatal_error_events == 0
            and stats.error_events == stats.tolerated_cancel_errors
        ),
        "transcripts_received": stats.output_transcript_deltas >= max(0, turns - barge_ins),
    }


def _build_report(
    *,
    mode: str,
    dialect: WireDialect,
    config: QwenLiveProbeConfig,
    wss_url: str,
    handshake: _HandshakeInfo | None,
    turns_requested: int,
    barge_ins_requested: int,
    stats: _SessionStats,
    queue: BoundedAudioQueue[bytes] | None,
    checks: dict[str, bool],
    notes: list[str],
    error: str | None,
) -> ProbeReport:
    secrets = config.secret_values()

    def scrub(value: str | None) -> str | None:
        return redact_text(value, secrets) if value is not None else None

    session_id: str | None = None
    if handshake is not None:
        session_id = handshake.updated_session_id or handshake.created_session_id
    service_model = config.session_model if dialect == "realtime" else QWEN_AUDIO_SERVICE_MODEL
    return ProbeReport(
        mode=mode,
        ok=error is None and all(checks.values()),
        wss_url=redact_text(wss_url, secrets),
        service_model=redact_text(service_model, secrets),
        requested_session_model=redact_text(config.session_model, secrets),
        effective_session_model=scrub(handshake.effective_session_model) if handshake else None,
        session_id=scrub(session_id),
        uplink_local_sample_rate_hz=config.uplink_sample_rate_hz,
        uplink_wire_sample_rate_hz=WIRE_UPLINK_SAMPLE_RATE_HZ,
        downlink_local_sample_rate_hz=config.downlink_sample_rate_hz,
        downlink_wire_sample_rate_hz=WIRE_DOWNLINK_SAMPLE_RATE_HZ,
        turns_requested=turns_requested,
        turns_completed=stats.turns_completed,
        turns_failed=stats.turns_failed,
        barge_ins_requested=barge_ins_requested,
        barge_ins_completed=stats.barge_ins_completed,
        uplink_frames_sent=stats.uplink_frames_sent,
        uplink_local_pcm_bytes_sent=stats.uplink_local_pcm_bytes_sent,
        uplink_wire_pcm_bytes_sent=stats.uplink_wire_pcm_bytes_sent,
        downlink_frames_received=stats.downlink_frames_received,
        downlink_wire_pcm_bytes_received=stats.downlink_wire_pcm_bytes,
        downlink_wire_rate_validated_frames=stats.downlink_wire_frames_validated,
        playback_resample_input_bytes=stats.playback_input_bytes,
        playback_resample_output_bytes=stats.playback_output_bytes,
        late_frames_after_barge_in=stats.late_frames_after_barge_in,
        input_transcript_deltas=stats.input_transcript_deltas,
        output_transcript_deltas=stats.output_transcript_deltas,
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
        barge_in_flush_latency_ms=summarize_latencies_ms(stats.barge_in_flush_latency_samples),
        barge_in_cancel_send_latency_ms=summarize_latencies_ms(
            stats.barge_in_cancel_send_latency_samples
        ),
        barge_in_total_latency_ms=summarize_latencies_ms(stats.barge_in_total_latency_samples),
        checks=checks,
        turn_failures=[redact_text(failure, secrets) for failure in stats.turn_failures],
        error=scrub(error),
        notes=[redact_text(note, secrets) for note in notes],
        dialect=dialect,
        redaction_secrets=tuple(SecretStr(value) for value in secrets),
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
    vad_silence_duration_ms: int = DEFAULT_VAD_SILENCE_DURATION_MS,
    frame_pacing_seconds: float = 0.0,
    input_frames: Sequence[bytes] | None = None,
    probe_cancel_support: bool = False,
) -> ProbeReport:
    if turns < 1:
        raise ValueError("turns must be >= 1")
    dialect = detect_wire_dialect(wss_url)
    notes: list[str] = []
    stats = _SessionStats()
    queue: BoundedAudioQueue[bytes] | None = None
    handshake: _HandshakeInfo | None = None
    barge_ins = len(barge_in_turns)
    try:
        async with connect(
            wss_url,
            additional_headers=dict(headers),
            proxy=None,
            open_timeout=min(turn_timeout_seconds, 15.0),
            max_size=16 * 1024 * 1024,
        ) as websocket:
            handshake = await _perform_handshake(
                websocket,
                config,
                dialect=dialect,
                vad_silence_duration_ms=vad_silence_duration_ms,
                timeout_seconds=turn_timeout_seconds,
            )
            notes.append(
                f"handshake dialect={dialect} session.created id={handshake.created_session_id}; "
                f"session.updated id={handshake.updated_session_id}; "
                f"effective session.model={handshake.effective_session_model}; "
                f"output_audio_format={handshake.output_audio_format}"
            )
            session = _ProbeSession(
                websocket,
                config,
                mode=mode,
                idle_turn_end_seconds=idle_turn_end_seconds,
                turn_timeout_seconds=turn_timeout_seconds,
                vad_silence_duration_ms=vad_silence_duration_ms,
                frame_pacing_seconds=frame_pacing_seconds,
                input_frames=input_frames,
                probe_cancel_support=probe_cancel_support,
                dialect=dialect,
                handshake_output_audio_format=handshake.output_audio_format,
            )
            stats = session.stats
            queue = session.queue
            if mode == "live" and dialect == "realtime" and input_frames is None:
                await session.seed_realtime_speech(need_barge_in_seed=barge_ins > 0)
                normal_count = len(session.input_frames or ())
                barge_count = len(session.barge_in_input_frames or ())
                notes.append(
                    f"realtime warmup TTS seed captured: normal_frames={normal_count}, "
                    f"barge_in_frames={barge_count}"
                )
            session.start_consumer()
            try:
                for turn_index in range(turns):
                    await session.run_turn(turn_index, barge_in=turn_index in barge_in_turns)
            finally:
                await session.stop_consumer()
            await _close_session(websocket, dialect=dialect)
        checks = _build_checks(stats, turns=turns, barge_ins=barge_ins)
        notes.append(
            "first_audio latency = last non-silent uplink frame -> first 24kHz "
            "output_audio.delta arrival (0 ms for overlapping speech); "
            "barge_in_flush latency = trigger -> local playback buffer cleared "
            "(synchronous, before cancel send); barge_in_cancel_send = network cancel send"
        )
        notes.append(
            f"wire contract: dialect={dialect} uplink {WIRE_UPLINK_SAMPLE_RATE_HZ} Hz / downlink "
            f"{WIRE_DOWNLINK_SAMPLE_RATE_HZ} Hz PCM16 mono; local rates: uplink "
            f"{config.uplink_sample_rate_hz} Hz / downlink {config.downlink_sample_rate_hz} Hz; "
            f"trailing silence {trailing_silence_ms(vad_silence_duration_ms)} ms "
            f"(VAD silence {vad_silence_duration_ms} ms)"
        )
        return _build_report(
            mode=mode,
            dialect=dialect,
            config=config,
            wss_url=wss_url,
            handshake=handshake,
            turns_requested=turns,
            barge_ins_requested=barge_ins,
            stats=stats,
            queue=queue,
            checks=checks,
            notes=notes,
            error=None,
        )
    except (QwenLiveProbeError, WebSocketException, OSError, TimeoutError, ValueError) as exc:
        checks = {"session_completed": False}
        if handshake is not None:
            checks.update(_build_checks(stats, turns=turns, barge_ins=barge_ins))
        notes.append(f"probe failed before completing all turns: {type(exc).__name__}")
        return _build_report(
            mode=mode,
            dialect=dialect,
            config=config,
            wss_url=wss_url,
            handshake=handshake,
            turns_requested=turns,
            barge_ins_requested=barge_ins,
            stats=stats,
            queue=queue,
            checks=checks,
            notes=notes,
            error=f"{type(exc).__name__}: {exc}",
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
    vad_silence_duration_ms: int = DEFAULT_VAD_SILENCE_DURATION_MS,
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
            downlink_sample_rate_hz=PLAYBACK_SAMPLE_RATE_HZ,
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
            vad_silence_duration_ms=vad_silence_duration_ms,
            frame_pacing_seconds=0.0,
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
    vad_silence_duration_ms: int = DEFAULT_VAD_SILENCE_DURATION_MS,
    frame_pacing_seconds: float = LIVE_FRAME_PACING_SECONDS,
    input_pcm_path: Path | None = None,
    probe_cancel_support: bool = False,
) -> ProbeReport:
    """Probe live WSS; probe_cancel_support tolerates only correlated unsupported-event errors.

    A barge-in still requires explicit response.done status=cancelled, never just idle.
    """
    resolved = config if config is not None else QwenLiveProbeConfig()
    resolved.require_live_credentials()
    wss_url = resolved.resolved_wss_url()
    barge_in_turns = choose_barge_in_turns(turns, barge_ins)
    input_frames = (
        _load_pcm16_frames(input_pcm_path, resolved.uplink_sample_rate_hz)
        if input_pcm_path is not None
        else None
    )
    return await _run_probe_session(
        mode="live",
        config=resolved,
        wss_url=wss_url,
        turns=turns,
        barge_in_turns=barge_in_turns,
        headers=build_auth_headers(resolved),
        turn_timeout_seconds=turn_timeout_seconds,
        idle_turn_end_seconds=idle_turn_end_seconds,
        vad_silence_duration_ms=vad_silence_duration_ms,
        frame_pacing_seconds=frame_pacing_seconds,
        input_frames=input_frames,
        probe_cancel_support=probe_cancel_support,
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
    parser.add_argument(
        "--probe-cancel-support",
        action="store_true",
        help="live only: tolerate matched unsupported cancel errors, still require cancelled",
    )
    parser.add_argument(
        "--input-pcm",
        type=Path,
        default=None,
        help="live only: raw mono PCM16LE recording at the configured uplink rate",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="live only: optional .env file path for credentials (without copying .env)",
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
        if args.probe_cancel_support:
            parser.error("--probe-cancel-support is only supported with --live")
        if args.input_pcm is not None:
            parser.error("--input-pcm is only supported with --live")
        if args.env_file is not None:
            parser.error("--env-file is only supported with --live")
        timeout_mock = float(args.timeout_seconds) if args.timeout_seconds is not None else 10.0
        report = asyncio.run(
            run_mock_probe(turns=turns, barge_ins=barge_ins, turn_timeout_seconds=timeout_mock)
        )
        print(report.to_json())
        return 0 if report.ok else 1

    timeout_live = float(args.timeout_seconds) if args.timeout_seconds is not None else 30.0
    if args.env_file is not None and not args.env_file.is_file():
        _print_error_report("live", f"env file not found: {args.env_file}")
        return 2
    try:
        config_kwargs: dict[str, Any] = {}
        if not os.environ.get("DOWNLINK_SAMPLE_RATE_HZ"):
            config_kwargs["downlink_sample_rate_hz"] = PLAYBACK_SAMPLE_RATE_HZ
        if args.env_file is not None:
            config = cast(Any, QwenLiveProbeConfig)(_env_file=args.env_file, **config_kwargs)
        else:
            config = QwenLiveProbeConfig(**config_kwargs)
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
                input_pcm_path=args.input_pcm,
                probe_cancel_support=args.probe_cancel_support,
            )
        )
    except MissingCredentialsError as exc:
        _print_error_report("live", redact_text(str(exc), config.secret_values()))
        return 2
    except (QwenLiveProbeError, ValueError) as exc:
        _print_error_report("live", redact_text(str(exc), config.secret_values()))
        return 1
    print(report.to_json())
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
