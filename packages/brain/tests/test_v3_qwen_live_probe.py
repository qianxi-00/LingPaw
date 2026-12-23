"""Offline tests for Wave 0.5B ``qwen_live_probe`` (Qwen-Audio-Live + /v2/audio codec)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import struct
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest
from pydantic import SecretStr
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from lingpaw.config import LingPawSettings
from lingpaw.logging_redaction import REDACTED, SecretRedactingFilter, redact_text
from lingpaw.probes.qwen_live_probe import (
    AUDIO_FRAME_HEADER_SIZE,
    BARGE_IN_FLUSH_BUDGET_MS,
    DEFAULT_QWEN_REALTIME_WSS_TEMPLATE,
    DEFAULT_SESSION_MODEL,
    DEFAULT_VAD_SILENCE_DURATION_MS,
    LIVE_FRAME_PACING_SECONDS,
    MAX_STRAY_FRAMES_AFTER_BARGE_IN,
    MOCK_API_KEY,
    OFFICIAL_SESSION_MODELS,
    PLAYBACK_SAMPLE_RATE_HZ,
    QWEN_AUDIO_REALTIME_FLASH_MODEL,
    QWEN_AUDIO_REALTIME_PREVIEW_MODEL,
    QWEN_AUDIO_SERVICE_MODEL,
    TOLERATED_CANCEL_ERROR_CODES,
    VAD_SILENCE_MARGIN_MS,
    WIRE_DOWNLINK_SAMPLE_RATE_HZ,
    WIRE_UPLINK_SAMPLE_RATE_HZ,
    AudioFrame,
    AudioFrameError,
    AudioFrameType,
    BoundedAudioQueue,
    MissingCredentialsError,
    MockQwenServerConfig,
    ProbeReport,
    QwenLiveProbeConfig,
    QwenLiveProbeError,
    QwenProtocolError,
    ServerEventKind,
    _build_checks,
    _load_pcm16_frames,
    _ProbeSession,
    _SessionStats,
    _silence_frames_pcm16,
    build_auth_headers,
    build_conversation_item_create,
    build_input_audio_append,
    build_response_cancel,
    build_response_create,
    build_session_close,
    build_session_update,
    choose_barge_in_turns,
    configure_probe_logging,
    decode_audio_frame,
    detect_wire_dialect,
    encode_audio_frame,
    encode_downlink_pcm_frame,
    encode_flush_playback_frame,
    encode_uplink_pcm_frame,
    main,
    next_frame_seq,
    parse_server_event,
    resample_pcm16_mono,
    run_live_probe,
    run_mock_probe,
    running_mock_qwen_server,
    target_sample_count,
    trailing_silence_ms,
)

_ENV_VARS = (
    "DASHSCOPE_API_KEY",
    "DASHSCOPE_WORKSPACE_ID",
    "QWEN_AUDIO_WSS_URL",
    "QWEN_AUDIO_SESSION_MODEL",
)


@pytest.fixture(autouse=True)
def _clear_qwen_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _pcm16(values: Sequence[int]) -> bytes:
    return struct.pack(f"<{len(values)}h", *values)


def _sine_pcm16(
    sample_rate_hz: int,
    duration_ms: float,
    freq_hz: float,
    amplitude: float = 0.5,
) -> bytes:
    sample_count = int(round(sample_rate_hz * duration_ms / 1000.0))
    timeline = np.arange(sample_count, dtype=np.float64) / float(sample_rate_hz)
    wave = np.sin(2.0 * np.pi * freq_hz * timeline) * amplitude * 32767.0
    return np.rint(wave).astype("<i2").tobytes()


def _make_config(**overrides: Any) -> QwenLiveProbeConfig:
    values: dict[str, Any] = {
        "api_key": SecretStr("plainSecretValue12345"),
        "workspace_id": "ws-demo",
        "session_model": DEFAULT_SESSION_MODEL,
    }
    values.update(overrides)
    return QwenLiveProbeConfig(_env_file=None, **values)


def _session_update_payload(
    model: str,
    *,
    turn_type: str = "server_vad",
    silence_duration_ms: int | None = None,
) -> dict[str, Any]:
    turn_detection: dict[str, Any] = {
        "type": turn_type,
        "input_audio_format": "pcm",
        "output_audio_format": "pcm",
    }
    if turn_type == "server_vad":
        turn_detection["silence_duration_ms"] = (
            DEFAULT_VAD_SILENCE_DURATION_MS
            if silence_duration_ms is None
            else silence_duration_ms
        )
    return {
        "type": "session.update",
        "event_id": "evt_update_test",
        "session": {
            "model": model,
            "turn_detection": turn_detection,
            "delegation": {"type": "client"},
        },
    }


# ---------------------------------------------------------------------------
# /v2/audio binary frame codec
# ---------------------------------------------------------------------------


def test_v2_audio_header_layout_and_roundtrip() -> None:
    assert AUDIO_FRAME_HEADER_SIZE == 11
    payload = b"\x11\x22\x33\x44"
    raw = encode_audio_frame(AudioFrameType.UPLINK_PCM, 0x01020304, 16000, 1, payload)
    assert raw == struct.pack("!BIIH", 0x01, 0x01020304, 16000, 1) + payload
    assert raw[0] == 0x01
    assert struct.unpack("!I", raw[1:5])[0] == 0x01020304
    assert struct.unpack("!I", raw[5:9])[0] == 16000
    assert struct.unpack("!H", raw[9:11])[0] == 1
    assert raw[11:] == payload
    assert len(raw) == AUDIO_FRAME_HEADER_SIZE + len(payload)

    decoded = decode_audio_frame(raw)
    assert decoded == AudioFrame(AudioFrameType.UPLINK_PCM, 0x01020304, 16000, 1, payload)
    assert decode_audio_frame(bytearray(raw)) == decoded
    assert decode_audio_frame(memoryview(raw)) == decoded

    pcm = _pcm16([1, -2, 3, -4])
    down = decode_audio_frame(encode_downlink_pcm_frame(7, pcm, sample_rate_hz=24000))
    assert down.frame_type is AudioFrameType.DOWNLINK_PCM
    assert down.seq == 7
    assert down.sample_rate_hz == 24000
    assert down.channels == 1
    assert down.payload == pcm

    flush_raw = encode_flush_playback_frame(42)
    assert flush_raw == struct.pack("!BIIH", 0x03, 42, 0, 0)
    assert len(flush_raw) == AUDIO_FRAME_HEADER_SIZE
    flush = decode_audio_frame(flush_raw)
    assert flush.frame_type is AudioFrameType.FLUSH_PLAYBACK
    assert flush.payload == b""

    uplink_raw = encode_uplink_pcm_frame(3, pcm)
    assert decode_audio_frame(uplink_raw).sample_rate_hz == WIRE_UPLINK_SAMPLE_RATE_HZ
    assert decode_audio_frame(encode_downlink_pcm_frame(4, pcm)).sample_rate_hz == (
        WIRE_DOWNLINK_SAMPLE_RATE_HZ
    )


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("empty", b""),
        ("truncated-5", b"\x01\x00\x00\x00\x00"),
        ("truncated-10", struct.pack("!BIIH", 1, 0, 16000, 1)[:10]),
        ("unknown-type-0", struct.pack("!BIIH", 0x00, 0, 16000, 1)),
        ("unknown-type-7f", struct.pack("!BIIH", 0x7F, 0, 16000, 1)),
        ("unknown-type-ff", struct.pack("!BIIH", 0xFF, 0, 24000, 1)),
        ("uplink-zero-rate", struct.pack("!BIIH", 1, 0, 0, 1)),
        ("uplink-rate-too-high", struct.pack("!BIIH", 1, 0, 999999, 1)),
        ("uplink-stereo", struct.pack("!BIIH", 1, 0, 16000, 2)),
        ("uplink-odd-payload", struct.pack("!BIIH", 1, 0, 16000, 1) + b"\x00"),
        ("downlink-zero-rate", struct.pack("!BIIH", 2, 0, 0, 1)),
        ("downlink-odd-payload", struct.pack("!BIIH", 2, 0, 24000, 1) + b"\x01\x02\x03"),
        ("flush-with-payload", struct.pack("!BIIH", 3, 0, 0, 0) + b"\x00\x00"),
    ],
)
def test_v2_audio_rejects_malformed_frames(name: str, raw: bytes) -> None:
    assert name  # keeps parametrize ids readable in failure output
    with pytest.raises(AudioFrameError):
        decode_audio_frame(raw)


def test_v2_audio_encoder_rejects_invalid_inputs() -> None:
    with pytest.raises(AudioFrameError):
        encode_audio_frame(0x09, 0, 16000, 1)
    with pytest.raises(AudioFrameError):
        encode_audio_frame(0x00, 0, 16000, 1)
    with pytest.raises(AudioFrameError):
        encode_uplink_pcm_frame(-1, b"\x00\x00")
    with pytest.raises(AudioFrameError):
        encode_uplink_pcm_frame(0x1_0000_0000, b"\x00\x00")
    with pytest.raises(AudioFrameError):
        encode_audio_frame(AudioFrameType.UPLINK_PCM, 0, 16000, 2)
    with pytest.raises(AudioFrameError):
        encode_audio_frame(AudioFrameType.UPLINK_PCM, 0, 16000, 1, b"\x00")
    with pytest.raises(AudioFrameError):
        encode_audio_frame(AudioFrameType.UPLINK_PCM, 0, 0, 1)
    with pytest.raises(AudioFrameError):
        encode_audio_frame(AudioFrameType.UPLINK_PCM, 0, 16000, 70000)
    with pytest.raises(AudioFrameError):
        encode_audio_frame(AudioFrameType.FLUSH_PLAYBACK, 0, 0, 0, b"\x00")


def test_frame_sequence_wraps_modulo_uint32() -> None:
    assert next_frame_seq(0) == 1
    assert next_frame_seq(0xFFFFFFFE) == 0xFFFFFFFF
    assert next_frame_seq(0xFFFFFFFF) == 0
    assert encode_audio_frame(AudioFrameType.UPLINK_PCM, 0xFFFFFFFF, 16000, 1, b"\x00\x00")
    assert encode_audio_frame(AudioFrameType.UPLINK_PCM, 0, 16000, 1, b"\x00\x00")

    session = _ProbeSession(
        cast(Any, None),
        _make_config(),
        mode="mock",
        idle_turn_end_seconds=None,
        turn_timeout_seconds=1.0,
    )
    session._seq = 0xFFFFFFFF
    assert session._next_seq() == 0xFFFFFFFF
    assert session._seq == 0
    assert session._next_seq() == 0
    assert session._next_seq() == 1


# ---------------------------------------------------------------------------
# PCM16 resampler
# ---------------------------------------------------------------------------


def test_resample_exact_sample_counts_and_passthrough() -> None:
    assert target_sample_count(0, 16000, 24000) == 0
    assert target_sample_count(1600, 16000, 24000) == 2400
    assert target_sample_count(480, 24000, 48000) == 960
    assert target_sample_count(480, 24000, 16000) == 320
    assert target_sample_count(960, 48000, 24000) == 480
    assert target_sample_count(5, 16000, 24000) == 8
    assert target_sample_count(1, 48000, 16000) == 1

    tone_16k = _sine_pcm16(16000, 100.0, 440.0)
    assert len(tone_16k) == 3200
    up_24k = resample_pcm16_mono(tone_16k, 16000, 24000)
    assert len(up_24k) == 4800
    assert len(resample_pcm16_mono(up_24k, 24000, 16000)) == 3200

    tone_24k = _sine_pcm16(24000, 20.0, 660.0)
    assert len(tone_24k) == 960
    up_48k = resample_pcm16_mono(tone_24k, 24000, 48000)
    assert len(up_48k) == 1920
    assert len(resample_pcm16_mono(up_48k, 48000, 24000)) == 960
    assert len(resample_pcm16_mono(tone_24k, 24000, 16000)) == 640
    assert len(resample_pcm16_mono(tone_16k, 16000, 48000)) == 9600

    assert resample_pcm16_mono(tone_16k, 16000, 16000) == tone_16k
    assert resample_pcm16_mono(b"", 16000, 24000) == b""

    with pytest.raises(ValueError):
        resample_pcm16_mono(b"\x00\x01\x02", 16000, 24000)
    with pytest.raises(ValueError):
        resample_pcm16_mono(tone_16k, 0, 24000)
    with pytest.raises(ValueError):
        resample_pcm16_mono(tone_16k, 16000, -1)
    with pytest.raises(ValueError):
        target_sample_count(10, 16000, 0)
    with pytest.raises(ValueError):
        target_sample_count(-1, 16000, 24000)


def test_resample_preserves_tone_accuracy() -> None:
    tone_16k = _sine_pcm16(16000, 100.0, 440.0, amplitude=0.5)
    original = np.frombuffer(tone_16k, dtype="<i2").astype(np.float64)
    roundtrip = resample_pcm16_mono(
        resample_pcm16_mono(tone_16k, 16000, 24000), 24000, 16000
    )
    recovered = np.frombuffer(roundtrip, dtype="<i2").astype(np.float64)
    assert recovered.shape == original.shape
    peak = float(np.max(np.abs(original)))
    rms_error = float(np.sqrt(np.mean((recovered - original) ** 2)))
    max_error = float(np.max(np.abs(recovered - original)))
    assert rms_error < 0.02 * peak
    assert max_error < 0.06 * peak
    correlation = float(np.corrcoef(original, recovered)[0, 1])
    assert correlation > 0.999

    tone_24k = _sine_pcm16(24000, 100.0, 1000.0, amplitude=0.5)
    original_24 = np.frombuffer(tone_24k, dtype="<i2").astype(np.float64)
    rt_24 = resample_pcm16_mono(
        resample_pcm16_mono(tone_24k, 24000, 48000), 48000, 24000
    )
    recovered_24 = np.frombuffer(rt_24, dtype="<i2").astype(np.float64)
    assert recovered_24.shape == original_24.shape
    peak_24 = float(np.max(np.abs(original_24)))
    rms_error_24 = float(np.sqrt(np.mean((recovered_24 - original_24) ** 2)))
    assert rms_error_24 < 0.015 * peak_24


def test_resample_clips_and_handles_dc_without_wraparound() -> None:
    dc_max = _pcm16([32767] * 320)
    up_max = resample_pcm16_mono(dc_max, 16000, 24000)
    assert np.frombuffer(up_max, dtype="<i2").tolist() == [32767] * 480
    dc_min = _pcm16([-32768] * 320)
    up_min = resample_pcm16_mono(dc_min, 16000, 24000)
    assert np.frombuffer(up_min, dtype="<i2").tolist() == [-32768] * 480

    full_scale = _sine_pcm16(16000, 50.0, 500.0, amplitude=1.0)
    up = resample_pcm16_mono(full_scale, 16000, 24000)
    values = np.frombuffer(up, dtype="<i2")
    assert values.dtype == np.dtype("<i2")
    assert len(values) == 1200
    assert int(values.min()) >= -32768
    assert int(values.max()) <= 32767
    timeline = np.arange(len(values), dtype=np.float64) / 24000.0
    ideal = np.sin(2.0 * np.pi * 500.0 * timeline) * 32767.0
    correlation = float(np.corrcoef(values.astype(np.float64), ideal)[0, 1])
    assert correlation > 0.999


# ---------------------------------------------------------------------------
# BoundedAudioQueue
# ---------------------------------------------------------------------------


def test_bounded_audio_queue_drops_oldest_on_overflow() -> None:
    with pytest.raises(ValueError):
        BoundedAudioQueue(max_frames=0)

    queue: BoundedAudioQueue[bytes] = BoundedAudioQueue(max_frames=3)
    assert queue.max_frames == 3
    assert queue.empty() is True
    assert queue.put_nowait(b"f0") == 0
    assert queue.put_nowait(b"f1") == 0
    assert queue.put_nowait(b"f2") == 0
    assert queue.put_nowait(b"f3") == 1
    assert queue.put_nowait(b"f4") == 1
    assert queue.qsize() == 3
    assert len(queue) == 3
    assert queue.dropped_frames == 2
    assert queue.enqueued_frames == 5
    assert queue.get_nowait() == b"f2"
    assert queue.get_nowait() == b"f3"
    assert queue.get_nowait() == b"f4"
    assert queue.dequeued_frames == 3
    assert queue.empty() is True
    with pytest.raises(asyncio.QueueEmpty):
        queue.get_nowait()


def test_bounded_audio_queue_flush_is_instant() -> None:
    queue: BoundedAudioQueue[bytes] = BoundedAudioQueue(max_frames=10_000)
    payload = b"\x01\x00" * 480
    for _ in range(10_000):
        queue.put_nowait(payload)
    assert queue.qsize() == 10_000

    start = time.perf_counter()
    flushed = queue.flush()
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert flushed == 10_000
    assert queue.qsize() == 0
    assert queue.empty() is True
    assert queue.flushed_frames == 10_000
    assert queue.flush() == 0
    assert queue.flushed_frames == 10_000
    assert elapsed_ms < BARGE_IN_FLUSH_BUDGET_MS
    assert queue.put_nowait(b"after-flush") == 0
    assert queue.get_nowait() == b"after-flush"


async def test_bounded_audio_queue_async_get_wakes_on_put() -> None:
    queue: BoundedAudioQueue[bytes] = BoundedAudioQueue(max_frames=2)
    waiter = asyncio.create_task(queue.get())
    await asyncio.sleep(0)
    assert not waiter.done()
    assert await queue.put(b"frame-a") == 0
    assert await asyncio.wait_for(waiter, timeout=1.0) == b"frame-a"
    with pytest.raises(asyncio.QueueEmpty):
        queue.get_nowait()


# ---------------------------------------------------------------------------
# Config, credentials, and secret redaction
# ---------------------------------------------------------------------------


def test_default_session_model_is_official_frontend_model_distinct_from_route() -> None:
    assert DEFAULT_SESSION_MODEL == QWEN_AUDIO_REALTIME_FLASH_MODEL
    assert DEFAULT_SESSION_MODEL == "qwen-audio-3.1-realtime-flash"
    assert QWEN_AUDIO_SERVICE_MODEL == "qwen-audio-3.1-live"
    assert DEFAULT_SESSION_MODEL != QWEN_AUDIO_SERVICE_MODEL
    assert {
        QWEN_AUDIO_REALTIME_FLASH_MODEL,
        QWEN_AUDIO_REALTIME_PREVIEW_MODEL,
    } == OFFICIAL_SESSION_MODELS
    assert WIRE_UPLINK_SAMPLE_RATE_HZ == 16000
    assert WIRE_DOWNLINK_SAMPLE_RATE_HZ == 24000
    config = QwenLiveProbeConfig(_env_file=None)
    assert config.session_model == QWEN_AUDIO_REALTIME_FLASH_MODEL
    assert config.wss_url_template() == DEFAULT_QWEN_REALTIME_WSS_TEMPLATE
    assert config.wire_dialect() == "realtime"
    assert config.resolved_wss_url() == (
        "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-audio-3.1-realtime-flash"
    )
    scoped = _make_config()
    assert scoped.wire_dialect() == "live"
    assert scoped.wss_url_template().endswith("?model={service_model}")
    assert scoped.resolved_wss_url() == (
        "wss://ws-demo.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-3.1-live"
    )

    settings_realtime = LingPawSettings(_env_file=None)
    assert settings_realtime.resolved_qwen_audio_wss_url() == (
        "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-audio-3.1-realtime-flash"
    )
    settings_live = LingPawSettings(_env_file=None, dashscope_workspace_id="ws-demo")
    assert settings_live.resolved_qwen_audio_wss_url() == (
        "wss://ws-demo.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-3.1-live"
    )


def test_config_loads_from_env_and_coerces_blanks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert QwenLiveProbeConfig(_env_file=None).session_model == QWEN_AUDIO_REALTIME_FLASH_MODEL

    monkeypatch.setenv("DASHSCOPE_API_KEY", "plainSecretValue12345")
    monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "  ws-demo-01  ")
    monkeypatch.setenv("QWEN_AUDIO_SESSION_MODEL", QWEN_AUDIO_REALTIME_PREVIEW_MODEL)
    config = QwenLiveProbeConfig(_env_file=None)
    assert config.api_key is not None
    assert config.api_key.get_secret_value() == "plainSecretValue12345"
    assert config.workspace_id == "ws-demo-01"
    assert config.session_model == QWEN_AUDIO_REALTIME_PREVIEW_MODEL
    assert config.uplink_sample_rate_hz == 16000
    assert config.downlink_sample_rate_hz == 24000
    assert config.missing_credential_names() == []
    # The service route stays qwen-audio-3.1-live even when the frontend model is overridden.
    assert config.resolved_wss_url() == (
        "wss://ws-demo-01.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-3.1-live"
    )

    monkeypatch.setenv("DASHSCOPE_API_KEY", "   ")
    monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "   ")
    blank = QwenLiveProbeConfig(_env_file=None)
    assert blank.api_key is None
    assert blank.workspace_id is None
    assert blank.missing_credential_names() == ["DASHSCOPE_API_KEY"]


def test_config_wss_url_template_and_override() -> None:
    template = (
        "wss://{workspace_id}.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/live?model={model}"
    )
    config = QwenLiveProbeConfig(
        _env_file=None,
        api_key=SecretStr("plainSecretValue12345"),
        workspace_id="ws-abc",
        wss_url=template,
    )
    assert config.resolved_wss_url() == (
        "wss://ws-abc.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-3.1-live"
    )
    assert config.missing_credential_names() == []

    literal = QwenLiveProbeConfig(
        _env_file=None,
        api_key=SecretStr("plainSecretValue12345"),
        workspace_id=None,
        wss_url="ws://127.0.0.1:9999/api-ws/v1/live",
    )
    assert literal.resolved_wss_url() == "ws://127.0.0.1:9999/api-ws/v1/live"
    assert literal.missing_credential_names() == []

    bad = QwenLiveProbeConfig(
        _env_file=None,
        api_key=SecretStr("plainSecretValue12345"),
        workspace_id="ws-abc",
        wss_url="wss://example.invalid/{unknown_placeholder}",
    )
    with pytest.raises(QwenLiveProbeError, match="unsupported placeholder"):
        bad.resolved_wss_url()


def test_config_secret_redaction_never_leaks_api_key() -> None:
    secret = "plainSecretValue12345"
    config = QwenLiveProbeConfig(
        _env_file=None,
        api_key=SecretStr(secret),
        workspace_id="ws-demo",
    )
    assert config.secret_values() == (secret,)
    assert secret not in repr(config)
    assert secret not in str(config)
    assert secret not in config.model_dump_json()
    assert secret not in config.resolved_wss_url()
    described = config.describe()
    assert secret not in json.dumps(described)
    assert described["api_key_configured"] is True
    assert described["workspace_id_configured"] is True

    redacted = redact_text(
        f"Authorization: Bearer {secret} api_key={secret} leak={secret}",
        secrets=config.secret_values(),
    )
    assert secret not in redacted
    assert REDACTED in redacted

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    probe_logger = logging.getLogger("lingpaw.probes.qwen_live_probe")
    old_level = probe_logger.level
    probe_logger.setLevel(logging.INFO)
    probe_logger.addHandler(handler)
    try:
        redactor = configure_probe_logging(config)
        assert isinstance(redactor, SecretRedactingFilter)
        probe_logger.info("leaked value=%s", secret)
        probe_logger.info("Authorization: Bearer %s", "dynamic-bearer-token-9876")
    finally:
        probe_logger.removeHandler(handler)
        probe_logger.setLevel(old_level)
        for existing in list(probe_logger.filters):
            if isinstance(existing, SecretRedactingFilter):
                probe_logger.removeFilter(existing)

    output = stream.getvalue()
    assert secret not in output
    assert "dynamic-bearer-token-9876" not in output
    assert REDACTED in output
    assert "leaked value=" in output


def test_missing_credentials_fail_fast_without_secret(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    # Keep the CLI hermetic even when the developer's repo-root .env holds real credentials.
    monkeypatch.setitem(
        QwenLiveProbeConfig.model_config, "env_file", tmp_path / "absent.env"
    )
    config = QwenLiveProbeConfig(_env_file=None)
    assert config.missing_credential_names() == ["DASHSCOPE_API_KEY"]
    with pytest.raises(MissingCredentialsError) as excinfo:
        config.require_live_credentials()
    message = str(excinfo.value)
    assert "DASHSCOPE_API_KEY" in message
    with pytest.raises(MissingCredentialsError):
        build_auth_headers(config)

    # Workspace-scoped WSS URL template still requires DASHSCOPE_WORKSPACE_ID when unset.
    ws_template = QwenLiveProbeConfig(
        _env_file=None,
        wss_url="wss://{workspace_id}.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model={model}",
    )
    assert ws_template.missing_credential_names() == [
        "DASHSCOPE_API_KEY",
        "DASHSCOPE_WORKSPACE_ID",
    ]
    with pytest.raises(MissingCredentialsError):
        ws_template.resolved_wss_url()

    monkeypatch.setenv("DASHSCOPE_API_KEY", "plainOnlyKey12345")
    key_only = QwenLiveProbeConfig(_env_file=None)
    assert key_only.missing_credential_names() == []
    assert key_only.wire_dialect() == "realtime"
    assert "plainOnlyKey12345" not in json.dumps(key_only.describe())

    monkeypatch.delenv("DASHSCOPE_API_KEY")
    exit_code = main(["--live"])
    captured = capsys.readouterr()
    assert exit_code == 2
    payload = json.loads(captured.out)
    assert payload["mode"] == "live"
    assert payload["ok"] is False
    assert "DASHSCOPE_API_KEY" in payload["error"]


async def test_run_live_probe_without_credentials_raises_missing_credentials() -> None:
    config = QwenLiveProbeConfig(_env_file=None)
    with pytest.raises(MissingCredentialsError):
        await run_live_probe(config, turns=1, barge_ins=0)


# ---------------------------------------------------------------------------
# JSON event builders and server event parser
# ---------------------------------------------------------------------------


def test_event_builders_match_official_wire_contract() -> None:
    config = _make_config()
    tool = {
        "type": "function",
        "name": "lookup_stock",
        "description": "Look up item stock",
        "parameters": {
            "type": "object",
            "properties": {"item": {"type": "string"}},
            "required": ["item"],
            "additionalProperties": False,
        },
    }
    update = build_session_update(
        config,
        event_id="evt_update_1",
        instructions="You are LingPaw.",
        tools=[tool],
        voice="zhixia",
        vad_threshold=0.6,
        vad_silence_duration_ms=600,
    )
    assert update["type"] == "session.update"
    assert update["event_id"] == "evt_update_1"
    session = update["session"]
    assert session["model"] == QWEN_AUDIO_REALTIME_FLASH_MODEL
    assert session["model"] != QWEN_AUDIO_SERVICE_MODEL
    assert session["modalities"] == ["text", "audio"]
    assert session["voice"] == "zhixia"
    assert session["instructions"] == "You are LingPaw."
    assert session["delegation"] == {"type": "client"}
    assert session["tools"] == [tool]
    assert "transport" not in session
    turn_detection = session["turn_detection"]
    assert turn_detection["type"] == "server_vad"
    assert turn_detection["input_audio_format"] == "pcm"
    assert turn_detection["output_audio_format"] == "pcm"
    assert turn_detection["threshold"] == 0.6
    assert turn_detection["silence_duration_ms"] == 600
    assert turn_detection["create_response"] is True
    assert turn_detection["interrupt_response"] is True

    auto_one = build_session_update(config)
    auto_two = build_session_update(config)
    assert auto_one["event_id"] != auto_two["event_id"]
    assert 0 < len(auto_one["event_id"]) <= 128

    preview_config = _make_config(session_model=QWEN_AUDIO_REALTIME_PREVIEW_MODEL)
    duplex = build_session_update(preview_config, turn_detection_type="duplex")
    assert duplex["session"]["model"] == QWEN_AUDIO_REALTIME_PREVIEW_MODEL
    assert duplex["session"]["turn_detection"] == {
        "type": "duplex",
        "input_audio_format": "pcm",
        "output_audio_format": "pcm",
    }

    pcm = b"\x10\x00\x20\x00\x30\x00\x40\x00"
    append = build_input_audio_append(pcm, event_id="evt_append_1")
    assert append["type"] == "session.input_audio.append"
    assert append["event_id"] == "evt_append_1"
    assert base64.b64decode(append["audio"]) == pcm
    assert json.loads(json.dumps(append)) == append

    with pytest.raises(ValueError):
        build_input_audio_append(b"")
    with pytest.raises(ValueError):
        build_input_audio_append(b"\x00\x01\x02")

    assert build_response_cancel(event_id="evt_cancel_1") == {
        "type": "response.cancel",
        "event_id": "evt_cancel_1",
    }
    assert build_session_close(event_id="evt_close_1") == {
        "type": "session.close",
        "event_id": "evt_close_1",
    }


def test_parse_server_event_handles_all_contract_events() -> None:
    created = parse_server_event(
        json.dumps(
            {
                "type": "session.created",
                "event_id": "e1",
                "session": {"id": "sess_1", "model": "qwen-audio-3.1-realtime-flash"},
            }
        )
    )
    assert created.kind is ServerEventKind.SESSION_CREATED
    assert created.session_id == "sess_1"
    assert created.session_model == "qwen-audio-3.1-realtime-flash"

    updated = parse_server_event(
        json.dumps(
            {
                "type": "session.updated",
                "event_id": "e2",
                "session": {"id": "sess_1", "model": "qwen-audio-4.0-realtime-preview"},
            }
        )
    )
    assert updated.kind is ServerEventKind.SESSION_UPDATED
    assert updated.session_model == "qwen-audio-4.0-realtime-preview"

    started = parse_server_event(
        json.dumps(
            {
                "type": "input_audio_buffer.speech_started",
                "event_id": "e3",
                "audio_start_ms": 120,
            }
        )
    )
    assert started.kind is ServerEventKind.SPEECH_STARTED
    assert started.start_ms == 120.0

    stopped = parse_server_event(
        json.dumps(
            {
                "type": "input_audio_buffer.speech_stopped",
                "event_id": "e4",
                "audio_end_ms": 520,
            }
        )
    )
    assert stopped.kind is ServerEventKind.SPEECH_STOPPED
    assert stopped.end_ms == 520.0

    pcm = b"\x01\x02\x03\x04"
    delta = parse_server_event(
        json.dumps(
            {
                "type": "session.output_audio.delta",
                "event_id": "e5",
                "delta": _b64(pcm),
                "start_ms": 5400,
                "end_ms": 5420,
            }
        )
    )
    assert delta.kind is ServerEventKind.OUTPUT_AUDIO_DELTA
    assert delta.audio_pcm16 == pcm
    assert delta.start_ms == 5400.0
    assert delta.end_ms == 5420.0

    input_transcript = parse_server_event(
        json.dumps(
            {
                "type": "session.input_transcript.delta",
                "event_id": "e6",
                "delta": "帮我查库存。",
                "start_ms": 1600,
                "end_ms": 1600,
            }
        )
    )
    assert input_transcript.kind is ServerEventKind.INPUT_TRANSCRIPT_DELTA
    assert input_transcript.delta_text == "帮我查库存。"

    output_transcript = parse_server_event(
        json.dumps(
            {
                "type": "session.output_transcript.delta",
                "event_id": "e7",
                "delta": "库存还有七把雨伞。",
                "start_ms": 5400,
                "end_ms": 5400,
            }
        )
    )
    assert output_transcript.kind is ServerEventKind.OUTPUT_TRANSCRIPT_DELTA
    assert output_transcript.delta_text == "库存还有七把雨伞。"

    done = parse_server_event(
        json.dumps(
            {
                "type": "response.done",
                "event_id": "e8",
                "response": {"id": "resp_1", "status": "completed"},
            }
        )
    )
    assert done.kind is ServerEventKind.RESPONSE_DONE
    assert done.response_status == "completed"

    error = parse_server_event(
        json.dumps(
            {
                "type": "error",
                "event_id": "e9",
                "error": {
                    "type": "invalid_request_error",
                    "code": "invalid_event_state",
                    "message": "bad state",
                    "event_id": "evt_update_client",
                },
            }
        )
    )
    assert error.kind is ServerEventKind.ERROR
    assert error.error_code == "invalid_event_state"
    assert error.error_message == "bad state"
    assert error.error_event_id == "evt_update_client"

    closed = parse_server_event(
        json.dumps(
            {
                "type": "session.closed",
                "event_id": "e10",
                "reason": "close_requested",
                "session": {"id": "sess_1", "model": "qwen-audio-3.1-realtime-flash"},
            }
        )
    )
    assert closed.kind is ServerEventKind.SESSION_CLOSED
    assert closed.close_reason == "close_requested"
    assert closed.session_id == "sess_1"

    usage = parse_server_event(
        json.dumps(
            {"type": "session.usage.updated", "event_id": "e11", "usage": {"seconds": 32.5}}
        ).encode("utf-8")
    )
    assert usage.kind is ServerEventKind.UNKNOWN
    assert usage.event_type == "session.usage.updated"

    unknown = parse_server_event(
        json.dumps({"type": "response.event", "event_id": "e12", "delegation_id": "task_1"})
    )
    assert unknown.kind is ServerEventKind.UNKNOWN
    assert unknown.raw["delegation_id"] == "task_1"


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[1, 2, 3]",
        "{}",
        json.dumps({"type": 5}),
        json.dumps({"type": ""}),
        json.dumps({"type": "session.created", "event_id": "e1"}),
        json.dumps({"type": "session.output_audio.delta", "event_id": "e1"}),
        json.dumps(
            {"type": "session.output_audio.delta", "event_id": "e1", "delta": "!!!not-base64!!!"}
        ),
        json.dumps(
            {
                "type": "session.output_audio.delta",
                "event_id": "e1",
                "delta": _b64(b"\x01\x02\x03"),
            }
        ),
        json.dumps({"type": "session.input_transcript.delta", "event_id": "e1", "delta": 123}),
        json.dumps({"type": "error", "event_id": "e1"}),
        json.dumps(
            {
                "type": "error",
                "event_id": "e1",
                "error": {"type": "server_error", "message": "missing code"},
            }
        ),
        json.dumps({"type": "response.done", "event_id": "e1", "response": "nope"}),
        b"\xff\xfe\xfd",
    ],
)
def test_parse_server_event_rejects_malformed_events(raw: str | bytes) -> None:
    with pytest.raises(QwenProtocolError):
        parse_server_event(raw)


def test_choose_barge_in_turns_is_evenly_spread() -> None:
    assert choose_barge_in_turns(10, 3) == {2, 5, 7}
    assert choose_barge_in_turns(10, 0) == set()
    assert choose_barge_in_turns(3, 3) == {0, 1, 2}
    with pytest.raises(ValueError):
        choose_barge_in_turns(0, 0)
    with pytest.raises(ValueError):
        choose_barge_in_turns(2, 3)


def test_tolerated_cancel_error_codes_are_explicit() -> None:
    assert "unsupported_event" in TOLERATED_CANCEL_ERROR_CODES
    assert "unknown_event_type" in TOLERATED_CANCEL_ERROR_CODES
    for unrelated in (
        "insufficient_quota",
        "invalid_api_key",
        "invalid_event_state",
        "server_error",
    ):
        assert unrelated not in TOLERATED_CANCEL_ERROR_CODES


# ---------------------------------------------------------------------------
# VAD silence padding helpers (F2)
# ---------------------------------------------------------------------------


def test_trailing_silence_exceeds_vad_silence_duration_by_margin() -> None:
    assert trailing_silence_ms(DEFAULT_VAD_SILENCE_DURATION_MS) == (
        DEFAULT_VAD_SILENCE_DURATION_MS + VAD_SILENCE_MARGIN_MS
    )
    assert trailing_silence_ms(500) == 700
    assert trailing_silence_ms(900) == 1100
    assert trailing_silence_ms(0) == VAD_SILENCE_MARGIN_MS

    frames_16k = _silence_frames_pcm16(16000, 700.0)
    assert len(frames_16k) == 35
    assert all(len(frame) == 640 for frame in frames_16k)
    assert all(not any(frame) for frame in frames_16k)
    frames_8k = _silence_frames_pcm16(8000, 700.0)
    assert len(frames_8k) == 35
    assert all(len(frame) == 320 for frame in frames_8k)
    assert _silence_frames_pcm16(16000, 0) == []


def test_load_pcm16_frames_validates_input(tmp_path: Path) -> None:
    pcm_file = tmp_path / "input.pcm"
    tone = _sine_pcm16(16000, 45.0, 440.0)
    pcm_file.write_bytes(tone)
    frames = _load_pcm16_frames(pcm_file, 16000)
    assert len(frames) == 3
    assert all(len(frame) % 2 == 0 for frame in frames)
    assert b"".join(frames) == tone

    empty = tmp_path / "empty.pcm"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        _load_pcm16_frames(empty, 16000)

    odd = tmp_path / "odd.pcm"
    odd.write_bytes(b"\x00\x01\x02")
    with pytest.raises(ValueError, match="even"):
        _load_pcm16_frames(odd, 16000)


# ---------------------------------------------------------------------------
# Loopback mock WSS: handshake, auth, VAD, and negative-path behavior
# ---------------------------------------------------------------------------


async def test_mock_server_rejects_bad_auth_and_invalid_events() -> None:
    mock_config = MockQwenServerConfig(expected_api_key="expected-mock-key")
    async with running_mock_qwen_server(mock_config) as (url, state):
        async with connect(
            url,
            additional_headers={"Authorization": "Bearer wrong-bearer-token"},
            proxy=None,
        ) as websocket:
            with pytest.raises(ConnectionClosed) as excinfo:
                await websocket.recv()
            assert excinfo.value.rcvd is not None
            assert excinfo.value.rcvd.code == 4401
        assert state.connections == 1

        async with connect(
            url,
            additional_headers={"Authorization": "Bearer expected-mock-key"},
            proxy=None,
        ) as websocket:
            created = parse_server_event(await websocket.recv())
            assert created.kind is ServerEventKind.SESSION_CREATED

            bad_update = _session_update_payload(QWEN_AUDIO_REALTIME_FLASH_MODEL)
            session = bad_update["session"]
            session["turn_detection"]["input_audio_format"] = "opus"
            await websocket.send(json.dumps(bad_update))
            invalid_config = parse_server_event(await websocket.recv())
            assert invalid_config.kind is ServerEventKind.ERROR
            assert invalid_config.error_code == "invalid_session_configuration"

            await websocket.send(
                json.dumps(build_input_audio_append(b"\x01\x00", event_id="evt_append_early"))
            )
            invalid_state = parse_server_event(await websocket.recv())
            assert invalid_state.kind is ServerEventKind.ERROR
            assert invalid_state.error_code == "invalid_event_state"

            await websocket.send(json.dumps({"type": "nope.event", "event_id": "evt_nope"}))
            unsupported = parse_server_event(await websocket.recv())
            assert unsupported.kind is ServerEventKind.ERROR
            assert unsupported.error_code == "unsupported_event"

            await websocket.send(json.dumps(build_session_close(event_id="evt_close")))
            closed = parse_server_event(await websocket.recv())
            assert closed.kind is ServerEventKind.SESSION_CLOSED
            assert closed.close_reason == "close_requested"
        assert state.session_closes_received == 1


async def test_mock_server_rejects_service_route_as_session_model() -> None:
    mock_config = MockQwenServerConfig(expected_api_key="expected-mock-key")
    async with running_mock_qwen_server(mock_config) as (url, _state), connect(
        url,
        additional_headers={"Authorization": "Bearer expected-mock-key"},
        proxy=None,
    ) as websocket:
        await websocket.recv()  # session.created

        # The service route name is not a valid frontend session.model.
        await websocket.send(json.dumps(_session_update_payload(QWEN_AUDIO_SERVICE_MODEL)))
        rejected = parse_server_event(await websocket.recv())
        assert rejected.kind is ServerEventKind.ERROR
        assert rejected.error_code == "invalid_session_configuration"
        assert "official frontend model" in (rejected.error_message or "")

        # Duplex requires the 4.0 preview frontend model.
        await websocket.send(
            json.dumps(_session_update_payload(QWEN_AUDIO_REALTIME_FLASH_MODEL, turn_type="duplex"))
        )
        duplex_rejected = parse_server_event(await websocket.recv())
        assert duplex_rejected.kind is ServerEventKind.ERROR
        assert duplex_rejected.error_code == "invalid_session_configuration"
        assert QWEN_AUDIO_REALTIME_PREVIEW_MODEL in (duplex_rejected.error_message or "")

        await websocket.send(
            json.dumps(
                _session_update_payload(QWEN_AUDIO_REALTIME_PREVIEW_MODEL, turn_type="duplex")
            )
        )
        updated = parse_server_event(await websocket.recv())
        assert updated.kind is ServerEventKind.SESSION_UPDATED
        assert updated.session_model == QWEN_AUDIO_REALTIME_PREVIEW_MODEL

        await websocket.send(
            json.dumps(_session_update_payload(QWEN_AUDIO_REALTIME_FLASH_MODEL))
        )
        updated_flash = parse_server_event(await websocket.recv())
        assert updated_flash.kind is ServerEventKind.SESSION_UPDATED
        assert updated_flash.session_model == QWEN_AUDIO_REALTIME_FLASH_MODEL


async def test_mock_vad_waits_for_configured_silence_duration() -> None:
    mock_config = MockQwenServerConfig(
        expected_api_key="expected-mock-key", chunk_delay_seconds=0.0
    )
    async with running_mock_qwen_server(mock_config) as (url, _state):
        config = _make_config(
            api_key=SecretStr("expected-mock-key"),
            workspace_id="ws-mock",
            wss_url=url,
        )
        async with connect(
            url,
            additional_headers={"Authorization": "Bearer expected-mock-key"},
            proxy=None,
        ) as websocket:
            await websocket.recv()  # session.created
            await websocket.send(
                json.dumps(
                    build_session_update(
                        config,
                        event_id="evt_update_vad",
                        vad_silence_duration_ms=500,
                    )
                )
            )
            updated = parse_server_event(await websocket.recv())
            assert updated.kind is ServerEventKind.SESSION_UPDATED

            speech_frame = _sine_pcm16(16000, 20.0, 440.0)
            silence_frame = b"\x00\x00" * 320
            await websocket.send(
                json.dumps(build_input_audio_append(speech_frame, event_id="evt_s1"))
            )
            await websocket.send(
                json.dumps(build_input_audio_append(silence_frame, event_id="evt_z1"))
            )
            started = parse_server_event(await websocket.recv())
            assert started.kind is ServerEventKind.SPEECH_STARTED
            # Only 20 ms of silence so far: far below the handshake's 500 ms VAD threshold.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(websocket.recv(), timeout=0.15)

            # 24 more 20 ms silence frames bring the total to exactly 500 ms.
            for index in range(24):
                await websocket.send(
                    json.dumps(
                        build_input_audio_append(silence_frame, event_id=f"evt_z_{index}")
                    )
                )
            stopped = parse_server_event(await websocket.recv())
            assert stopped.kind is ServerEventKind.SPEECH_STOPPED
            assert (stopped.end_ms or 0.0) >= 500.0


# ---------------------------------------------------------------------------
# Loopback mock WSS E2E
# ---------------------------------------------------------------------------


async def test_mock_probe_e2e_10_turns_3_barge_ins() -> None:
    report = await run_mock_probe()
    assert isinstance(report, ProbeReport)
    assert report.mode == "mock"
    assert report.ok is True, report.to_dict()
    assert report.turns_requested == 10
    assert report.turns_completed == 10
    assert report.turns_failed == 0
    assert report.barge_ins_requested == 3
    assert report.barge_ins_completed == 3
    assert all(report.checks.values()), report.checks

    # 8 synthetic speech frames + 35 silence frames (700 ms > 500 ms VAD) per turn.
    assert report.uplink_frames_sent == 10 * 43
    assert report.uplink_local_pcm_bytes_sent == 10 * 43 * 640
    assert report.uplink_wire_pcm_bytes_sent == 10 * 43 * 640
    assert report.downlink_frames_received == 7 * 12 + 3 * 3
    assert report.downlink_wire_pcm_bytes_received == report.downlink_frames_received * 960
    assert report.downlink_wire_rate_validated_frames == report.downlink_frames_received
    assert report.playback_resample_input_bytes == (
        report.downlink_frames_received - report.queue_flushed_frames
    ) * 960
    assert report.playback_resample_output_bytes == report.playback_resample_input_bytes * 2

    assert report.first_audio_latency_ms.samples == 10
    assert report.first_audio_latency_ms.min_ms <= report.first_audio_latency_ms.p50_ms
    assert report.first_audio_latency_ms.p50_ms <= report.first_audio_latency_ms.p95_ms
    assert report.barge_in_flush_latency_ms.samples == 3
    assert report.barge_in_cancel_send_latency_ms.samples == 3
    assert report.barge_in_total_latency_ms.samples == 3
    assert report.barge_in_flush_latency_ms.max_ms < BARGE_IN_FLUSH_BUDGET_MS
    assert report.queue_flushed_frames >= 3
    assert report.queue_dropped_frames == 0
    assert report.input_transcript_deltas == 10
    assert report.output_transcript_deltas == 10
    assert report.speech_started_events == 10
    assert report.speech_stopped_events == 10
    assert report.error_events == 0
    assert report.tolerated_cancel_errors == 0
    assert report.turn_failures == []

    payload = json.loads(report.to_json())
    assert payload["ok"] is True
    assert payload["protocol"]["v2_audio_header_bytes"] == 11
    assert payload["protocol"]["service_model"] == QWEN_AUDIO_SERVICE_MODEL
    assert payload["protocol"]["session_model"] == QWEN_AUDIO_REALTIME_FLASH_MODEL
    assert payload["protocol"]["effective_session_model"] == QWEN_AUDIO_REALTIME_FLASH_MODEL
    assert payload["protocol"]["uplink"] == {
        "wire_format": "pcm_s16le",
        "wire_sample_rate_hz": 16000,
        "local_sample_rate_hz": 16000,
        "channels": 1,
        "resampled_to_wire": False,
    }
    assert payload["protocol"]["downlink"] == {
        "wire_format": "pcm_s16le",
        "wire_sample_rate_hz": 24000,
        "local_sample_rate_hz": 48000,
        "channels": 1,
        "resampled_from_wire": True,
    }
    assert payload["turns"] == {"requested": 10, "completed": 10, "failed": 0}
    assert payload["latency_ms"]["first_audio"]["samples"] == 10
    assert payload["latency_ms"]["barge_in_flush"]["samples"] == 3
    assert payload["queue"]["flushed_frames"] >= 3
    assert any("mock server:" in note for note in report.notes)
    assert MOCK_API_KEY not in report.to_json()


async def test_mock_probe_supports_zero_barge_ins() -> None:
    report = await run_mock_probe(turns=2, barge_ins=0)
    assert report.ok is True, report.to_dict()
    assert report.turns_completed == 2
    assert report.turns_failed == 0
    assert report.barge_ins_completed == 0
    assert report.barge_in_flush_latency_ms.samples == 0
    assert report.uplink_frames_sent == 2 * 43
    assert report.downlink_frames_received == 2 * 12
    assert report.playback_resample_input_bytes == 24 * 960
    assert report.playback_resample_output_bytes == 24 * 1920
    assert report.checks["barge_in_flushed_buffered_audio"] is True
    assert report.checks["queue_flush_under_5ms"] is True


async def test_mock_probe_vad_silence_padding_scales_with_configured_vad() -> None:
    report = await run_mock_probe(turns=1, barge_ins=0, vad_silence_duration_ms=900)
    assert report.ok is True, report.to_dict()
    # 8 speech frames + 55 silence frames (1100 ms > 900 ms configured VAD silence).
    assert report.uplink_frames_sent == 8 + 55
    assert any("trailing silence 1100 ms (VAD silence 900 ms)" in note for note in report.notes)


# ---------------------------------------------------------------------------
# F3: per-turn success accounting
# ---------------------------------------------------------------------------


async def test_mock_probe_failed_turns_are_not_counted_as_success() -> None:
    mock_config = MockQwenServerConfig(
        failed_turn_indices=frozenset({2, 4, 7, 9, 10}),
        chunk_delay_seconds=0.001,
    )
    report = await run_mock_probe(turns=10, barge_ins=3, mock_config=mock_config)
    assert report.ok is False
    assert report.turns_completed == 5
    assert report.turns_failed == 5
    assert len(report.turn_failures) == 5
    assert all("status=failed" in failure for failure in report.turn_failures)
    assert report.first_audio_latency_ms.samples == 5
    assert report.checks["turns_completed"] is False
    assert report.checks["first_audio_latency_sampled_per_turn"] is False
    # Barge-in turns (probe turns 3, 6, 8 -> mock turns 3, 6, 8) still succeeded.
    assert report.barge_ins_completed == 3
    payload = report.to_dict()
    assert payload["turns"] == {"requested": 10, "completed": 5, "failed": 5}
    assert len(payload["failures"]) == 5


async def test_mock_probe_empty_audio_turn_is_not_counted_as_success() -> None:
    mock_config = MockQwenServerConfig(
        empty_audio_turn_indices=frozenset({1}),
        chunk_delay_seconds=0.001,
    )
    report = await run_mock_probe(turns=2, barge_ins=0, mock_config=mock_config)
    assert report.ok is False
    assert report.turns_completed == 1
    assert report.turns_failed == 1
    assert report.turn_failures == ["turn 1: no downlink audio received"]
    assert report.checks["turns_completed"] is False


async def test_mock_probe_failed_barge_in_turn_is_not_counted() -> None:
    # turns=3, barge_ins=1 -> barge-in on probe turn 2 (mock turn 2).
    mock_config = MockQwenServerConfig(
        failed_turn_indices=frozenset({2}),
        chunk_delay_seconds=0.001,
    )
    report = await run_mock_probe(turns=3, barge_ins=1, mock_config=mock_config)
    assert report.ok is False
    assert report.turns_completed == 2
    assert report.turns_failed == 1
    assert report.barge_ins_completed == 0
    assert report.checks["barge_ins_completed"] is False
    assert report.checks["turns_completed"] is False
    assert any("barge-in not triggered" in failure for failure in report.turn_failures)


# ---------------------------------------------------------------------------
# F4: strict cancel-error handling and stray-frame accounting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("probe_cancel_support", "omit_event_id"), [(False, False), (True, False), (True, True)]
)
async def test_rejected_cancel_without_done_never_confirms_barge_in(
    probe_cancel_support: bool, omit_event_id: bool
) -> None:
    mock_config = MockQwenServerConfig(
        cancel_error_code="unsupported_event",
        omit_cancel_error_event_id=omit_event_id,
        honor_cancel=False,
        emit_response_done=False,
        output_chunk_count=3,
    )
    async with running_mock_qwen_server(mock_config) as (url, state):
        report = await run_live_probe(
            _make_config(wss_url=url),
            turns=2,
            barge_ins=1,
            turn_timeout_seconds=3.0,
            idle_turn_end_seconds=0.1,
            frame_pacing_seconds=0.0,
            probe_cancel_support=probe_cancel_support,
        )
        assert state.cancels_received == 1
    assert report.ok is False
    assert report.turns_completed == 1
    assert report.turns_failed == 1
    assert report.barge_ins_completed == 0
    assert report.checks["barge_ins_completed"] is False
    if probe_cancel_support and not omit_event_id:
        assert report.tolerated_cancel_errors == 1
        assert report.turn_failures == ["turn 2: response ended without cancel confirmation"]
    else:
        assert report.tolerated_cancel_errors == 0
        assert report.error is not None and "unsupported_event" in report.error


async def test_live_probe_tolerates_associated_unsupported_cancel_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainLiveSecretKey98765"
    mock_config = MockQwenServerConfig(
        expected_api_key=secret,
        cancel_error_code="unsupported_event",
        honor_cancel=True,
        chunk_delay_seconds=0.001,
    )
    async with running_mock_qwen_server(mock_config) as (url, state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=2,
            barge_ins=1,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
            probe_cancel_support=True,
        )
        assert report.ok is True, report.to_dict()
        assert report.barge_ins_completed == 1
        assert report.error_events == 1
        assert report.tolerated_cancel_errors == 1
        assert report.checks["no_fatal_protocol_errors"] is True
        assert state.cancels_received == 1


async def test_live_probe_fails_on_unrelated_error_after_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainLiveSecretKey98765"
    mock_config = MockQwenServerConfig(
        expected_api_key=secret,
        cancel_error_code="insufficient_quota",
        cancel_error_event_id="evt_unrelated",
        honor_cancel=False,
        chunk_delay_seconds=0.001,
    )
    async with running_mock_qwen_server(mock_config) as (url, _state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=2,
            barge_ins=1,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
            probe_cancel_support=True,
        )
        assert report.ok is False
        assert report.error is not None
        assert "insufficient_quota" in report.error
        assert report.turns_completed == 1
        assert report.barge_ins_completed == 0
        assert report.tolerated_cancel_errors == 0
        assert secret not in report.to_json()


async def test_live_probe_fails_on_mismatched_cancel_error_event_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainLiveSecretKey98765"
    mock_config = MockQwenServerConfig(
        expected_api_key=secret,
        cancel_error_code="unsupported_event",
        cancel_error_event_id="evt_unrelated",
        honor_cancel=True,
        chunk_delay_seconds=0.001,
    )
    async with running_mock_qwen_server(mock_config) as (url, _state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=2,
            barge_ins=1,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
            probe_cancel_support=True,
        )
        assert report.ok is False
        assert report.error is not None
        assert "unsupported_event" in report.error
        assert report.tolerated_cancel_errors == 0
        assert report.barge_ins_completed == 0


async def test_post_cancel_stray_frames_ignored_and_bounded() -> None:
    within_bound = MockQwenServerConfig(
        stray_chunks_after_cancel=MAX_STRAY_FRAMES_AFTER_BARGE_IN,
        chunk_delay_seconds=0.02,
    )
    report = await run_mock_probe(turns=2, barge_ins=1, mock_config=within_bound)
    assert report.ok is True, report.to_dict()
    assert report.barge_ins_completed == 1
    assert report.late_frames_after_barge_in == MAX_STRAY_FRAMES_AFTER_BARGE_IN
    # 12 frames from turn 1 + 3 accepted frames before cancel on turn 2; stray frames excluded.
    assert report.downlink_frames_received == 15
    assert report.downlink_wire_pcm_bytes_received == 15 * 960

    over_bound = MockQwenServerConfig(
        stray_chunks_after_cancel=MAX_STRAY_FRAMES_AFTER_BARGE_IN + 1,
        chunk_delay_seconds=0.02,
    )
    failed = await run_mock_probe(turns=2, barge_ins=1, mock_config=over_bound)
    assert failed.ok is False
    assert failed.barge_ins_completed == 0
    assert failed.turns_completed == 1
    assert failed.turns_failed == 1
    assert failed.late_frames_after_barge_in == MAX_STRAY_FRAMES_AFTER_BARGE_IN + 1
    assert any("stray frames" in failure for failure in failed.turn_failures)


async def test_barge_in_turn_fails_when_server_completes_response() -> None:
    mock_config = MockQwenServerConfig(honor_cancel=False, chunk_delay_seconds=0.001)
    report = await run_mock_probe(turns=2, barge_ins=1, mock_config=mock_config)
    assert report.ok is False
    assert report.barge_ins_completed == 0
    assert report.turns_completed == 1
    assert report.turns_failed == 1
    assert report.late_frames_after_barge_in > 0
    assert any("server did not cancel response" in failure for failure in report.turn_failures)
    assert report.checks["barge_ins_completed"] is False


# ---------------------------------------------------------------------------
# F5: barge-in flush ordering and latency measurement
# ---------------------------------------------------------------------------


class _SlowSendWebSocket:
    def __init__(self, delay_seconds: float) -> None:
        self.delay_seconds = delay_seconds
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        await asyncio.sleep(self.delay_seconds)
        self.sent.append(message)


async def test_barge_in_flushes_locally_before_slow_cancel_send() -> None:
    websocket = _SlowSendWebSocket(delay_seconds=0.12)
    session = _ProbeSession(
        cast(Any, websocket),
        _make_config(),
        mode="mock",
        idle_turn_end_seconds=None,
        turn_timeout_seconds=5.0,
    )
    for _ in range(3):
        session.queue.put_nowait(b"\x01\x00" * 480)
    assert session.queue.qsize() == 3

    started = time.perf_counter()
    task = asyncio.create_task(session._trigger_barge_in())
    await asyncio.sleep(0.02)
    # Local playback is already flushed while the cancel send is still blocked on the network.
    assert session.queue.qsize() == 0
    assert not task.done()
    assert session.stats.flushed_frames_total == 3
    assert session.stats.barge_in_flush_latency_samples[0] < BARGE_IN_FLUSH_BUDGET_MS
    assert session.stats.barge_in_cancel_send_latency_samples == []

    flushed = await asyncio.wait_for(task, timeout=1.0)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert flushed == 3
    assert len(websocket.sent) == 1
    assert json.loads(websocket.sent[0])["type"] == "response.cancel"
    assert session.stats.barge_in_cancel_send_latency_samples[0] >= 100.0
    assert session.stats.barge_in_total_latency_samples[0] >= 100.0
    assert elapsed_ms >= 100.0
    assert session._generation == 1


def test_queue_flush_budget_uses_trigger_to_clear_latency() -> None:
    stats = _SessionStats()
    stats.barge_in_flush_latency_samples.extend([0.4, 0.9])
    stats.barge_in_cancel_send_latency_samples.extend([250.0, 250.0])
    stats.barge_in_total_latency_samples.extend([250.4, 250.9])
    checks = _build_checks(stats, turns=0, barge_ins=2)
    assert checks["queue_flush_under_5ms"] is True

    stats.barge_in_flush_latency_samples.append(6.0)
    checks = _build_checks(stats, turns=0, barge_ins=3)
    assert checks["queue_flush_under_5ms"] is False


# ---------------------------------------------------------------------------
# F6: report-wide secret scrubbing
# ---------------------------------------------------------------------------


async def test_report_redacts_session_and_error_echoes_before_serialization() -> None:
    secret = uuid.uuid4().hex
    mock_config = MockQwenServerConfig(
        expected_api_key=secret,
        echo_auth_in_session_id=True,
        cancel_error_code="invalid_request_error",
        cancel_error_message=f"server echoed {secret}",
        honor_cancel=False,
    )
    async with running_mock_qwen_server(mock_config) as (url, _state):
        report = await run_live_probe(
            _make_config(api_key=SecretStr(secret), wss_url=url),
            turns=1,
            barge_ins=1,
            frame_pacing_seconds=0.0,
        )
    assert report.ok is False
    assert report.error is not None and f"server echoed {REDACTED}" in report.error
    assert report.session_id is not None and REDACTED in report.session_id
    assert secret not in report.session_id
    assert secret not in repr(report)
    assert secret not in str(report)
    assert REDACTED in str(report.notes)
    assert secret not in str(report.notes)
    assert REDACTED in str(report.turn_failures)
    assert secret not in str(report.turn_failures)
    assert secret not in report.to_json()


async def test_report_scrubs_server_echoed_secrets_across_all_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainCanarySecretValue12345"
    mock_config = MockQwenServerConfig(
        expected_api_key=secret,
        echo_auth_in_session_id=True,
        chunk_delay_seconds=0.001,
    )
    async with running_mock_qwen_server(mock_config) as (url, state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=1,
            barge_ins=0,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
        )
        assert report.ok is True, report.to_dict()
        assert secret not in report.to_json()
        serialized = report.to_dict()
        assert secret not in json.dumps(serialized, ensure_ascii=False)
        assert secret not in json.dumps(serialized["notes"], ensure_ascii=False)
        assert secret not in str(serialized["protocol"]["session_id"])
        assert REDACTED in str(serialized["protocol"]["session_id"])
        assert REDACTED in json.dumps(serialized["notes"], ensure_ascii=False)
        assert state.session_updates[0]["model"] == QWEN_AUDIO_REALTIME_FLASH_MODEL


# ---------------------------------------------------------------------------
# F7: wire-format resampling and wire sample-rate validation
# ---------------------------------------------------------------------------


async def test_probe_enforces_wire_rates_for_non_wire_local_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainLiveSecretKey98765"
    mock_config = MockQwenServerConfig(expected_api_key=secret, chunk_delay_seconds=0.001)
    async with running_mock_qwen_server(mock_config) as (url, state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(
            _env_file=None,
            uplink_sample_rate_hz=8000,
            downlink_sample_rate_hz=16000,
        )
        report = await run_live_probe(
            config,
            turns=2,
            barge_ins=0,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
        )
        assert report.ok is True, report.to_dict()
        # Local 8 kHz 20 ms frames are 320 bytes; wire 16 kHz frames must be 640 bytes.
        assert report.uplink_frames_sent == 2 * 43
        assert report.uplink_local_pcm_bytes_sent == 2 * 43 * 320
        assert report.uplink_wire_pcm_bytes_sent == 2 * 43 * 640
        assert set(state.append_lengths) == {640}
        # Wire 24 kHz downlink (960-byte frames) resampled to local 16 kHz (640-byte frames).
        assert report.downlink_frames_received == 24
        assert report.downlink_wire_pcm_bytes_received == 24 * 960
        assert report.playback_resample_input_bytes == 24 * 960
        assert report.playback_resample_output_bytes == 24 * 640
        protocol = report.to_dict()["protocol"]
        assert protocol["uplink"] == {
            "wire_format": "pcm_s16le",
            "wire_sample_rate_hz": 16000,
            "local_sample_rate_hz": 8000,
            "channels": 1,
            "resampled_to_wire": True,
        }
        assert protocol["downlink"] == {
            "wire_format": "pcm_s16le",
            "wire_sample_rate_hz": 24000,
            "local_sample_rate_hz": 16000,
            "channels": 1,
            "resampled_from_wire": True,
        }
        assert report.checks["uplink_wire_16k_ok"] is True
        assert report.checks["downlink_wire_24k_ok"] is True
        assert report.checks["playback_resample_ok"] is True


async def test_probe_rejects_downlink_wire_rate_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainLiveSecretKey98765"
    mock_config = MockQwenServerConfig(
        expected_api_key=secret,
        output_chunk_samples=320,
        chunk_delay_seconds=0.0,
    )
    async with running_mock_qwen_server(mock_config) as (url, _state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=1,
            barge_ins=0,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
        )
        assert report.ok is False
        assert report.error is not None
        assert "wire rate validation failed" in report.error
        assert "16000 Hz" in report.error
        assert report.turns_completed == 0
        assert report.downlink_wire_rate_validated_frames == 0


async def test_probe_rejects_downlink_delta_missing_timing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainLiveSecretKey98765"
    mock_config = MockQwenServerConfig(
        expected_api_key=secret,
        emit_delta_timing=False,
        chunk_delay_seconds=0.0,
    )
    async with running_mock_qwen_server(mock_config) as (url, _state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=1,
            barge_ins=0,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
        )
        assert report.ok is False
        assert report.error is not None
        assert "missing start_ms/end_ms" in report.error
        assert report.turns_completed == 0


# ---------------------------------------------------------------------------
# Live wiring against the loopback mock
# ---------------------------------------------------------------------------


async def test_run_live_probe_against_loopback_mock_redacts_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainLiveSecretKey98765"
    mock_config = MockQwenServerConfig(expected_api_key=secret, chunk_delay_seconds=0.001)
    async with running_mock_qwen_server(mock_config) as (url, state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=2,
            barge_ins=1,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
        )
        assert report.ok is True, report.to_dict()
        assert report.mode == "live"
        assert report.turns_completed == 2
        assert report.turns_failed == 0
        assert report.barge_ins_completed == 1
        assert report.effective_session_model == QWEN_AUDIO_REALTIME_FLASH_MODEL
        assert state.connections == 1
        assert state.session_updates[0]["model"] == QWEN_AUDIO_REALTIME_FLASH_MODEL
        serialized = report.to_json()
        assert secret not in serialized
        assert json.loads(serialized)["ok"] is True


async def test_live_probe_rejects_service_route_as_session_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainLiveSecretKey98765"
    mock_config = MockQwenServerConfig(expected_api_key=secret, chunk_delay_seconds=0.001)
    async with running_mock_qwen_server(mock_config) as (url, _state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        monkeypatch.setenv("QWEN_AUDIO_SESSION_MODEL", QWEN_AUDIO_SERVICE_MODEL)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=1,
            barge_ins=0,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
        )
        assert report.ok is False
        assert report.error is not None
        assert "invalid_session_configuration" in report.error
        assert report.turns_completed == 0
        assert secret not in report.to_json()


async def test_live_probe_auth_failure_report_is_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plainWrongSecretKey54321"
    mock_config = MockQwenServerConfig(expected_api_key="some-other-key")
    async with running_mock_qwen_server(mock_config) as (url, state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=1,
            barge_ins=0,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
        )
        assert report.ok is False
        assert report.error is not None
        assert report.checks == {"session_completed": False}
        assert secret not in report.to_json()
        assert secret not in report.error
        assert state.connections == 1


async def test_live_probe_uses_pcm_input_file_and_paces_frames(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    secret = "plainLiveSecretKey98765"
    pcm_file = tmp_path / "utterance.pcm"
    pcm_file.write_bytes(_sine_pcm16(16000, 200.0, 440.0))  # 10 x 20 ms frames
    mock_config = MockQwenServerConfig(expected_api_key=secret, chunk_delay_seconds=0.001)
    async with running_mock_qwen_server(mock_config) as (url, state):
        monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
        monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
        monkeypatch.setenv("QWEN_AUDIO_WSS_URL", url)
        config = QwenLiveProbeConfig(_env_file=None)
        report = await run_live_probe(
            config,
            turns=1,
            barge_ins=0,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
            input_pcm_path=pcm_file,
        )
        assert report.ok is True, report.to_dict()
        assert report.uplink_frames_sent == 10 + 35
        assert set(state.append_lengths) == {640}
        assert len(state.append_lengths) == 45


async def test_default_pacing_interrupts_during_uplink_and_measures_speech_end() -> None:
    mock_config = MockQwenServerConfig(chunk_delay_seconds=0.01)
    async with running_mock_qwen_server(mock_config) as (url, state):
        report = await run_live_probe(
            _make_config(wss_url=url), turns=1, barge_ins=1, turn_timeout_seconds=5.0
        )
        assert state.cancels_received == 1
        assert 0 < state.appends_at_cancel < state.appends_received == 43
        expected_ms = (state.first_audio_sent_at - state.last_speech_frame_at) * 1000.0
    assert report.ok is True, report.to_dict()
    assert report.barge_ins_completed == 1
    assert report.first_audio_latency_ms.samples == 1
    assert expected_ms >= 450.0
    assert report.first_audio_latency_ms.min_ms == pytest.approx(expected_ms, abs=50.0)


async def test_live_session_pacing_delays_between_frames() -> None:
    class _RecordingWebSocket:
        def __init__(self) -> None:
            self.sent_at: list[float] = []

        async def send(self, _message: str) -> None:
            self.sent_at.append(time.perf_counter())

    websocket = _RecordingWebSocket()
    session = _ProbeSession(
        cast(Any, websocket),
        _make_config(),
        mode="live",
        idle_turn_end_seconds=None,
        turn_timeout_seconds=5.0,
        vad_silence_duration_ms=0,
        frame_pacing_seconds=0.01,
        input_frames=[_sine_pcm16(16000, 20.0, 440.0)],
    )
    started = time.perf_counter()
    await session._send_uplink_utterance(0)
    elapsed = time.perf_counter() - started
    # 1 speech frame + 10 silence frames (200 ms margin) = 11 frames -> 10 pacing gaps.
    assert session.stats.uplink_frames_sent == 11
    assert len(websocket.sent_at) == 11
    assert websocket.sent_at[-1] - websocket.sent_at[0] >= 0.08
    assert elapsed >= 0.08
    assert pytest.approx(0.02) == LIVE_FRAME_PACING_SECONDS


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_mock_prints_valid_json_report(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["--mock", "--turns", "3", "--barge-ins", "1"])
    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["mode"] == "mock"
    assert payload["ok"] is True
    assert payload["turns"] == {"requested": 3, "completed": 3, "failed": 0}
    assert payload["barge_ins"]["requested"] == 1
    assert payload["barge_ins"]["completed"] == 1
    assert payload["protocol"]["v2_audio_header_bytes"] == 11
    assert payload["protocol"]["session_model"] == QWEN_AUDIO_REALTIME_FLASH_MODEL
    assert payload["protocol"]["service_model"] == QWEN_AUDIO_SERVICE_MODEL
    assert MOCK_API_KEY not in captured.out
    assert MOCK_API_KEY not in captured.err


def test_cli_rejects_invalid_turn_counts() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--mock", "--turns", "2", "--barge-ins", "3"])
    assert excinfo.value.code == 2


def test_cli_rejects_input_pcm_with_mock() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--mock", "--input-pcm", "utterance.pcm"])
    assert excinfo.value.code == 2


def test_cli_live_rejects_invalid_input_pcm_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setitem(
        QwenLiveProbeConfig.model_config, "env_file", tmp_path / "absent.env"
    )
    monkeypatch.setenv("DASHSCOPE_API_KEY", "plainLiveKeyForCliTest")
    monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-loopback")
    odd = tmp_path / "odd.pcm"
    odd.write_bytes(b"\x00\x01\x02")
    exit_code = main(["--live", "--input-pcm", str(odd)])
    captured = capsys.readouterr()
    assert exit_code == 1
    payload = json.loads(captured.out)
    assert payload["mode"] == "live"
    assert payload["ok"] is False
    assert "even byte length" in payload["error"]
    assert "plainLiveKeyForCliTest" not in captured.out
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# Official single-key /api-ws/v1/realtime dialect tests
# ---------------------------------------------------------------------------


def test_realtime_dialect_builders_and_parser() -> None:
    assert (
        detect_wire_dialect(
            "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-audio-3.1-realtime-flash"
        )
        == "realtime"
    )
    assert (
        detect_wire_dialect(
            "wss://ws-1.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-3.1-live"
        )
        == "live"
    )

    cfg = QwenLiveProbeConfig(_env_file=None, api_key=SecretStr("plainRealtimeKey12345"))
    update = build_session_update(cfg, instructions="test instructions")
    assert update["type"] == "session.update"
    session = update["session"]
    assert "model" not in session
    assert "transport" not in session
    assert "delegation" not in session
    assert session["modalities"] == ["text", "audio"]
    assert session["input_audio_format"] == "pcm16"
    assert session["output_audio_format"] == "pcm16"
    assert session["instructions"] == "test instructions"
    assert session["turn_detection"] == {
        "type": "server_vad",
        "threshold": 0.5,
        "silence_duration_ms": DEFAULT_VAD_SILENCE_DURATION_MS,
    }

    append = build_input_audio_append(b"\x01\x00\x02\x00", dialect="realtime")
    assert append["type"] == "input_audio_buffer.append"

    item = build_conversation_item_create("你好")
    assert item["type"] == "conversation.item.create"
    assert item["item"]["content"] == [{"type": "input_text", "text": "你好"}]
    assert build_response_create()["type"] == "response.create"

    pcm = b"\x11\x00\x22\x00"
    audio_evt = parse_server_event(
        json.dumps({"type": "response.audio.delta", "delta": _b64(pcm)})
    )
    assert audio_evt.kind is ServerEventKind.OUTPUT_AUDIO_DELTA
    assert audio_evt.audio_pcm16 == pcm
    assert audio_evt.start_ms is None and audio_evt.end_ms is None

    in_delta = parse_server_event(
        json.dumps({"type": "conversation.item.input_audio_transcription.delta", "delta": "你"})
    )
    assert in_delta.kind is ServerEventKind.INPUT_TRANSCRIPT_DELTA
    assert in_delta.delta_text == "你"

    in_stash = parse_server_event(
        json.dumps(
            {
                "type": "conversation.item.input_audio_transcription.delta",
                "text": "你",
                "stash": "好呀",
            }
        )
    )
    assert in_stash.kind is ServerEventKind.INPUT_TRANSCRIPT_DELTA
    assert in_stash.delta_text == "你好呀"

    in_done = parse_server_event(
        json.dumps(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "transcript": "你好呀",
            }
        )
    )
    assert in_done.kind is ServerEventKind.INPUT_TRANSCRIPT_COMPLETED
    assert in_done.delta_text == "你好呀"

    out_delta = parse_server_event(
        json.dumps({"type": "response.audio_transcript.delta", "delta": "收到"})
    )
    assert out_delta.kind is ServerEventKind.OUTPUT_TRANSCRIPT_DELTA
    assert out_delta.delta_text == "收到"

    out_done = parse_server_event(
        json.dumps({"type": "response.audio_transcript.done", "transcript": "收到啦"})
    )
    assert out_done.kind is ServerEventKind.OUTPUT_TRANSCRIPT_DONE
    assert out_done.delta_text == "收到啦"


async def test_realtime_dialect_live_probe_e2e_single_key_with_warmup_seed() -> None:
    secret = "plainRealtimeSingleKey98765"
    mock_config = MockQwenServerConfig(
        dialect="realtime",
        expected_api_key=secret,
        chunk_delay_seconds=0.001,
    )
    async with running_mock_qwen_server(mock_config) as (url, state):
        # Single API key only: NO workspace_id required!
        config = QwenLiveProbeConfig(
            _env_file=None,
            api_key=SecretStr(secret),
            workspace_id=None,
            wss_url=url,
            downlink_sample_rate_hz=PLAYBACK_SAMPLE_RATE_HZ,
        )
        assert config.missing_credential_names() == []
        report = await run_live_probe(
            config,
            turns=3,
            barge_ins=1,
            turn_timeout_seconds=5.0,
            idle_turn_end_seconds=None,
            frame_pacing_seconds=0.0,
        )
        assert report.ok is True, report.to_dict()
        assert report.dialect == "realtime"
        assert report.turns_completed == 3
        assert report.turns_failed == 0
        assert report.barge_ins_completed == 1
        assert report.downlink_wire_rate_validated_frames == report.downlink_frames_received
        assert report.playback_resample_output_bytes == report.playback_resample_input_bytes * 2
        assert state.cancels_received == 1
        assert state.session_closes_received == 0
        assert any("realtime warmup TTS seed captured" in note for note in report.notes)
        serialized = report.to_json()
        assert secret not in serialized
        payload = json.loads(serialized)
        assert payload["protocol"]["dialect"] == "realtime"
        assert payload["protocol"]["downlink"]["local_sample_rate_hz"] == 48000
        assert payload["protocol"]["downlink"]["resampled_from_wire"] is True


def test_cli_env_file_flag_validation(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--mock", "--env-file", str(tmp_path / "missing.env")])
    assert excinfo.value.code == 2

    missing_code = main(["--live", "--env-file", str(tmp_path / "nonexistent.env")])
    captured = capsys.readouterr()
    assert missing_code == 2
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "env file not found" in payload["error"]
