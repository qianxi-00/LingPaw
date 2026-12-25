"""Wave 3B E2E tests for Brain /v2/control, /v2/audio, SixClocks v3 telemetry, and v3 config."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
import websockets
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from lingpaw.config import REPO_ROOT, LingPawSettings
from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime
from lingpaw.logging_redaction import REDACTED, configure_logging
from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.models import MatchPhase, StateSnapshot, TargetSignature, VerifyStatus
from lingpaw.safety.touch_guard import MockEmulatorDriver
from lingpaw.server import protocol as v1
from lingpaw.server import protocol_v2 as v2
from lingpaw.server.audio_ws import (
    WS_CLOSE_POLICY_VIOLATION,
    WS_CLOSE_UNSUPPORTED_DATA,
    AudioUplinkFrame,
)
from lingpaw.server.six_clocks import SixClocksEntry, SixClocksLogger
from lingpaw.server.ws_server import (
    WS_CLOSE_AUTH_FAILED,
    WS_CLOSE_FORBIDDEN_ORIGIN,
    BrainApp,
    create_brain_app,
)

TEST_OWNER_TOKEN = "f0e1d2c3b4a5968778695a4b3c2d1e0ff0e1d2c3b4a5968778695a4b3c2d1e0f"


def _fixed_cursor() -> tuple[int, int]:
    return (640, 360)


def _make_snapshot(
    frame_id: int,
    state_revision: int,
    *,
    phase: MatchPhase = MatchPhase.IDLE,
) -> StateSnapshot:
    sig = TargetSignature(label="target_0", slot_index=0, expected_cost=1)
    return StateSnapshot(
        frame_id=frame_id,
        state_revision=state_revision,
        phase=phase,
        captured_at_monotonic=time.monotonic(),
        target_signatures={sig.label: sig},
    )


def _make_runtime() -> BrainRuntime:
    return BrainRuntime(
        driver=MockEmulatorDriver(),
        snapshot_producer=_make_snapshot,
        cursor_pos_getter=_fixed_cursor,
        takeover_mode="manual",
    )


def _find_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _run_uvicorn(app: BrainApp) -> AsyncIterator[int]:
    port = _find_free_loopback_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        ws="websockets-sansio",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    deadline = time.monotonic() + 5.0
    while not server.started:
        if task.done():
            await task
            raise RuntimeError("Uvicorn server exited prematurely")
        if time.monotonic() > deadline:
            raise TimeoutError("Timed out waiting for Uvicorn server to start")
        await asyncio.sleep(0.01)

    try:
        yield port
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


def test_v2_control_handshake_rejects_bad_hmac_non_hello_and_non_loopback() -> None:
    """/v2/control enforces strict loopback (4403) and mutual HMAC-SHA256 (4401)."""
    app = create_brain_app(_make_runtime(), TEST_OWNER_TOKEN)
    client = TestClient(app)

    # Bad HMAC -> error payload + 4401
    bad_hello = v2.build_hello("wrong-owner-token", seq=0)
    with client.websocket_connect("/v2/control") as ws:
        ws.send_text(json.dumps(bad_hello))
        err = v2.validate_message(json.loads(ws.receive_text()), channel="/v2/control")
        assert err["type"] == "error"
        assert err["payload"]["code"] == "auth_failed"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_AUTH_FAILED

    # Non-hello first message -> auth_required + 4401
    with client.websocket_connect("/v2/control") as ws:
        ws.send_text(json.dumps(v2.build_heartbeat(seq=0, client_ts_ms=v1.now_ts_ms())))
        err = v2.validate_message(json.loads(ws.receive_text()), channel="/v2/control")
        assert err["type"] == "error"
        assert err["payload"]["code"] == "auth_required"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_AUTH_FAILED

    # Non-loopback host -> forbidden_host + 4403
    remote_client = TestClient(app, client=("192.168.1.99", 54321))
    with remote_client.websocket_connect("/v2/control") as ws:
        err = v2.validate_message(json.loads(ws.receive_text()), channel="/v2/control")
        assert err["type"] == "error"
        assert err["payload"]["code"] == "forbidden_host"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_FORBIDDEN_ORIGIN


@pytest.mark.asyncio
async def test_v2_control_full_command_surface_confirm_voice_rejection_and_broadcasts(
    tmp_path: Path,
) -> None:
    """/v2/control handles levels, cartridges, grants, UI-only confirm, and all broadcasts."""
    runtime = _make_runtime()
    core_runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=2.5)
    received_text_commands: list[str] = []
    voice_toggles: list[bool] = []
    resumed_notes: list[str] = []

    app = create_brain_app(
        runtime,
        TEST_OWNER_TOKEN,
        core_runtime=core_runtime,
        on_user_text_command=received_text_commands.append,
        on_voice_control=voice_toggles.append,
        on_resume=resumed_notes.append,
    )

    await runtime.start()
    await core_runtime.start()
    try:
        async with (
            _run_uvicorn(app) as port,
            websockets.connect(f"ws://127.0.0.1:{port}/v2/control") as ws,
        ):
            # 1. Mutual HMAC handshake + hello_ack verification
            hello = v2.build_hello(TEST_OWNER_TOKEN, seq=0, client_nonce="v2_stage_nonce_0001")
            await ws.send(json.dumps(hello))

            ack = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert ack["type"] == "hello_ack"
            assert ack["payload"]["heartbeat_timeout_ms"] == 2500
            assert v2.verify_hello_ack_hmac(
                TEST_OWNER_TOKEN,
                hello["payload"]["client_nonce"],
                ack["payload"]["server_nonce"],
                ack["payload"]["audio_session_token"],
                ack["ts_ms"],
                ack["payload"]["hmac_sha256"],
            )

            init_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert init_state["type"] == "state_update"
            assert init_state["payload"]["embodiment_level"] == "L0"
            assert init_state["payload"]["grant_active"] is False

            # 2. Heartbeat -> heartbeat_ack
            await ws.send(json.dumps(v2.build_heartbeat(seq=1, client_ts_ms=v1.now_ts_ms())))
            hb_ack = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert hb_ack["type"] == "heartbeat_ack"
            assert hb_ack["payload"]["grant_active"] is False

            # 3. set_embodiment_level -> state_update
            await ws.send(json.dumps(v2.build_set_embodiment_level(seq=2, level="L2")))
            lvl_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert lvl_state["type"] == "state_update"
            assert lvl_state["payload"]["embodiment_level"] == "L2"

            # 4. switch_cartridge -> state_update
            await ws.send(
                json.dumps(v2.build_switch_cartridge(seq=3, cartridge_id="windows_desktop"))
            )
            cart_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert cart_state["type"] == "state_update"
            assert cart_state["payload"]["cartridge_id"] == "windows_desktop"

            # 5. grant_task_scope (window_allowlist & workspace_scoped)
            await ws.send(
                json.dumps(
                    v2.build_grant_task_scope(
                        seq=4,
                        policy="window_allowlist",
                        label="calc_task",
                        allowed_windows=("Calculator",),
                    )
                )
            )
            grant_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert grant_state["type"] == "state_update"
            assert grant_state["payload"]["grant_active"] is True
            assert grant_state["payload"]["grant_id"] is not None
            assert core_runtime.grant_manager.is_window_allowed("Calculator")

            workspace = tmp_path / "repo"
            workspace.mkdir()
            await ws.send(
                json.dumps(
                    v2.build_grant_task_scope(
                        seq=5,
                        policy="workspace_scoped",
                        label="code_task",
                        workspace_path=str(workspace),
                    )
                )
            )
            ws_grant_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert ws_grant_state["payload"]["grant_active"] is True
            assert core_runtime.grant_manager.is_workspace_path_allowed(workspace / "a.py")

            # 6. confirm_request -> reject "voice" with protocol error -> approve via "ui_click"
            confirm_queue: asyncio.Queue[Any] = asyncio.Queue()
            confirm_waiter = asyncio.create_task(
                core_runtime.confirm_gate.request_and_wait(
                    cartridge_id="windows_desktop",
                    action_summary="Click Send button",
                    risk_reason="Irreversible message send",
                    roi_norm_box=(400, 700, 600, 780),
                    on_request=confirm_queue.put_nowait,
                    timeout_s=5.0,
                )
            )
            confirm_req = await asyncio.wait_for(confirm_queue.get(), timeout=1.0)
            assert await app.broadcast_confirm_request(confirm_req) == 1
            pushed_confirm = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert pushed_confirm["type"] == "confirm_request"
            assert pushed_confirm["payload"]["confirm_id"] == confirm_req.confirm_id

            # Attempt forbidden "voice" confirmation -> MUST be rejected with error payload!
            voice_confirm_payload = {
                "version": "2.0",
                "type": "confirm_decision",
                "seq": 6,
                "ts_ms": v1.now_ts_ms(),
                "payload": {
                    "confirm_id": confirm_req.confirm_id,
                    "approved": True,
                    "source": "voice",
                },
            }
            await ws.send(json.dumps(voice_confirm_payload))
            voice_err = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert voice_err["type"] == "error"
            assert voice_err["payload"]["code"] == "invalid_confirm_source"
            assert "voice" in voice_err["payload"]["message"].lower()
            assert not confirm_waiter.done()

            # Now approve legitimately via ui_click -> resolves ConfirmGate to "approved"
            await ws.send(
                json.dumps(
                    v2.build_confirm_decision(
                        seq=7,
                        confirm_id=confirm_req.confirm_id,
                        approved=True,
                        source="ui_click",
                    )
                )
            )
            confirm_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert confirm_state["type"] == "state_update"
            assert await asyncio.wait_for(confirm_waiter, timeout=1.0) == "approved"

            # Replaying the same confirm_id must return error (single-use atomic consumption)
            await ws.send(
                json.dumps(
                    v2.build_confirm_decision(
                        seq=8,
                        confirm_id=confirm_req.confirm_id,
                        approved=True,
                        source="physical_key",
                    )
                )
            )
            replay_err = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert replay_err["type"] == "error"
            assert replay_err["payload"]["code"] == "confirm_already_consumed"

            # 7. user_text_command & voice_control
            await ws.send(json.dumps(v2.build_user_text_command(seq=9, text="计算 27 * 13")))
            await ws.send(json.dumps(v2.build_voice_control(seq=10, enabled=True)))
            voice_state_msg = v2.validate_message(
                json.loads(await ws.recv()), channel="/v2/control"
            )
            assert voice_state_msg["type"] == "voice_state"
            assert voice_state_msg["payload"]["state"] == "listening"
            assert received_text_commands == ["计算 27 * 13"]
            assert voice_toggles == [True]

            # 8. Broadcast helpers: overlay_draw/clear, task_progress, safety_alert, action_event
            assert (
                await app.broadcast_overlay_draw(
                    overlay_id="calc_btn",
                    kind="box",
                    roi_norm_box=(100, 120, 300, 220),
                    label="Multiply",
                )
                == 1
            )
            draw_msg = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert draw_msg["type"] == "overlay_draw"
            assert draw_msg["payload"]["overlay_id"] == "calc_btn"

            assert await app.broadcast_overlay_clear(overlay_id="calc_btn") == 1
            clear_msg = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert clear_msg["type"] == "overlay_clear"
            assert clear_msg["payload"]["overlay_id"] == "calc_btn"

            assert (
                await app.broadcast_task_progress(
                    task_id="task-42",
                    status="running",
                    summary="Computing 27 * 13",
                )
                == 1
            )
            prog_msg = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert prog_msg["type"] == "task_progress"
            assert prog_msg["payload"]["status"] == "running"

            assert (
                await app.broadcast_safety_alert(
                    severity="paused_unknown",
                    reason="occluded_window",
                    description="Target window occluded by dialog",
                    requires_manual_reset=False,
                    phase="paused_unknown",
                )
                == 1
            )
            alert_msg = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert alert_msg["type"] == "safety_alert"
            assert alert_msg["payload"]["severity"] == "paused_unknown"

            assert (
                await app.broadcast_action_event(
                    match_id="task-42",
                    action_id="act-1",
                    action_name="uia_invoke_equals",
                    verify_status=VerifyStatus.VERIFIED,
                )
                == 1
            )
            act_msg = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert act_msg["type"] == "action_event"
            assert act_msg["payload"]["task_id"] == "task-42"
            assert act_msg["payload"]["verify_status"] == "verified"

            # 9. resume_from_pause gate
            runtime.on_phase_observed(MatchPhase.PAUSED_UNKNOWN)
            await ws.send(json.dumps(v2.build_resume_from_pause(seq=11, note="dialog_cleared")))
            resumed_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert resumed_state["type"] == "state_update"
            assert resumed_notes == ["dialog_cleared"]
    finally:
        await core_runtime.stop()
        await runtime.stop()

@pytest.mark.asyncio
async def test_v2_audio_auth_binary_roundtrip_and_emergency_stop_flush_and_token_invalidation(
) -> None:
    """/v2/audio validates loopback+token+HMAC, streams 16k/24k PCM, and flushes on stop."""
    runtime = _make_runtime()
    uplink_frames: list[AudioUplinkFrame] = []
    app = create_brain_app(
        runtime,
        TEST_OWNER_TOKEN,
        on_uplink_pcm=uplink_frames.append,
    )

    # Non-loopback host on /v2/audio closes 4403 with ZERO JSON text frames
    remote_client = TestClient(app, client=("10.0.0.8", 44444))
    with remote_client.websocket_connect("/v2/audio") as ws:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_FORBIDDEN_ORIGIN

    # Unmatched audio_session_token closes 4401 with ZERO JSON text frames
    client = TestClient(app)
    bogus_token = "A" * 43
    with client.websocket_connect("/v2/audio") as ws:
        bogus_hello = v2.build_audio_hello(
            TEST_OWNER_TOKEN, seq=0, audio_session_token=bogus_token
        )
        ws.send_text(json.dumps(bogus_hello))
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_AUTH_FAILED

    # Binary first frame on /v2/audio closes 4401 with ZERO JSON text frames
    with client.websocket_connect("/v2/audio") as ws:
        ws.send_bytes(v2.pack_audio_header(v2.UPLINK_PCM, 0) + b"\x00\x00")
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_AUTH_FAILED

    await runtime.start()
    try:
        async with _run_uvicorn(app) as port:
            ctl_url = f"ws://127.0.0.1:{port}/v2/control"
            aud_url = f"ws://127.0.0.1:{port}/v2/audio"

            async with websockets.connect(ctl_url) as ctl_ws:
                await ctl_ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
                ack = v2.validate_message(json.loads(await ctl_ws.recv()), channel="/v2/control")
                _ = await ctl_ws.recv()  # initial state_update
                audio_token: str = ack["payload"]["audio_session_token"]

                # Bad HMAC with valid token -> immediate close 4401, zero JSON text frames
                async with websockets.connect(aud_url) as bad_aud:
                    bad_audio_hello = v2.build_audio_hello(
                        "wrong-secret-token", seq=0, audio_session_token=audio_token
                    )
                    await bad_aud.send(json.dumps(bad_audio_hello))
                    with pytest.raises(websockets.exceptions.ConnectionClosedError) as close_exc:
                        await bad_aud.recv()
                    assert close_exc.value.rcvd is not None
                    assert close_exc.value.rcvd.code == WS_CLOSE_AUTH_FAILED

                # Valid audio_hello -> 16 kHz uplink + 24 kHz downlink + FLUSH_PLAYBACK on stop
                async with websockets.connect(aud_url) as aud_ws:
                    await aud_ws.send(
                        json.dumps(
                            v2.build_audio_hello(
                                TEST_OWNER_TOKEN,
                                seq=0,
                                audio_session_token=audio_token,
                            )
                        )
                    )
                    # Send 16 kHz mono PCM16 uplink frame
                    uplink_pcm = bytes(range(64)) * 10  # 640 bytes (20ms @ 16kHz PCM16)
                    await aud_ws.send(v2.pack_audio_header(v2.UPLINK_PCM, 7) + uplink_pcm)

                    deadline = time.monotonic() + 1.0
                    while not uplink_frames and time.monotonic() < deadline:
                        await asyncio.sleep(0.005)
                    assert len(uplink_frames) == 1
                    assert uplink_frames[0].seq == 7
                    assert uplink_frames[0].sample_rate_hz == 16000
                    assert uplink_frames[0].channels == 1
                    assert uplink_frames[0].pcm_bytes == uplink_pcm

                    # Send 24 kHz mono PCM16 downlink frame from Brain
                    downlink_pcm = b"\x01\x02" * 480  # 960 bytes (20ms @ 24kHz PCM16)
                    assert await app.send_audio_downlink(downlink_pcm) == 1
                    raw_downlink = await asyncio.wait_for(aud_ws.recv(), timeout=1.0)
                    assert isinstance(raw_downlink, bytes)
                    dl_header = v2.unpack_audio_header(raw_downlink)
                    assert dl_header.frame_type == v2.DOWNLINK_PCM
                    assert dl_header.sample_rate_hz == 24000
                    assert dl_header.channels == 1
                    assert raw_downlink[v2.AUDIO_HEADER.size :] == downlink_pcm

                    # Trigger emergency_stop on /v2/control -> emits 0x03 FLUSH_PLAYBACK on audio
                    await ctl_ws.send(
                        json.dumps(v2.build_emergency_stop(seq=1, reason="user_panic"))
                    )
                    stopped_state = v2.validate_message(
                        json.loads(await asyncio.wait_for(ctl_ws.recv(), timeout=1.0)),
                        channel="/v2/control",
                    )
                    assert stopped_state["payload"]["is_stopped"] is True
                    assert stopped_state["payload"]["last_stop_reason"] == "user_panic"

                    flush_frame = await asyncio.wait_for(aud_ws.recv(), timeout=1.0)
                    assert isinstance(flush_frame, bytes)
                    assert len(flush_frame) == v2.AUDIO_HEADER.size
                    flush_header = v2.unpack_audio_header(flush_frame)
                    assert flush_header.frame_type == v2.FLUSH_PLAYBACK
                    assert flush_header.sample_rate_hz == 0
                    assert flush_header.channels == 0

            # Token minted on a new control session is invalidated immediately on emergency_stop
            async with websockets.connect(ctl_url) as ctl_ws2:
                await ctl_ws2.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
                ack2 = v2.validate_message(json.loads(await ctl_ws2.recv()), channel="/v2/control")
                _ = await ctl_ws2.recv()
                unspent_token: str = ack2["payload"]["audio_session_token"]

                await ctl_ws2.send(
                    json.dumps(v2.build_emergency_stop(seq=1, reason="revoke_unspent_token"))
                )
                _ = await ctl_ws2.recv()

                async with websockets.connect(aud_url) as late_aud:
                    await late_aud.send(
                        json.dumps(
                            v2.build_audio_hello(
                                TEST_OWNER_TOKEN,
                                seq=0,
                                audio_session_token=unspent_token,
                            )
                        )
                    )
                    with pytest.raises(websockets.exceptions.ConnectionClosedError) as close_exc:
                        await late_aud.recv()
                    assert close_exc.value.rcvd is not None
                    assert close_exc.value.rcvd.code == WS_CLOSE_AUTH_FAILED
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_v2_control_disconnect_triggers_emergency_stop_and_closes_paired_audio() -> None:
    """Unexpected /v2/control disconnect immediately triggers ws_disconnected & closes /v2/audio."""
    runtime = _make_runtime()
    core_runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=2.5)
    app = create_brain_app(runtime, TEST_OWNER_TOKEN, core_runtime=core_runtime)

    await runtime.start()
    await core_runtime.start()
    try:
        async with _run_uvicorn(app) as port:
            ctl_url = f"ws://127.0.0.1:{port}/v2/control"
            aud_url = f"ws://127.0.0.1:{port}/v2/audio"

            ctl_ws = await websockets.connect(ctl_url)
            await ctl_ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
            ack = v2.validate_message(json.loads(await ctl_ws.recv()), channel="/v2/control")
            _ = await ctl_ws.recv()
            audio_token: str = ack["payload"]["audio_session_token"]

            await ctl_ws.send(
                json.dumps(
                    v2.build_grant_task_scope(
                        seq=1,
                        policy="window_allowlist",
                        label="disconnect_test",
                        allowed_windows=("Notepad",),
                    )
                )
            )
            granted = v2.validate_message(json.loads(await ctl_ws.recv()), channel="/v2/control")
            assert granted["payload"]["grant_active"] is True

            aud_ws = await websockets.connect(aud_url)
            try:
                await aud_ws.send(
                    json.dumps(
                        v2.build_audio_hello(
                            TEST_OWNER_TOKEN,
                            seq=0,
                            audio_session_token=audio_token,
                        )
                    )
                )
                # Confirm audio socket is bound before disconnecting control
                deadline = time.monotonic() + 1.0
                while app.audio_hub.active_session_count == 0 and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
                assert app.audio_hub.active_session_count == 1

                # Abruptly drop /v2/control
                await ctl_ws.close()

                # Paired /v2/audio socket MUST be closed automatically
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    await asyncio.wait_for(aud_ws.recv(), timeout=1.0)
            finally:
                with contextlib.suppress(Exception):
                    await aud_ws.close()

            assert core_runtime.stop_signal.is_stopped is True
            assert core_runtime.stop_signal.last_reason == "ws_disconnected"
            assert core_runtime.grant_manager.current_grant() is None
            assert runtime.stop_signal.is_stopped is True
            assert runtime.stop_signal.last_reason == "ws_disconnected"
            assert app.audio_hub.active_session_count == 0
    finally:
        await core_runtime.stop()
        await runtime.stop()

@pytest.mark.asyncio
async def test_high_throughput_audio_flood_zero_hol_blocking_on_control_emergency_stop() -> None:
    """Streaming 100 rapid binary PCM frames on /v2/audio never delays /v2/control stop."""
    runtime = _make_runtime()
    received_count = 0

    def _on_uplink(_frame: AudioUplinkFrame) -> None:
        nonlocal received_count
        received_count += 1

    app = create_brain_app(runtime, TEST_OWNER_TOKEN, on_uplink_pcm=_on_uplink)
    await runtime.start()
    try:
        async with _run_uvicorn(app) as port:
            ctl_url = f"ws://127.0.0.1:{port}/v2/control"
            aud_url = f"ws://127.0.0.1:{port}/v2/audio"

            async with websockets.connect(ctl_url) as ctl_ws:
                await ctl_ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
                ack = v2.validate_message(json.loads(await ctl_ws.recv()), channel="/v2/control")
                _ = await ctl_ws.recv()
                audio_token: str = ack["payload"]["audio_session_token"]

                await ctl_ws.send(
                    json.dumps(
                        v2.build_grant_task_scope(
                            seq=1,
                            policy="window_allowlist",
                            label="flood_isolation",
                            allowed_windows=("Calculator",),
                        )
                    )
                )
                _ = await ctl_ws.recv()

                async with websockets.connect(aud_url) as aud_ws:
                    await aud_ws.send(
                        json.dumps(
                            v2.build_audio_hello(
                                TEST_OWNER_TOKEN,
                                seq=0,
                                audio_session_token=audio_token,
                            )
                        )
                    )
                    # Wait until audio session is bound on server
                    deadline = time.monotonic() + 1.0
                    while app.audio_hub.active_session_count == 0 and time.monotonic() < deadline:
                        await asyncio.sleep(0.002)
                    assert app.audio_hub.active_session_count == 1

                    pcm_chunk = b"\x11\x22" * 320  # 640 bytes @ 16 kHz mono PCM16
                    flood_started = asyncio.Event()

                    async def _flood_audio() -> None:
                        for seq in range(100):
                            frame = v2.pack_audio_header(v2.UPLINK_PCM, seq) + pcm_chunk
                            await aud_ws.send(frame)
                            if seq == 10:
                                flood_started.set()

                    flood_task = asyncio.create_task(_flood_audio())
                    await asyncio.wait_for(flood_started.wait(), timeout=1.0)

                    t0 = time.perf_counter()
                    await ctl_ws.send(
                        json.dumps(
                            v2.build_emergency_stop(seq=2, reason="urgent_audio_flood_stop")
                        )
                    )
                    stopped_msg = v2.validate_message(
                        json.loads(await asyncio.wait_for(ctl_ws.recv(), timeout=1.0)),
                        channel="/v2/control",
                    )
                    stop_latency_ms = (time.perf_counter() - t0) * 1000.0

                    await asyncio.wait_for(flood_task, timeout=2.0)

                    assert stopped_msg["type"] == "state_update"
                    assert stopped_msg["payload"]["is_stopped"] is True
                    assert stopped_msg["payload"]["last_stop_reason"] == "urgent_audio_flood_stop"
                    assert stop_latency_ms < 50.0, (
                        f"emergency_stop delayed under audio flood: {stop_latency_ms:.2f}ms"
                    )

                    # Audio channel must immediately receive 0x03 FLUSH_PLAYBACK
                    flush_raw = await asyncio.wait_for(aud_ws.recv(), timeout=1.0)
                    assert isinstance(flush_raw, bytes)
                    flush_hdr = v2.unpack_audio_header(flush_raw)
                    assert flush_hdr.frame_type == v2.FLUSH_PLAYBACK

                    # Wait briefly for remaining queued uplink frames to finish draining cleanly
                    drain_deadline = time.monotonic() + 1.0
                    while received_count < 100 and time.monotonic() < drain_deadline:
                        await asyncio.sleep(0.005)
                    assert received_count == 100
    finally:
        await runtime.stop()


def test_v3_config_defaults_env_example_and_dashscope_secret_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New v3 settings have safe defaults, coerce blanks, and redact DASHSCOPE_API_KEY."""
    for var in (
        "DASHSCOPE_API_KEY",
        "DASHSCOPE_WORKSPACE_ID",
        "QWEN_AUDIO_WSS_URL",
        "QWEN_AUDIO_MODEL",
        "VOICE_ENABLED",
        "ACP_DEFAULT_AGENT",
        "DESKTOP_DEFAULT_TAKEOVER_MODE",
    ):
        monkeypatch.delenv(var, raising=False)

    defaults = LingPawSettings(_env_file=None)
    assert defaults.dashscope_api_key is None
    assert defaults.dashscope_workspace_id is None
    assert defaults.qwen_audio_wss_url is None
    assert defaults.qwen_audio_model == "qwen-audio-3.1-realtime-flash"
    assert defaults.voice_enabled is False
    assert defaults.acp_default_agent == "codex"
    assert defaults.desktop_default_takeover_mode == "manual"

    dash_secret = "ds-live-ultra-secret-dashscope-987654"
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                f"DASHSCOPE_API_KEY={dash_secret}",
                "DASHSCOPE_WORKSPACE_ID=ws-prod-01",
                "QWEN_AUDIO_WSS_URL=   ",
                "VOICE_ENABLED=true",
                "DESKTOP_DEFAULT_TAKEOVER_MODE=strict",
            ]
        ),
        encoding="utf-8",
    )
    loaded = LingPawSettings(_env_file=env_file)
    assert loaded.dashscope_api_key is not None
    assert dash_secret not in repr(loaded.dashscope_api_key)
    assert dash_secret not in str(loaded)
    assert loaded.dashscope_workspace_id == "ws-prod-01"
    assert loaded.qwen_audio_wss_url is None
    assert loaded.voice_enabled is True
    assert loaded.desktop_default_takeover_mode == "strict"
    assert dash_secret in loaded.secret_values()
    assert dash_secret in loaded.all_secrets()

    # Global logging redactor scrubs DASHSCOPE_API_KEY
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_filters = list(root.filters)
    old_level = root.level
    try:
        root.handlers = [handler]
        root.filters = []
        configure_logging(loaded)
        logging.getLogger("lingpaw.test.v3").info("dashscope leaked=%s", dash_secret)
        output = stream.getvalue()
        assert dash_secret not in output
        assert REDACTED in output
    finally:
        root.handlers = old_handlers
        root.filters = old_filters
        root.setLevel(old_level)

    # .env.example documents every new v3 and v4 variable
    example_text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for env_key in (
        "DASHSCOPE_API_KEY",
        "DASHSCOPE_WORKSPACE_ID",
        "QWEN_AUDIO_WSS_URL",
        "QWEN_AUDIO_MODEL",
        "VOICE_ENABLED",
        "ACP_DEFAULT_AGENT",
        "DESKTOP_DEFAULT_TAKEOVER_MODE",
        "AGENT_MODEL",
        "AGENT_REASONING_EFFORT",
        "AGENT_MAX_TOKENS",
        "AGENT_LLM_TIMEOUT_S",
        "AGENT_INNER_LOOP_BUDGET_S",
        "AGENT_VISUAL_HISTORY_FRAMES",
        "LINGPAW_MEMORY_DIR",
        "SEARCH_MCP_COMMAND",
        "ANY_SEARCH_BASE_URL",
        "ANY_SEARCH_API_KEY",
        "ESCAPE_HOTKEY",
    ):
        assert env_key in example_text


def test_six_clocks_v3_telemetry_logging_and_secret_redaction(tmp_path: Path) -> None:
    """SixClocksLogger logs redacted v3 telemetry while keeping v1 SixClocksEntry intact."""
    dash_secret = "ds-secret-key-for-six-clocks-42"
    owner_secret = "owner-secret-token-for-six-clocks-99"
    six_clocks = SixClocksLogger(
        runs_dir=tmp_path / "runs",
        secrets=[dash_secret, owner_secret],
    )

    # 1. Dedicated v3 telemetry event with all optional fields + attempted secret leaks
    v3_path = six_clocks.log_v3_event(
        "desktop_session_01",
        task_id="task-calc-1",
        cartridge_id="windows_desktop",
        ptc_script_hash="sha256:abcdef0123456789",
        ast_steps=14,
        uia_hit=True,
        pointer_fallback=False,
        confirm_wait_ms=412.5,
        voice_barge_in_ms=22.4,
        metadata={
            "note": f"DASHSCOPE_API_KEY={dash_secret} owner={owner_secret}",
            "auth": "Bearer live_bearer_should_redact",
        },
    )
    raw_v3 = v3_path.read_text(encoding="utf-8").strip()
    assert dash_secret not in raw_v3
    assert owner_secret not in raw_v3
    assert "live_bearer_should_redact" not in raw_v3
    parsed_v3 = json.loads(raw_v3)
    assert parsed_v3["schema_version"] == "3.0"
    assert parsed_v3["ptc_script_hash"] == "sha256:abcdef0123456789"
    assert parsed_v3["ast_steps"] == 14
    assert parsed_v3["uia_hit"] is True
    assert parsed_v3["pointer_fallback"] is False
    assert parsed_v3["confirm_wait_ms"] == 412.5
    assert parsed_v3["voice_barge_in_ms"] == 22.4
    assert REDACTED in parsed_v3["metadata"]["note"]

    # 2. Existing SixClocksEntry remains backward-compatible & supports optional v3 fields
    legacy_entry = SixClocksEntry(
        match_id="legacy_match_1",
        round_id="2-1",
        frame_id=1,
        state_revision=1,
        decision_id="dec-1",
        action_id="act-1",
        action_name="buy_shop_slot_0",
        session_counter=1,
        verify_status=VerifyStatus.VERIFIED,
    )
    assert "ptc_script_hash" not in legacy_entry.to_dict()
    enriched_entry = SixClocksEntry(
        match_id="legacy_match_1",
        round_id="2-1",
        frame_id=2,
        state_revision=2,
        decision_id="dec-2",
        action_id="act-2",
        action_name="uia_invoke",
        session_counter=1,
        verify_status=VerifyStatus.VERIFIED,
        ptc_script_hash="sha256:1234",
        ast_steps=5,
        uia_hit=True,
    )
    out = six_clocks.append(enriched_entry)
    parsed_enriched = json.loads(out.read_text(encoding="utf-8").splitlines()[-1])
    assert parsed_enriched["ptc_script_hash"] == "sha256:1234"
    assert parsed_enriched["ast_steps"] == 5
    assert parsed_enriched["uia_hit"] is True


def test_v1_session_and_health_remain_100pct_backward_compatible() -> None:
    """Mounting /v2/control and /v2/audio leaves /health and /v1/session completely intact."""
    app = create_brain_app(_make_runtime(), TEST_OWNER_TOKEN)
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    hello = v1.build_hello(TEST_OWNER_TOKEN, seq=0, client_nonce="v1_compat_nonce_0001")
    with client.websocket_connect("/v1/session") as ws:
        ws.send_text(json.dumps(hello))
        ack = v1.validate_message(json.loads(ws.receive_text()))
        assert ack["type"] == "hello_ack"
        state = v1.validate_message(json.loads(ws.receive_text()))
        assert state["type"] == "state_update"
        assert state["payload"]["grant_active"] is False

        ws.send_text(
            json.dumps(
                {
                    "version": "1.0",
                    "type": "grant_single_match",
                    "seq": 1,
                    "ts_ms": v1.now_ts_ms(),
                    "payload": {"match_label": "v1_regression_match"},
                }
            )
        )
        granted = v1.validate_message(json.loads(ws.receive_text()))
        assert granted["type"] == "state_update"
        assert granted["payload"]["grant_active"] is True

        ws.send_text(
            json.dumps(
                {
                    "version": "1.0",
                    "type": "emergency_stop",
                    "seq": 2,
                    "ts_ms": v1.now_ts_ms(),
                    "payload": {"reason": "v1_stop_check"},
                }
            )
        )
        stopped = v1.validate_message(json.loads(ws.receive_text()))
        assert stopped["type"] == "state_update"
        assert stopped["payload"]["is_stopped"] is True
        assert stopped["payload"]["last_stop_reason"] == "v1_stop_check"


@pytest.mark.asyncio
async def test_emergency_stop_then_reauthorize_reports_authorized_phase() -> None:
    """Defect 1 regression: emergency_stop -> grant_task_scope reports phase='authorized'."""
    for use_core in (False, True):
        runtime = _make_runtime()
        core_runtime = (
            CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=2.5)
            if use_core
            else None
        )
        app = create_brain_app(runtime, TEST_OWNER_TOKEN, core_runtime=core_runtime)
        await runtime.start()
        if core_runtime is not None:
            await core_runtime.start()
        try:
            async with (
                _run_uvicorn(app) as port,
                websockets.connect(f"ws://127.0.0.1:{port}/v2/control") as ws,
            ):
                await ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
                _ = await ws.recv()  # hello_ack
                _ = await ws.recv()  # initial state_update

                await ws.send(json.dumps(v2.build_emergency_stop(seq=1, reason="stop_first")))
                stopped = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
                assert stopped["payload"]["phase"] == "stopped"
                assert stopped["payload"]["is_stopped"] is True
                assert stopped["payload"]["grant_active"] is False

                await ws.send(
                    json.dumps(
                        v2.build_grant_task_scope(
                            seq=2,
                            policy="window_allowlist",
                            label="reauth_task",
                            allowed_windows=("Calculator",),
                        )
                    )
                )
                reauth = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
                assert reauth["payload"]["phase"] == "authorized"
                assert reauth["payload"]["is_stopped"] is False
                assert reauth["payload"]["grant_active"] is True

                await ws.send(json.dumps(v2.build_heartbeat(seq=3, client_ts_ms=v1.now_ts_ms())))
                hb = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
                assert hb["type"] == "heartbeat_ack"
                assert hb["payload"]["phase"] == "authorized"
                assert hb["payload"]["grant_active"] is True
        finally:
            if core_runtime is not None:
                await core_runtime.stop()
            await runtime.stop()


@pytest.mark.asyncio
async def test_v2_audio_post_auth_violations_close_strictly_without_json_and_notify_control(
) -> None:
    """Defect 2 & Polish 7: /v2/audio closes 1003/1008 (0 JSON frames), prunes expired tickets."""
    runtime = _make_runtime()
    app = create_brain_app(runtime, TEST_OWNER_TOKEN)

    # Polish 7: Expired audio ticket is pruned on TTL check failure
    expired_token = app.audio_hub.issue_token(
        "ctl-expired",
        issued_at_mono=time.monotonic() - (v2.AUDIO_TOKEN_TTL_S + 5.0),
    )
    assert app.audio_hub.pending_token_count == 1
    client = TestClient(app)
    with client.websocket_connect("/v2/audio") as ws:
        ws.send_text(
            json.dumps(
                v2.build_audio_hello(
                    TEST_OWNER_TOKEN,
                    seq=0,
                    audio_session_token=expired_token,
                )
            )
        )
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_AUTH_FAILED
    assert app.audio_hub.pending_token_count == 0

    await runtime.start()
    try:
        async with _run_uvicorn(app) as port:
            ctl_url = f"ws://127.0.0.1:{port}/v2/control"
            aud_url = f"ws://127.0.0.1:{port}/v2/audio"

            async with websockets.connect(ctl_url) as ctl_ws:
                await ctl_ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
                ack = v2.validate_message(json.loads(await ctl_ws.recv()), channel="/v2/control")
                _ = await ctl_ws.recv()
                tok1: str = ack["payload"]["audio_session_token"]

                # 1. Text frame post-auth on /v2/audio -> close 1003 (0 text on audio), error on ctl
                async with websockets.connect(aud_url) as aud_ws:
                    await aud_ws.send(
                        json.dumps(
                            v2.build_audio_hello(TEST_OWNER_TOKEN, seq=0, audio_session_token=tok1)
                        )
                    )
                    await aud_ws.send("unexpected text frame")
                    with pytest.raises(websockets.exceptions.ConnectionClosedError) as close_exc:
                        await aud_ws.recv()
                    assert close_exc.value.rcvd is not None
                    assert close_exc.value.rcvd.code == WS_CLOSE_UNSUPPORTED_DATA

                ctl_err = v2.validate_message(
                    json.loads(await asyncio.wait_for(ctl_ws.recv(), timeout=1.0)),
                    channel="/v2/control",
                )
                assert ctl_err["type"] == "error"
                assert ctl_err["payload"]["code"] == "binary_frame_required"

            async with websockets.connect(ctl_url) as ctl_ws2:
                await ctl_ws2.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
                ack2 = v2.validate_message(json.loads(await ctl_ws2.recv()), channel="/v2/control")
                _ = await ctl_ws2.recv()
                tok2: str = ack2["payload"]["audio_session_token"]

                # 2. Malformed !BIIH binary frame -> close 1008, error routed to /v2/control
                async with websockets.connect(aud_url) as aud_ws2:
                    await aud_ws2.send(
                        json.dumps(
                            v2.build_audio_hello(TEST_OWNER_TOKEN, seq=0, audio_session_token=tok2)
                        )
                    )
                    await aud_ws2.send(b"\x01\x02\x03")
                    with pytest.raises(websockets.exceptions.ConnectionClosedError) as close_exc2:
                        await aud_ws2.recv()
                    assert close_exc2.value.rcvd is not None
                    assert close_exc2.value.rcvd.code == WS_CLOSE_POLICY_VIOLATION

                ctl_err2 = v2.validate_message(
                    json.loads(await asyncio.wait_for(ctl_ws2.recv(), timeout=1.0)),
                    channel="/v2/control",
                )
                assert ctl_err2["type"] == "error"
                assert ctl_err2["payload"]["code"] == "invalid_audio_frame"

            async with websockets.connect(ctl_url) as ctl_ws3:
                await ctl_ws3.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
                ack3 = v2.validate_message(json.loads(await ctl_ws3.recv()), channel="/v2/control")
                _ = await ctl_ws3.recv()
                tok3: str = ack3["payload"]["audio_session_token"]

                # 3. Client-sent DOWNLINK_PCM -> close 1008, error routed to /v2/control
                async with websockets.connect(aud_url) as aud_ws3:
                    await aud_ws3.send(
                        json.dumps(
                            v2.build_audio_hello(TEST_OWNER_TOKEN, seq=0, audio_session_token=tok3)
                        )
                    )
                    await aud_ws3.send(v2.pack_audio_header(v2.DOWNLINK_PCM, 1) + b"\x00\x00")
                    with pytest.raises(websockets.exceptions.ConnectionClosedError) as close_exc3:
                        await aud_ws3.recv()
                    assert close_exc3.value.rcvd is not None
                    assert close_exc3.value.rcvd.code == WS_CLOSE_POLICY_VIOLATION

                ctl_err3 = v2.validate_message(
                    json.loads(await asyncio.wait_for(ctl_ws3.recv(), timeout=1.0)),
                    channel="/v2/control",
                )
                assert ctl_err3["type"] == "error"
                assert ctl_err3["payload"]["code"] == "unexpected_audio_frame"
    finally:
        await runtime.stop()


def test_v2_control_clamps_oversized_fields_and_handles_binary_frames_safely() -> None:
    """Defect 3 regression: oversized errors/state clamp safely; binary frames are safe."""
    runtime = _make_runtime()
    runtime.stop_signal.trigger_stop("X" * 350)
    app = create_brain_app(runtime, TEST_OWNER_TOKEN)
    client = TestClient(app)

    # 1. Binary frame BEFORE handshake returns v2 error + closes 4401 (no KeyError crash)
    with client.websocket_connect("/v2/control") as ws:
        ws.send_bytes(b"\x01\x02\x03\x04")
        err = v2.validate_message(json.loads(ws.receive_text()), channel="/v2/control")
        assert err["type"] == "error"
        assert err["payload"]["code"] == "invalid_handshake"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_AUTH_FAILED

    # 2. Oversized stop reason clamps to 200 chars in initial state_update; binary post-auth safe
    with client.websocket_connect("/v2/control") as ws:
        ws.send_text(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
        _ = v2.validate_message(json.loads(ws.receive_text()), channel="/v2/control")
        state = v2.validate_message(json.loads(ws.receive_text()), channel="/v2/control")
        assert state["type"] == "state_update"
        assert state["payload"]["last_stop_reason"] == "X" * 200

        # Binary frame AFTER handshake returns error without dropping session
        ws.send_bytes(b"\xde\xad\xbe\xef")
        bin_err = v2.validate_message(json.loads(ws.receive_text()), channel="/v2/control")
        assert bin_err["type"] == "error"
        assert bin_err["payload"]["code"] == "text_frame_required"

        # Oversized grant error message (> 400 chars) clamps cleanly to <= 400 chars
        huge_path = "relative/" + ("a" * 500)
        ws.send_text(
            json.dumps(
                v2.build_grant_task_scope(
                    seq=1,
                    policy="workspace_scoped",
                    label="oversized_err_test",
                    workspace_path=huge_path,
                )
            )
        )
        grant_err = v2.validate_message(json.loads(ws.receive_text()), channel="/v2/control")
        assert grant_err["type"] == "error"
        assert grant_err["payload"]["code"] == "invalid_grant"
        assert 1 <= len(grant_err["payload"]["message"]) <= 400

        # Connection remains healthy after binary & oversized error
        ws.send_text(json.dumps(v2.build_heartbeat(seq=2, client_ts_ms=v1.now_ts_ms())))
        hb = v2.validate_message(json.loads(ws.receive_text()), channel="/v2/control")
        assert hb["type"] == "heartbeat_ack"


@pytest.mark.asyncio
async def test_v2_disconnect_stops_core_even_with_v1_open_and_non_ws_stop_flushes_audio() -> None:
    """Defect 4 regression: v2 disconnect stops CoreSafetyRuntime even with /v1/session open;
    hardware/non-WS StopSignal also emits 0x03 FLUSH_PLAYBACK on active /v2/audio streams."""
    runtime = _make_runtime()
    core_runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=2.5)
    app = create_brain_app(runtime, TEST_OWNER_TOKEN, core_runtime=core_runtime)

    await runtime.start()
    await core_runtime.start()
    try:
        async with _run_uvicorn(app) as port:
            v1_url = f"ws://127.0.0.1:{port}/v1/session"
            ctl_url = f"ws://127.0.0.1:{port}/v2/control"
            aud_url = f"ws://127.0.0.1:{port}/v2/audio"

            # Keep a /v1/session client connected throughout
            async with websockets.connect(v1_url) as v1_ws:
                await v1_ws.send(json.dumps(v1.build_hello(TEST_OWNER_TOKEN, seq=0)))
                _ = await v1_ws.recv()  # v1 hello_ack
                _ = await v1_ws.recv()  # v1 state_update

                # Part A: Non-WS StopSignal (simulated hardware thread) flushes /v2/audio
                async with websockets.connect(ctl_url) as ctl_ws:
                    await ctl_ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
                    ack = v2.validate_message(
                        json.loads(await ctl_ws.recv()), channel="/v2/control"
                    )
                    _ = await ctl_ws.recv()
                    aud_token: str = ack["payload"]["audio_session_token"]

                    await ctl_ws.send(
                        json.dumps(
                            v2.build_grant_task_scope(
                                seq=1,
                                policy="window_allowlist",
                                label="hw_flush_test",
                                allowed_windows=("Calculator",),
                            )
                        )
                    )
                    _ = await ctl_ws.recv()

                    async with websockets.connect(aud_url) as aud_ws:
                        await aud_ws.send(
                            json.dumps(
                                v2.build_audio_hello(
                                    TEST_OWNER_TOKEN,
                                    seq=0,
                                    audio_session_token=aud_token,
                                )
                            )
                        )
                        deadline = time.monotonic() + 1.0
                        while (
                            app.audio_hub.active_session_count == 0
                            and time.monotonic() < deadline
                        ):
                            await asyncio.sleep(0.005)
                        assert app.audio_hub.active_session_count == 1

                        # Trigger hardware StopSignal from a worker thread (not /v2/control)
                        await asyncio.to_thread(
                            core_runtime.trigger_emergency_stop, "hardware_escape_key"
                        )
                        flush_frame = await asyncio.wait_for(aud_ws.recv(), timeout=1.0)
                        assert isinstance(flush_frame, bytes)
                        flush_hdr = v2.unpack_audio_header(flush_frame)
                        assert flush_hdr.frame_type == v2.FLUSH_PLAYBACK

                # Part B: Re-connect /v2/control, grant CoreSafetyRuntime, then drop /v2/control
                # while /v1/session stays open -> CoreSafetyRuntime MUST stop immediately!
                ctl_ws2 = await websockets.connect(ctl_url)
                await ctl_ws2.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
                _ = await ctl_ws2.recv()
                _ = await ctl_ws2.recv()
                await ctl_ws2.send(
                    json.dumps(
                        v2.build_grant_task_scope(
                            seq=1,
                            policy="window_allowlist",
                            label="v1_coexist_disconnect",
                            allowed_windows=("Notepad",),
                        )
                    )
                )
                granted = v2.validate_message(
                    json.loads(await ctl_ws2.recv()), channel="/v2/control"
                )
                assert granted["payload"]["grant_active"] is True
                assert app.hub.active_client_count == 1

                await ctl_ws2.close()
                deadline = time.monotonic() + 1.0
                while not core_runtime.stop_signal.is_stopped and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
                assert core_runtime.stop_signal.is_stopped is True
                assert core_runtime.stop_signal.last_reason == "ws_disconnected"
                assert core_runtime.grant_manager.current_grant() is None
    finally:
        await core_runtime.stop()
        await runtime.stop()


# ---------------------------------------------------------------------------
# v4.2 P0-5: Grant completion, watchdog disarm, single terminal progress
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p05_finish_settles_grant_disarms_watchdog_and_ws_broadcasts_idle() -> None:
    """finish(completed) settles grant without phantom heartbeat_timeout and broadcasts IDLE."""
    import httpx
    import numpy as np

    from lingpaw.core.orchestrator.general_agent import GeneralAgentConfig, UnifiedGeneralAgent
    from lingpaw.core.ptc.models import ToolResult
    from lingpaw.core.runtime.transport import FrameGeometry, TransportFrame
    from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime, create_v3_app

    class _FinishTransport:
        transport_kind = "windows_desktop"

        def bind_target(self, _window_id: int) -> None:
            pass

        def current_target_id(self) -> int:
            return 505

        def capture(self, *, encode_jpeg: bool = False) -> TransportFrame:
            _ = encode_jpeg
            img = np.full((180, 320, 3), 60, dtype=np.uint8)
            return TransportFrame(
                frame_bgr=img,
                geometry=FrameGeometry(
                    hwnd=505,
                    title="DemoApp",
                    class_name="Cls",
                    client_rect=(0, 0, 320, 180),
                    window_rect=(0, 0, 320, 180),
                    pid=42,
                ),
                epoch_id=1,
                epoch_invalidated=False,
                captured_at_mono=time.monotonic(),
            )

        def is_norm_point_occluded(
            self, _nx: int, _ny: int, _rect: tuple[int, int, int, int]
        ) -> bool:
            return False

        def click(self, _nx: int, _ny: int, **_kw: Any) -> ToolResult:
            return ToolResult(ok=True, code="ok")

        def drag(self, *_a: Any, **_kw: Any) -> ToolResult:
            return ToolResult(ok=True, code="ok")

        def hover(self, *_a: Any, **_kw: Any) -> ToolResult:
            return ToolResult(ok=True, code="ok")

        def scroll(self, *_a: Any, **_kw: Any) -> ToolResult:
            return ToolResult(ok=True, code="ok")

        def press_key(self, _key: str) -> ToolResult:
            return ToolResult(ok=True, code="ok")

        def hotkey(self, _keys: Any) -> ToolResult:
            return ToolResult(ok=True, code="ok")

        def type_text(self, _text: str) -> ToolResult:
            return ToolResult(ok=True, code="ok")

        def release_all(self) -> None:
            pass

    bundle_ref: list[Any] = []

    class _FinishAgentRunner:
        async def run_command(
            self,
            command_text: str,
            *,
            task_id: str,
            on_thought_pill: Any = None,
            on_task_progress: Any = None,
            on_action_event: Any = None,
        ) -> dict[str, Any]:
            _ = (command_text, task_id, on_thought_pill, on_task_progress, on_action_event)
            b = bundle_ref[0]
            grant = b.core_runtime.grant_manager.current_grant()
            assert grant is not None

            def _handler(_req: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "fin-1",
                                            "type": "function",
                                            "function": {
                                                "name": "finish",
                                                "arguments": json.dumps(
                                                    {
                                                        "status": "completed",
                                                        "summary": "All done",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
                agent = UnifiedGeneralAgent(
                    transport=_FinishTransport(),  # type: ignore[arg-type]
                    stop_signal=b.core_runtime.stop_signal,
                    endpoint_url="https://mock.local/v1/chat/completions",
                    api_key="sk-test",
                    config=GeneralAgentConfig(enable_grounding=False, step_delay_s=0.0),
                    core_runtime=b.core_runtime,
                    grant_id=grant.grant_id,
                    client=client,
                )
                res = await agent.run(goal="Finish cleanly", max_steps=2)
                return {
                    "ok": res.ok,
                    "stop_reason": res.stop_reason,
                    "summary": res.summary,
                }

    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        heartbeat_timeout_s=0.15,
        general_agent_runner=_FinishAgentRunner(),
    )
    bundle_ref.append(bundle)
    app = create_v3_app(TEST_OWNER_TOKEN, v3_bundle=bundle, manage_runtime_lifecycle=True)

    async with (
        _run_uvicorn(app) as port,
        websockets.connect(f"ws://127.0.0.1:{port}/v2/control") as ws,
    ):
        await ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
        _ = await ws.recv()
        _ = await ws.recv()

        await ws.send(
            json.dumps(
                v2.build_grant_task_scope(
                    seq=1,
                    policy="window_allowlist",
                    label="finish_test",
                    allowed_windows=("DemoApp",),
                )
            )
        )
        grant_msg = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
        assert grant_msg["payload"]["grant_active"] is True
        old_grant_id = grant_msg["payload"]["grant_id"]

        await ws.send(json.dumps(v2.build_user_text_command(seq=2, text="Finish now")))

        terminal_progress: list[dict[str, Any]] = []
        idle_states: list[dict[str, Any]] = []
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (terminal_progress and idle_states):
            msg = v2.validate_message(
                json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0)),
                channel="/v2/control",
            )
            if msg["type"] == "task_progress" and msg["payload"]["status"] in (
                "completed",
                "failed",
                "cancelled",
                "paused",
            ):
                terminal_progress.append(msg)
            elif (
                msg["type"] == "state_update"
                and msg["payload"]["phase"] == "idle"
                and msg["payload"]["grant_active"] is False
                and msg["payload"]["thought_pill"] == ""
            ):
                idle_states.append(msg)

        assert len(terminal_progress) == 1
        assert terminal_progress[0]["payload"]["status"] == "completed"
        assert idle_states
        assert bundle.core_runtime.grant_manager.current_grant() is None

        # Wait past heartbeat_timeout_s=0.15s: watchdog MUST remain disarmed!
        await asyncio.sleep(0.25)
        assert bundle.core_runtime.stop_signal.is_stopped is False

        # Settling a stale grant_id must NOT revoke a newer grant.
        new_grant = bundle.core_runtime.authorize(
            "window_allowlist", "newer_grant", allowed_windows=("DemoApp",)
        )
        assert bundle.core_runtime.complete_grant_session(old_grant_id, "late_finish") is False
        cur = bundle.core_runtime.grant_manager.current_grant()
        assert cur is not None and cur.grant_id == new_grant.grant_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected_terminal"),
    [
        ("finish_completed", "completed"),
        ("finish_paused", "paused"),
        ("finish_blocked", "failed"),
        ("target_window_occluded", "paused"),
        ("cancelled", "cancelled"),
    ],
)
async def test_p05_run_agent_slot_emits_single_terminal_progress_for_all_outcomes(
    outcome: str,
    expected_terminal: str,
) -> None:
    """_run_agent_slot emits strictly one terminal task_progress regardless of runner emits."""
    from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime

    terminal_statuses: list[str] = []

    class _OutcomeRunner:
        async def run_command(
            self,
            command_text: str,
            *,
            task_id: str,
            on_thought_pill: Any = None,
            on_task_progress: Any = None,
            on_action_event: Any = None,
        ) -> dict[str, Any]:
            _ = (command_text, task_id, on_thought_pill, on_action_event)
            if on_task_progress is not None:
                await on_task_progress("running", "Working")
                # Emit an internal terminal update that _run_agent_slot must collapse.
                await on_task_progress(expected_terminal, "Inner terminal")
            if outcome == "finish_completed":
                return {"ok": True, "stop_reason": "goal_completed", "summary": "ok"}
            if outcome == "finish_paused":
                return {"ok": False, "stop_reason": "finish:paused", "summary": "paused"}
            if outcome == "finish_blocked":
                return {"ok": False, "stop_reason": "finish:blocked", "summary": "blocked"}
            if outcome == "target_window_occluded":
                return {
                    "ok": False,
                    "stop_reason": "target_window_occluded",
                    "summary": "occluded",
                }
            raise asyncio.CancelledError("cancelled")

    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=_OutcomeRunner(),
    )
    bundle.bind_stage_callbacks(
        on_task_progress=lambda _tid, status, _summary: (
            terminal_statuses.append(status)
            if status in ("completed", "failed", "cancelled", "paused")
            else None
        )
    )
    await bundle.start()
    try:
        bundle.core_runtime.authorize("window_allowlist", "slot_test", allowed_windows=("Demo",))
        tid = await bundle.user_text_command(f"Run {outcome}")
        assert tid is not None
        assert bundle.active_runner_task is not None
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(bundle.active_runner_task, timeout=1.0)
        assert terminal_statuses == [expected_terminal]
        assert bundle.runner_state == "idle"
    finally:
        await bundle.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_reason",
    ["window_not_found", "missing_llm_config", "missing_grant"],
)
async def test_p05_preflight_failures_do_not_revoke_active_grant(stop_reason: str) -> None:
    """Pre-flight failures never revoke the user's active task-scope grant."""
    from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime

    class _PreflightFailRunner:
        async def run_command(
            self,
            command_text: str,
            *,
            task_id: str,
            on_thought_pill: Any = None,
            on_task_progress: Any = None,
            on_action_event: Any = None,
        ) -> dict[str, Any]:
            _ = (command_text, task_id, on_thought_pill, on_task_progress, on_action_event)
            return {"ok": False, "stop_reason": stop_reason, "summary": stop_reason}

    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=_PreflightFailRunner(),
    )
    await bundle.start()
    try:
        grant = bundle.core_runtime.authorize(
            "window_allowlist", "keep_grant", allowed_windows=("Demo",)
        )
        tid = await bundle.user_text_command("Preflight check")
        assert tid is not None
        assert bundle.active_runner_task is not None
        await asyncio.wait_for(bundle.active_runner_task, timeout=1.0)
        cur = bundle.core_runtime.grant_manager.current_grant()
        assert cur is not None and cur.grant_id == grant.grant_id
        assert bundle.runner_state == "idle"
    finally:
        await bundle.stop()


# ---------------------------------------------------------------------------
# v4.2 Slice 2 P0-4/5/6 edge regressions (#6-#12)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s2_06_bound_grant_at_enqueue_and_prestart_cancel_settles_grant() -> None:
    """Enqueue with no grant never settles a later grant; pre-start cancel settles bound grant."""
    from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime

    called: list[str] = []
    progress_events: list[tuple[str, str]] = []

    class _SimpleRunner:
        async def run_command(
            self,
            command_text: str,
            *,
            task_id: str,
            on_thought_pill: Any = None,
            on_task_progress: Any = None,
            on_action_event: Any = None,
        ) -> dict[str, Any]:
            _ = (task_id, on_thought_pill, on_task_progress, on_action_event)
            called.append(command_text)
            return {"ok": True, "stop_reason": "goal_completed", "summary": "ok"}

    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=_SimpleRunner(),
    )
    bundle.bind_stage_callbacks(
        on_task_progress=lambda _tid, status, _summary: progress_events.append((_tid, status))
    )
    await bundle.start()
    try:
        # Part A: queued with no grant -> grant issued before start is NOT touched or revoked.
        tid1 = await bundle.user_text_command("No grant yet")
        assert tid1 is not None
        grant_later = bundle.core_runtime.authorize(
            "window_allowlist", "later", allowed_windows=("Demo",)
        )
        assert bundle.active_runner_task is not None
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(bundle.active_runner_task, timeout=1.0)
        assert called == []
        cur = bundle.core_runtime.grant_manager.current_grant()
        assert cur is not None and cur.grant_id == grant_later.grant_id

        # Part B: pre-start cancel with an active bound grant settles it & disarms guards.
        progress_events.clear()
        tid2 = await bundle.user_text_command("Prestart cancel")
        assert tid2 is not None
        assert bundle.active_runner_task is not None
        bundle.active_runner_task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0.05)

        assert bundle.core_runtime.grant_manager.current_grant() is None
        assert bundle.core_runtime.heartbeat_watchdog.is_armed is False
        assert bundle.core_runtime.input_guard.is_armed is False
        assert bundle.runner_state == "idle"
        assert [st for tid, st in progress_events if tid == tid2] == ["cancelled"]
    finally:
        await bundle.stop()


@pytest.mark.asyncio
async def test_s2_07_summary_secrets_redacted_in_live_runner_and_v3_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unstructured secrets in result.summary are redacted in LiveRunner and V3RuntimeBundle."""
    import lingpaw.cartridges.windows_desktop.live_runner as lr
    from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime

    runner_secret = "sk-super-secret-live-runner-xyz999"
    bundle_secret = "bundle-secret-token-888"

    class _FakeSandbox:
        def __init__(self, *, stop_signal: Any) -> None:
            _ = stop_signal

        async def warmup(self) -> bool:
            return True

        async def aclose(self) -> None:
            pass

    class _FakeTransport:
        transport_kind = "windows_desktop"

        def __init__(self, **_kw: Any) -> None:
            pass

        def close(self) -> None:
            pass

    class _LeakyAgent:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def run(self, *, goal: str, max_steps: int) -> Any:
            _ = (goal, max_steps)
            return type(
                "_Res",
                (),
                {
                    "ok": True,
                    "stop_reason": "goal_completed",
                    "summary": f"leaked {runner_secret}",
                    "steps_completed": 1,
                    "actions_executed": 0,
                    "total_llm_calls": 1,
                },
            )()

    monkeypatch.setattr(lr, "WarmComputeSandbox", _FakeSandbox)
    monkeypatch.setattr(lr, "UnifiedGeneralAgent", _LeakyAgent)
    monkeypatch.setattr(lr, "WindowsDesktopTransport", _FakeTransport)
    monkeypatch.setattr(
        lr,
        "find_visible_window",
        lambda title: lr.MatchedWindow(hwnd=123, title=title, class_name="Cls", pid=55),
    )
    monkeypatch.setattr(lr, "focus_hwnd_soft", lambda _hwnd: True)
    monkeypatch.setattr(lr, "Win32CaptureBackend", lambda: object())
    monkeypatch.setattr(lr, "DesktopWindowCapturer", lambda _b: object())
    monkeypatch.setattr(lr, "Win32SendInputDriver", lambda **_kw: object())

    # Part A: LiveGeneralAgentRunner.run_command
    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        settings = LingPawSettings(
            _env_file=None,
            llm_base_url="https://mock.local/v1",
            llm_api_key=runner_secret,
            agent_memory_dir=tmp_path / "mem",
            lingpaw_captures_dir=tmp_path / "caps" / "m0a",
        )
        live_runner = lr.LiveGeneralAgentRunner(
            settings=settings, core_runtime=runtime, max_steps=1
        )
        runtime.authorize("window_allowlist", "redact", allowed_windows=("DemoApp",))
        out = await live_runner.run_command("Test", task_id="task-redact")
        assert runner_secret not in str(out["summary"])
        assert REDACTED in str(out["summary"])
    finally:
        await runtime.stop()

    # Part B: V3RuntimeBundle(secrets=...)
    seen_summaries: list[str] = []

    class _BundleLeakyRunner:
        async def run_command(
            self,
            command_text: str,
            *,
            task_id: str,
            on_thought_pill: Any = None,
            on_task_progress: Any = None,
            on_action_event: Any = None,
        ) -> dict[str, Any]:
            _ = (command_text, task_id, on_thought_pill, on_task_progress, on_action_event)
            return {
                "ok": True,
                "stop_reason": "goal_completed",
                "summary": f"oops {bundle_secret}",
            }

    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=_BundleLeakyRunner(),
        secrets=(bundle_secret,),
    )
    bundle.bind_stage_callbacks(
        on_task_progress=lambda _tid, status, summary: (
            seen_summaries.append(summary) if status == "completed" else None
        )
    )
    await bundle.start()
    try:
        bundle.core_runtime.authorize("window_allowlist", "b_redact", allowed_windows=("Demo",))
        await bundle.user_text_command("Leak check")
        assert bundle.active_runner_task is not None
        await asyncio.wait_for(bundle.active_runner_task, timeout=1.0)
        assert len(seen_summaries) == 1
        assert bundle_secret not in seen_summaries[0]
        assert REDACTED in seen_summaries[0]
    finally:
        await bundle.stop()


@pytest.mark.asyncio
async def test_s2_08_09_shielded_terminal_broadcast_on_stop_and_stale_terminal_isolated() -> None:
    """STOP mid-terminal send still completes cleanup + shielded send; stale terminal ignored."""
    from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime, create_v3_app

    send_entered = asyncio.Event()
    release_send = asyncio.Event()

    class _QuickRunner:
        async def run_command(
            self,
            command_text: str,
            *,
            task_id: str,
            on_thought_pill: Any = None,
            on_task_progress: Any = None,
            on_action_event: Any = None,
        ) -> dict[str, Any]:
            _ = (command_text, task_id, on_task_progress, on_action_event)
            if on_thought_pill is not None:
                await on_thought_pill("Working pill")
            return {"ok": True, "stop_reason": "goal_completed", "summary": "Done"}

    bundle = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=_QuickRunner(),
    )
    app = create_v3_app(TEST_OWNER_TOKEN, v3_bundle=bundle, manage_runtime_lifecycle=True)

    orig_broadcast = app.v2_hub.broadcast_task_progress

    async def _delayed_broadcast(
        *, task_id: str, status: v2.TaskStatus, summary: str
    ) -> int:
        if status == "completed":
            send_entered.set()
            await release_send.wait()
        return await orig_broadcast(task_id=task_id, status=status, summary=summary)

    app.v2_hub.broadcast_task_progress = _delayed_broadcast  # type: ignore[method-assign]

    async with (
        _run_uvicorn(app) as port,
        websockets.connect(f"ws://127.0.0.1:{port}/v2/control") as ws,
    ):
        await ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
        _ = await ws.recv()
        _ = await ws.recv()

        # Part A (#8): STOP arriving while terminal send is suspended.
        await ws.send(
            json.dumps(
                v2.build_grant_task_scope(
                    seq=1,
                    policy="window_allowlist",
                    label="s208",
                    allowed_windows=("DemoApp",),
                )
            )
        )
        _ = await ws.recv()
        await ws.send(json.dumps(v2.build_user_text_command(seq=2, text="Run s208")))
        await asyncio.wait_for(send_entered.wait(), timeout=2.0)

        # Sync local cleanup MUST already be finished before terminal network await completes,
        # while the runner slot remains held until the terminal emit finishes or is cancelled.
        assert bundle.core_runtime.grant_manager.current_grant() is None
        assert bundle.runner_state == "running"
        assert app.state.runtime.thought_pill == ""

        await ws.send(json.dumps(v2.build_emergency_stop(seq=3, reason="stop_during_terminal")))
        await asyncio.sleep(0.03)
        assert bundle.runner_state == "idle"
        release_send.set()

        seen_terminal: list[dict[str, Any]] = []
        seen_cleared_pill = False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (seen_terminal and seen_cleared_pill):
            msg = v2.validate_message(
                json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0)),
                channel="/v2/control",
            )
            if msg["type"] == "task_progress" and msg["payload"]["status"] == "completed":
                seen_terminal.append(msg)
            elif msg["type"] == "state_update" and msg["payload"]["thought_pill"] == "":
                seen_cleared_pill = True
        assert len(seen_terminal) == 1
        assert seen_cleared_pill is True

        # Part B (#9): Stale terminal callback from old session never touches new session.
        old_session = bundle.core_runtime.stop_signal.session_counter
        await ws.send(
            json.dumps(
                v2.build_grant_task_scope(
                    seq=4,
                    policy="window_allowlist",
                    label="s209_new",
                    allowed_windows=("DemoApp",),
                )
            )
        )
        reauth: dict[str, Any] | None = None
        reauth_deadline = time.monotonic() + 2.0
        while time.monotonic() < reauth_deadline:
            candidate = v2.validate_message(
                json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0)),
                channel="/v2/control",
            )
            if candidate["type"] == "state_update" and candidate["payload"]["grant_active"] is True:
                reauth = candidate
                break
        assert reauth is not None
        assert reauth["payload"]["grant_active"] is True
        assert bundle.core_runtime.stop_signal.session_counter > old_session

        confirm_queue: asyncio.Queue[Any] = asyncio.Queue()
        confirm_waiter = asyncio.create_task(
            app.v2_hub.confirm_gate.request_and_wait(
                cartridge_id="windows_desktop",
                action_summary="Keep confirm alive",
                risk_reason="New session confirm",
                roi_norm_box=(100, 100, 300, 200),
                on_request=confirm_queue.put_nowait,
                timeout_s=5.0,
            )
        )
        req = await asyncio.wait_for(confirm_queue.get(), timeout=1.0)
        app.state.runtime.set_live_status(thought_pill="New session pill", active_batch="")

        # Fire stale resumed terminal from old_session!
        assert bundle._on_task_progress_terminal is not None
        await bundle._on_task_progress_terminal("old-task", "failed", "stale", old_session)

        assert not confirm_waiter.done()
        assert app.state.runtime.thought_pill == "New session pill"
        # Clean up pending confirmation cleanly.
        app.v2_hub.confirm_gate.decide(req.confirm_id, approved=False, source="ui_click")
        assert await asyncio.wait_for(confirm_waiter, timeout=1.0) == "denied"


@pytest.mark.asyncio
async def test_s2_08b_hung_terminal_broadcast_never_overwrites_new_task_pill() -> None:
    """Hung terminal send resuming after re-auth/new task never overwrites B_NEW_PILL with ''."""
    from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime, create_v3_app

    async def _run_scenario(mode: str) -> None:
        hang_first_terminal = asyncio.Event()
        release_first_terminal = asyncio.Event()
        second_pill_emitted = asyncio.Event()
        release_second_task = asyncio.Event()
        first_task_id_box: list[str] = []
        run_count = [0]

        class _SequencedRunner:
            async def run_command(
                self,
                command_text: str,
                *,
                task_id: str,
                on_thought_pill: Any = None,
                on_task_progress: Any = None,
                on_action_event: Any = None,
            ) -> dict[str, Any]:
                _ = (command_text, on_task_progress, on_action_event)
                run_count[0] += 1
                if run_count[0] == 1:
                    first_task_id_box.append(task_id)
                    if on_thought_pill is not None:
                        await on_thought_pill("A_OLD_PILL")
                    return {"ok": True, "stop_reason": "goal_completed", "summary": "A done"}
                if on_thought_pill is not None:
                    await on_thought_pill("B_NEW_PILL")
                second_pill_emitted.set()
                await release_second_task.wait()
                return {"ok": True, "stop_reason": "goal_completed", "summary": "B done"}

        bundle = build_v3_runtime(
            takeover_mode="manual",
            allow_stop_button_only=True,
            general_agent_runner=_SequencedRunner(),
        )
        bundle.terminal_emit_timeout_s = 0.05
        app = create_v3_app(TEST_OWNER_TOKEN, v3_bundle=bundle, manage_runtime_lifecycle=True)

        orig_broadcast = app.v2_hub.broadcast_task_progress

        async def _hanging_first_broadcast(
            *, task_id: str, status: v2.TaskStatus, summary: str
        ) -> int:
            if (
                status == "completed"
                and first_task_id_box
                and task_id == first_task_id_box[0]
                and not hang_first_terminal.is_set()
            ):
                hang_first_terminal.set()
                await release_first_terminal.wait()
            return await orig_broadcast(task_id=task_id, status=status, summary=summary)

        app.v2_hub.broadcast_task_progress = (  # type: ignore[method-assign]
            _hanging_first_broadcast
        )

        async with (
            _run_uvicorn(app) as port,
            websockets.connect(f"ws://127.0.0.1:{port}/v2/control") as ws,
        ):
            seq = 0
            await ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=seq)))
            seq += 1
            _ = await ws.recv()
            _ = await ws.recv()

            await ws.send(
                json.dumps(
                    v2.build_grant_task_scope(
                        seq=seq,
                        policy="window_allowlist",
                        label=f"grant_a_{mode}",
                        allowed_windows=("DemoApp",),
                    )
                )
            )
            seq += 1
            _ = await ws.recv()

            await ws.send(json.dumps(v2.build_user_text_command(seq=seq, text="Task A")))
            seq += 1
            await asyncio.wait_for(hang_first_terminal.wait(), timeout=2.0)

            # Defect #8: memory pill already cleared before hung network await resumes.
            assert app.state.runtime.thought_pill == ""
            assert bundle.core_runtime.grant_manager.current_grant() is None

            # Wait for emit_task timeout to release the runner slot (leaving emit_task pending).
            deadline = time.monotonic() + 2.0
            while bundle.runner_state != "idle" and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert bundle.runner_state == "idle"
            assert len(bundle._pending_emit_tasks) == 1

            session_before_b = bundle.core_runtime.stop_signal.session_counter
            if mode == "stop_cross_session":
                await ws.send(
                    json.dumps(v2.build_emergency_stop(seq=seq, reason="stop_before_b"))
                )
                seq += 1
                await ws.send(
                    json.dumps(
                        v2.build_grant_task_scope(
                            seq=seq,
                            policy="window_allowlist",
                            label="grant_b_cross",
                            allowed_windows=("DemoApp",),
                        )
                    )
                )
                seq += 1
            elif mode == "normal_reauth":
                await ws.send(
                    json.dumps(
                        v2.build_grant_task_scope(
                            seq=seq,
                            policy="window_allowlist",
                            label="grant_b_reauth",
                            allowed_windows=("DemoApp",),
                        )
                    )
                )
                seq += 1
            else:
                # Literal same session_counter (no STOP, no reset_for_new_session):
                # issue a fresh grant directly in the same session before starting Task B.
                bundle.core_runtime.grant_manager.issue(
                    "window_allowlist",
                    "grant_b_same_session",
                    allowed_windows=("DemoApp",),
                )
                assert bundle.core_runtime.stop_signal.session_counter == session_before_b

            # Start Task B and wait until client has received state_update("B_NEW_PILL").
            await ws.send(json.dumps(v2.build_user_text_command(seq=seq, text="Task B")))
            seq += 1
            await asyncio.wait_for(second_pill_emitted.wait(), timeout=2.0)

            received_pills: list[str] = []
            seen_b_pill = False
            poll_deadline = time.monotonic() + 2.0
            while time.monotonic() < poll_deadline and not seen_b_pill:
                msg = v2.validate_message(
                    json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0)),
                    channel="/v2/control",
                )
                if msg["type"] == "state_update":
                    pill = msg["payload"]["thought_pill"]
                    if isinstance(pill, str):
                        received_pills.append(pill)
                    if pill == "B_NEW_PILL":
                        seen_b_pill = True
            assert seen_b_pill is True

            # Release Task A's hung terminal broadcast and drain wire messages.
            release_first_terminal.set()
            seen_a_terminal = False
            drain_deadline = time.monotonic() + 2.0
            while time.monotonic() < drain_deadline:
                try:
                    raw = await asyncio.wait_for(
                        ws.recv(),
                        timeout=0.08 if seen_a_terminal else 1.0,
                    )
                except TimeoutError:
                    if seen_a_terminal:
                        break
                    continue
                msg = v2.validate_message(json.loads(raw), channel="/v2/control")
                if (
                    msg["type"] == "task_progress"
                    and msg["payload"]["task_id"] == first_task_id_box[0]
                    and msg["payload"]["status"] == "completed"
                ):
                    seen_a_terminal = True
                elif msg["type"] == "state_update":
                    pill = msg["payload"]["thought_pill"]
                    if isinstance(pill, str):
                        received_pills.append(pill)

            assert seen_a_terminal is True
            assert received_pills[-1] == "B_NEW_PILL", (
                f"[{mode}] stale terminal overwrote B_NEW_PILL: {received_pills!r}"
            )
            assert app.state.runtime.thought_pill == "B_NEW_PILL"

            # Finish Task B cleanly.
            release_second_task.set()
            if bundle.active_runner_task is not None:
                await asyncio.wait_for(bundle.active_runner_task, timeout=2.0)

    await _run_scenario("stop_cross_session")
    await _run_scenario("normal_reauth")
    await _run_scenario("normal_same_session")


@pytest.mark.asyncio
async def test_s2_09b_runner_cancel_preserves_cancelled_and_stop_cleans_pending_emit_tasks() -> (
    None
):
    """Cancelling runner_task keeps task.cancelled() True; stop() drains timed-out emit tasks."""
    from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime

    # Part A1: External task.cancel() mid-run_command preserves task.cancelled() True.
    run_started = asyncio.Event()
    never_finish = asyncio.Event()
    seen_cancel_terminal: list[tuple[str, str]] = []

    class _SlowRunner:
        async def run_command(
            self,
            command_text: str,
            *,
            task_id: str,
            on_thought_pill: Any = None,
            on_task_progress: Any = None,
            on_action_event: Any = None,
        ) -> dict[str, Any]:
            _ = (command_text, task_id, on_thought_pill, on_task_progress, on_action_event)
            run_started.set()
            await never_finish.wait()
            return {"ok": True, "stop_reason": "goal_completed", "summary": "unreachable"}

    bundle_mid = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=_SlowRunner(),
    )
    bundle_mid.bind_stage_callbacks(
        on_task_progress_terminal=lambda tid, status, _summary, _sess: seen_cancel_terminal.append(
            (tid, status)
        )
    )
    await bundle_mid.start()
    try:
        tid_mid = await bundle_mid.user_text_command("Cancel mid-run")
        assert tid_mid is not None
        mid_task = bundle_mid.active_runner_task
        assert mid_task is not None
        await asyncio.wait_for(run_started.wait(), timeout=1.0)
        mid_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(mid_task, timeout=1.0)
        assert mid_task.cancelled() is True
        assert bundle_mid.runner_state == "idle"
        assert seen_cancel_terminal == [(tid_mid, "cancelled")]
    finally:
        await bundle_mid.stop()

    # Part A2: External task.cancel() while emit_task is suspended preserves task.cancelled() True.
    emit_entered = asyncio.Event()
    release_emit = asyncio.Event()

    class _FastRunner:
        async def run_command(
            self,
            command_text: str,
            *,
            task_id: str,
            on_thought_pill: Any = None,
            on_task_progress: Any = None,
            on_action_event: Any = None,
        ) -> dict[str, Any]:
            _ = (command_text, task_id, on_thought_pill, on_task_progress, on_action_event)
            return {"ok": True, "stop_reason": "goal_completed", "summary": "done"}

    async def _blocking_terminal(
        _tid: str, _status: str, _summary: str, _session: int | None
    ) -> None:
        emit_entered.set()
        await release_emit.wait()

    bundle_a = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=_FastRunner(),
    )
    bundle_a.bind_stage_callbacks(on_task_progress_terminal=_blocking_terminal)
    await bundle_a.start()
    try:
        tid = await bundle_a.user_text_command("Cancel during emit")
        assert tid is not None
        runner_task = bundle_a.active_runner_task
        assert runner_task is not None
        await asyncio.wait_for(emit_entered.wait(), timeout=1.0)
        # Slot must NOT be released before emit completes/cancels/times out.
        assert bundle_a.runner_state == "running"
        assert len(bundle_a._pending_emit_tasks) == 1

        runner_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner_task, timeout=1.0)
        assert runner_task.cancelled() is True
        assert bundle_a.runner_state == "idle"
        assert bundle_a.active_runner_task is None
        # Shielded emit_task stays tracked until released or bundle.stop().
        assert len(bundle_a._pending_emit_tasks) == 1
        release_emit.set()
        await asyncio.sleep(0.02)
        assert len(bundle_a._pending_emit_tasks) == 0
    finally:
        await bundle_a.stop()

    # Part B: Timed-out emit_task stays tracked and is cancelled + drained by bundle.stop().
    hung_emit_entered = asyncio.Event()
    never_release = asyncio.Event()

    async def _hung_terminal(
        _tid: str, _status: str, _summary: str, _session: int | None
    ) -> None:
        hung_emit_entered.set()
        await never_release.wait()

    bundle_b = build_v3_runtime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        general_agent_runner=_FastRunner(),
    )
    bundle_b.terminal_emit_timeout_s = 0.05
    bundle_b.bind_stage_callbacks(on_task_progress_terminal=_hung_terminal)
    await bundle_b.start()
    await bundle_b.user_text_command("Hung terminal")
    runner_task_b = bundle_b.active_runner_task
    assert runner_task_b is not None
    await asyncio.wait_for(hung_emit_entered.wait(), timeout=1.0)
    assert bundle_b.runner_state == "running"

    await asyncio.wait_for(runner_task_b, timeout=1.0)
    assert bundle_b.runner_state == "idle"
    assert len(bundle_b._pending_emit_tasks) == 1
    pending_task = next(iter(bundle_b._pending_emit_tasks))
    assert not pending_task.done()

    await bundle_b.stop()
    assert pending_task.done() is True
    assert pending_task.cancelled() is True
    assert len(bundle_b._pending_emit_tasks) == 0


@pytest.mark.asyncio
async def test_s2_10_complete_grant_session_resets_strict_tail_for_next_manual_auth() -> None:
    """Settling during the 300ms strict tail resets mode to manual for the next authorization."""
    runtime = CoreSafetyRuntime(
        takeover_mode="manual",
        escalate_to_strict=True,
        allow_stop_button_only=True,
        tail_settle_s=0.35,
        heartbeat_timeout_s=30.0,
    )
    await runtime.start()
    try:
        g1 = runtime.authorize("window_allowlist", "g1", allowed_windows=("Demo",))
        with runtime.physical_input(g1.grant_id, "Demo") as lease1:
            assert lease1.active is True
        # Immediately after exiting lease1 we are inside the 350ms strict tail window.
        assert runtime.physical_leases.effective_mode == "strict"

        assert runtime.complete_grant_session(g1.grant_id, "finish:completed") is True
        assert runtime.physical_leases.effective_mode == "manual"
        assert runtime.strict_guard_armed is False

        # Next authorization within the tail window must succeed cleanly.
        g2 = runtime.authorize("window_allowlist", "g2", allowed_windows=("Demo",))
        with runtime.physical_input(g2.grant_id, "Demo") as lease2:
            assert lease2.active is True
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_s2_11_v1_grant_single_match_settles_core_grant_and_disarms_watchdog() -> None:
    """/v1/session grant_single_match settles active core grant and disarms core watchdog."""
    runtime = _make_runtime()
    core_runtime = CoreSafetyRuntime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        heartbeat_timeout_s=0.15,
    )
    app = create_brain_app(runtime, TEST_OWNER_TOKEN, core_runtime=core_runtime)
    await runtime.start()
    await core_runtime.start()
    try:
        core_runtime.authorize("window_allowlist", "core_old", allowed_windows=("Demo",))
        assert core_runtime.heartbeat_watchdog.is_armed is True

        async with (
            _run_uvicorn(app) as port,
            websockets.connect(f"ws://127.0.0.1:{port}/v1/session") as v1_ws,
        ):
            await v1_ws.send(json.dumps(v1.build_hello(TEST_OWNER_TOKEN, seq=0)))
            _ = await v1_ws.recv()
            _ = await v1_ws.recv()

            await v1_ws.send(
                json.dumps(
                    {
                        "version": "1.0",
                        "type": "grant_single_match",
                        "seq": 1,
                        "ts_ms": v1.now_ts_ms(),
                        "payload": {"match_label": "v1_match_after_core"},
                    }
                )
            )
            granted = v1.validate_message(json.loads(await v1_ws.recv()))
            assert granted["payload"]["grant_active"] is True
            assert core_runtime.grant_manager.current_grant() is None
            assert core_runtime.heartbeat_watchdog.is_armed is False

            # Sleep past core heartbeat_timeout_s=0.15s: no phantom timeout may stop the v1 grant!
            await asyncio.sleep(0.25)
            assert core_runtime.stop_signal.is_stopped is False
            assert runtime.grant_manager.current_grant() is not None
    finally:
        await core_runtime.stop()
        await runtime.stop()


def test_s2_12_v2_current_phase_preserves_explicit_stopped_and_hard_stopped() -> None:
    """_V2ControlHub.current_phase() preserves explicit STOPPED/HARD_STOPPED without grant."""
    runtime = _make_runtime()
    app = create_brain_app(runtime, TEST_OWNER_TOKEN)
    assert runtime.stop_signal.is_stopped is False
    assert app.v2_hub.current_grant_id() is None

    runtime.on_phase_observed(MatchPhase.STOPPED)
    assert app.v2_hub.current_phase() == MatchPhase.STOPPED.value

    runtime.on_phase_observed(MatchPhase.HARD_STOPPED)
    assert app.v2_hub.current_phase() == MatchPhase.HARD_STOPPED.value
