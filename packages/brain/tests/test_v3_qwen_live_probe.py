"""Offline tests for Wave 0.5B ``qwen_live_probe`` (Qwen-Audio-Live + /v2/audio codec)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import struct
import time
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pytest
from pydantic import SecretStr
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from lingpaw.logging_redaction import REDACTED, SecretRedactingFilter, redact_text
from lingpaw.probes.qwen_live_probe import (
    AUDIO_FRAME_HEADER_SIZE,
    BARGE_IN_FLUSH_BUDGET_MS,
    DEFAULT_DOWNLINK_SAMPLE_RATE_HZ,
    DEFAULT_UPLINK_SAMPLE_RATE_HZ,
    MOCK_API_KEY,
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
    build_auth_headers,
    build_input_audio_append,
    build_response_cancel,
    build_session_close,
    build_session_update,
    choose_barge_in_turns,
    configure_probe_logging,
    decode_audio_frame,
    encode_audio_frame,
    encode_downlink_pcm_frame,
    encode_flush_playback_frame,
    encode_uplink_pcm_frame,
    main,
    parse_server_event,
    resample_pcm16_mono,
    run_live_probe,
    run_mock_probe,
    running_mock_qwen_server,
    target_sample_count,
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
    assert decode_audio_frame(uplink_raw).sample_rate_hz == DEFAULT_UPLINK_SAMPLE_RATE_HZ
    assert decode_audio_frame(encode_downlink_pcm_frame(4, pcm)).sample_rate_hz == (
        DEFAULT_DOWNLINK_SAMPLE_RATE_HZ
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


def test_config_loads_from_env_and_coerces_blanks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", "plainSecretValue12345")
    monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "  ws-demo-01  ")
    monkeypatch.setenv("QWEN_AUDIO_SESSION_MODEL", "qwen-audio-4.0-realtime-preview")
    config = QwenLiveProbeConfig(_env_file=None)
    assert config.api_key is not None
    assert config.api_key.get_secret_value() == "plainSecretValue12345"
    assert config.workspace_id == "ws-demo-01"
    assert config.session_model == "qwen-audio-4.0-realtime-preview"
    assert config.uplink_sample_rate_hz == 16000
    assert config.downlink_sample_rate_hz == 24000
    assert config.missing_credential_names() == []
    assert config.resolved_wss_url() == (
        "wss://ws-demo-01.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-3.1-live"
    )

    monkeypatch.setenv("DASHSCOPE_API_KEY", "   ")
    monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "   ")
    blank = QwenLiveProbeConfig(_env_file=None)
    assert blank.api_key is None
    assert blank.workspace_id is None
    assert blank.missing_credential_names() == ["DASHSCOPE_API_KEY", "DASHSCOPE_WORKSPACE_ID"]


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
    assert config.missing_credential_names() == ["DASHSCOPE_API_KEY", "DASHSCOPE_WORKSPACE_ID"]
    with pytest.raises(MissingCredentialsError) as excinfo:
        config.require_live_credentials()
    message = str(excinfo.value)
    assert "DASHSCOPE_API_KEY" in message
    assert "DASHSCOPE_WORKSPACE_ID" in message
    with pytest.raises(MissingCredentialsError):
        config.resolved_wss_url()
    with pytest.raises(MissingCredentialsError):
        build_auth_headers(config)

    monkeypatch.setenv("DASHSCOPE_API_KEY", "plainOnlyKey12345")
    key_only = QwenLiveProbeConfig(_env_file=None)
    assert key_only.missing_credential_names() == ["DASHSCOPE_WORKSPACE_ID"]
    assert "plainOnlyKey12345" not in json.dumps(key_only.describe())

    monkeypatch.delenv("DASHSCOPE_API_KEY")
    exit_code = main(["--live"])
    captured = capsys.readouterr()
    assert exit_code == 2
    payload = json.loads(captured.out)
    assert payload["mode"] == "live"
    assert payload["ok"] is False
    assert "DASHSCOPE_API_KEY" in payload["error"]
    assert "DASHSCOPE_WORKSPACE_ID" in payload["error"]


async def test_run_live_probe_without_credentials_raises_missing_credentials() -> None:
    config = QwenLiveProbeConfig(_env_file=None)
    with pytest.raises(MissingCredentialsError):
        await run_live_probe(config, turns=1, barge_ins=0)


# ---------------------------------------------------------------------------
# JSON event builders and server event parser
# ---------------------------------------------------------------------------


def test_event_builders_match_official_wire_contract() -> None:
    config = QwenLiveProbeConfig(
        _env_file=None,
        api_key=SecretStr("plainSecretValue12345"),
        workspace_id="ws-demo",
    )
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
    assert session["model"] == "qwen-audio-3.1-live"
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

    duplex = build_session_update(config, turn_detection_type="duplex")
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
                "session": {"id": "sess_1", "model": "qwen-audio-3.1-live"},
            }
        )
    )
    assert created.kind is ServerEventKind.SESSION_CREATED
    assert created.session_id == "sess_1"
    assert created.session_model == "qwen-audio-3.1-live"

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
                },
            }
        )
    )
    assert error.kind is ServerEventKind.ERROR
    assert error.error_code == "invalid_event_state"
    assert error.error_message == "bad state"

    closed = parse_server_event(
        json.dumps(
            {
                "type": "session.closed",
                "event_id": "e10",
                "reason": "close_requested",
                "session": {"id": "sess_1", "model": "qwen-audio-3.1-live"},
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


# ---------------------------------------------------------------------------
# Loopback mock WSS E2E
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

            bad_update = {
                "type": "session.update",
                "event_id": "evt_bad_update",
                "session": {
                    "model": "qwen-audio-3.1-live",
                    "turn_detection": {
                        "type": "server_vad",
                        "input_audio_format": "opus",
                        "output_audio_format": "pcm",
                    },
                    "delegation": {"type": "client"},
                },
            }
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


async def test_mock_probe_e2e_10_turns_3_barge_ins() -> None:
    report = await run_mock_probe()
    assert isinstance(report, ProbeReport)
    assert report.mode == "mock"
    assert report.ok is True, report.to_dict()
    assert report.turns_requested == 10
    assert report.turns_completed == 10
    assert report.barge_ins_requested == 3
    assert report.barge_ins_completed == 3
    assert all(report.checks.values()), report.checks

    assert report.uplink_frames_sent == 10 * 9
    assert report.uplink_pcm_bytes_sent == 10 * 9 * 640
    assert report.downlink_frames_received > 0
    assert report.downlink_pcm_bytes_received == report.downlink_frames_received * 960
    assert report.resampled_input_bytes > 0
    assert report.resampled_output_bytes == report.resampled_input_bytes * 2

    assert report.first_audio_latency_ms.samples == 10
    assert report.first_audio_latency_ms.min_ms <= report.first_audio_latency_ms.p50_ms
    assert report.first_audio_latency_ms.p50_ms <= report.first_audio_latency_ms.p95_ms
    assert report.barge_in_latency_ms.samples == 3
    assert report.queue_flush_latency_ms.samples == 3
    assert report.queue_flush_latency_ms.max_ms < BARGE_IN_FLUSH_BUDGET_MS
    assert report.queue_flushed_frames >= 3
    assert report.queue_dropped_frames == 0
    assert report.transcript_deltas >= 10
    assert report.speech_started_events == 10
    assert report.speech_stopped_events == 10
    assert report.error_events == 0
    assert report.tolerated_cancel_errors == 0

    payload = json.loads(report.to_json())
    assert payload["ok"] is True
    assert payload["protocol"]["v2_audio_header_bytes"] == 11
    assert payload["protocol"]["uplink"]["sample_rate_hz"] == 16000
    assert payload["protocol"]["downlink"]["sample_rate_hz"] == 24000
    assert payload["latency_ms"]["first_audio"]["samples"] == 10
    assert payload["queue"]["flushed_frames"] >= 3
    assert any("mock server:" in note for note in report.notes)
    assert MOCK_API_KEY not in report.to_json()


async def test_mock_probe_supports_zero_barge_ins() -> None:
    report = await run_mock_probe(turns=2, barge_ins=0)
    assert report.ok is True, report.to_dict()
    assert report.turns_completed == 2
    assert report.barge_ins_completed == 0
    assert report.barge_in_latency_ms.samples == 0
    assert report.queue_flush_latency_ms.samples == 0
    assert report.checks["barge_in_flushed_buffered_audio"] is True
    assert report.checks["queue_flush_under_5ms"] is True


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
        )
        assert report.ok is True, report.to_dict()
        assert report.mode == "live"
        assert report.turns_completed == 2
        assert report.barge_ins_completed == 1
        assert state.connections == 1
        assert state.session_updates[0]["model"] == "qwen-audio-3.1-live"
        serialized = report.to_json()
        assert secret not in serialized
        assert json.loads(serialized)["ok"] is True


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
    assert payload["turns"] == {"requested": 3, "completed": 3}
    assert payload["barge_ins"]["requested"] == 1
    assert payload["barge_ins"]["completed"] == 1
    assert payload["protocol"]["v2_audio_header_bytes"] == 11
    assert MOCK_API_KEY not in captured.out
    assert MOCK_API_KEY not in captured.err


def test_cli_rejects_invalid_turn_counts() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--mock", "--turns", "2", "--barge-ins", "3"])
    assert excinfo.value.code == 2
