"""Brain-side voice boundary and /v2/audio network-byte-order frames."""

from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Literal, Protocol

AUDIO_FRAME_HEADER_STRUCT = struct.Struct("!BIIH")
UPLINK_SAMPLE_RATE_HZ = 16_000
DOWNLINK_SAMPLE_RATE_HZ = 24_000
NARROW_TOOLS = (
    "set_embodiment_level",
    "get_task_status",
    "update_preference",
    "read_screen_digest",
)


class AudioFrameType(IntEnum):
    UPLINK_PCM = 0x01
    DOWNLINK_PCM = 0x02
    FLUSH_PLAYBACK = 0x03


@dataclass(frozen=True, slots=True)
class AudioFrame:
    frame_type: AudioFrameType
    seq: int
    sample_rate_hz: int
    channels: int
    payload: bytes = field(default=b"", repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.seq, bool) or not 0 <= self.seq <= 0xFFFFFFFF:
            raise ValueError("seq must be in 0..0xFFFFFFFF")
        if self.frame_type == AudioFrameType.FLUSH_PLAYBACK:
            if self.payload or self.sample_rate_hz or self.channels:
                raise ValueError("FLUSH_PLAYBACK requires an empty frame with zero rate/channels")
            return
        rate = (
            UPLINK_SAMPLE_RATE_HZ
            if self.frame_type == AudioFrameType.UPLINK_PCM
            else DOWNLINK_SAMPLE_RATE_HZ
        )
        if self.sample_rate_hz != rate or self.channels != 1:
            raise ValueError(f"expected mono PCM16 at {rate} Hz")
        if not self.payload or len(self.payload) % 2:
            raise ValueError("expected non-empty, sample-aligned PCM16")


def next_frame_seq(seq: int) -> int:
    return (seq + 1) & 0xFFFFFFFF


def encode_audio_frame(
    frame_type: AudioFrameType | int,
    seq: int,
    sample_rate_hz: int,
    channels: int,
    payload: bytes = b"",
) -> bytes:
    frame = AudioFrame(
        AudioFrameType(frame_type), seq & 0xFFFFFFFF, sample_rate_hz, channels, payload
    )
    return (
        AUDIO_FRAME_HEADER_STRUCT.pack(
            frame.frame_type, frame.seq, frame.sample_rate_hz, frame.channels
        )
        + frame.payload
    )


def decode_audio_frame(data: bytes) -> AudioFrame:
    if len(data) < AUDIO_FRAME_HEADER_STRUCT.size:
        raise ValueError("truncated /v2/audio header")
    kind, seq, rate, channels = AUDIO_FRAME_HEADER_STRUCT.unpack_from(data)
    payload = data[AUDIO_FRAME_HEADER_STRUCT.size :]
    return AudioFrame(AudioFrameType(kind), seq, rate, channels, payload)


def encode_flush_playback_frame(seq: int) -> bytes:
    return encode_audio_frame(AudioFrameType.FLUSH_PLAYBACK, seq, 0, 0)


@dataclass(frozen=True, slots=True)
class VoiceEvent:
    kind: Literal[
        "speech_started",
        "speech_stopped",
        "partial_transcript",
        "final_transcript",
        "downlink_audio",
        "playback_flushed",
        "tool_intent",
        "error",
    ]
    text: str = ""
    duration_ms: float = 0.0
    pcm_bytes: bytes = field(default=b"", repr=False)
    sample_rate_hz: int = 0
    frame: bytes = field(default=b"", repr=False)
    tool_name: str = ""


VoiceEventCallback = Callable[[VoiceEvent], None]


class VoiceFrontendAdapter(Protocol):
    """Callbacks and local interruption run synchronously on the Brain event loop."""

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def push_uplink_pcm(self, pcm16_bytes: bytes, sample_rate_hz: int) -> None: ...

    def interrupt_playback(self) -> None:
        """Flush buffered audio and emit FLUSH_PLAYBACK without awaiting the network."""
        ...

    async def enqueue_spoken_reply(self, text: str) -> None:
        """Wait for playout, not just network enqueue; cancellation abandons speech only."""
        ...

    def set_event_callback(self, callback: VoiceEventCallback | None) -> None: ...
