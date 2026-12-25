"""Wave 3 Brain v3 end-to-end integration tests.

Verifies:
1. Multi-cartridge registration (WindowsDesktopCartridge, AcpCodingCartridge, JccS19Cartridge)
   and hot-switching over /v2/control via V3RuntimeBundle.
2. Real RestrictedPTCRunner + HostToolProxy execution against WindowsDesktopCartridge:
   - read-only tool returns pass sanitize_tool_return;
   - idempotent nav triggers PhysicalInputLease (strict takeover during dispatch);
   - sensitive/mutating action pauses at ConfirmGate, rejects "voice", and succeeds on "ui_click".
3. DualDecoupledOrchestrator + QwenAudioLiveAdapter barge-in flushing playback and cancelling
   active tasks cleanly.
4. emergency_stop across /v2/control + /v2/audio stopping active tasks, revoking grants,
   interrupting voice playback, and emitting 0x03 FLUSH_PLAYBACK.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import socket
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import uvicorn
import websockets
from numpy.typing import NDArray
from pydantic import SecretStr

from lingpaw.cartridges.acp_coding.cartridge import AcpCodingCartridge
from lingpaw.cartridges.jcc_s19.cartridge import JccS19Cartridge
from lingpaw.cartridges.windows_desktop.capture import (
    DesktopWindowCapturer,
    PrintWindowOutcome,
)
from lingpaw.cartridges.windows_desktop.cartridge import WindowsDesktopCartridge
from lingpaw.cartridges.windows_desktop.models import (
    ClientRect,
    UiaActionResult,
    UiaControl,
    UiaQueryResult,
    WindowGeometry,
)
from lingpaw.cartridges.windows_desktop.pointer_fallback import DualTierEffectExecutor
from lingpaw.cartridges.windows_desktop.safety_rules import DesktopSafetyGuard
from lingpaw.core.orchestrator.runtime import DualDecoupledOrchestrator, ThreeWayMixedRouter
from lingpaw.core.ptc.host_proxy import sanitize_tool_return
from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime, create_v3_app
from lingpaw.core.voice.base import AudioFrameType, decode_audio_frame
from lingpaw.core.voice.qwen_live import QwenAudioLiveAdapter, QwenLiveConfig
from lingpaw.server import protocol_v2 as v2
from lingpaw.server.ws_server import BrainApp

TEST_OWNER_TOKEN = "c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3"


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


class _FakeCaptureBackend:
    def __init__(self, geometry: WindowGeometry) -> None:
        self.geometry = geometry
        self.frame_value = 32

    def ensure_pmv2(self) -> bool:
        return True

    def get_window_geometry(self, hwnd: int) -> WindowGeometry:
        assert hwnd == self.geometry.hwnd
        return self.geometry

    def get_active_window(self) -> WindowGeometry:
        return self.geometry

    def window_from_point(self, _x_phys: int, _y_phys: int) -> int:
        return self.geometry.hwnd

    def root_window(self, hwnd: int) -> int:
        return hwnd

    def print_window(self, _hwnd: int, width: int, height: int) -> PrintWindowOutcome:
        frame = np.full((max(1, height), max(1, width), 3), self.frame_value, dtype=np.uint8)
        return PrintWindowOutcome(frame_bgr=frame, api_ok=True, is_all_black=False)

    def screen_crop(self, rect: ClientRect) -> NDArray[np.uint8] | None:
        w = max(1, rect[2] - rect[0])
        h = max(1, rect[3] - rect[1])
        return np.full((h, w, 3), self.frame_value, dtype=np.uint8)


class _FakeUiaClient:
    def __init__(self, controls: tuple[UiaControl, ...], backend: _FakeCaptureBackend) -> None:
        self._controls = controls
        self._backend = backend
        self.values: dict[str, str] = {"display_text": "0"}
        self.invocations: list[str] = []

    def scan_controls(
        self,
        hwnd: int,
        *,
        client_rect: ClientRect | None = None,
        bypass_cache: bool = False,
    ) -> UiaQueryResult:
        _ = (client_rect, bypass_cache)
        return UiaQueryResult(hwnd=hwnd, controls=self._controls)

    def invoke(self, _hwnd: int, aid: str, *, name: str = "") -> UiaActionResult:
        _ = name
        self.invocations.append(aid)
        self._backend.frame_value = (self._backend.frame_value + 40) % 255
        return UiaActionResult(ok=True, action="invoke", aid=aid)

    def set_value(self, _hwnd: int, aid: str, value: str, *, name: str = "") -> UiaActionResult:
        _ = name
        self.values[aid] = value
        self._backend.frame_value = (self._backend.frame_value + 50) % 255
        return UiaActionResult(ok=True, action="set_value", aid=aid, value=value)

    def get_text(self, _hwnd: int, aid: str, *, name: str = "") -> UiaActionResult:
        _ = name
        return UiaActionResult(ok=True, action="get_text", aid=aid, value=self.values.get(aid, ""))


class _RecordingPhysicalDriver:
    def __init__(self, core_runtime: Any) -> None:
        self._core_runtime = core_runtime
        self.clicks: list[tuple[int, int, str]] = []
        self.drags: list[tuple[int, int, int, int]] = []
        self.scrolls: list[tuple[int, int, int]] = []
        self.keys: list[str] = []

    def click(self, x_phys: int, y_phys: int) -> None:
        mode = self._core_runtime.physical_leases.effective_mode
        self.clicks.append((x_phys, y_phys, mode))

    def drag(self, x1_phys: int, y1_phys: int, x2_phys: int, y2_phys: int) -> None:
        self.drags.append((x1_phys, y1_phys, x2_phys, y2_phys))

    def scroll(self, x_phys: int, y_phys: int, delta: int) -> None:
        self.scrolls.append((x_phys, y_phys, delta))

    def send_keys(self, keys: str) -> None:
        self.keys.append(keys)


def _build_three_cartridges(
    bundle_core: Any, tmp_path: Path
) -> tuple[WindowsDesktopCartridge, AcpCodingCartridge, JccS19Cartridge]:
    workspace = tmp_path / "acp_ws"
    workspace.mkdir(exist_ok=True)
    desktop = WindowsDesktopCartridge(
        safety_guard=DesktopSafetyGuard(bundle_core.grant_manager, bundle_core.confirm_gate),
        stop_signal=bundle_core.stop_signal,
    )
    acp = AcpCodingCartridge(
        command=(sys.executable, "-c", "pass"),
        workspace_path=workspace,
        stop_signal=bundle_core.stop_signal,
        cli_read_only=True,
    )
    jcc = JccS19Cartridge()
    return desktop, acp, jcc


@pytest.mark.asyncio
async def test_v3_bootstrap_registers_and_hot_switches_all_three_cartridges_over_v2(
    tmp_path: Path,
) -> None:
    """V3RuntimeBundle registers Desktop + ACP + JCC and hot-switches over /v2/control."""
    bundle = build_v3_runtime(takeover_mode="manual")
    desktop, acp, jcc = _build_three_cartridges(bundle.core_runtime, tmp_path)
    for cartridge in (desktop, acp, jcc):
        bundle.register_cartridge(cartridge)
    bundle.switch_cartridge("windows_desktop")

    app = create_v3_app(
        TEST_OWNER_TOKEN,
        v3_bundle=bundle,
        manage_runtime_lifecycle=True,
    )

    async with (
        _run_uvicorn(app) as port,
        websockets.connect(f"ws://127.0.0.1:{port}/v2/control") as ws,
    ):
        await ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
        ack = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
        assert ack["type"] == "hello_ack"
        init_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
        assert init_state["payload"]["cartridge_id"] == "windows_desktop"

        for seq, target_id in enumerate(("acp_coding", "jcc_s19", "windows_desktop"), start=1):
            await ws.send(json.dumps(v2.build_switch_cartridge(seq=seq, cartridge_id=target_id)))
            state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
            assert state["type"] == "state_update"
            assert state["payload"]["cartridge_id"] == target_id
            assert bundle.registry.active is not None
            assert bundle.registry.active.manifest.cartridge_id == target_id

        # Switching to an unregistered cartridge returns a structured error and keeps current active
        await ws.send(json.dumps(v2.build_switch_cartridge(seq=10, cartridge_id="unknown_cart")))
        err = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
        assert err["type"] == "error"
        assert err["payload"]["code"] == "unknown_cartridge"
        assert bundle.registry.active is not None
        assert bundle.registry.active.manifest.cartridge_id == "windows_desktop"

        # Prefix-locked ledger recorded all valid switches as text receipts
        history_text = " ".join(m["content"] for m in bundle.ledger.messages[1:])
        assert "[CartridgeSwitched: acp_coding]" in history_text
        assert "[CartridgeSwitched: jcc_s19]" in history_text
        assert "[CartridgeSwitched: windows_desktop]" in history_text


@pytest.mark.asyncio
async def test_v3_ptc_runner_desktop_readonly_lease_and_ui_only_confirm_gate() -> None:
    """PTC + HostToolProxy executes Desktop read-only, leased nav, and UI-only ConfirmGate."""
    bundle = build_v3_runtime(takeover_mode="manual")
    geom = WindowGeometry(
        hwnd=0x2001,
        title="Calculator",
        class_name="ApplicationFrameWindow",
        client_rect=(100, 100, 500, 500),
        window_rect=(92, 68, 508, 508),
        per_monitor_v2=True,
    )
    controls = (
        UiaControl(
            aid="display_text",
            name="Display",
            role="Text",
            norm_xy=(500, 150),
            norm_box=(100, 80, 900, 220),
            patterns=("Value",),
        ),
        UiaControl(
            aid="edit_note",
            name="Memo",
            role="Edit",
            norm_xy=(500, 500),
            norm_box=(100, 420, 900, 580),
            patterns=("Value",),
        ),
    )
    backend = _FakeCaptureBackend(geom)
    capturer = DesktopWindowCapturer(backend)
    uia = _FakeUiaClient(controls, backend)
    driver = _RecordingPhysicalDriver(bundle.core_runtime)
    executor = DualTierEffectExecutor(
        driver=driver,
        lease_manager=bundle.core_runtime.physical_leases,
        stop_signal=bundle.core_runtime.stop_signal,
        default_settle_ms=0,
        async_button_settle_ms=0,
        wait_fn=lambda _s: False,
    )
    desktop = WindowsDesktopCartridge(
        safety_guard=DesktopSafetyGuard(
            bundle.core_runtime.grant_manager,
            bundle.core_runtime.confirm_gate,
        ),
        capturer=capturer,
        uia_client=uia,
        executor=executor,
        stop_signal=bundle.core_runtime.stop_signal,
        target_hwnd=geom.hwnd,
    )
    bundle.register_cartridge(desktop)
    bundle.switch_cartridge("windows_desktop")

    app = create_v3_app(
        TEST_OWNER_TOKEN,
        v3_bundle=bundle,
        manage_runtime_lifecycle=True,
    )

    async with (
        _run_uvicorn(app) as port,
        websockets.connect(f"ws://127.0.0.1:{port}/v2/control") as ws,
    ):
        await ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
        _ = await ws.recv()  # hello_ack
        _ = await ws.recv()  # initial state_update

        # Authorize window_allowlist grant over /v2/control
        await ws.send(
            json.dumps(
                v2.build_grant_task_scope(
                    seq=1,
                    policy="window_allowlist",
                    label="calc_ptc",
                    allowed_windows=("Calculator",),
                )
            )
        )
        grant_state = v2.validate_message(json.loads(await ws.recv()), channel="/v2/control")
        assert grant_state["payload"]["grant_active"] is True

        _jpeg, latest_meta, events = await desktop.capture_and_extract()
        assert events == []

        # Push confirm_request onto /v2/control when ConfirmGate opens
        loop = asyncio.get_running_loop()
        confirm_pushed = asyncio.Event()
        pushed_tasks: list[asyncio.Task[int]] = []

        def _broadcast_confirm(req: Any) -> None:
            task = loop.create_task(app.broadcast_confirm_request(req))
            pushed_tasks.append(task)
            confirm_pushed.set()

        runner = bundle.build_ptc_runner(
            cartridge_id="windows_desktop",
            latest_meta=latest_meta,
            on_confirm_request=_broadcast_confirm,
            confirm_timeout_s=5.0,
            loop=loop,
        )

        # Script exercises: read-only -> leased idempotent_nav -> mutating ConfirmGate action
        script = (
            "ctrls = ctx.list_controls()\n"
            'txt = ctx.uia_text("display_text")\n'
            "nav = ctx.pointer_click(500, 500)\n"
            'mut = ctx.uia_set_value("edit_note", "42")\n'
            "count = len(ctrls)\n"
            't = txt["text"]\n'
            'ns = nav["status"]\n'
            'ms = mut["status"]\n'
            'ctx.done(f"n={count} t={t} nav={ns} mut={ms}")\n'
        )
        ptc_task = asyncio.create_task(runner.run_async(script))

        # Wait for ConfirmGate to pause at uia_set_value and push confirm_request over /v2/control
        await asyncio.wait_for(confirm_pushed.wait(), timeout=2.0)
        confirm_msg = v2.validate_message(
            json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)),
            channel="/v2/control",
        )
        assert confirm_msg["type"] == "confirm_request"
        confirm_id = confirm_msg["payload"]["confirm_id"]
        assert not ptc_task.done()

        # Verify read-only return is sanitized primitives & pointer_click ran under manual lease
        # (v4.0 default escalate_to_strict=False keeps mouse movement free of false interrupts).
        assert sanitize_tool_return(desktop.get_ptc_toolbox()["list_controls"].handler()) == [
            c.to_primitive_dict() for c in controls
        ]
        assert len(driver.clicks) == 1
        assert driver.clicks[0] == (300, 300, "manual")

        # Voice confirmation MUST be rejected while PTC script stays paused
        await ws.send(
            json.dumps(
                {
                    "version": "2.0",
                    "type": "confirm_decision",
                    "seq": 2,
                    "ts_ms": 1700000000100,
                    "payload": {
                        "confirm_id": confirm_id,
                        "approved": True,
                        "source": "voice",
                    },
                }
            )
        )
        err_msg = v2.validate_message(
            json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)),
            channel="/v2/control",
        )
        assert err_msg["type"] == "error"
        assert err_msg["payload"]["code"] == "invalid_confirm_source"
        assert not ptc_task.done()
        assert "edit_note" not in uia.values

        # Approve via ui_click -> PTC completes and mutates control
        await ws.send(
            json.dumps(
                v2.build_confirm_decision(
                    seq=3,
                    confirm_id=confirm_id,
                    approved=True,
                    source="ui_click",
                )
            )
        )
        _ = v2.validate_message(
            json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)),
            channel="/v2/control",
        )

        report = await asyncio.wait_for(ptc_task, timeout=3.0)
        await asyncio.gather(*pushed_tasks)
        assert report.ok is True
        assert report.done_summary == "n=2 t=0 nav=verified mut=verified"
        assert uia.values["edit_note"] == "42"


@pytest.mark.asyncio
async def test_v3_orchestrator_and_qwen_live_barge_in_flushes_audio_and_cancels_task() -> None:
    """QwenAudioLiveAdapter barge-in flushes playback (0x03) and cancels active task cleanly."""
    bundle = build_v3_runtime(takeover_mode="manual")
    adapter = QwenAudioLiveAdapter(
        QwenLiveConfig(
            api_key=SecretStr("sk-test-qwen-secret"),
            workspace_id="ws-demo-01",
        )
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _long_ptc_runner(_req: str) -> str:
        started.set()
        try:
            await asyncio.sleep(30.0)
            return "never"
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def _noop_runner(_req: str) -> str:
        return "ok"

    router = ThreeWayMixedRouter(
        narrow_tools={"get_task_status": _noop_runner},
        ptc_runner=_long_ptc_runner,
        spawn_task=_noop_runner,
        authorize=lambda _name, _req: True,
    )
    orchestrator = DualDecoupledOrchestrator(
        adapter,
        router,
        bundle.core_runtime.stop_signal,
        coalesce_ms=10.0,
        silence_ms=10.0,
    )
    bundle.attach_orchestrator(orchestrator)

    try:
        task = orchestrator.dispatch("ptc", "run desktop workflow")
        await asyncio.wait_for(started.wait(), timeout=1.0)

        # Simulate Qwen downlink 24 kHz PCM queued for playback
        pcm_chunk = b"\x01\x02" * 240
        adapter._receive(
            json.dumps(
                {
                    "type": "session.output_audio.delta",
                    "delta": base64.b64encode(pcm_chunk).decode("ascii"),
                }
            )
        )

        # Barge-in: speech_started immediately flushes playback queue and emits 0x03 FLUSH_PLAYBACK
        adapter._receive(
            json.dumps(
                {
                    "type": "input_audio_buffer.speech_started",
                    "audio_start_ms": 1000,
                }
            )
        )
        flush_bytes = await asyncio.wait_for(adapter.next_playback_frame(), timeout=1.0)
        flush_frame = decode_audio_frame(flush_bytes)
        assert flush_frame.frame_type is AudioFrameType.FLUSH_PLAYBACK
        assert flush_frame.sample_rate_hz == 0
        assert flush_frame.channels == 0
        assert flush_frame.payload == b""

        # Final cancel utterance (>= 250ms speech) cancels the active orchestrator task cleanly
        adapter._receive(
            json.dumps(
                {
                    "type": "input_audio_buffer.speech_stopped",
                    "audio_end_ms": 1450,
                }
            )
        )
        adapter._receive(json.dumps({"type": "session.input_transcript.delta", "delta": "别动了"}))
        adapter._receive(json.dumps({"type": "session.input_transcript.done"}))

        await asyncio.wait_for(cancelled.wait(), timeout=1.0)
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await bundle.stop()


@pytest.mark.asyncio
async def test_v3_emergency_stop_across_control_and_audio_cancels_task_revokes_grant_and_flushes(
) -> None:
    """/v2/control emergency_stop stops active tasks, revokes grants, and emits 0x03 on audio."""
    bundle = build_v3_runtime(takeover_mode="manual")
    adapter = QwenAudioLiveAdapter(
        QwenLiveConfig(
            api_key=SecretStr("sk-test-qwen-secret-2"),
            workspace_id="ws-demo-02",
        )
    )
    task_started = asyncio.Event()
    task_cancelled = asyncio.Event()

    async def _slow_task(_req: str) -> str:
        task_started.set()
        try:
            await asyncio.sleep(30.0)
            return "never"
        except asyncio.CancelledError:
            task_cancelled.set()
            raise

    async def _noop(_req: str) -> str:
        return "ok"

    router = ThreeWayMixedRouter(
        narrow_tools={"get_task_status": _noop},
        ptc_runner=_slow_task,
        spawn_task=_noop,
        authorize=lambda _n, _r: True,
    )
    orchestrator = DualDecoupledOrchestrator(
        adapter,
        router,
        bundle.core_runtime.stop_signal,
        coalesce_ms=10.0,
        silence_ms=10.0,
    )
    bundle.attach_orchestrator(orchestrator)

    app = create_v3_app(
        TEST_OWNER_TOKEN,
        v3_bundle=bundle,
        manage_runtime_lifecycle=True,
    )

    async with _run_uvicorn(app) as port:
        ctl_url = f"ws://127.0.0.1:{port}/v2/control"
        aud_url = f"ws://127.0.0.1:{port}/v2/audio"
        async with websockets.connect(ctl_url) as ctl_ws:
            await ctl_ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
            ack = v2.validate_message(json.loads(await ctl_ws.recv()), channel="/v2/control")
            _ = await ctl_ws.recv()
            audio_token: str = ack["payload"]["audio_session_token"]

            async with websockets.connect(aud_url) as aud_ws:
                await aud_ws.send(
                    json.dumps(
                        v2.build_audio_hello(
                            TEST_OWNER_TOKEN, seq=0, audio_session_token=audio_token
                        )
                    )
                )
                deadline = time.monotonic() + 1.0
                while app.audio_hub.active_session_count == 0 and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
                assert app.audio_hub.active_session_count == 1

                # Issue active grant + dispatch active orchestrator task
                await ctl_ws.send(
                    json.dumps(
                        v2.build_grant_task_scope(
                            seq=1,
                            policy="window_allowlist",
                            label="stop_e2e",
                            allowed_windows=("Calculator",),
                        )
                    )
                )
                granted = v2.validate_message(
                    json.loads(await ctl_ws.recv()), channel="/v2/control"
                )
                assert granted["payload"]["grant_active"] is True

                active_task = orchestrator.dispatch("ptc", "long running operation")
                await asyncio.wait_for(task_started.wait(), timeout=1.0)

                # Trigger emergency_stop on /v2/control
                await ctl_ws.send(
                    json.dumps(v2.build_emergency_stop(seq=2, reason="integration_panic"))
                )
                stopped = v2.validate_message(
                    json.loads(await asyncio.wait_for(ctl_ws.recv(), timeout=1.0)),
                    channel="/v2/control",
                )
                assert stopped["type"] == "state_update"
                assert stopped["payload"]["is_stopped"] is True
                assert stopped["payload"]["grant_active"] is False
                assert stopped["payload"]["last_stop_reason"] == "integration_panic"

                # Active orchestrator task cancelled + grant revoked
                await asyncio.wait_for(task_cancelled.wait(), timeout=1.0)
                with pytest.raises(asyncio.CancelledError):
                    await active_task
                assert bundle.core_runtime.grant_manager.current_grant() is None

                # Audio channel receives 0x03 FLUSH_PLAYBACK
                raw_flush = await asyncio.wait_for(aud_ws.recv(), timeout=1.0)
                assert isinstance(raw_flush, bytes)
                flush_hdr = v2.unpack_audio_header(raw_flush)
                assert flush_hdr.frame_type == v2.FLUSH_PLAYBACK
                assert len(raw_flush) == v2.AUDIO_HEADER.size

                # Voice adapter playback was also flushed (emits 0x03 frame)
                adapter_flush = decode_audio_frame(
                    await asyncio.wait_for(adapter.next_playback_frame(), timeout=1.0)
                )
                assert adapter_flush.frame_type is AudioFrameType.FLUSH_PLAYBACK


@pytest.mark.asyncio
async def test_v3_ptc_pointer_click_on_sensitive_or_password_control_requires_ui_confirmation(
) -> None:
    """Blocker #1 regression: pointer_click hitting a password/sensitive control in latest_meta
    must pause at ConfirmGate, fail closed without confirm/on deny/on voice, and run only after
    ui_click approval."""
    bundle = build_v3_runtime(takeover_mode="manual")
    geom = WindowGeometry(
        hwnd=0x2010,
        title="Calculator",
        class_name="ApplicationFrameWindow",
        client_rect=(100, 100, 500, 500),
        window_rect=(92, 68, 508, 508),
        per_monitor_v2=True,
    )
    controls = (
        UiaControl(
            aid="pwd_input",
            name="Secret Field",
            role="Edit",
            norm_xy=(500, 500),
            norm_box=(400, 400, 600, 600),
            patterns=("Value",),
            is_password=True,
        ),
    )
    backend = _FakeCaptureBackend(geom)
    capturer = DesktopWindowCapturer(backend)
    uia = _FakeUiaClient(controls, backend)
    driver = _RecordingPhysicalDriver(bundle.core_runtime)
    executor = DualTierEffectExecutor(
        driver=driver,
        lease_manager=bundle.core_runtime.physical_leases,
        stop_signal=bundle.core_runtime.stop_signal,
        default_settle_ms=0,
        async_button_settle_ms=0,
        wait_fn=lambda _s: False,
    )
    desktop = WindowsDesktopCartridge(
        safety_guard=DesktopSafetyGuard(
            bundle.core_runtime.grant_manager,
            bundle.core_runtime.confirm_gate,
        ),
        capturer=capturer,
        uia_client=uia,
        executor=executor,
        stop_signal=bundle.core_runtime.stop_signal,
        target_hwnd=geom.hwnd,
    )
    bundle.register_cartridge(desktop)
    bundle.switch_cartridge("windows_desktop")

    app = create_v3_app(
        TEST_OWNER_TOKEN,
        v3_bundle=bundle,
        manage_runtime_lifecycle=True,
    )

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
                    label="pwd_click_test",
                    allowed_windows=("Calculator",),
                )
            )
        )
        _ = await ws.recv()

        _jpeg, latest_meta, _events = await desktop.capture_and_extract()
        click_script = 'res = ctx.pointer_click(500, 500)\nctx.done("clicked")\n'

        # 1) Without confirm_callback -> fails closed with 0 OS clicks
        no_confirm_runner = bundle.build_ptc_runner(
            cartridge_id="windows_desktop",
            latest_meta=latest_meta,
        )
        denied_report = await no_confirm_runner.run_async(click_script)
        assert denied_report.ok is False
        assert denied_report.aborted_reason == "confirmation_denied"
        assert driver.clicks == []

        # 2) With ConfirmGate over /v2/control: voice rejected, ui_click deny -> 0 OS clicks
        loop = asyncio.get_running_loop()
        pushed_tasks: list[asyncio.Task[int]] = []

        def _broadcast_confirm(req: Any) -> None:
            pushed_tasks.append(loop.create_task(app.broadcast_confirm_request(req)))

        runner = bundle.build_ptc_runner(
            cartridge_id="windows_desktop",
            latest_meta=latest_meta,
            on_confirm_request=_broadcast_confirm,
            confirm_timeout_s=5.0,
            loop=loop,
        )

        ptc_deny_task = asyncio.create_task(runner.run_async(click_script))
        confirm_msg = v2.validate_message(
            json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)),
            channel="/v2/control",
        )
        assert confirm_msg["type"] == "confirm_request"
        cid_deny = confirm_msg["payload"]["confirm_id"]
        assert driver.clicks == []

        # Voice confirmation rejected while still paused
        await ws.send(
            json.dumps(
                {
                    "version": "2.0",
                    "type": "confirm_decision",
                    "seq": 2,
                    "ts_ms": 1700000000200,
                    "payload": {
                        "confirm_id": cid_deny,
                        "approved": True,
                        "source": "voice",
                    },
                }
            )
        )
        err = v2.validate_message(
            json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)),
            channel="/v2/control",
        )
        assert err["payload"]["code"] == "invalid_confirm_source"
        assert driver.clicks == []

        # Explicit UI denial -> 0 OS clicks executed
        await ws.send(
            json.dumps(
                v2.build_confirm_decision(
                    seq=3,
                    confirm_id=cid_deny,
                    approved=False,
                    source="ui_click",
                )
            )
        )
        _ = await asyncio.wait_for(ws.recv(), timeout=2.0)
        deny_res = await asyncio.wait_for(ptc_deny_task, timeout=2.0)
        assert deny_res.ok is False
        assert deny_res.aborted_reason == "confirmation_denied"
        assert driver.clicks == []

        # 3) Explicit ui_click approval -> executes click under active PhysicalInputLease
        ptc_ok_task = asyncio.create_task(runner.run_async(click_script))
        confirm_msg2 = v2.validate_message(
            json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)),
            channel="/v2/control",
        )
        assert confirm_msg2["type"] == "confirm_request"
        await ws.send(
            json.dumps(
                v2.build_confirm_decision(
                    seq=4,
                    confirm_id=confirm_msg2["payload"]["confirm_id"],
                    approved=True,
                    source="ui_click",
                )
            )
        )
        _ = await asyncio.wait_for(ws.recv(), timeout=2.0)
        ok_res = await asyncio.wait_for(ptc_ok_task, timeout=2.0)
        await asyncio.gather(*pushed_tasks)
        assert ok_res.ok is True
        assert ok_res.done_summary == "clicked"
        assert driver.clicks == [(300, 300, "manual")]


@pytest.mark.asyncio
async def test_v3_physical_lease_fails_closed_without_valid_grant_or_window_title() -> None:
    """Blocker #2 regression: missing/revoked grant or empty/unallowlisted window title fails
    closed with PermissionError and 0 physical clicks executed."""
    bundle = build_v3_runtime(takeover_mode="manual")
    geom = WindowGeometry(
        hwnd=0x2011,
        title="Calculator",
        class_name="ApplicationFrameWindow",
        client_rect=(100, 100, 500, 500),
        window_rect=(92, 68, 508, 508),
        per_monitor_v2=True,
    )
    backend = _FakeCaptureBackend(geom)
    capturer = DesktopWindowCapturer(backend)
    driver = _RecordingPhysicalDriver(bundle.core_runtime)
    executor = DualTierEffectExecutor(
        driver=driver,
        lease_manager=bundle.core_runtime.physical_leases,
        stop_signal=bundle.core_runtime.stop_signal,
        default_settle_ms=0,
        async_button_settle_ms=0,
        wait_fn=lambda _s: False,
    )
    desktop = WindowsDesktopCartridge(
        safety_guard=DesktopSafetyGuard(
            bundle.core_runtime.grant_manager,
            bundle.core_runtime.confirm_gate,
        ),
        capturer=capturer,
        executor=executor,
        stop_signal=bundle.core_runtime.stop_signal,
        target_hwnd=geom.hwnd,
    )
    bundle.register_cartridge(desktop)
    bundle.switch_cartridge("windows_desktop")

    await bundle.start()
    try:
        # 1. No active grant -> PermissionError + 0 physical clicks
        with pytest.raises(PermissionError, match="active grant"):
            bundle.acquire_physical_lease(
                cartridge=desktop,
                latest_meta={"window_title": "Calculator"},
            )

        runner = bundle.build_ptc_runner(
            cartridge_id="windows_desktop",
            latest_meta={"window_title": "Calculator"},
        )
        no_grant_report = await runner.run_async('ctx.pointer_click(100, 100)\nctx.done("ok")\n')
        assert no_grant_report.ok is False
        assert driver.clicks == []

        # 2. Active grant with empty or unallowlisted window_title -> PermissionError
        bundle.core_runtime.authorize(
            "window_allowlist",
            "calc_only",
            allowed_windows=("Calculator",),
        )
        with pytest.raises(PermissionError, match="window_title"):
            bundle.acquire_physical_lease(cartridge=desktop, latest_meta={})
        with pytest.raises(PermissionError, match="No active grant"):
            bundle.acquire_physical_lease(
                cartridge=desktop,
                latest_meta={"window_title": "Notepad"},
            )

        # 3. Revoked grant -> PermissionError + 0 physical clicks
        bundle.core_runtime.grant_manager.revoke("operator_revoked")
        with pytest.raises(PermissionError, match="active grant"):
            bundle.acquire_physical_lease(
                cartridge=desktop,
                latest_meta={"window_title": "Calculator"},
            )
        revoked_report = await runner.run_async('ctx.pointer_click(100, 100)\nctx.done("ok")\n')
        assert revoked_report.ok is False
        assert driver.clicks == []
    finally:
        await bundle.stop()


@pytest.mark.asyncio
async def test_v3_non_ws_stop_signal_interrupts_voice_adapter_and_flushes_audio() -> None:
    """Lifecycle polish #4: non-WS StopSignal (e.g. hardware Esc thread) interrupts voice adapter
    playback and emits 0x03 FLUSH_PLAYBACK on /v2/audio."""
    import threading

    bundle = build_v3_runtime(takeover_mode="manual")
    adapter = QwenAudioLiveAdapter(
        QwenLiveConfig(
            api_key=SecretStr("sk-test-qwen-secret-3"),
            workspace_id="ws-demo-03",
        )
    )
    bundle.voice_adapter = adapter

    app = create_v3_app(
        TEST_OWNER_TOKEN,
        v3_bundle=bundle,
        manage_runtime_lifecycle=True,
    )

    async with _run_uvicorn(app) as port:
        ctl_url = f"ws://127.0.0.1:{port}/v2/control"
        aud_url = f"ws://127.0.0.1:{port}/v2/audio"
        async with websockets.connect(ctl_url) as ctl_ws:
            await ctl_ws.send(json.dumps(v2.build_hello(TEST_OWNER_TOKEN, seq=0)))
            ack = v2.validate_message(json.loads(await ctl_ws.recv()), channel="/v2/control")
            _ = await ctl_ws.recv()
            audio_token: str = ack["payload"]["audio_session_token"]

            async with websockets.connect(aud_url) as aud_ws:
                await aud_ws.send(
                    json.dumps(
                        v2.build_audio_hello(
                            TEST_OWNER_TOKEN, seq=0, audio_session_token=audio_token
                        )
                    )
                )
                deadline = time.monotonic() + 1.0
                while app.audio_hub.active_session_count == 0 and time.monotonic() < deadline:
                    await asyncio.sleep(0.005)
                assert app.audio_hub.active_session_count == 1

                # Trigger non-WS hardware StopSignal from a separate OS thread
                t = threading.Thread(
                    target=bundle.core_runtime.trigger_emergency_stop,
                    args=("hardware_escape",),
                )
                t.start()
                t.join(timeout=1.0)

                raw_flush = await asyncio.wait_for(aud_ws.recv(), timeout=1.0)
                assert isinstance(raw_flush, bytes)
                assert v2.unpack_audio_header(raw_flush).frame_type == v2.FLUSH_PLAYBACK

                adapter_flush = decode_audio_frame(
                    await asyncio.wait_for(adapter.next_playback_frame(), timeout=1.0)
                )
                assert adapter_flush.frame_type is AudioFrameType.FLUSH_PLAYBACK


@pytest.mark.asyncio
async def test_v3_explicit_escalate_to_strict_still_elevates_physical_lease() -> None:
    """Opting into escalate_to_strict=True preserves strict takeover escalation on dispatch."""
    bundle = build_v3_runtime(takeover_mode="manual", escalate_to_strict=True)
    geom = WindowGeometry(
        hwnd=0x2015,
        title="Calculator",
        class_name="ApplicationFrameWindow",
        client_rect=(100, 100, 500, 500),
        window_rect=(92, 68, 508, 508),
        per_monitor_v2=True,
    )
    backend = _FakeCaptureBackend(geom)
    capturer = DesktopWindowCapturer(backend)
    driver = _RecordingPhysicalDriver(bundle.core_runtime)
    executor = DualTierEffectExecutor(
        driver=driver,
        lease_manager=bundle.core_runtime.physical_leases,
        stop_signal=bundle.core_runtime.stop_signal,
        default_settle_ms=0,
        async_button_settle_ms=0,
        wait_fn=lambda _s: False,
    )
    desktop = WindowsDesktopCartridge(
        safety_guard=DesktopSafetyGuard(
            bundle.core_runtime.grant_manager,
            bundle.core_runtime.confirm_gate,
        ),
        capturer=capturer,
        executor=executor,
        stop_signal=bundle.core_runtime.stop_signal,
        target_hwnd=geom.hwnd,
    )
    bundle.register_cartridge(desktop)
    bundle.switch_cartridge("windows_desktop")

    await bundle.start()
    try:
        bundle.core_runtime.authorize(
            "window_allowlist",
            "strict_opt_in",
            allowed_windows=("Calculator",),
        )
        _jpeg, latest_meta, _events = await desktop.capture_and_extract()
        runner = bundle.build_ptc_runner(
            cartridge_id="windows_desktop",
            latest_meta=latest_meta,
        )
        report = await runner.run_async('ctx.pointer_click(500, 500)\nctx.done("ok")\n')
        assert report.ok is True
        assert driver.clicks == [(300, 300, "strict")]
    finally:
        await bundle.stop()
