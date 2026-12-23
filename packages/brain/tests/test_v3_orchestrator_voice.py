"""Hermetic task, speech and real TLS loopback checks, without host audio or OS actions."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import ssl
import struct
import subprocess
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from websockets.asyncio.server import ServerConnection, serve

from lingpaw.core.orchestrator.runtime import (
    DeliveryState,
    DualDecoupledOrchestrator,
    Route,
    Runner,
    ThreeWayMixedRouter,
)
from lingpaw.core.ptc.models import StopAbortedError
from lingpaw.core.voice import QwenAudioLiveAdapter, QwenLiveConfig, VoiceCancelGuard, VoiceEvent
from lingpaw.core.voice.base import (
    NARROW_TOOLS,
    AudioFrame,
    AudioFrameType,
    VoiceEventCallback,
    decode_audio_frame,
    encode_audio_frame,
    encode_flush_playback_frame,
    next_frame_seq,
)
from lingpaw.safety.stop_signal import StopSignal


@pytest.mark.parametrize(
    "phrase",
    ["停一下", "别点了", "停下来", "取消任务", "别动了", "停止操作", "STOP now!", "cancel task"],
)
def test_cancel_requires_both_gates(phrase: str) -> None:
    assert VoiceCancelGuard.should_cancel(phrase, 250)
    for burst in (0, 249.999, float("nan"), float("inf")):
        assert not VoiceCancelGuard.should_cancel(phrase, burst)


@pytest.mark.parametrize(
    "phrase",
    [
        "先别停一下",
        "不用取消任务",
        "不是让你停下来",
        "别取消任务",
        "别停",
        "允许",
        "don't stop now",
        "do not cancel task",
        "Don't cancel task",
        "我再想想",
        "unstoppable",
    ],
)
def test_negated_or_non_command_never_stops(phrase: str) -> None:
    assert not VoiceCancelGuard.should_cancel(phrase, 1000)


def test_network_frames_and_sequence_rollover() -> None:
    pcm = b"\x10\x00"
    frame = encode_audio_frame(1, 2**32 + 3, 16000, 1, pcm)
    assert frame == struct.pack("!BIIH", 1, 3, 16000, 1) + pcm
    assert decode_audio_frame(frame).payload == pcm
    assert next_frame_seq(0xFFFFFFFF) == 0
    assert encode_flush_playback_frame(0) == b"\x03" + bytes(10)
    for invalid in (
        frame[:10],
        frame[:-1],
        b"\xff" + frame[1:],
        encode_flush_playback_frame(0) + pcm,
        struct.pack("!BIIH", 2, 0, 16000, 1) + pcm,
        struct.pack("!BIIH", 1, 0, 16000, 2) + pcm,
    ):
        with pytest.raises(ValueError):
            decode_audio_frame(invalid)
    for bad_seq in (-1, 0x1_0000_0000, True):
        with pytest.raises(ValueError):
            AudioFrame(AudioFrameType.FLUSH_PLAYBACK, bad_seq, 0, 0)


class MockVoice:
    def __init__(self) -> None:
        self.callback: VoiceEventCallback | None = None
        self.flushes: list[bytes] = []
        self.replies: asyncio.Queue[str] = asyncio.Queue()
        self.playout = asyncio.Event()
        self.playout.set()

    async def connect(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def push_uplink_pcm(self, pcm16_bytes: bytes, sample_rate_hz: int) -> None:
        raise AssertionError("audio should not reach task runners")

    def set_event_callback(self, callback: VoiceEventCallback | None) -> None:
        self.callback = callback

    def emit(self, event: VoiceEvent) -> None:
        assert self.callback is not None
        self.callback(event)

    def interrupt_playback(self) -> None:
        frame = encode_flush_playback_frame(len(self.flushes))
        self.flushes.append(frame)
        self.emit(VoiceEvent("playback_flushed", frame=frame))

    async def enqueue_spoken_reply(self, text: str) -> None:
        self.replies.put_nowait(text)
        await self.playout.wait()

    async def next_reply(self) -> str:
        return await asyncio.wait_for(self.replies.get(), 2)


async def echo(request: str) -> str:
    return request


@asynccontextmanager
async def runtime(
    voice: MockVoice, runner: Runner = echo, **windows: float
) -> AsyncIterator[DualDecoupledOrchestrator]:
    router = ThreeWayMixedRouter(
        narrow_tools=dict.fromkeys(NARROW_TOOLS, runner),
        ptc_runner=runner,
        spawn_task=runner,
        authorize=lambda name, request: request != "denied",
    )
    brain = DualDecoupledOrchestrator(voice, router, StopSignal(), **windows)
    try:
        async with asyncio.timeout(5):
            yield brain
    finally:
        await brain.close()


async def test_voice_cannot_approve_high_risk_or_bypass_pending_card() -> None:
    voice = MockVoice()
    assert VoiceCancelGuard.is_voice_confirmation_allowed() is False
    async with runtime(voice) as brain:
        brain.high_risk_confirmation_pending = True
        for approval in ("允许", "我同意", "确认"):
            voice.emit(VoiceEvent("speech_started"))
            voice.emit(VoiceEvent("speech_stopped", duration_ms=900))
            voice.emit(VoiceEvent("final_transcript", text=approval))
            reminder = await voice.next_reply()
            assert "确认卡片" in reminder and "物理确认键" in reminder
            assert brain.high_risk_confirmation_pending
            with pytest.raises(PermissionError):
                brain.dispatch("ptc", approval)


async def test_routes_permissions_and_barge_in_leave_background_work_running() -> None:
    voice = MockVoice()
    calls: list[str] = []
    release = asyncio.Event()

    async def run(request: str) -> str:
        calls.append(request)
        if request in ("gui", "code"):
            await release.wait()
        return request

    async with runtime(voice, run, coalesce_ms=20, silence_ms=30) as brain:
        with pytest.raises(PermissionError):
            brain.dispatch("click", "point")
        with pytest.raises(PermissionError):
            brain.dispatch("ptc", "denied")
        for name in NARROW_TOOLS:
            assert (await brain.dispatch(name, "read")).route == Route.NARROW_TOOL
        desktop = brain.dispatch("ptc", "gui")
        coding = brain.dispatch("acp", "code")
        assert "后台" in await voice.next_reply()
        assert calls == ["read"] * 4 + ["gui", "code"]
        voice.emit(VoiceEvent("speech_started"))
        assert voice.flushes == [encode_flush_playback_frame(0)]
        voice.emit(VoiceEvent("partial_transcript", "停一下"))
        voice.emit(VoiceEvent("final_transcript", "不用取消任务"))
        voice.emit(VoiceEvent("speech_stopped", duration_ms=500))
        voice.emit(VoiceEvent("speech_started"))
        voice.emit(VoiceEvent("speech_stopped", duration_ms=249))
        voice.emit(VoiceEvent("final_transcript", "停一下"))
        await asyncio.sleep(0)
        assert not desktop.done() and not coding.done()
        release.set()
        assert (await desktop).route == Route.PTC
        assert (await coding).route == Route.ACP


@pytest.mark.parametrize("hardware", [True, False])
async def test_hardware_or_explicit_cancel_aborts_ptc_and_acp(hardware: bool) -> None:
    voice = MockVoice()
    aborted: list[str] = []

    async def blocked(request: str) -> str:
        try:
            await asyncio.Event().wait()
        finally:
            aborted.append(request)
        raise AssertionError("unreachable")

    async with runtime(voice, blocked) as brain:
        desktop = brain.dispatch("ptc", "desktop")
        coding = brain.dispatch("acp", "coding")
        await voice.next_reply()
        if hardware:
            await asyncio.to_thread(brain.stop_signal.trigger_stop, "physical")
            with pytest.raises(PermissionError):
                brain.dispatch("get_task_status", "blocked")
        else:
            brain.on_user_speech_start()
            brain.on_user_speech_stop(250)
            brain.on_final_transcript("停一下")
            assert not brain.stop_signal.is_stopped
        await asyncio.gather(desktop, coding, return_exceptions=True)
        assert desktop.cancelled() and coding.cancelled()
        assert sorted(aborted) == ["coding", "desktop"]


async def test_default_coalescing_and_post_speech_silence() -> None:
    voice = MockVoice()
    async with runtime(voice) as brain:
        brain.on_user_speech_start()
        first = await brain.dispatch("ptc", "one")
        second = await brain.dispatch("get_task_status", "two")
        await asyncio.sleep(0.42)
        assert voice.replies.empty()
        assert first.state == second.state == DeliveryState.COMPLETED_PENDING_DELIVERY
        stopped = time.monotonic()
        brain.on_user_speech_stop(100)
        assert json.loads(await voice.next_reply()) == [{"ptc": "one"}, {"narrow_tool": "two"}]
        assert time.monotonic() - stopped >= 0.6
        started = time.monotonic()
        await brain.dispatch("ptc", "three")
        await asyncio.sleep(0.05)
        await brain.dispatch("ptc", "four")
        assert json.loads(await voice.next_reply()) == [{"ptc": "three"}, {"ptc": "four"}]
        assert time.monotonic() - started >= 0.4


async def test_interrupted_delivery_replays_speech_not_side_effects() -> None:
    voice = MockVoice()
    voice.playout.clear()
    calls = 0

    async def execute(request: str) -> str:
        nonlocal calls
        calls += 1
        return request

    async with runtime(voice, execute, coalesce_ms=1, silence_ms=5) as brain:
        receipt = await brain.dispatch("ptc", "操作完成。" * 100)
        report = await voice.next_reply()
        assert len(report.encode()) <= 80 and json.loads(report)[0]["ptc"]
        assert receipt.state == DeliveryState.DELIVERING
        brain.on_user_speech_start()
        assert receipt.state == DeliveryState.INTERRUPTED_PENDING_REDELIVERY
        assert decode_audio_frame(voice.flushes[-1]).frame_type is AudioFrameType.FLUSH_PLAYBACK
        await asyncio.sleep(0.01)
        assert voice.replies.empty()
        voice.playout.set()
        brain.on_user_speech_stop(300)
        assert await voice.next_reply() == report
        await asyncio.sleep(0)
        assert receipt.state == DeliveryState.DELIVERED
        assert calls == 1


@pytest.fixture(scope="module")
def tls(tmp_path_factory: pytest.TempPathFactory) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    directory = tmp_path_factory.mktemp("voice-tls")
    cert, key, conf = directory / "cert.pem", directory / "key.pem", directory / "openssl.cnf"
    conf.write_text("[req]\ndistinguished_name = dn\n[dn]\n", encoding="utf-8")
    git = Path(shutil.which("git") or "git").resolve()
    openssl = shutil.which("openssl") or git.parents[1] / "usr/bin/openssl.exe"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-config",
            conf,
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-out",
            cert,
            "-keyout",
            key,
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    client = ssl.create_default_context(cafile=str(cert))
    return server, client


@asynccontextmanager
async def loopback(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> AsyncIterator[tuple[QwenAudioLiveAdapter, asyncio.Queue[ServerConnection], QwenLiveConfig]]:
    connections: asyncio.Queue[ServerConnection] = asyncio.Queue()
    marker = uuid4().hex

    async def handshake(socket: ServerConnection) -> None:
        assert socket.request is not None
        assert socket.request.path == "/api-ws/v1/live?model=qwen-audio-3.1-live"
        assert socket.request.headers["Authorization"] == f"Bearer {marker}"
        await socket.send(json.dumps({"type": "session.created", "session": {"id": "local"}}))
        update = json.loads(await socket.recv())
        assert update["type"] == "session.update"
        session = update["session"]
        assert session["model"] == "qwen-audio-3.1-realtime-flash"
        assert session["delegation"] == {"type": "client"} and "transport" not in session
        assert {tool["name"] for tool in session["tools"]} == {*NARROW_TOOLS, "ptc", "acp"}
        vad = session["turn_detection"]
        assert vad["input_audio_format"] == vad["output_audio_format"] == "pcm"
        assert vad["interrupt_response"] and vad["type"] == "server_vad"
        await socket.send(json.dumps({"type": "session.updated", "session": {"id": "local"}}))
        connections.put_nowait(socket)
        await socket.wait_closed()

    async with serve(handshake, "127.0.0.1", 0, ssl=tls[0]) as server:
        port = server.sockets[0].getsockname()[1]
        config = QwenLiveConfig(
            _env_file=None,
            DASHSCOPE_API_KEY=marker,
            DASHSCOPE_WORKSPACE_ID="offline",
            QWEN_AUDIO_SESSION_MODEL="qwen-audio-3.1-realtime-flash",
            QWEN_AUDIO_WSS_URL=f"wss://127.0.0.1:{port}/api-ws/v1/live?model={{model}}",
        )
        adapter = QwenAudioLiveAdapter(config, max_frames=2, ssl_context=tls[1])
        try:
            async with asyncio.timeout(5):
                yield adapter, connections, config
        finally:
            await adapter.close()


def audio_delta(pcm: bytes) -> str:
    return json.dumps(
        {"type": "session.output_audio.delta", "delta": base64.b64encode(pcm).decode()}
    )


async def test_duplex_wss_backpressure_framing_and_flush(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> None:
    async with loopback(tls) as (adapter, connections, _):
        events: asyncio.Queue[VoiceEvent] = asyncio.Queue()
        adapter.set_event_callback(events.put_nowait)
        for bad, rate in [(b"", 16000), (b"!", 16000), (bytes(2), 24000)]:
            with pytest.raises(ValueError):
                await adapter.push_uplink_pcm(bad, rate)
        for number in (1, 2, 3):
            await adapter.push_uplink_pcm(bytes([number, 0]) * 320, 16000)
        assert adapter.dropped_uplink == 1
        await adapter.connect()
        socket = await connections.get()
        for number in (2, 3):
            append = json.loads(await socket.recv())
            assert append["type"] == "session.input_audio.append"
            assert base64.b64decode(append["audio"], validate=True) == bytes([number, 0]) * 320
        for number in (1, 2, 3):
            pcm = bytes([number, 0]) * 480
            await socket.send(audio_delta(pcm))
            event = await events.get()
            assert event.kind == "downlink_audio" and event.sample_rate_hz == 24000
            assert event.pcm_bytes == pcm
            assert event.frame == struct.pack("!BIIH", 2, number - 1, 24000, 1) + pcm
        assert adapter.dropped_downlink == 1
        assert decode_audio_frame(await adapter.next_playback_frame()).seq == 1
        started = time.perf_counter()
        adapter.interrupt_playback()
        elapsed_ms = (time.perf_counter() - started) * 1000
        assert elapsed_ms < 5
        flush = events.get_nowait()
        assert flush.kind == "playback_flushed" and flush.frame == encode_flush_playback_frame(3)
        assert await adapter.next_playback_frame() == flush.frame
        assert adapter.flush() == 0
        await adapter.push_uplink_pcm(bytes(640), 16000)
        assert json.loads(await socket.recv())["type"] == "session.input_audio.append"


async def test_wss_ingestion_sanitizes_events_and_deduplicates_calls(
    tls: tuple[ssl.SSLContext, ssl.SSLContext], caplog: pytest.LogCaptureFixture
) -> None:
    async with loopback(tls) as (adapter, connections, config):
        marker = config.api_key.get_secret_value()
        assert marker not in repr(config) + repr(adapter)
        events: asyncio.Queue[VoiceEvent] = asyncio.Queue()
        adapter.set_event_callback(events.put_nowait)
        await adapter.connect()
        socket = await connections.get()
        await socket.send(
            json.dumps({"type": "input_audio_buffer.speech_started", "audio_start_ms": 100})
        )
        assert (await events.get()).kind == "speech_started"
        assert (await events.get()).kind == "playback_flushed"
        await socket.send(audio_delta(bytes(60)))
        await socket.send(
            json.dumps({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 350})
        )
        assert (await events.get()).duration_ms == 250
        await socket.send(json.dumps({"type": "session.input_transcript.delta", "delta": marker}))
        intent = {
            "type": "session.event",
            "event": {
                "type": "response.output_item.added",
                "item": {
                    "type": "function_call",
                    "name": "ptc",
                    "status": "completed",
                    "call_id": "task1",
                    "arguments": json.dumps({"request": marker}),
                },
            },
        }
        await socket.send(json.dumps(intent))
        await socket.send(json.dumps(intent))
        await socket.send(json.dumps({"type": "error", "error": {"message": marker}}))
        for expected in ("partial_transcript", "final_transcript", "tool_intent", "error"):
            event = await events.get()
            assert event.kind == expected and event.text == "[REDACTED]"
            assert marker not in repr(event)
        assert marker not in caplog.text


async def test_wss_reconnects_and_does_not_finish_speech_at_enqueue(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> None:
    async with loopback(tls) as (adapter, connections, _):
        await adapter.connect()
        first = await connections.get()
        await first.close()
        second = await connections.get()
        await adapter.connect()
        report = asyncio.create_task(adapter.enqueue_spoken_reply("任务完成"))
        message = json.loads(await second.recv())
        assert message["type"] == "session.commentary.append" and message["content"] == "任务完成"
        await second.send(audio_delta(bytes(960)))
        assert decode_audio_frame(await adapter.next_playback_frame()).sample_rate_hz == 24000
        assert not report.done()
        adapter.interrupt_playback()
        with pytest.raises(asyncio.CancelledError):
            await report


async def test_wss_to_brain_interruption_only_redelivers_the_receipt(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> None:
    executions: list[str] = []

    async def execute(request: str) -> str:
        executions.append(request)
        return "完成"

    async with loopback(tls) as (adapter, connections, _):
        router = ThreeWayMixedRouter(
            narrow_tools={},
            ptc_runner=execute,
            spawn_task=execute,
            authorize=lambda name, request: name == "ptc" and request == "desktop",
        )
        brain = DualDecoupledOrchestrator(
            adapter, router, StopSignal(), coalesce_ms=5, silence_ms=15
        )
        try:
            await adapter.connect()
            socket = await connections.get()
            item = {
                "type": "function_call",
                "status": "completed",
                "name": "ptc",
                "call_id": "first-call",
                "arguments": json.dumps({"request": "desktop"}),
            }
            await socket.send(json.dumps({"type": "session.event", "event": {"item": item}}))
            first = json.loads(await socket.recv())
            assert json.loads(first["content"]) == [{"ptc": "完成"}]
            await socket.send(audio_delta(bytes(960)))
            await adapter.next_playback_frame()
            item["call_id"] = "report-must-not-become-a-command"
            await socket.send(json.dumps({"type": "session.event", "event": {"item": item}}))
            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_started", "audio_start_ms": 0})
            )
            assert await adapter.next_playback_frame() == encode_flush_playback_frame(1)
            assert brain.collector.user_speaking
            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 400})
            )
            repeated = json.loads(await socket.recv())
            assert repeated["content"] == first["content"]
            assert repeated["event_id"] != first["event_id"]
            assert executions == ["desktop"]
        finally:
            await brain.close()


async def test_streaming_asr_split_across_speech_stopped_cancels_task(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> None:
    async def blocked(request: str) -> str:
        await asyncio.Event().wait()
        return request

    async with loopback(tls) as (adapter, connections, _):
        router = ThreeWayMixedRouter(
            narrow_tools={},
            ptc_runner=blocked,
            spawn_task=blocked,
            authorize=lambda name, request: True,
        )
        brain = DualDecoupledOrchestrator(
            adapter, router, StopSignal(), coalesce_ms=5, silence_ms=15
        )
        try:
            await adapter.connect()
            socket = await connections.get()
            task = brain.dispatch("ptc", "desktop")
            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_started", "audio_start_ms": 100})
            )
            await socket.send(json.dumps({"type": "session.input_transcript.delta", "delta": "停"}))
            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 600})
            )
            await asyncio.sleep(0.05)
            assert not task.done()
            await socket.send(
                json.dumps({"type": "session.input_transcript.delta", "delta": "一下"})
            )
            await socket.send(json.dumps({"type": "session.input_transcript.done"}))
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 0.5)
        finally:
            await brain.close()


@pytest.mark.parametrize(
    ("head", "tail", "expected"),
    [("先别", "停", "先别停"), ("先别", "停一下", "先别停一下")],
)
async def test_streaming_asr_split_across_speech_stopped_preserves_negation(
    tls: tuple[ssl.SSLContext, ssl.SSLContext], head: str, tail: str, expected: str
) -> None:
    release = asyncio.Event()

    async def wait_release(request: str) -> str:
        await release.wait()
        return request

    async with loopback(tls) as (adapter, connections, _):
        router = ThreeWayMixedRouter(
            narrow_tools={},
            ptc_runner=wait_release,
            spawn_task=wait_release,
            authorize=lambda name, request: True,
        )
        brain = DualDecoupledOrchestrator(
            adapter, router, StopSignal(), coalesce_ms=5, silence_ms=15
        )
        finals: list[str] = []
        original_callback = brain.on_voice_event

        def spy(event: VoiceEvent) -> None:
            if event.kind == "final_transcript":
                finals.append(event.text)
            original_callback(event)

        adapter.set_event_callback(spy)
        try:
            await adapter.connect()
            socket = await connections.get()
            task = brain.dispatch("ptc", "desktop")
            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_started", "audio_start_ms": 100})
            )
            await socket.send(json.dumps({"type": "session.input_transcript.delta", "delta": head}))
            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 600})
            )
            await asyncio.sleep(0.05)
            await socket.send(json.dumps({"type": "session.input_transcript.delta", "delta": tail}))
            await asyncio.sleep(0.32)
            assert finals == [expected]
            assert not task.done()
            release.set()
            assert (await task).route == Route.PTC
        finally:
            await brain.close()


async def test_spoken_reply_fails_promptly_on_server_error_without_lock_stall(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> None:
    async with loopback(tls) as (adapter, connections, _):
        await adapter.connect()
        socket = await connections.get()
        started = time.monotonic()
        reply = asyncio.create_task(adapter.enqueue_spoken_reply("任务完成"))
        message = json.loads(await socket.recv())
        assert message["type"] == "session.commentary.append"
        await socket.send(json.dumps({"type": "error", "error": {"message": "rate_limited"}}))
        with pytest.raises(RuntimeError, match="rate_limited"):
            await asyncio.wait_for(reply, 0.5)
        assert time.monotonic() - started < 0.5
        followup = asyncio.create_task(adapter.enqueue_spoken_reply("恢复正常"))
        assert json.loads(await socket.recv())["content"] == "恢复正常"
        await socket.send(json.dumps({"type": "response.done"}))
        await asyncio.wait_for(followup, 0.5)


async def test_spoken_reply_resolves_promptly_on_response_done(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> None:
    async with loopback(tls) as (adapter, connections, _):
        await adapter.connect()
        socket = await connections.get()
        started = time.monotonic()
        silent_reply = asyncio.create_task(adapter.enqueue_spoken_reply("无音频完成"))
        assert json.loads(await socket.recv())["type"] == "session.commentary.append"
        await socket.send(json.dumps({"type": "response.done"}))
        await asyncio.wait_for(silent_reply, 0.5)
        assert time.monotonic() - started < 0.5

        started = time.monotonic()
        voiced_reply = asyncio.create_task(adapter.enqueue_spoken_reply("短音频完成"))
        assert json.loads(await socket.recv())["type"] == "session.commentary.append"
        await socket.send(audio_delta(bytes(960)))
        await socket.send(json.dumps({"type": "response.done"}))
        await asyncio.wait_for(voiced_reply, 0.5)
        assert time.monotonic() - started < 0.5


async def test_mid_speech_notice_and_spoken_reply_do_not_send_or_stall(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> None:
    async def wait_runner(request: str) -> str:
        await asyncio.Event().wait()
        return request

    async with loopback(tls) as (adapter, connections, _):
        router = ThreeWayMixedRouter(
            narrow_tools={},
            ptc_runner=wait_runner,
            spawn_task=wait_runner,
            authorize=lambda name, request: request != "denied",
        )
        brain = DualDecoupledOrchestrator(
            adapter, router, StopSignal(), coalesce_ms=5, silence_ms=15
        )
        try:
            await adapter.connect()
            socket = await connections.get()
            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_started", "audio_start_ms": 0})
            )
            await adapter.next_playback_frame()
            assert brain.collector.user_speaking

            started = time.monotonic()
            brain.dispatch("acp", "code")
            brain.on_voice_event(VoiceEvent("tool_intent", "denied", tool_name="ptc"))
            with pytest.raises(RuntimeError, match="speaking"):
                await asyncio.wait_for(adapter.enqueue_spoken_reply("插话"), 0.5)
            assert time.monotonic() - started < 0.5
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(socket.recv(), 0.08)

            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 400})
            )
            await asyncio.sleep(0.02)
            assert not brain.collector.user_speaking
            started = time.monotonic()
            after = asyncio.create_task(adapter.enqueue_spoken_reply("继续播报"))
            assert json.loads(await socket.recv())["content"] == "继续播报"
            await socket.send(json.dumps({"type": "response.done"}))
            await asyncio.wait_for(after, 0.5)
            assert time.monotonic() - started < 0.5
        finally:
            await brain.close()


async def test_stop_aborted_error_and_task_done_callback_leave_no_unretrieved_exception() -> None:
    voice = MockVoice()
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

    async def aborting_runner(request: str) -> str:
        if request == "stop":
            raise StopAbortedError("stop_requested")
        raise BaseException("synthetic_base_failure")

    try:
        async with runtime(voice, aborting_runner, coalesce_ms=5, silence_ms=5) as brain:
            task = brain.dispatch("ptc", "stop")
            with pytest.raises(asyncio.CancelledError):
                await task
            assert voice.replies.empty()

            brain.on_voice_event(VoiceEvent("tool_intent", "stop", tool_name="ptc"))
            brain.on_voice_event(VoiceEvent("tool_intent", "boom", tool_name="ptc"))
            await asyncio.sleep(0.02)
            brain.collector._deliver()
        await asyncio.sleep(0.02)
        assert not unhandled
    finally:
        loop.set_exception_handler(previous_handler)


async def test_connect_restarts_done_worker(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> None:
    async with loopback(tls) as (adapter, connections, _):
        dead: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
        await dead
        adapter._worker = dead
        await adapter.connect()
        assert await connections.get() is not None


def test_qwen_live_config_defaults_to_single_key_realtime_and_preserves_workspace_live() -> None:
    realtime_cfg = QwenLiveConfig(_env_file=None, DASHSCOPE_API_KEY="sk-single-key-only")
    assert realtime_cfg.workspace_id is None
    assert realtime_cfg.endpoint() == (
        "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-audio-3.1-realtime-flash"
    )
    assert realtime_cfg.wire_dialect() == "realtime"

    blank_ws_cfg = QwenLiveConfig(
        _env_file=None,
        DASHSCOPE_API_KEY="sk-single-key-only",
        DASHSCOPE_WORKSPACE_ID="   ",
        QWEN_AUDIO_WSS_URL="",
    )
    assert blank_ws_cfg.workspace_id is None
    assert blank_ws_cfg.wire_dialect() == "realtime"

    live_cfg = QwenLiveConfig(
        _env_file=None,
        DASHSCOPE_API_KEY="sk-workspace-key",
        DASHSCOPE_WORKSPACE_ID="ws-beijing-01",
    )
    assert live_cfg.endpoint() == (
        "wss://ws-beijing-01.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-3.1-live"
    )
    assert live_cfg.wire_dialect() == "live"


@asynccontextmanager
async def loopback_realtime(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> AsyncIterator[tuple[QwenAudioLiveAdapter, asyncio.Queue[ServerConnection], QwenLiveConfig]]:
    connections: asyncio.Queue[ServerConnection] = asyncio.Queue()
    marker = uuid4().hex

    async def handshake(socket: ServerConnection) -> None:
        assert socket.request is not None
        assert (
            socket.request.path
            == "/api-ws/v1/realtime?model=qwen-audio-3.1-realtime-flash"
        )
        assert socket.request.headers["Authorization"] == f"Bearer {marker}"
        await socket.send(
            json.dumps(
                {
                    "type": "session.created",
                    "session": {
                        "id": "rt-local",
                        "model": "qwen-audio-3.1-realtime-flash",
                        "voice": "longanqian_v3.1",
                        "input_audio_transcription": {"model": "fun-asr"},
                    },
                }
            )
        )
        update = json.loads(await socket.recv())
        assert update["type"] == "session.update"
        session = update["session"]
        assert "model" not in session and "transport" not in session
        assert session["modalities"] == ["text", "audio"]
        assert session["input_audio_format"] == "pcm16"
        assert session["output_audio_format"] == "pcm16"
        assert session["turn_detection"]["type"] == "server_vad"
        assert session["turn_detection"]["silence_duration_ms"] == 500
        await socket.send(
            json.dumps(
                {
                    "type": "session.updated",
                    "session": {
                        "id": "rt-local",
                        "input_audio_format": "pcm16",
                        "output_audio_format": "pcm16",
                    },
                }
            )
        )
        connections.put_nowait(socket)
        await socket.wait_closed()

    async with serve(handshake, "127.0.0.1", 0, ssl=tls[0]) as server:
        port = server.sockets[0].getsockname()[1]
        config = QwenLiveConfig(
            _env_file=None,
            DASHSCOPE_API_KEY=marker,
            QWEN_AUDIO_WSS_URL=f"wss://127.0.0.1:{port}/api-ws/v1/realtime?model={{model}}",
        )
        adapter = QwenAudioLiveAdapter(config, max_frames=4, ssl_context=tls[1])
        try:
            async with asyncio.timeout(5):
                yield adapter, connections, config
        finally:
            await adapter.close()


async def test_realtime_dialect_uplink_downlink_reply_cancel_and_voice_guard(
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
) -> None:
    async def blocked(request: str) -> str:
        await asyncio.Event().wait()
        return request

    async with loopback_realtime(tls) as (adapter, connections, _):
        assert adapter.wire_dialect == "realtime"
        router = ThreeWayMixedRouter(
            narrow_tools={},
            ptc_runner=blocked,
            spawn_task=blocked,
            authorize=lambda name, request: True,
        )
        brain = DualDecoupledOrchestrator(
            adapter, router, StopSignal(), coalesce_ms=5, silence_ms=15
        )
        seen_events: list[VoiceEvent] = []
        original_cb = brain.on_voice_event

        def spy(event: VoiceEvent) -> None:
            seen_events.append(event)
            original_cb(event)

        adapter.set_event_callback(spy)
        try:
            await adapter.connect()
            socket = await connections.get()

            # 1) Uplink uses input_audio_buffer.append
            pcm_up = bytes([5, 0]) * 320
            await adapter.push_uplink_pcm(pcm_up, 16000)
            up_msg = json.loads(await socket.recv())
            assert up_msg["type"] == "input_audio_buffer.append"
            assert base64.b64decode(up_msg["audio"], validate=True) == pcm_up

            # 2) Spoken reply uses conversation.item.create + response.create,
            #    receives response.audio.delta, and barge-in sends response.cancel
            reply_task = asyncio.create_task(adapter.enqueue_spoken_reply("任务进展播报"))
            create_msg = json.loads(await socket.recv())
            assert create_msg["type"] == "conversation.item.create"
            assert create_msg["item"]["content"] == [
                {"type": "input_text", "text": "任务进展播报"}
            ]
            resp_create = json.loads(await socket.recv())
            assert resp_create["type"] == "response.create"

            pcm_down = bytes([7, 0]) * 480
            await socket.send(
                json.dumps(
                    {
                        "type": "response.audio.delta",
                        "delta": base64.b64encode(pcm_down).decode("ascii"),
                    }
                )
            )
            frame = decode_audio_frame(await adapter.next_playback_frame())
            assert frame.frame_type is AudioFrameType.DOWNLINK_PCM
            assert frame.sample_rate_hz == 24000 and frame.payload == pcm_down

            # Trigger barge-in -> immediate FLUSH_PLAYBACK + wire response.cancel
            adapter.interrupt_playback()
            assert (
                decode_audio_frame(await adapter.next_playback_frame()).frame_type
                is AudioFrameType.FLUSH_PLAYBACK
            )
            cancel_msg = json.loads(await socket.recv())
            assert cancel_msg["type"] == "response.cancel"
            await socket.send(
                json.dumps({"type": "response.done", "response": {"status": "cancelled"}})
            )
            with pytest.raises(asyncio.CancelledError):
                await reply_task

            # 3) Input transcription completed preserves speech duration_ms for VoiceCancelGuard
            bg_task = brain.dispatch("ptc", "desktop")
            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_started", "audio_start_ms": 100})
            )
            await socket.send(
                json.dumps({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 500})
            )
            await socket.send(
                json.dumps(
                    {
                        "type": "conversation.item.input_audio_transcription.delta",
                        "text": "",
                        "stash": "停",
                    }
                )
            )
            await socket.send(
                json.dumps(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "transcript": "停一下",
                    }
                )
            )
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(bg_task, 0.5)
            finals = [e for e in seen_events if e.kind == "final_transcript"]
            assert finals and finals[-1].text == "停一下" and finals[-1].duration_ms == 400.0
        finally:
            await brain.close()
