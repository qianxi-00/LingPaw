"""Offline Wave 1A safety, protocol interoperability and isolation checks."""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import secrets
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

from lingpaw.core.runtime import CoreSafetyRuntime
from lingpaw.core.safety import (
    ConfirmGate,
    ConfirmRequest,
    PhysicalInputLeaseManager,
    StopSignal,
    TaskScopeGrantManager,
)
from lingpaw.safety import (
    ActionEnvelope,
    ActionKind,
    MatchPhase,
    SemanticAction,
    StateSnapshot,
    TargetSignature,
    VerifyStatus,
)
from lingpaw.safety.touch_guard import IdempotentTouchGuard, MockEmulatorDriver
from lingpaw.server import protocol_v2 as v2
from lingpaw.server.protocol import ProtocolValidationError

BOX = (100, 200, 800, 900)
PREVIEW = {
    "cartridge_id": "desktop",
    "action_summary": "Send draft",
    "risk_reason": "Cannot be undone",
}


def _messages() -> list[v2.Message]:
    owner = secrets.token_urlsafe(32)
    hello = v2.build_hello(owner, seq=0)
    ack = v2.build_hello_ack(
        owner, seq=1, client_nonce=hello["payload"]["client_nonce"], session_counter=1
    )
    request = ConfirmGate(StopSignal()).request(**PREVIEW, roi_norm_box=BOX)
    return [
        hello,
        ack,
        v2.build_heartbeat(seq=2, client_ts_ms=5000),
        v2.build_heartbeat_ack(seq=3, session_counter=1, phase="idle", grant_active=False),
        v2.build_emergency_stop(seq=4, reason="user_stop"),
        v2.build_resume_from_pause(seq=5),
        v2.build_set_embodiment_level(seq=6, level="L2"),
        v2.build_switch_cartridge(seq=7, cartridge_id="desktop"),
        v2.build_grant_task_scope(
            seq=8, policy="window_allowlist", label="math", allowed_windows=("Calculator",)
        ),
        v2.build_grant_single_match(seq=9, match_label="once"),
        v2.build_confirm_request(seq=10, request=request),
        v2.build_confirm_decision(
            seq=11, confirm_id=request.confirm_id, approved=True, source="physical_key"
        ),
        v2.build_overlay_draw(seq=12, overlay_id="highlight", kind="box", roi_norm_box=BOX),
        v2.build_overlay_clear(seq=13),
        v2.build_task_progress(seq=14, task_id="current", status="running", summary="Reading"),
        v2.build_voice_control(seq=15, enabled=True),
        v2.build_voice_state(seq=16, state="listening"),
        v2.build_user_text_command(seq=17, text="计算乘积"),
        v2.build_state_update(
            seq=18,
            phase="idle",
            session_counter=1,
            grant_active=False,
            grant_id=None,
            is_stopped=False,
            last_stop_reason=None,
            cartridge_id=None,
            embodiment_level="L0",
            takeover_mode="manual",
        ),
        v2.build_safety_alert(
            seq=19,
            severity="hard_stopped",
            phase="stopped",
            reason="user_stop",
            description="Stopped by user",
            requires_manual_reset=True,
        ),
        v2.build_action_event(
            seq=20,
            task_id="current",
            action_id="one",
            action_name="read",
            verify_status="verified",
            session_counter=1,
        ),
        v2.build_error(seq=21, code="unexpected_message", message="Not supported"),
        v2.build_audio_hello(
            owner, seq=0, audio_session_token=ack["payload"]["audio_session_token"]
        ),
    ]


def test_builder_coverage_and_schema() -> None:
    schema = v2.load_protocol_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["properties"]["version"]["const"] == "2.0"
    types = {message["type"] for message in _messages()}
    assert len(types) == 23
    assert types == set(schema["properties"]["type"]["enum"])


@pytest.mark.parametrize("message", _messages(), ids=lambda message: message["type"])
def test_strict_message_round_trip(message: v2.Message) -> None:
    channel = "/v2/audio" if message["type"] == "audio_hello" else "/v2/control"
    other = "/v2/control" if channel == "/v2/audio" else "/v2/audio"
    assert message["version"] == "2.0"
    assert v2.validate_message(json.loads(json.dumps(message)), channel=channel) == message
    with pytest.raises(ProtocolValidationError):
        v2.validate_message(message, channel=other)
    for invalid in (
        {**message, "extra": True},
        {**message, "payload": {**message["payload"], "extra": True}},
        {**message, "version": "1.0"},
        {**message, "seq": -1},
    ):
        with pytest.raises(ProtocolValidationError):
            v2.validate_message(invalid)


def test_strict_scope_and_confirmation_payloads(tmp_path: Path) -> None:
    grant = v2.build_grant_task_scope(
        seq=0, policy="workspace_scoped", label="edit", workspace_path=str(tmp_path)
    )
    assert grant["payload"]["os_sandbox_enforced"] is False
    for changes in ({"os_sandbox_enforced": True}, {"allowed_windows": ["other"]}):
        with pytest.raises(ProtocolValidationError):
            v2.validate_message({**grant, "payload": {**grant["payload"], **changes}})
    with pytest.raises(ProtocolValidationError):
        v2.build_grant_task_scope(seq=1, policy="window_allowlist", label="empty")
    with pytest.raises(ProtocolValidationError):
        v2.build_grant_task_scope(
            seq=1, policy="window_allowlist", label="work", allowed_windows="Editor"
        )
    with pytest.raises(ProtocolValidationError):
        v2.build_set_embodiment_level(seq=2, level="L4")
    request = ConfirmGate(StopSignal(), clock=lambda: 10.25).request(**PREVIEW)
    payload = v2.build_confirm_request(seq=3, request=request)["payload"]
    assert payload["expires_at_mono_ms"] == 40250 and payload["roi_norm_box"] is None
    decision = v2.build_confirm_decision(
        seq=4, confirm_id=request.confirm_id, approved=False, source="ui_click"
    )
    for bad in ({"source": "voice"}, {"confirm_id": "not-a-uuid"}, {"approved": 1}):
        with pytest.raises(ProtocolValidationError):
            v2.validate_message({**decision, "payload": {**decision["payload"], **bad}})
    with pytest.raises(ProtocolValidationError):
        v2.build_confirm_decision(
            seq=5, confirm_id=request.confirm_id, approved=True, source="voice"
        )


def test_roi_scale_is_shared_by_preview_overlay_and_wire_schema() -> None:
    gate = ConfirmGate(StopSignal())
    full = (0, 0, 1000, 1000)
    request = gate.request(**PREVIEW, roi_norm_box=full)
    preview = v2.build_confirm_request(seq=1, request=request)
    overlay = v2.build_overlay_draw(seq=2, overlay_id="box", kind="box", roi_norm_box=full)
    validator = v2.get_protocol_validator()
    for message in (preview, overlay):
        assert message["payload"]["roi_norm_box"] == list(full)
        assert validator.is_valid(message)
        for invalid in (
            (-1, 0, 1000, 1000),
            (0, 0, 1001, 1000),
            (0, 0, 1000, 1001),
            (800, 100, 800, 900),
            (100, 900, 800, 200),
        ):
            with pytest.raises(ValueError):
                gate.request(**PREVIEW, roi_norm_box=invalid)
            payload = {**message["payload"], "roi_norm_box": list(invalid)}
            malformed = {**message, "payload": payload}
            if min(invalid) < 0 or max(invalid) > 1000:
                assert not validator.is_valid(malformed)
            with pytest.raises(ProtocolValidationError):
                v2.validate_message(malformed)


def test_control_and_audio_handshake_binding() -> None:
    owner = secrets.token_urlsafe(32)
    client = secrets.token_hex(16)
    hello = v2.build_hello(owner, seq=0, client_nonce=client, ts_ms=10)["payload"]
    digest = hello["hmac_sha256"]
    expected = hmac.digest(owner.encode(), f"v2:hello:{client}:10".encode(), "sha256")
    assert digest == expected.hex()
    assert v2.verify_hello_hmac(owner, client, 10, digest)
    assert not v2.verify_hello_hmac(owner, client, 11, digest)
    assert not v2.verify_hello_hmac(owner, client, 10, "非 ASCII")
    assert not v2.verify_hello_hmac("", client, 10, digest)
    with pytest.raises(ValueError):
        v2.build_hello("", seq=0)
    ack = v2.build_hello_ack(owner, seq=1, client_nonce=client, session_counter=1, ts_ms=11)
    server = ack["payload"]["server_nonce"]
    token = ack["payload"]["audio_session_token"]
    signature = ack["payload"]["hmac_sha256"]
    expected_text = f"v2:hello_ack:{client}:{server}:{token}:11"
    assert signature == hmac.digest(owner.encode(), expected_text.encode(), "sha256").hex()
    assert v2.verify_hello_ack_hmac(owner, client, server, token, 11, signature)
    assert not v2.verify_hello_ack_hmac(owner, client, server, token + "a", 11, signature)
    audio = v2.build_audio_hello(owner, seq=0, audio_session_token=token, ts_ms=12)
    expected = hmac.digest(owner.encode(), f"v2:audio_hello:{token}:12".encode(), "sha256")
    assert audio["payload"]["hmac_sha256"] == expected.hex()
    now = time.monotonic()
    assert v2.verify_audio_hello(owner, audio, expected_token=token, issued_at_mono=now)
    assert not v2.verify_audio_hello(owner, audio, expected_token=client, issued_at_mono=now)
    assert not v2.verify_audio_hello(owner, ack, expected_token=token, issued_at_mono=now)
    assert not v2.verify_audio_hello(owner, audio, expected_token=token, issued_at_mono=now - 30)
    audio["ts_ms"] += 1
    assert not v2.verify_audio_hello(owner, audio, expected_token=token, issued_at_mono=now)


@pytest.mark.parametrize("kind,rate,channels", [(1, 16000, 1), (2, 24000, 1), (3, 0, 0)])
def test_audio_wire_format(kind: int, rate: int, channels: int) -> None:
    seq = 0xFE010203
    header = v2.pack_audio_header(kind, seq)
    assert len(header) == 11 and header == struct.pack("!BIIH", kind, seq, rate, channels)
    assert header == v2.pack_audio_header(kind, seq, rate, channels)
    samples = b"" if not channels else bytes(320)
    assert v2.unpack_audio_header(header + samples) == (kind, seq, rate, channels)


@pytest.mark.parametrize(
    "values", [(4, 1, 0, 0), (1, 2, 24000, 1), (2, 2, 16000, 1), (1, 2, 16000, 2), (3, 0, 0, 1)]
)
def test_invalid_audio_headers(values: tuple[int, ...]) -> None:
    with pytest.raises(ProtocolValidationError):
        v2.pack_audio_header(*values)
    with pytest.raises(ProtocolValidationError):
        v2.unpack_audio_header(struct.pack("!BIIH", *values))


def test_invalid_audio_lengths_and_sequence() -> None:
    for seq in (-1, 2**32, True):
        with pytest.raises(ProtocolValidationError):
            v2.pack_audio_header(v2.UPLINK_PCM, seq)
    for frame in (
        bytes(10),
        v2.pack_audio_header(v2.DOWNLINK_PCM, 1) + bytes(1),
        v2.pack_audio_header(v2.FLUSH_PLAYBACK, 2) + bytes(2),
    ):
        with pytest.raises(ProtocolValidationError):
            v2.unpack_audio_header(frame)


@pytest.mark.parametrize(
    "phase", [MatchPhase.END_SCREEN, MatchPhase.IDLE, MatchPhase.STOPPED, MatchPhase.HARD_STOPPED]
)
def test_single_match_grant_is_not_reusable(phase: MatchPhase) -> None:
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grant = grants.issue("single_match", "once")
    assert grants.validate(grant.grant_id)
    assert not grants.is_window_allowed("Calculator")
    assert not grants.validate(None)
    with pytest.raises(FrozenInstanceError):
        grant.label = "again"
    grants.on_phase_transition(MatchPhase.AUTHORIZED)
    assert grants.current_grant() is grant
    grants.on_phase_transition(phase)
    assert not grants.validate(grant.grant_id)
    assert grants.last_revoke_reason == f"phase_transition:{phase}"
    assert grants.issue("single_match", "once").grant_id != grant.grant_id


def test_window_grant_session_replacement_and_stop(tmp_path: Path) -> None:
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grant = grants.issue("window_allowlist", "work", allowed_windows=("Editor", "Calendar"))
    assert grants.is_window_allowed("Editor")
    assert not grants.is_window_allowed(None)
    assert not grants.is_window_allowed("editor")
    assert not grants.is_window_allowed("Editor - other")
    assert not grants.is_workspace_path_allowed(tmp_path)
    other = grants.issue("window_allowlist", "next", allowed_windows=("Calendar",))
    assert not grants.validate(grant.grant_id, window_title="Calendar")
    assert grants.validate(other.grant_id, window_title="Calendar")
    stop.trigger_stop("physical_input")
    assert grants.current_grant() is None
    assert grants.last_revoke_reason == "physical_input"
    with pytest.raises(InterruptedError):
        grants.issue("single_match", "stopped")
    stop.reset_for_new_session()
    assert not grants.validate(other.grant_id)
    fresh = grants.issue("single_match", "fresh")
    assert fresh.session_counter == stop.session_counter
    stop.reset_for_new_session()
    assert not grants.validate(fresh.grant_id)


def test_workspace_grant_checks_resolved_path_components(tmp_path: Path) -> None:
    grants = TaskScopeGrantManager(StopSignal())
    root = tmp_path / "work"
    root.mkdir()
    grant = grants.issue("workspace_scoped", "edit", workspace_path=root)
    assert not grant.os_sandbox_enforced
    assert grants.is_workspace_path_allowed(root)
    assert not grants.is_workspace_path_allowed(None)
    assert grants.validate(grant.grant_id, workspace_path=root / "sub" / "new.txt")
    assert not grants.is_window_allowed("Editor")
    for path in (root / ".." / "secret", tmp_path / "work-copy", Path("relative")):
        assert not grants.is_workspace_path_allowed(path)
    grants.revoke("user_revoked")
    assert not grants.is_workspace_path_allowed(root)
    assert grants.last_revoke_reason == "user_revoked"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"policy": "other"},
        {"policy": "window_allowlist"},
        {"policy": "window_allowlist", "allowed_windows": (" ",)},
        {"policy": "workspace_scoped"},
        {"policy": "workspace_scoped", "workspace_path": "relative"},
        {"policy": "single_match", "allowed_windows": ("Editor",)},
        {"policy": "single_match", "workspace_path": ""},
    ],
)
def test_grants_reject_ambiguous_scope(kwargs: dict[str, object]) -> None:
    grants = TaskScopeGrantManager(StopSignal())
    with pytest.raises(ValueError):
        grants.issue(label="test", **kwargs)
    with pytest.raises(ValueError):
        grants.issue("single_match", "  ")
    assert grants.current_grant() is None


def test_overlapping_leases_hold_strict_until_last_tail_expires() -> None:
    transitions: list[str] = []
    restored = threading.Event()

    def transition(mode: str) -> None:
        transitions.append(mode)
        if mode == "manual":
            restored.set()

    manager = PhysicalInputLeaseManager(
        StopSignal(), on_mode_change=transition, escalate_to_strict=True
    )
    outer = manager.acquire()
    with manager.acquire() as inner:
        outer.release()
        outer.release()
        assert inner.active and not outer.active
        assert manager.effective_mode == "strict"
    assert manager.effective_mode == "strict"
    with manager.acquire() as last:
        assert last.active
        assert not restored.wait(0.35)
        start = time.monotonic()
    assert restored.wait(2)
    assert time.monotonic() - start >= 0.29
    assert manager.effective_mode == "manual"
    assert transitions == ["strict", "manual"]


def test_stop_preempts_lease_and_stale_release_cannot_disarm_new_lease() -> None:
    stop = StopSignal()
    transitions: list[str] = []
    manager = PhysicalInputLeaseManager(
        stop, on_mode_change=transitions.append, escalate_to_strict=True
    )
    old = manager.acquire()
    stop.trigger_stop("key")
    assert not old.active and manager.effective_mode == "manual"
    with pytest.raises(InterruptedError):
        manager.acquire()
    stop.reset_for_new_session()
    with manager.acquire() as current:
        old.release()
        assert current.active and manager.effective_mode == "strict"
    assert manager.effective_mode == "strict"
    stop.trigger_stop("tail takeover")
    assert transitions == ["strict", "manual", "strict", "manual"]


def test_lease_handle_cannot_be_entered_twice() -> None:
    stop = StopSignal()
    transitions: list[str] = []
    manager = PhysicalInputLeaseManager(
        stop, on_mode_change=transitions.append, escalate_to_strict=True
    )
    with manager.acquire() as lease:
        with pytest.raises(RuntimeError, match="already entered"), lease:
            pytest.fail("Re-entering the same handle must not release the outer lease")
        assert lease.active and transitions == ["strict"]
    assert not lease.active and manager.effective_mode == "strict"
    stop.trigger_stop("cleanup")


@pytest.mark.parametrize("tail", [0, 0.01, 0.299999, float("nan"), float("inf")])
def test_runtime_rejects_unsafe_lease_tail(tail: float) -> None:
    with pytest.raises(ValueError, match="tail_settle_s"):
        PhysicalInputLeaseManager(StopSignal(), on_mode_change=Mock(), tail_settle_s=tail)
    with pytest.raises(ValueError, match="tail_settle_s"):
        CoreSafetyRuntime(tail_settle_s=tail)


def test_strict_base_and_interruption_during_guard_activation() -> None:
    stop = StopSignal()
    changes: list[str] = []
    strict = PhysicalInputLeaseManager(stop, takeover_mode="strict", on_mode_change=changes.append)
    with strict.acquire():
        assert strict.effective_mode == "strict"
    assert not changes and strict.effective_mode == "strict"

    def interrupt(mode: str) -> None:
        if mode == "strict":
            stop.trigger_stop("key")

    manager = PhysicalInputLeaseManager(
        stop, on_mode_change=interrupt, escalate_to_strict=True
    )
    with pytest.raises(InterruptedError):
        manager.acquire()
    assert manager.effective_mode == "manual"
    with pytest.raises(ValueError):
        PhysicalInputLeaseManager(stop, on_mode_change=interrupt, tail_settle_s=-1)


@pytest.mark.parametrize("approved", [True, False])
def test_confirm_decision_is_single_use_and_voice_is_not_a_source(approved: bool) -> None:
    gate = ConfirmGate(StopSignal())
    first = gate.request(**PREVIEW, roi_norm_box=BOX)
    second = gate.request(**PREVIEW)
    assert UUID(first.confirm_id).version == 4 and first.confirm_id != second.confirm_id
    with pytest.raises(ValueError):
        gate.decide(first.confirm_id, approved=True, source="voice")
    with pytest.raises(ValueError):
        gate.decide(first.confirm_id, approved="false", source="ui_click")
    result = gate.decide(first.confirm_id, approved=approved, source="ui_click")
    assert result == ("approved" if approved else "denied")
    assert gate.decide(first.confirm_id, approved=True, source="physical_key") == "already_consumed"
    gate.cancel_all()
    assert gate.decide(second.confirm_id, approved=True, source="ui_click") == "already_consumed"


def test_confirm_decisions_are_atomic_under_contention() -> None:
    gate = ConfirmGate(StopSignal())
    request = gate.request(**PREVIEW)
    barrier = threading.Barrier(8)

    def race(index: int) -> str:
        barrier.wait(timeout=3)
        return gate.decide(request.confirm_id, approved=index % 2 == 0, source="physical_key")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(race, range(8)))
    assert results.count("already_consumed") == 7
    assert results.count("approved") + results.count("denied") == 1


def test_confirm_exact_deadline_and_session_boundary() -> None:
    now = 5.0
    stop = StopSignal()
    gate = ConfirmGate(stop, clock=lambda: now)
    request = gate.request(**PREVIEW)
    assert request.expires_at_mono == 35.0
    now = 35.0
    for _ in range(2):
        assert gate.decide(request.confirm_id, approved=True, source="ui_click") == "expired"
    stale = gate.request(**PREVIEW)
    stop.reset_for_new_session()
    assert gate.decide(stale.confirm_id, approved=True, source="ui_click") == "cancelled"
    with pytest.raises(ValueError):
        gate.request(**PREVIEW, timeout_s=float("nan"))
    with pytest.raises(ValueError):
        gate.request(**PREVIEW, roi_norm_box=(0, 0, 1001, 1))


def test_expired_status_survives_later_timeouts_and_session_changes() -> None:
    now = 0.0
    stop = StopSignal()
    gate = ConfirmGate(stop, clock=lambda: now)
    first = gate.request(**PREVIEW)
    for _ in range(1025):
        now += 30.0
        gate.request(**PREVIEW)
    stop.trigger_stop("end")
    stop.reset_for_new_session()
    assert gate.decide(first.confirm_id, approved=True, source="ui_click") == "expired"


async def test_async_confirmation_timeout_and_immediate_publish_response() -> None:
    gate = ConfirmGate(StopSignal())
    requests: list[ConfirmRequest] = []
    result = await gate.request_and_wait(**PREVIEW, on_request=requests.append, timeout_s=0.02)
    assert result == "expired"
    assert gate.decide(requests[0].confirm_id, approved=True, source="physical_key") == "expired"

    def answer(request: ConfirmRequest) -> None:
        gate.decide(request.confirm_id, approved=True, source="physical_key")

    assert await gate.request_and_wait(**PREVIEW, on_request=answer) == "approved"


async def test_async_confirmation_stop_wakes_waiter_from_another_thread() -> None:
    stop = StopSignal()
    gate = ConfirmGate(stop)
    queue: asyncio.Queue[ConfirmRequest] = asyncio.Queue()
    waiter = asyncio.create_task(gate.request_and_wait(**PREVIEW, on_request=queue.put_nowait))
    request = await asyncio.wait_for(queue.get(), 1)
    await asyncio.to_thread(stop.trigger_stop, "user_stop")
    assert await asyncio.wait_for(waiter, 0.5) == "cancelled"
    assert gate.decide(request.confirm_id, approved=True, source="ui_click") == "already_consumed"
    with pytest.raises(InterruptedError):
        gate.request(**PREVIEW)


async def test_cancelled_caller_leaves_no_approvable_request() -> None:
    gate = ConfirmGate(StopSignal())
    queue: asyncio.Queue[ConfirmRequest] = asyncio.Queue()
    waiter = asyncio.create_task(gate.request_and_wait(**PREVIEW, on_request=queue.put_nowait))
    request = await asyncio.wait_for(queue.get(), 1)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert gate.decide(request.confirm_id, approved=True, source="ui_click") == "already_consumed"


async def test_stop_cleanup_serializes_with_reauthorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = CoreSafetyRuntime(escalate_to_strict=True)
    await runtime.start()
    paused = threading.Barrier(2, timeout=3)
    resume = threading.Barrier(2, timeout=3)
    disarm = runtime.heartbeat_watchdog.disarm

    def pause_after_generation_check() -> None:
        paused.wait()
        resume.wait()
        disarm()

    try:
        runtime.authorize("single_match", "old")
        with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patches:
            patches.setattr(runtime.heartbeat_watchdog, "disarm", pause_after_generation_check)
            stopped = pool.submit(runtime.trigger_emergency_stop, "old_stop")
            paused.wait()
            try:
                assert runtime.stop_signal.is_stopped
                assert not runtime._lifecycle_lock.acquire(blocking=False)
            finally:
                resume.wait()
            grant = runtime.authorize("window_allowlist", "new", allowed_windows=("Editor",))
            with runtime.physical_input(grant.grant_id, "Editor") as lease:
                assert stopped.result(timeout=3) < grant.session_counter
                assert runtime.grant_manager.validate(grant.grant_id) and lease.active
                assert runtime.heartbeat_watchdog.is_armed and runtime.input_guard.is_armed
                assert runtime.strict_guard is not None and runtime.strict_guard.is_armed
    finally:
        await runtime.stop()


@pytest.mark.parametrize("mode", ["manual", "strict"])
async def test_late_native_cleanup_cannot_disarm_next_lease(mode: str) -> None:
    runtime = CoreSafetyRuntime(takeover_mode=mode, escalate_to_strict=(mode == "manual"))
    await runtime.start()
    barrier = threading.Barrier(2, timeout=3)

    def pause_before_native_return(_reason: str, _session: int) -> None:
        barrier.wait()
        barrier.wait()

    try:
        guard = runtime.strict_guard
        assert guard is not None
        old = runtime.authorize("window_allowlist", "old", allowed_windows=("Editor",))
        old_lease = runtime.physical_input(old.grant_id, "Editor")
        runtime.stop_signal.register_callback(pause_before_native_return)
        with ThreadPoolExecutor(max_workers=1) as pool:
            stopped = pool.submit(guard.dispatch_key_down, 65, 1)
            barrier.wait()
            runtime.stop_signal.unregister_callback(pause_before_native_return)
            assert not old_lease.active and not guard.is_armed
            fresh = runtime.authorize("window_allowlist", "new", allowed_windows=("Editor",))
            with runtime.physical_input(fresh.grant_id, "Editor") as lease:
                barrier.wait()
                assert stopped.result(timeout=3) == "physical_key:0x41"
                assert runtime.grant_manager.validate(fresh.grant_id) and lease.active
                assert runtime.heartbeat_watchdog.is_armed and runtime.input_guard.is_armed
                takeover = guard.dispatch_mouse_relative(7, 0, 1)
                assert takeover == "physical_mouse_move"
                assert not lease.active
    finally:
        runtime.stop_signal.unregister_callback(pause_before_native_return)
        await runtime.stop()


async def test_runtime_mouse_and_key_takeover_including_tail() -> None:
    runtime = CoreSafetyRuntime(escalate_to_strict=True)
    with pytest.raises(RuntimeError):
        runtime.authorize("single_match", "not started")
    await runtime.start()
    try:
        guard = runtime.strict_guard
        assert guard is not None
        grant = runtime.authorize("window_allowlist", "work", allowed_windows=("Editor",))
        assert runtime.heartbeat_watchdog.is_armed and runtime.input_guard.is_armed
        assert guard.dispatch_key_down(65, 1) is None
        with pytest.raises(PermissionError):
            runtime.physical_input(grant.grant_id, "Editor - other")
        with pytest.raises(PermissionError):
            runtime.physical_input(grant.grant_id, None)
        with runtime.physical_input(grant.grant_id, "Editor") as lease:
            assert runtime.input_guard.is_armed and guard.is_armed
            assert guard.dispatch_mouse_relative(100, 0, 0) is None
            assert guard.dispatch_mouse_relative(6, 0, 1) is None
            assert guard.dispatch_mouse_relative(1, 0, 1) == "physical_mouse_move"
            assert runtime.stop_signal.is_stopped and not lease.active
        assert not runtime.heartbeat_watchdog.is_armed
        assert runtime.grant_manager.current_grant() is None
        fresh = runtime.authorize("window_allowlist", "work", allowed_windows=("Editor",))
        with runtime.physical_input(fresh.grant_id, "Editor"):
            assert guard.dispatch_key_down(65, 0) is None
        assert guard.dispatch_key_down(65, 1) == "physical_key:0x41"
        assert runtime.stop_signal.is_stopped and not guard.is_armed
    finally:
        await runtime.stop()
    assert not runtime.input_guard.is_running
    assert runtime.strict_guard is not None and not runtime.strict_guard.is_running


async def test_runtime_watchdog_revokes_scope_and_cancels_confirmations() -> None:
    runtime = CoreSafetyRuntime(heartbeat_timeout_s=0.06, takeover_mode="strict")
    await runtime.start()
    try:
        runtime.authorize("single_match", "once")
        assert runtime.strict_guard is runtime.input_guard
        assert runtime.record_heartbeat() > 0
        result = await asyncio.wait_for(
            runtime.confirm_gate.request_and_wait(**PREVIEW, on_request=lambda _request: None), 1
        )
        assert result == "cancelled"
        assert runtime.stop_signal.last_reason == "heartbeat_timeout"
        assert runtime.grant_manager.current_grant() is None
        assert not runtime.input_guard.is_armed
    finally:
        await runtime.stop()


async def test_runtime_existing_executor_uses_session_and_single_match_scope() -> None:
    target = TargetSignature("target")
    perception = Mock()
    perception.get_latest_snapshot.return_value = StateSnapshot(
        1, 1, MatchPhase.AUTHORIZED, time.monotonic(), {target.label: target}
    )
    touch = IdempotentTouchGuard(MockEmulatorDriver())
    runtime = CoreSafetyRuntime(touch_guard=touch, perception=perception)
    await runtime.start()
    try:
        executor = runtime.executor
        assert executor is not None and executor.is_running
        grant = runtime.authorize("single_match", "once")
        action = ActionEnvelope(
            action_id="tap",
            action=SemanticAction(ActionKind.TAP, "tap", 1, 1),
            expected_session=grant.session_counter,
            frame_id=1,
            state_revision=1,
            expected_phase=MatchPhase.AUTHORIZED,
            expires_at_monotonic=time.monotonic() + 3,
            target_identity=target,
            grant_id=grant.grant_id,
        )
        record = await asyncio.wrap_future(executor.submit(action))
        assert record.status is VerifyStatus.VERIFIED and touch.touch_down_calls == 1
        runtime.on_phase_observed(MatchPhase.END_SCREEN)
        assert runtime.grant_manager.current_grant() is None
        assert not runtime.heartbeat_watchdog.is_armed
        fresh = runtime.authorize("window_allowlist", "work", allowed_windows=("Editor",))
        scoped = replace(action, grant_id=fresh.grant_id, expected_session=fresh.session_counter)
        rejected = await asyncio.wrap_future(executor.submit(scoped))
        assert rejected.cancel_reason == "grant_invalid" and touch.touch_down_calls == 1
    finally:
        await runtime.stop()


def test_core_has_no_cartridge_specific_vocabulary() -> None:
    core = Path(__file__).resolve().parents[1] / "lingpaw" / "core"
    forbidden = re.compile(
        r"doudizhu|斗地主|地主|王炸|欢乐豆|jcc|hextech|satchel|carousel|金铲铲|海克斯",
        re.IGNORECASE,
    )
    sources = list(core.rglob("*.py"))
    assert sources
    assert not [path for path in sources if forbidden.search(path.read_text(encoding="utf-8"))]
