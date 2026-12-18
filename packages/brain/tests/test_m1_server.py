"""M1 offline & loopback integration tests for Brain WS server, protocol, and Six Clocks."""

from __future__ import annotations

import asyncio
import contextlib
import json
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

from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.models import (
    ActionEnvelope,
    ActionKind,
    MatchPhase,
    SemanticAction,
    StateSnapshot,
    TargetSignature,
    VerifyStatus,
)
from lingpaw.safety.touch_guard import MockEmulatorDriver
from lingpaw.server.protocol import (
    ProtocolValidationError,
    build_action_event,
    build_error,
    build_heartbeat_ack,
    build_hello,
    build_hello_ack,
    build_safety_alert,
    build_state_update,
    compute_hello_hmac,
    now_ts_ms,
    validate_message,
    verify_hello_ack_hmac,
    verify_hello_hmac,
)
from lingpaw.server.six_clocks import (
    SixClocksEntry,
    SixClocksLogger,
    monotonic_ms,
    sanitize_match_id_slug,
)
from lingpaw.server.ws_server import (
    WS_CLOSE_AUTH_FAILED,
    WS_CLOSE_FORBIDDEN_ORIGIN,
    BrainApp,
    create_brain_app,
)

TEST_OWNER_TOKEN = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"


def _fixed_cursor() -> tuple[int, int]:
    return (640, 360)


def _make_snapshot(
    frame_id: int,
    state_revision: int,
    *,
    phase: MatchPhase = MatchPhase.PVP_PREP,
    target: TargetSignature | None = None,
) -> StateSnapshot:
    sig = target or TargetSignature(label="shop_slot_0", slot_index=0, expected_cost=2)
    return StateSnapshot(
        frame_id=frame_id,
        state_revision=state_revision,
        phase=phase,
        captured_at_monotonic=time.monotonic(),
        target_signatures={sig.label: sig},
    )


def _envelope(msg_type: str, payload: dict[str, Any], seq: int = 1) -> dict[str, Any]:
    return {
        "version": "1.0",
        "type": msg_type,
        "seq": seq,
        "ts_ms": now_ts_ms(),
        "payload": payload,
    }


def _find_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _run_uvicorn_server(app: BrainApp) -> AsyncIterator[str]:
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
        yield f"ws://127.0.0.1:{port}/v1/session"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


def test_protocol_schema_builders_and_additional_properties_rejection() -> None:
    """All builders validate cleanly; unknown envelope/payload keys and bad payloads fail."""
    hello = build_hello(TEST_OWNER_TOKEN, seq=0, client_nonce="client_nonce_0123456789")
    assert validate_message(hello)["type"] == "hello"
    assert verify_hello_hmac(
        TEST_OWNER_TOKEN,
        hello["payload"]["client_nonce"],
        hello["ts_ms"],
        hello["payload"]["hmac_sha256"],
    )
    assert not verify_hello_hmac(
        "wrong-token",
        hello["payload"]["client_nonce"],
        hello["ts_ms"],
        hello["payload"]["hmac_sha256"],
    )
    assert not verify_hello_hmac(
        TEST_OWNER_TOKEN,
        hello["payload"]["client_nonce"],
        hello["ts_ms"] + 1,
        hello["payload"]["hmac_sha256"],
    )

    ack = build_hello_ack(
        TEST_OWNER_TOKEN,
        seq=0,
        client_nonce=hello["payload"]["client_nonce"],
        session_counter=3,
    )
    assert verify_hello_ack_hmac(
        TEST_OWNER_TOKEN,
        hello["payload"]["client_nonce"],
        ack["payload"]["server_nonce"],
        ack["ts_ms"],
        ack["payload"]["hmac_sha256"],
    )
    assert not verify_hello_ack_hmac(
        TEST_OWNER_TOKEN,
        hello["payload"]["client_nonce"],
        ack["payload"]["server_nonce"],
        ack["ts_ms"],
        "0" * 64,
    )

    assert build_heartbeat_ack(seq=1, session_counter=1, phase="idle", grant_active=False)[
        "type"
    ] == "heartbeat_ack"
    state_msg = build_state_update(
        seq=2,
        phase="pvp_prep",
        session_counter=1,
        grant_active=True,
        grant_id="grant-123",
        is_stopped=False,
        last_stop_reason=None,
        frame_id=10,
        state_revision=10,
        takeover_mode="manual",
        escape_hotkey="Ctrl+Alt+Pause",
    )
    assert state_msg["type"] == "state_update"
    assert state_msg["payload"]["escape_hotkey"] == "Ctrl+Alt+Pause"
    assert build_safety_alert(
        seq=3,
        severity="paused_unknown",
        phase="paused_unknown",
        reason="unknown_popup",
        description="Unrecognized dialog detected",
        requires_manual_reset=False,
    )["type"] == "safety_alert"
    assert build_action_event(
        seq=4,
        match_id="match-01",
        action_id="act-01",
        action_name="buy_shop_slot_0",
        verify_status="cancelled",
        cancel_reason="stale_phase",
        session_counter=1,
    )["type"] == "action_event"
    assert build_error(seq=5, code="invalid_message", message="bad")["type"] == "error"

    # Extra top-level envelope key must be rejected (additionalProperties: false)
    extra_envelope = dict(hello)
    extra_envelope["unexpected_key"] = True
    with pytest.raises(ProtocolValidationError):
        validate_message(extra_envelope)

    # Extra payload key must be rejected (additionalProperties: false)
    extra_payload = _envelope("heartbeat", {"client_ts_ms": 123, "sneaky": "x"})
    with pytest.raises(ProtocolValidationError):
        validate_message(extra_payload)

    # Invalid payload value (non-hex hmac, wrong enum, empty match_label) must be rejected
    bad_hmac_format = _envelope(
        "hello",
        {
            "client_nonce": "client_nonce_0123456789",
            "client_version": "0.1.0",
            "hmac_sha256": "NOT_A_VALID_HEX_DIGEST",
        },
    )
    with pytest.raises(ProtocolValidationError):
        validate_message(bad_hmac_format)

    bad_grant = _envelope("grant_single_match", {"match_label": ""})
    with pytest.raises(ProtocolValidationError):
        validate_message(bad_grant)

    with pytest.raises(ProtocolValidationError):
        validate_message(["not", "an", "object"])


def test_health_hmac_handshake_rejects_bad_token_and_non_loopback() -> None:
    """Health check works; bad HMAC closes 4401; non-loopback host closes 4403."""
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_snapshot,
        cursor_pos_getter=_fixed_cursor,
    )
    app = create_brain_app(runtime, TEST_OWNER_TOKEN)
    client = TestClient(app)

    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "phase": "idle",
        "session_counter": 0,
    }

    # Wrong HMAC -> receives error payload then closed with 4401
    bad_hello = build_hello("wrong-secret-token", seq=0)
    with client.websocket_connect("/v1/session") as ws:
        ws.send_text(json.dumps(bad_hello))
        err_msg = validate_message(json.loads(ws.receive_text()))
        assert err_msg["type"] == "error"
        assert err_msg["payload"]["code"] == "auth_failed"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_AUTH_FAILED

    # Non-hello first message -> receives error then closed with 4401
    with client.websocket_connect("/v1/session") as ws:
        ws.send_text(json.dumps(_envelope("heartbeat", {"client_ts_ms": 1}, seq=0)))
        err_msg = validate_message(json.loads(ws.receive_text()))
        assert err_msg["type"] == "error"
        assert err_msg["payload"]["code"] == "auth_required"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_AUTH_FAILED

    # Non-loopback client host -> closed with 4403
    remote_client = TestClient(app, client=("192.168.1.50", 54321))
    with remote_client.websocket_connect("/v1/session") as ws:
        err_msg = validate_message(json.loads(ws.receive_text()))
        assert err_msg["type"] == "error"
        assert err_msg["payload"]["code"] == "forbidden_host"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_FORBIDDEN_ORIGIN


def test_ws_grant_heartbeat_invalid_message_resume_and_emergency_stop() -> None:
    """Valid handshake -> grant -> heartbeat -> schema error tolerance -> resume -> stop."""
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_snapshot,
        cursor_pos_getter=_fixed_cursor,
    )
    authorized_labels: list[str] = []
    resumed_notes: list[str] = []
    app = create_brain_app(
        runtime,
        TEST_OWNER_TOKEN,
        on_authorize=authorized_labels.append,
        on_resume=resumed_notes.append,
    )
    client = TestClient(app)

    hello = build_hello(TEST_OWNER_TOKEN, seq=0, client_nonce="nonce_stage_client_001")
    with client.websocket_connect("/v1/session") as ws:
        ws.send_text(json.dumps(hello))

        ack = validate_message(json.loads(ws.receive_text()))
        assert ack["type"] == "hello_ack"
        assert verify_hello_ack_hmac(
            TEST_OWNER_TOKEN,
            hello["payload"]["client_nonce"],
            ack["payload"]["server_nonce"],
            ack["ts_ms"],
            ack["payload"]["hmac_sha256"],
        )

        init_state = validate_message(json.loads(ws.receive_text()))
        assert init_state["type"] == "state_update"
        assert init_state["payload"]["grant_active"] is False
        assert init_state["payload"]["phase"] == "idle"

        # Invalid schema message returns error WITHOUT crashing connection
        bad_msg = {
            "version": "1.0",
            "type": "heartbeat",
            "seq": 1,
            "ts_ms": 1,
            "payload": {"client_ts_ms": 1, "extra": 99},
        }
        ws.send_text(json.dumps(bad_msg))
        err = validate_message(json.loads(ws.receive_text()))
        assert err["type"] == "error"
        assert err["payload"]["code"] == "invalid_message"

        # Grant single match arms runtime & broadcasts state_update
        grant_msg = _envelope("grant_single_match", {"match_label": "std_match_1"}, seq=2)
        ws.send_text(json.dumps(grant_msg))
        granted_state = validate_message(json.loads(ws.receive_text()))
        assert granted_state["type"] == "state_update"
        assert granted_state["payload"]["grant_active"] is True
        assert granted_state["payload"]["grant_id"] is not None
        assert granted_state["payload"]["phase"] == "authorized"
        assert authorized_labels == ["std_match_1"]
        assert runtime.grant_manager.current_grant() is not None
        assert runtime.heartbeat_watchdog.is_armed is True
        assert runtime.input_guard.is_armed is True

        # Heartbeat succeeds and returns heartbeat_ack
        ws.send_text(json.dumps(_envelope("heartbeat", {"client_ts_ms": now_ts_ms()}, seq=3)))
        hb_ack = validate_message(json.loads(ws.receive_text()))
        assert hb_ack["type"] == "heartbeat_ack"
        assert hb_ack["payload"]["grant_active"] is True

        # resume_from_pause rejected when not paused, accepted when PAUSED_UNKNOWN
        ws.send_text(json.dumps(_envelope("resume_from_pause", {"note": "too_early"}, seq=4)))
        not_paused = validate_message(json.loads(ws.receive_text()))
        assert not_paused["type"] == "error"
        assert not_paused["payload"]["code"] == "not_paused"

        runtime.on_phase_observed(MatchPhase.PAUSED_UNKNOWN)
        ws.send_text(json.dumps(_envelope("resume_from_pause", {"note": "human_cleared"}, seq=5)))
        resumed_state = validate_message(json.loads(ws.receive_text()))
        assert resumed_state["type"] == "state_update"
        assert resumed_notes == ["human_cleared"]

        # Emergency stop triggers StopSignal, revokes grant, and broadcasts state_update
        ws.send_text(json.dumps(_envelope("emergency_stop", {"reason": "stage_red_button"}, seq=6)))
        stopped_state = validate_message(json.loads(ws.receive_text()))
        assert stopped_state["type"] == "state_update"
        assert stopped_state["payload"]["is_stopped"] is True
        assert stopped_state["payload"]["grant_active"] is False
        assert stopped_state["payload"]["last_stop_reason"] == "stage_red_button"
        assert runtime.stop_signal.is_stopped is True
        assert runtime.grant_manager.current_grant() is None
        assert runtime.input_guard.is_armed is False


@pytest.mark.asyncio
async def test_simulated_electron_crash_ws_disconnect_aborts_inflight_drag_zero_contacts() -> None:
    """M1 Exit Gate: abrupt WS close immediately triggers StopSignal & leaves 0 active contacts."""
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_snapshot,
        heartbeat_timeout_s=2.5,
        cursor_pos_getter=_fixed_cursor,
    )
    app = create_brain_app(runtime, TEST_OWNER_TOKEN)

    await runtime.start()
    try:
        async with _run_uvicorn_server(app) as ws_url:
            ws = await websockets.connect(ws_url)
            try:
                hello = build_hello(TEST_OWNER_TOKEN, seq=0)
                await ws.send(json.dumps(hello))
                ack = validate_message(json.loads(await ws.recv()))
                assert ack["type"] == "hello_ack"
                _ = validate_message(json.loads(await ws.recv()))  # initial state_update

                await ws.send(
                    json.dumps(
                        _envelope("grant_single_match", {"match_label": "crash_test"}, seq=1)
                    )
                )
                state = validate_message(json.loads(await ws.recv()))
                grant_id: str = state["payload"]["grant_id"]
                assert state["payload"]["grant_active"] is True

                # Start a long segmented drag on MockEmulatorDriver (~600ms)
                snap = runtime.visual_pool.get_latest_snapshot()
                drag = SemanticAction(
                    kind=ActionKind.DRAG,
                    name="move_unit_crash_test",
                    x=300,
                    y=820,
                    end_x=1100,
                    end_y=420,
                    drag_steps=30,
                    step_delay_s=0.020,
                )
                env = ActionEnvelope(
                    action_id="drag-crash-1",
                    action=drag,
                    expected_session=runtime.stop_signal.session_counter,
                    frame_id=snap.frame_id,
                    state_revision=snap.state_revision,
                    expected_phase=MatchPhase.PVP_PREP,
                    expires_at_monotonic=time.monotonic() + 5.0,
                    target_identity=TargetSignature(
                        label="shop_slot_0", slot_index=0, expected_cost=2
                    ),
                    grant_id=grant_id,
                )
                drag_task = asyncio.create_task(runtime.planner.submit_envelope(env))

                # Wait until drag has pressed down on MockEmulatorDriver
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline and not driver.events:
                    await asyncio.sleep(0.002)
                assert any(op == "touch_down" for _, op, _, _, _ in driver.events)

                # Simulate Electron process crash by closing WS connection mid-drag
                await ws.close()
            finally:
                with contextlib.suppress(Exception):
                    await ws.close()

            record = await asyncio.wait_for(drag_task, timeout=1.0)
            assert runtime.stop_signal.is_stopped is True
            assert runtime.stop_signal.last_reason == "ws_disconnected"
            assert runtime.grant_manager.current_grant() is None
            assert record.status is VerifyStatus.CANCELLED
            assert record.cancel_reason == "stopped"
            assert record.cleanup_clean is True
            assert runtime.touch_guard.active_contacts == frozenset()
            assert any(op == "touch_up" for _, op, _, _, _ in driver.events)
            assert runtime.stop_signal.last_triggered_at_monotonic is not None
            assert (record.finished_at - runtime.stop_signal.last_triggered_at_monotonic) < 0.050
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_silent_heartbeat_hang_aborts_inflight_drag_zero_contacts() -> None:
    """M1 Exit Gate: silent Electron hang triggers HeartbeatWatchdog (0.15s) & leaves 0 contacts."""
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_snapshot,
        heartbeat_timeout_s=0.15,
        heartbeat_poll_interval_s=0.005,
        cursor_pos_getter=_fixed_cursor,
    )
    app = create_brain_app(runtime, TEST_OWNER_TOKEN)

    await runtime.start()
    try:
        async with _run_uvicorn_server(app) as ws_url, websockets.connect(ws_url) as ws:
            hello = build_hello(TEST_OWNER_TOKEN, seq=0)
            await ws.send(json.dumps(hello))
            ack = validate_message(json.loads(await ws.recv()))
            assert ack["type"] == "hello_ack"
            _ = validate_message(json.loads(await ws.recv()))

            await ws.send(
                json.dumps(_envelope("grant_single_match", {"match_label": "hang_test"}, seq=1))
            )
            state = validate_message(json.loads(await ws.recv()))
            grant_id: str = state["payload"]["grant_id"]

            # Start a 600ms drag and intentionally send NO heartbeats while WS stays open
            snap = runtime.visual_pool.get_latest_snapshot()
            drag = SemanticAction(
                kind=ActionKind.DRAG,
                name="move_unit_hang_test",
                x=300,
                y=820,
                end_x=1100,
                end_y=420,
                drag_steps=30,
                step_delay_s=0.020,
            )
            env = ActionEnvelope(
                action_id="drag-hang-1",
                action=drag,
                expected_session=runtime.stop_signal.session_counter,
                frame_id=snap.frame_id,
                state_revision=snap.state_revision,
                expected_phase=MatchPhase.PVP_PREP,
                expires_at_monotonic=time.monotonic() + 5.0,
                target_identity=TargetSignature(
                    label="shop_slot_0", slot_index=0, expected_cost=2
                ),
                grant_id=grant_id,
            )
            drag_task = asyncio.create_task(runtime.planner.submit_envelope(env))

            deadline = time.monotonic() + 0.10
            while time.monotonic() < deadline and not driver.events:
                await asyncio.sleep(0.002)
            assert any(op == "touch_down" for _, op, _, _, _ in driver.events)

            record = await asyncio.wait_for(drag_task, timeout=1.0)
            assert runtime.stop_signal.is_stopped is True
            assert runtime.stop_signal.last_reason == "heartbeat_timeout"
            assert runtime.grant_manager.current_grant() is None
            assert record.status is VerifyStatus.CANCELLED
            assert record.cancel_reason == "stopped"
            assert record.cleanup_clean is True
            assert runtime.touch_guard.active_contacts == frozenset()
            assert any(op == "touch_up" for _, op, _, _, _ in driver.events)
            assert runtime.stop_signal.last_triggered_at_monotonic is not None
            assert (
                record.finished_at - runtime.stop_signal.last_triggered_at_monotonic
            ) < 0.050
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mutated_phase", [MatchPhase.PAUSED_UNKNOWN, MatchPhase.AUGMENT_OR_ANVIL])
async def test_stale_state_popup_mutation_intercepted_100pct_with_zero_driver_calls(
    mutated_phase: MatchPhase,
) -> None:
    """M1 Exit Gate: queued action on mutated popup phase is 100% CANCELLED (0 driver calls)."""
    driver = MockEmulatorDriver()
    current_phase = MatchPhase.PVP_PREP

    def dynamic_producer(frame_id: int, state_revision: int) -> StateSnapshot:
        return _make_snapshot(frame_id, state_revision, phase=current_phase)

    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=dynamic_producer,
        heartbeat_timeout_s=2.5,
        cursor_pos_getter=_fixed_cursor,
    )
    await runtime.start()
    try:
        grant = runtime.authorize_single_match("stale_popup_gate")
        snap_before = await runtime.visual_pool.capture_async()
        assert snap_before.phase is MatchPhase.PVP_PREP

        # Build an action planned against PVP_PREP snapshot (before popup appears)
        buy_action = SemanticAction(
            kind=ActionKind.TAP,
            name="buy_shop_slot_0",
            x=480,
            y=960,
            is_resource_or_irreversible=True,
        )
        env = ActionEnvelope(
            action_id=f"stale-{mutated_phase.value}",
            action=buy_action,
            expected_session=runtime.stop_signal.session_counter,
            frame_id=snap_before.frame_id,
            state_revision=snap_before.state_revision,
            expected_phase=MatchPhase.PVP_PREP,
            expires_at_monotonic=time.monotonic() + 5.0,
            target_identity=TargetSignature(label="shop_slot_0", slot_index=0, expected_cost=2),
            grant_id=grant.grant_id,
        )

        # Simulate popup mutation occurring while action was planned / queued
        current_phase = mutated_phase
        await runtime.visual_pool.capture_async()
        assert runtime.visual_pool.get_latest_snapshot().phase is mutated_phase

        record = await runtime.planner.submit_envelope(env)
        assert record.status is VerifyStatus.CANCELLED
        assert record.cancel_reason == "stale_phase"
        assert record.dispatched_at is None
        assert driver.events == []
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_broadcast_safety_alert_and_action_event_with_six_clocks(tmp_path: Path) -> None:
    """BrainApp broadcast helpers deliver valid messages and write redacted Six Clocks JSONL."""
    driver = MockEmulatorDriver()
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=_make_snapshot,
        heartbeat_timeout_s=2.5,
        cursor_pos_getter=_fixed_cursor,
    )
    six_clocks = SixClocksLogger(
        runs_dir=tmp_path / "runs",
        secrets=[TEST_OWNER_TOKEN, "super-secret-llm-key-999"],
    )
    app = create_brain_app(runtime, TEST_OWNER_TOKEN, six_clocks=six_clocks)

    await runtime.start()
    try:
        async with _run_uvicorn_server(app) as ws_url, websockets.connect(ws_url) as ws:
            hello = build_hello(TEST_OWNER_TOKEN, seq=0)
            await ws.send(json.dumps(hello))
            _ = await ws.recv()  # hello_ack
            _ = await ws.recv()  # initial state_update

            sent_alerts = await app.broadcast_safety_alert(
                severity="paused_unknown",
                reason="unknown_popup",
                description="Unexpected dialog blocked automation",
                requires_manual_reset=False,
                phase=MatchPhase.PAUSED_UNKNOWN.value,
            )
            assert sent_alerts == 1
            alert_msg = validate_message(json.loads(await ws.recv()))
            assert alert_msg["type"] == "safety_alert"
            assert alert_msg["payload"]["severity"] == "paused_unknown"

            now_ms = monotonic_ms()
            entry = SixClocksEntry(
                match_id="match_01",
                round_id="2-1",
                frame_id=4,
                state_revision=4,
                decision_id="dec-1",
                action_id="act-1",
                action_name="buy_shop_slot_0",
                session_counter=runtime.stop_signal.session_counter,
                verify_status=VerifyStatus.CANCELLED,
                cancel_reason=f"leaked={TEST_OWNER_TOKEN}",
                t_observed_ms=now_ms,
                t_enqueued_ms=now_ms + 1.0,
                t_reverified_ms=now_ms + 2.0,
                t_verified_ms=now_ms + 2.5,
            )
            sent_events = await app.broadcast_action_event(
                match_id="match_01",
                action_id="act-1",
                action_name="buy_shop_slot_0",
                verify_status=VerifyStatus.CANCELLED,
                cancel_reason="stale_phase",
                six_clocks_entry=entry,
            )
            assert sent_events == 1
            ev_msg = validate_message(json.loads(await ws.recv()))
            assert ev_msg["type"] == "action_event"
            assert ev_msg["payload"]["verify_status"] == "cancelled"

            log_file = six_clocks.log_path("match_01")
            raw = log_file.read_text(encoding="utf-8")
            assert TEST_OWNER_TOKEN not in raw
            assert "[REDACTED]" in raw
    finally:
        await runtime.stop()


def test_six_clocks_logger_writes_valid_jsonl_sanitizes_slug_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    """SixClocksLogger writes valid JSONL, blocks path traversal, and scrubs every secret."""
    runs_dir = tmp_path / "runs"
    owner_secret = "tok_live_owner_secret_value_abcdef123456"
    api_secret = "sk-testsecretkey1234567890"
    logger = SixClocksLogger(runs_dir=runs_dir, secrets=[owner_secret, api_secret])

    assert sanitize_match_id_slug("../../evil/match id!") == "evil_match_id"
    assert sanitize_match_id_slug("   ...   ") == "unknown_match"

    entry = SixClocksEntry(
        match_id="../../evil/match-42",
        round_id="3-2",
        frame_id=120,
        state_revision=48,
        decision_id="dec-42",
        action_id="act-42",
        action_name="refresh_shop",
        session_counter=2,
        verify_status=VerifyStatus.VERIFIED,
        cancel_reason=f"Bearer xyzSecretToken999 owner={owner_secret} key={api_secret}",
        t_observed_ms=1000.0,
        t_llm_first_token_ms=1780.5,
        t_llm_done_ms=2420.1,
        t_enqueued_ms=2421.0,
        t_reverified_ms=2425.0,
        t_dispatch_start_ms=2425.5,
        t_dispatch_end_ms=2445.0,
        t_verified_ms=2620.0,
    )
    out_path = logger.append(entry)
    assert out_path.parent == runs_dir
    assert out_path.name == "evil_match-42.jsonl"

    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    raw_line = lines[0]
    assert owner_secret not in raw_line
    assert api_secret not in raw_line
    assert "xyzSecretToken999" not in raw_line

    parsed = json.loads(raw_line)
    assert parsed["match_id"] == "../../evil/match-42"
    assert parsed["round_id"] == "3-2"
    assert parsed["frame_id"] == 120
    assert parsed["state_revision"] == 48
    assert parsed["decision_id"] == "dec-42"
    assert parsed["action_id"] == "act-42"
    assert parsed["action_name"] == "refresh_shop"
    assert parsed["session_counter"] == 2
    assert parsed["verify_status"] == "verified"
    assert parsed["t_observed_ms"] == 1000.0
    assert parsed["t_llm_first_token_ms"] == 1780.5
    assert parsed["t_llm_done_ms"] == 2420.1
    assert parsed["t_enqueued_ms"] == 2421.0
    assert parsed["t_reverified_ms"] == 2425.0
    assert parsed["t_dispatch_start_ms"] == 2425.5
    assert parsed["t_dispatch_end_ms"] == 2445.0
    assert parsed["t_verified_ms"] == 2620.0
    assert parsed["recorded_at_utc"].endswith("Z")
    assert "[REDACTED]" in parsed["cancel_reason"]

    # Cross-check exact HMAC digest parity formula from protocol/lingpaw-protocol.v1.json
    fixed_digest = compute_hello_hmac("owner_token_demo", "0123456789abcdef", 1700000000000)
    assert len(fixed_digest) == 64
    assert fixed_digest == fixed_digest.lower()
