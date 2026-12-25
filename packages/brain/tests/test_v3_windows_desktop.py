"""Hermetic Wave 2A tests for the Windows Desktop cartridge."""

from __future__ import annotations

import ctypes
import io
import sys
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray

from lingpaw.cartridges.base import CartridgeRegistry, EnvironmentCartridge
from lingpaw.cartridges.windows_desktop import (
    DesktopSafetyGuard,
    DesktopWindowCapturer,
    DualTierEffectExecutor,
    ManagedWorkerProcess,
    PrintWindowOutcome,
    UiaActionResult,
    UiaControl,
    UiaQueryResult,
    UiaSubprocessClient,
    WindowGeometry,
    WindowsDesktopCartridge,
    capture_print_window_gdi,
    capture_screen_crop_gdi,
    spawn_job_bound_worker,
)
from lingpaw.cartridges.windows_desktop.capture import Win32CaptureBackend
from lingpaw.cartridges.windows_desktop.uia_worker_proc import (
    ComUiaEngine,
    handle_worker_request,
    normalize_box_to_client_rect,
)
from lingpaw.core.ptc.host_proxy import sanitize_tool_return
from lingpaw.core.safety import ConfirmGate, PhysicalInputLeaseManager, TaskScopeGrantManager
from lingpaw.core.safety.confirm_gate import ConfirmRequest
from lingpaw.core.safety.runtime_bridge import TakeoverMode
from lingpaw.safety.models import VerifyStatus
from lingpaw.safety.stop_signal import StopSignal


def _is_pid_alive(pid: int) -> bool:
    if sys.platform != "win32":
        return False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    k32.GetExitCodeProcess.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    handle = k32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_uint32(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _write_fake_worker(tmp_path: Path, body: str) -> tuple[str, ...]:
    script = tmp_path / "fake_uia_worker.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return (sys.executable, "-u", str(script))


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingDriver:
    def __init__(self, lease_mgr: PhysicalInputLeaseManager) -> None:
        self._lease_mgr = lease_mgr
        self.events: list[tuple[str, tuple[Any, ...], TakeoverMode]] = []

    def click(self, x_phys: int, y_phys: int) -> None:
        self.events.append(("click", (x_phys, y_phys), self._lease_mgr.effective_mode))

    def drag(self, x1_phys: int, y1_phys: int, x2_phys: int, y2_phys: int) -> None:
        self.events.append(
            ("drag", (x1_phys, y1_phys, x2_phys, y2_phys), self._lease_mgr.effective_mode)
        )

    def scroll(self, x_phys: int, y_phys: int, delta: int) -> None:
        self.events.append(("scroll", (x_phys, y_phys, delta), self._lease_mgr.effective_mode))

    def send_keys(self, keys: str) -> None:
        self.events.append(("send_keys", (keys,), self._lease_mgr.effective_mode))


class FakeCaptureBackend:
    def __init__(
        self,
        geometry: WindowGeometry,
        *,
        pw_outcome: PrintWindowOutcome | None = None,
        crop_frame: NDArray[np.uint8] | None = None,
        hit_hwnd: int | None = None,
        geometry_sequence: list[WindowGeometry] | None = None,
        pmv2: bool = True,
    ) -> None:
        self.geometry = geometry
        self.geometry_sequence = list(geometry_sequence or [])
        self.pw_outcome = pw_outcome
        self.crop_frame = crop_frame
        self.hit_hwnd = geometry.hwnd if hit_hwnd is None else hit_hwnd
        self.pmv2 = pmv2
        self.screen_crop_calls = 0
        self.window_from_point_calls = 0

    def ensure_pmv2(self) -> bool:
        return self.pmv2

    def get_window_geometry(self, hwnd: int) -> WindowGeometry:
        if self.geometry_sequence:
            self.geometry = self.geometry_sequence.pop(0)
        return self.geometry

    def get_active_window(self) -> WindowGeometry:
        return self.geometry

    def window_from_point(self, x_phys: int, y_phys: int) -> int:
        self.window_from_point_calls += 1
        return self.hit_hwnd

    def root_window(self, hwnd: int) -> int:
        return hwnd

    def print_window(self, hwnd: int, width: int, height: int) -> PrintWindowOutcome:
        if self.pw_outcome is not None:
            return self.pw_outcome
        frame = np.full((max(1, height), max(1, width), 3), 120, dtype=np.uint8)
        return PrintWindowOutcome(frame_bgr=frame, api_ok=True, is_all_black=False)

    def screen_crop(self, rect: tuple[int, int, int, int]) -> NDArray[np.uint8] | None:
        self.screen_crop_calls += 1
        return self.crop_frame


class FakeUiaClient:
    def __init__(self, controls: tuple[UiaControl, ...] = ()) -> None:
        self.controls = controls
        self.invoke_calls: list[tuple[int, str]] = []
        self.set_value_calls: list[tuple[int, str, str]] = []

    def scan_controls(
        self,
        hwnd: int,
        *,
        client_rect: tuple[int, int, int, int] | None = None,
        bypass_cache: bool = False,
    ) -> UiaQueryResult:
        return UiaQueryResult(hwnd=hwnd, controls=self.controls, per_monitor_v2=True)

    def invoke(self, hwnd: int, aid: str, *, name: str = "") -> UiaActionResult:
        self.invoke_calls.append((hwnd, aid))
        return UiaActionResult(ok=True, action="invoke", aid=aid)

    def set_value(
        self, hwnd: int, aid: str, value: str, *, name: str = ""
    ) -> UiaActionResult:
        self.set_value_calls.append((hwnd, aid, value))
        return UiaActionResult(ok=True, action="set_value", aid=aid)

    def get_text(self, hwnd: int, aid: str, *, name: str = "") -> UiaActionResult:
        return UiaActionResult(ok=True, action="get_text", aid=aid, value="351")


# --- 1. Cartridge Conformance & Registry ---


def test_cartridge_conforms_to_protocol_registry_and_toolbox_contract() -> None:
    cartridge = WindowsDesktopCartridge()
    assert isinstance(cartridge, EnvironmentCartridge)
    assert cartridge.manifest.cartridge_id == "windows_desktop"
    assert cartridge.manifest.grant_policy == "window_allowlist"
    # Compact tool signature must stay well within 180 tokens (~4 chars/token).
    assert len(cartridge.manifest.compact_tool_signature.split()) <= 60
    assert len(cartridge.manifest.compact_tool_signature) <= 500

    registry = CartridgeRegistry()
    registry.register(cartridge)
    assert registry.get("windows_desktop") is cartridge
    assert registry.switch("windows_desktop") is cartridge
    assert registry.active is cartridge

    tools = cartridge.get_ptc_toolbox()
    expected: dict[str, str] = {
        "list_controls": "read_only",
        "uia_text": "read_only",
        "active_window": "read_only",
        "wait_until_control": "read_only",
        "wait_until_change": "read_only",
        "focus_window": "idempotent_nav",
        "uia_invoke": "idempotent_nav",
        "scroll": "idempotent_nav",
        "pointer_click": "idempotent_nav",
        "uia_set_value": "side_effect_mutating",
        "uia_key": "side_effect_mutating",
        "uia_invoke_mutating": "side_effect_mutating",
        "pointer_drag": "side_effect_mutating",
    }
    assert set(tools.keys()) == set(expected.keys())
    for name, effect in expected.items():
        assert tools[name].name == name
        assert tools[name].effect_class == effect
    matcher = tools["uia_invoke"].high_risk_matcher
    assert matcher is not None
    assert matcher(("确认删除",), {}) is True
    assert matcher(("btn_7",), {}) is False
    assert matcher((), {"is_password": True}) is True


# --- 2. UIA Subprocess (Job Object, Timeouts, Overload, PMv2, Decoupled Locks) ---


def test_uia_worker_normalizes_coords_and_refuses_non_pmv2() -> None:
    norm = normalize_box_to_client_rect((150, 250, 350, 450), (100, 200, 1100, 1200))
    assert norm == ((150, 150), (50, 50, 250, 250))

    engine = ComUiaEngine()
    resp = handle_worker_request(
        {"op": "scan", "req_id": "r1", "hwnd": 1001},
        engine=engine,
        per_monitor_v2=False,
    )
    assert resp["ok"] is False
    assert resp["degraded_visual_only"] is True
    assert resp["controls"] == []
    assert resp["per_monitor_v2"] is False
    assert resp["error"] == "dpi_awareness_not_pmv2"


def test_uia_subprocess_soft_timeout_cache_and_non_pmv2_refusal(tmp_path: Path) -> None:
    clock = FakeClock()
    cmd = _write_fake_worker(
        tmp_path,
        """
        import json, sys, time
        for line in sys.stdin:
            req = json.loads(line)
            op = req.get("op")
            hwnd = req.get("hwnd", 0)
            if op == "scan" and hwnd == 100:
                controls = [
                    {
                        "aid": f"btn_{i}",
                        "name": f"Btn {i}",
                        "role": "Button",
                        "norm_xy": [100, 100],
                        "norm_box": [80, 80, 120, 120],
                        "patterns": ["Invoke"],
                        "is_password": False,
                    }
                    for i in range(55)
                ]
                out = {"req_id": req["req_id"], "ok": True, "hwnd": hwnd,
                       "controls": controls, "per_monitor_v2": True}
            elif op == "scan" and hwnd == 200:
                out = {"req_id": req["req_id"], "ok": True, "hwnd": hwnd,
                       "controls": [{"aid": "x", "name": "X", "role": "Button",
                                     "norm_xy": [10, 10], "norm_box": [0, 0, 20, 20]}],
                       "per_monitor_v2": False}
            elif op == "scan" and hwnd == 300:
                time.sleep(0.38)
                out = {"req_id": req["req_id"], "ok": True, "hwnd": hwnd,
                       "controls": [], "per_monitor_v2": True}
            else:
                out = {"req_id": req["req_id"], "ok": True, "per_monitor_v2": True}
            sys.stdout.write(json.dumps(out) + "\\n")
            sys.stdout.flush()
        """,
    )
    client = UiaSubprocessClient(
        worker_command=cmd,
        soft_timeout_ms=250.0,
        hard_timeout_ms=600.0,
        degrade_cache_s=30.0,
        clock=clock,
    )
    try:
        assert client.ping()["ok"] is True

        # 1. Normal scan enforces 40-control cap.
        ok = client.scan_controls(100)
        assert not ok.degraded_visual_only
        assert ok.per_monitor_v2 is True
        assert len(ok.controls) == 40

        # 2. Non-PMv2 worker output is refused with empty controls.
        bad_dpi = client.scan_controls(200)
        assert bad_dpi.degraded_visual_only is True
        assert bad_dpi.per_monitor_v2 is False
        assert bad_dpi.controls == ()
        assert bad_dpi.error == "dpi_awareness_not_pmv2"

        # 3. Soft timeout (250ms) triggers immediate visual-only degradation + 30s cache.
        slow = client.scan_controls(300)
        assert slow.degraded_visual_only is True
        assert slow.error == "uia_soft_timeout"
        assert client.is_hwnd_degraded(300) is True

        # Cached hit does not call worker.
        cached = client.scan_controls(300)
        assert cached.degraded_visual_only is True
        assert cached.from_degraded_cache is True
        assert cached.error == "hwnd_degraded_cached"

        # Wait for late reply from hwnd=300 to arrive; late reply MUST NOT reset soft timeout count!
        time.sleep(0.22)
        assert client.consecutive_soft_timeouts == 1

        # Advance 31s -> cache expires.
        clock.advance(31.0)
        assert client.is_hwnd_degraded(300) is False
    finally:
        client.close()


def test_uia_subprocess_two_soft_timeouts_and_hard_timeout_kill_respawn_zero_orphans(
    tmp_path: Path,
) -> None:
    cmd = _write_fake_worker(
        tmp_path,
        """
        import json, os, sys, time
        for line in sys.stdin:
            req = json.loads(line)
            hwnd = req.get("hwnd", 0)
            if req.get("op") == "ping":
                out = {"req_id": req["req_id"], "ok": True, "pid": os.getpid(),
                       "per_monitor_v2": True}
            elif hwnd == 401:
                time.sleep(0.36)
                out = {"req_id": req["req_id"], "ok": True, "controls": [], "per_monitor_v2": True}
            elif hwnd == 402:
                time.sleep(10.0)
                out = {"req_id": req["req_id"], "ok": True, "controls": [], "per_monitor_v2": True}
            else:
                out = {"req_id": req["req_id"], "ok": True, "controls": [], "per_monitor_v2": True}
            sys.stdout.write(json.dumps(out) + "\\n")
            sys.stdout.flush()
        """,
    )
    client = UiaSubprocessClient(
        worker_command=cmd,
        soft_timeout_ms=250.0,
        hard_timeout_ms=600.0,
        degrade_cache_s=30.0,
    )
    try:
        ping1 = client.ping()
        assert ping1["ok"] is True
        first_pid = int(ping1["pid"])

        # 1st soft timeout (late reply at ~360ms must NOT reset counter).
        r1 = client.scan_controls(401, bypass_cache=True)
        assert r1.error == "uia_soft_timeout"
        time.sleep(0.20)
        assert client.consecutive_soft_timeouts == 1

        # 2nd consecutive soft timeout -> triggers immediate hard kill + respawn!
        r2 = client.scan_controls(401, bypass_cache=True)
        assert r2.error == "uia_soft_timeout"
        assert r2.worker_restarted is True

        deadline = time.monotonic() + 2.0
        while client.kill_count < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert client.kill_count >= 1
        assert client.last_kill_ms < 100.0
        if sys.platform == "win32":
            assert not _is_pid_alive(first_pid)

        ping2 = client.ping()
        assert ping2["ok"] is True
        second_pid = int(ping2["pid"])
        assert second_pid != first_pid

        # Hard timeout (600ms): 10s hang -> killed + respawned.
        hung = client.scan_controls(402, bypass_cache=True)
        assert hung.degraded_visual_only is True
        assert hung.error == "uia_soft_timeout"

        deadline = time.monotonic() + 2.0
        while client.kill_count < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert client.kill_count >= 2
        assert client.last_kill_ms < 100.0
        if sys.platform == "win32":
            assert not _is_pid_alive(second_pid)
    finally:
        pids = client.spawned_pids
        client.close()

    # Zero-orphan verification on Windows after close.
    if sys.platform == "win32":
        for pid in pids:
            assert not _is_pid_alive(pid)


def test_uia_subprocess_max_in_flight_overload_and_decoupled_stdin_lock() -> None:
    write_started = threading.Event()
    release_write = threading.Event()

    class BlockingStdin(io.StringIO):
        def write(self, s: str) -> int:
            write_started.set()
            release_write.wait(timeout=2.0)
            return len(s)

        def flush(self) -> None:
            return None

    class IdleStdout(io.StringIO):
        def readline(self, size: int = -1) -> str:
            release_write.wait(timeout=2.0)
            return ""

    def fake_spawner(_cmd: Any) -> ManagedWorkerProcess:
        return ManagedWorkerProcess(pid=99999, stdin=BlockingStdin(), stdout=IdleStdout())

    client = UiaSubprocessClient(
        spawner=fake_spawner,
        max_in_flight=8,
        soft_timeout_ms=500.0,
        hard_timeout_ms=1000.0,
    )
    try:
        # Launch 8 concurrent requests; first blocks inside stdin.write() holding ONLY _write_lock.
        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = [pool.submit(client.scan_controls, 500 + i) for i in range(8)]
            assert write_started.wait(timeout=1.0)
            # _state_lock MUST NOT be held while stdin.write() is blocked!
            # Wait briefly until all 8 have registered in _pending.
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with client._state_lock:
                    if len(client._pending) == 8:
                        break
                time.sleep(0.005)
            # 9th request must reject immediately with worker_overloaded without waiting on stdin!
            t0 = time.monotonic()
            ninth = client.scan_controls(999)
            elapsed = (time.monotonic() - t0) * 1000.0
            assert ninth.degraded_visual_only is True
            assert ninth.error == "worker_overloaded"
            assert elapsed < 100.0
            release_write.set()
            for fut in futs:
                fut.result(timeout=2.0)
    finally:
        release_write.set()
        client.close()


# --- 3. Capture: GDI SelectObject Order, PrintWindow Error vs All-Black, Occlusion, Epoch ---


def test_gdi_deselects_bitmap_before_getdibits_and_releases_handles_on_error() -> None:
    calls: list[str] = []

    class TraceGdiOps:
        def __init__(self, *, fail_pw: bool = False, raise_in_dibits: bool = False) -> None:
            self.fail_pw = fail_pw
            self.raise_in_dibits = raise_in_dibits

        def get_dc(self, hwnd: int) -> int:
            calls.append("get_dc")
            return 11

        def create_compatible_dc(self, hdc: int) -> int:
            calls.append("create_dc")
            return 22

        def create_compatible_bitmap(self, hdc: int, width: int, height: int) -> int:
            calls.append("create_bmp")
            return 33

        def select_object(self, hdc: int, obj: int) -> int:
            calls.append(f"select:{obj}")
            return 44 if obj == 33 else 33

        def print_window(self, hwnd: int, hdc: int, flags: int) -> bool:
            calls.append("print_window")
            return not self.fail_pw

        def get_dibits_bgr(
            self, hdc: int, hbmp: int, width: int, height: int
        ) -> NDArray[np.uint8] | None:
            calls.append("get_dibits")
            if self.raise_in_dibits:
                raise RuntimeError("boom")
            return np.full((height, width, 3), 80, dtype=np.uint8)

        def delete_object(self, obj: int) -> None:
            calls.append(f"delete_obj:{obj}")

        def delete_dc(self, hdc: int) -> None:
            calls.append(f"delete_dc:{hdc}")

        def release_dc(self, hwnd: int, hdc: int) -> None:
            calls.append(f"release_dc:{hdc}")

    res = capture_print_window_gdi(10, 16, 16, TraceGdiOps())
    assert res.api_ok is True
    assert res.is_all_black is False
    # SelectObject(mem_dc, old_bmp=44) MUST happen BEFORE get_dibits!
    assert calls.index("select:44") < calls.index("get_dibits")
    assert "delete_obj:33" in calls and "delete_dc:22" in calls and "release_dc:11" in calls

    # PrintWindow API error is distinguished from all-black frame and still cleans up GDI handles.
    calls.clear()
    err_res = capture_print_window_gdi(10, 16, 16, TraceGdiOps(fail_pw=True))
    assert err_res.api_ok is False
    assert err_res.is_all_black is False
    assert err_res.error == "print_window_api_error"
    assert "select:44" in calls and "delete_obj:33" in calls and "delete_dc:22" in calls
    assert "release_dc:11" in calls

    # Exception inside GetDIBits still frees all handles.
    calls.clear()
    with pytest.raises(RuntimeError, match="boom"):
        capture_print_window_gdi(10, 16, 16, TraceGdiOps(raise_in_dibits=True))
    assert "delete_obj:33" in calls and "delete_dc:22" in calls and "release_dc:11" in calls


def test_capture_occlusion_first_fallback_empty_points_and_window_move_epoch() -> None:
    geom = WindowGeometry(
        hwnd=77,
        title="Calculator",
        class_name="ApplicationFrameWindow",
        client_rect=(100, 100, 500, 500),
        window_rect=(90, 90, 510, 510),
    )
    black_pw = PrintWindowOutcome(
        frame_bgr=np.zeros((400, 400, 3), dtype=np.uint8),
        api_ok=True,
        is_all_black=True,
    )
    good_crop = np.full((400, 400, 3), 200, dtype=np.uint8)

    # 1. Occluded by another window -> abort BEFORE screen_crop (0 crop calls).
    occluded_backend = FakeCaptureBackend(
        geom, pw_outcome=black_pw, crop_frame=good_crop, hit_hwnd=999
    )
    capturer = DesktopWindowCapturer(occluded_backend)
    frame = capturer.capture(77)
    assert frame.occluded is True
    assert frame.capture_path == "failed"
    assert frame.error == "window_occluded"
    assert occluded_backend.window_from_point_calls > 0
    assert occluded_backend.screen_crop_calls == 0

    # 2. Empty sample points -> fail-closed occluded (0 crop calls).
    unoccluded_backend = FakeCaptureBackend(
        geom, pw_outcome=black_pw, crop_frame=good_crop, hit_hwnd=77
    )
    capturer2 = DesktopWindowCapturer(unoccluded_backend)
    empty_frame = capturer2.capture(77, sample_points=())
    assert empty_frame.occluded is True
    assert unoccluded_backend.screen_crop_calls == 0

    # 3. Unoccluded all-black GPU frame -> takes screen_crop fallback cleanly.
    ok_crop = capturer2.capture(77)
    assert ok_crop.occluded is False
    assert ok_crop.capture_path == "screen_crop"
    assert unoccluded_backend.screen_crop_calls == 1

    # 4. PrintWindow API error -> fails cleanly without misclassifying as GPU black frame.
    api_err_backend = FakeCaptureBackend(
        geom,
        pw_outcome=PrintWindowOutcome(frame_bgr=None, api_ok=False, error="print_window_api_error"),
        crop_frame=good_crop,
        hit_hwnd=77,
    )
    api_err_frame = DesktopWindowCapturer(api_err_backend).capture(77)
    assert api_err_frame.capture_path == "failed"
    assert api_err_frame.error == "print_window_api_error"
    assert api_err_backend.screen_crop_calls == 0

    # 5. Window moved mid-capture -> epoch invalidated!
    moved_geom = geom.model_copy(
        update={"client_rect": (200, 150, 600, 550), "window_rect": (190, 140, 610, 560)}
    )
    moving_backend = FakeCaptureBackend(geom, geometry_sequence=[geom, moved_geom])
    moving_capturer = DesktopWindowCapturer(moving_backend)
    initial_epoch = moving_capturer.epoch_id
    moved_frame = moving_capturer.capture(77)
    assert moved_frame.epoch_invalidated is True
    assert moved_frame.error == "window_moved_or_resized"
    assert moved_frame.epoch_id > initial_epoch


# --- 4. Dual-Tier Effect Model & PhysicalInputLease ---


def test_idempotent_nav_uia_no_effect_single_leased_fallback_and_prefer_pointer_cache() -> None:
    stop = StopSignal()
    modes: list[TakeoverMode] = []
    lease_mgr = PhysicalInputLeaseManager(
        stop,
        on_mode_change=modes.append,
        takeover_mode="manual",
        escalate_to_strict=True,
        tail_settle_s=0.30,
    )
    driver = RecordingDriver(lease_mgr)
    executor = DualTierEffectExecutor(
        driver=driver,
        lease_manager=lease_mgr,
        stop_signal=stop,
        wait_fn=lambda _s: False,
    )
    geom = WindowGeometry(
        hwnd=10,
        title="Calculator",
        class_name="CustomElectronClass",
        client_rect=(100, 200, 500, 600),
        window_rect=(100, 200, 500, 600),
    )

    frame_seq = [
        np.full((400, 400, 3), 50, dtype=np.uint8),  # before
        np.full((400, 400, 3), 50, dtype=np.uint8),  # after UIA (no change!)
        np.full((400, 400, 3), 200, dtype=np.uint8),  # after pointer fallback (changed!)
    ]
    uia_calls = 0

    def _uia_noop() -> UiaActionResult:
        nonlocal uia_calls
        uia_calls += 1
        return UiaActionResult(ok=True, action="invoke", aid="btn_7")

    outcome = executor.execute_uia_action(
        tool_name="uia_invoke",
        effect_class="idempotent_nav",
        geometry=geom,
        target_norm_xy=(500, 500),
        uia_action=_uia_noop,
        capture_frame=lambda: frame_seq.pop(0),
        read_uia_state=lambda: {"child_count": 5},
    )
    assert outcome.status is VerifyStatus.VERIFIED
    assert outcome.used_pointer_fallback is True
    assert outcome.fallback_attempts == 1
    assert outcome.prefer_pointer_cached is True
    assert uia_calls == 1
    assert len(driver.events) == 1
    # Physical click MUST have executed while PhysicalInputLease armed strict takeover!
    assert driver.events[0] == ("click", (300, 400), "strict")
    assert "strict" in modes
    assert executor.prefers_pointer("CustomElectronClass") is True

    # Even if fallback produces no change, AT MOST 1 fallback is ever performed (never 2!).
    driver.events.clear()
    static_frame = np.full((400, 400, 3), 50, dtype=np.uint8)
    geom2 = geom.model_copy(update={"class_name": "StubbornClass"})
    no_effect = executor.execute_uia_action(
        tool_name="uia_invoke",
        effect_class="idempotent_nav",
        geometry=geom2,
        target_norm_xy=(500, 500),
        uia_action=_uia_noop,
        capture_frame=lambda: static_frame,
        read_uia_state=lambda: {"child_count": 5},
    )
    assert no_effect.status is VerifyStatus.UNCERTAIN
    assert no_effect.fallback_attempts == 1
    assert len(driver.events) == 1

    # Direct physical tools (pointer_click, pointer_drag, scroll, uia_key) all arm strict lease.
    driver.events.clear()
    assert executor.pointer_click(geom, (250, 250)).status is VerifyStatus.VERIFIED
    assert executor.pointer_drag(geom, (100, 100), (900, 900)).status is VerifyStatus.VERIFIED
    assert executor.scroll(geom, (500, 500), -120).status is VerifyStatus.VERIFIED
    assert executor.send_keys_leased("abc").status is VerifyStatus.VERIFIED
    assert [ev[0] for ev in driver.events] == ["click", "drag", "scroll", "send_keys"]
    assert all(ev[2] == "strict" for ev in driver.events)

    # Occluded pointer_click aborts with ZERO driver calls.
    driver.events.clear()
    occ = executor.pointer_click(geom, (500, 500), check_occluded=lambda _xy: True)
    assert occ.status is VerifyStatus.REJECTED
    assert occ.code == "target_occluded"
    assert driver.events == []


def test_side_effect_mutating_uia_no_effect_returns_uncertain_with_zero_fallback() -> None:
    stop = StopSignal()
    modes: list[TakeoverMode] = []
    lease_mgr = PhysicalInputLeaseManager(
        stop, on_mode_change=modes.append, takeover_mode="manual", tail_settle_s=0.30
    )
    driver = RecordingDriver(lease_mgr)
    waited_s: list[float] = []
    executor = DualTierEffectExecutor(
        driver=driver,
        lease_manager=lease_mgr,
        stop_signal=stop,
        async_button_settle_ms=350,
        wait_fn=lambda s: (waited_s.append(s), False)[1],
    )
    geom = WindowGeometry(
        hwnd=20,
        title="Mail Client",
        class_name="CustomElectronClass",
        client_rect=(0, 0, 800, 600),
        window_rect=(0, 0, 800, 600),
    )
    # Even if prefer_pointer was cached for this class, mutating MUST NOT auto-click!
    executor.mark_prefer_pointer("CustomElectronClass", True)
    static_frame = np.full((600, 800, 3), 90, dtype=np.uint8)
    uia_calls = 0

    def _uia_send() -> UiaActionResult:
        nonlocal uia_calls
        uia_calls += 1
        return UiaActionResult(ok=True, action="invoke", aid="btn_send")

    outcome = executor.execute_uia_action(
        tool_name="uia_invoke_mutating",
        effect_class="side_effect_mutating",
        geometry=geom,
        target_norm_xy=(500, 500),
        uia_action=_uia_send,
        capture_frame=lambda: static_frame,
        read_uia_state=lambda: {"child_count": 3},
    )
    assert outcome.status is VerifyStatus.UNCERTAIN
    assert outcome.used_pointer_fallback is False
    assert outcome.fallback_attempts == 0
    assert uia_calls == 1  # ZERO retries!
    assert driver.events == []  # ZERO pointer fallbacks!
    assert modes == []  # PhysicalInputLease was not even touched!
    assert waited_s == [pytest.approx(0.35)]


# --- 5. DesktopSafetyGuard & ConfirmGate (Allowlist, UAC, Password/Sensitive, Voice Ban) ---


@pytest.mark.parametrize(
    "label",
    [
        "发送",
        "删除",
        "清空",
        "卸载",
        "格式化",
        "转账",
        "确认删除",
        "Delete",
        "remove",
        "Send",
        "Uninstall",
        "format",
    ],
)
def test_safety_guard_flags_sensitive_labels_password_uac_and_allowlist(label: str) -> None:
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    confirm = ConfirmGate(stop)
    guard = DesktopSafetyGuard(grants, confirm)

    # 1. UAC / elevated window triggers immediate hard_stop=True even without grant.
    uac = guard.evaluate("uia_invoke", "idempotent_nav", ("ok",), {}, {"is_elevated": True})
    assert uac.allow is False and uac.hard_stop is True
    assert uac.abort_reason == "uac_or_elevated_window"

    # 2. Missing allowlist grant -> denied.
    no_grant = guard.evaluate(
        "uia_invoke", "idempotent_nav", ("btn_1",), {}, {"window_title": "Calc"}
    )
    assert no_grant.allow is False and no_grant.hard_stop is False

    # 3. Wrong window title -> denied.
    grants.issue("window_allowlist", "desktop", allowed_windows=("AllowedApp",))
    wrong_win = guard.evaluate(
        "uia_invoke", "idempotent_nav", ("btn_1",), {}, {"window_title": "Other"}
    )
    assert wrong_win.allow is False and wrong_win.abort_reason == "window_not_in_allowlist"

    # 4. Sensitive label -> requires_confirmation=True.
    meta = {
        "window_title": "AllowedApp",
        "controls": [{"aid": "btn_x", "name": label, "is_password": False}],
    }
    sensitive = guard.evaluate("uia_invoke", "idempotent_nav", ("btn_x",), {}, meta)
    assert sensitive.allow is True
    assert sensitive.requires_confirmation is True
    assert sensitive.confirm_prompt


async def test_safety_guard_password_voice_rejected_and_denied_executes_zero_os_actions() -> None:
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grants.issue("window_allowlist", "desktop", allowed_windows=("LoginApp",))
    confirm = ConfirmGate(stop)
    guard = DesktopSafetyGuard(grants, confirm)

    lease_mgr = PhysicalInputLeaseManager(
        stop,
        on_mode_change=lambda _m: None,
        takeover_mode="manual",
        escalate_to_strict=True,
        tail_settle_s=0.30,
    )
    driver = RecordingDriver(lease_mgr)
    executor = DualTierEffectExecutor(
        driver=driver, lease_manager=lease_mgr, stop_signal=stop, wait_fn=lambda _s: False
    )
    geom = WindowGeometry(
        hwnd=55, title="LoginApp", class_name="LoginClass", client_rect=(0, 0, 400, 300)
    )
    uia = FakeUiaClient(
        controls=(
            UiaControl(
                aid="pwd_box",
                name="Password",
                role="Edit",
                norm_xy=(500, 500),
                norm_box=(400, 450, 600, 550),
                patterns=("Value",),
                is_password=True,
            ),
        )
    )
    capturer = DesktopWindowCapturer(FakeCaptureBackend(geom))
    cartridge = WindowsDesktopCartridge(
        safety_guard=guard,
        capturer=capturer,
        uia_client=uia,
        executor=executor,
        stop_signal=stop,
        target_hwnd=55,
    )

    _, meta, events = await cartridge.capture_and_extract()
    assert not events
    verdict = cartridge.pre_dispatch_guard("uia_invoke", ("pwd_box",), {}, meta)
    assert verdict.allow is True and verdict.requires_confirmation is True

    # Voice confirmation MUST be rejected with ValueError!
    req = confirm.request(
        cartridge_id="windows_desktop",
        action_summary="uia_invoke(pwd_box)",
        risk_reason="password",
    )
    with pytest.raises(ValueError):
        guard.submit_decision(req.confirm_id, approved=True, source="voice")  # type: ignore[arg-type]

    # Denied UI click executes ZERO OS actions!
    def _deny(request: ConfirmRequest) -> None:
        guard.submit_decision(request.confirm_id, approved=False, source="ui_click")

    denied = await cartridge.dispatch_guarded(
        "uia_set_value", "pwd_box", "secret", latest_meta=meta, on_confirm_request=_deny
    )
    assert denied.status is VerifyStatus.REJECTED
    assert denied.code == "confirmation_denied"
    assert uia.set_value_calls == []
    assert driver.events == []

    # Approved physical_key executes cleanly.
    def _approve(request: ConfirmRequest) -> None:
        guard.submit_decision(request.confirm_id, approved=True, source="physical_key")

    approved = await cartridge.dispatch_guarded(
        "uia_key", "Enter", latest_meta=meta, on_confirm_request=_approve
    )
    assert approved.status is VerifyStatus.VERIFIED
    assert driver.events == [("send_keys", ("Enter",), "strict")]


# --- 6. End-to-End Capture Epoch Invalidation & Verify Receipt ---


async def test_capture_and_extract_epoch_invalidation_and_uncertain_receipt() -> None:
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grants.issue("window_allowlist", "desktop", allowed_windows=("Notepad",))
    confirm = ConfirmGate(stop)
    guard = DesktopSafetyGuard(grants, confirm)

    geom1 = WindowGeometry(
        hwnd=88,
        title="Notepad",
        class_name="Notepad",
        client_rect=(0, 0, 500, 400),
        window_rect=(0, 0, 500, 400),
    )
    geom2 = geom1.model_copy(
        update={"client_rect": (100, 50, 600, 450), "window_rect": (100, 50, 600, 450)}
    )
    # 1st two calls inside capture() see geom1, 3rd call after UIA scan sees geom2!
    backend = FakeCaptureBackend(geom1, geometry_sequence=[geom1, geom1, geom2])
    capturer = DesktopWindowCapturer(backend)
    cartridge = WindowsDesktopCartridge(
        safety_guard=guard,
        capturer=capturer,
        uia_client=FakeUiaClient(),
        stop_signal=stop,
        target_hwnd=88,
    )
    jpeg, meta, _ = await cartridge.capture_and_extract()
    assert jpeg.startswith(b"\xff\xd8")
    assert meta["epoch_invalidated"] is True
    assert meta["error"] == "window_moved_or_resized"

    # Dispatch on invalidated epoch is refused.
    blocked = cartridge.pre_dispatch_guard("uia_invoke", ("btn",), {}, meta)
    assert blocked.allow is False and blocked.abort_reason == "window_epoch_invalidated"

    # verify_and_summarize surfaces uncertain mutating actions in <= 80 tokens.
    receipt = await cartridge.verify_and_summarize(
        {"epoch_id": 1},
        {"epoch_id": 2},
        [
            {
                "status": "verified",
                "tool_name": "uia_invoke",
                "effect_class": "idempotent_nav",
                "used_pointer_fallback": True,
            },
            {
                "status": "uncertain",
                "tool_name": "uia_invoke_mutating",
                "effect_class": "side_effect_mutating",
                "used_pointer_fallback": False,
            },
        ],
    )
    assert "UNCERTAIN_MUTATING[1:uia_invoke_mutating]" in receipt
    assert "desktop[uncertain]" in receipt
    assert "fb=1" in receipt
    assert len(receipt) <= 180
    assert len(receipt.split()) <= 20


# --- 7. Review Regressions (Allowlist, Pointer Hit-Test, Stderr/Handles, BitBlt, PTC Return) ---


def test_focus_window_enforces_target_title_allowlist() -> None:
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grants.issue("window_allowlist", "desktop", allowed_windows=("AllowedApp",))
    guard = DesktopSafetyGuard(grants, ConfirmGate(stop))
    allowed_meta = {"window_title": "AllowedApp"}

    # Unallowed target title MUST be rejected even when latest_meta shows an allowlisted window!
    bad_pos = guard.evaluate("focus_window", "idempotent_nav", ("UnallowedApp",), {}, allowed_meta)
    assert bad_pos.allow is False and bad_pos.abort_reason == "window_not_in_allowlist"

    bad_kw = guard.evaluate(
        "focus_window", "idempotent_nav", (), {"title": "UnallowedApp"}, allowed_meta
    )
    assert bad_kw.allow is False and bad_kw.abort_reason == "window_not_in_allowlist"

    bad_empty = guard.evaluate("focus_window", "idempotent_nav", ("  ",), {}, allowed_meta)
    assert bad_empty.allow is False and bad_empty.abort_reason == "window_not_in_allowlist"

    ok = guard.evaluate("focus_window", "idempotent_nav", ("AllowedApp",), {}, allowed_meta)
    assert ok.allow is True and ok.requires_confirmation is False


@pytest.mark.parametrize(
    ("x", "y", "expected_match"),
    [
        (150, 150, "password"),
        (350, 350, "删除"),
        (550, 550, "转账"),
        (750, 750, "发送"),
    ],
)
async def test_pointer_click_and_drag_hittest_sensitive_or_password_controls(
    x: int, y: int, expected_match: str
) -> None:
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grants.issue("window_allowlist", "desktop", allowed_windows=("ShopApp",))
    confirm = ConfirmGate(stop)
    guard = DesktopSafetyGuard(grants, confirm)
    lease_mgr = PhysicalInputLeaseManager(
        stop, on_mode_change=lambda _m: None, takeover_mode="manual", tail_settle_s=0.30
    )
    driver = RecordingDriver(lease_mgr)
    executor = DualTierEffectExecutor(
        driver=driver, lease_manager=lease_mgr, stop_signal=stop, wait_fn=lambda _s: False
    )
    geom = WindowGeometry(
        hwnd=61, title="ShopApp", class_name="ShopCls", client_rect=(0, 0, 1000, 1000)
    )
    controls = (
        UiaControl(
            aid="pwd",
            name="PIN",
            role="Edit",
            norm_xy=(150, 150),
            norm_box=(100, 100, 200, 200),
            is_password=True,
        ),
        UiaControl(
            aid="btn_del",
            name="确认删除",
            role="Button",
            norm_xy=(350, 350),
            norm_box=(300, 300, 400, 400),
        ),
        UiaControl(
            aid="btn_transfer",
            name="转账",
            role="Button",
            norm_xy=(550, 550),
            norm_box=(500, 500, 600, 600),
        ),
        UiaControl(
            aid="btn_send",
            name="发送",
            role="Button",
            norm_xy=(750, 750),
            norm_box=(700, 700, 800, 800),
        ),
    )
    capturer = DesktopWindowCapturer(FakeCaptureBackend(geom))
    cartridge = WindowsDesktopCartridge(
        safety_guard=guard,
        capturer=capturer,
        uia_client=FakeUiaClient(controls=controls),
        executor=executor,
        stop_signal=stop,
        target_hwnd=61,
    )
    _, meta, _ = await cartridge.capture_and_extract()

    # Clicking outside sensitive/password controls requires no confirmation.
    safe = cartridge.pre_dispatch_guard("pointer_click", (50, 50), {}, meta)
    assert safe.allow is True and safe.requires_confirmation is False

    # Clicking inside password/sensitive control MUST require confirmation!
    verdict = cartridge.pre_dispatch_guard("pointer_click", (x, y), {}, meta)
    assert verdict.allow is True and verdict.requires_confirmation is True
    prompt = verdict.confirm_prompt
    assert expected_match in prompt.lower() or expected_match in prompt

    # pointer_drag hitting the control at either endpoint also requires confirmation.
    drag_verdict = cartridge.pre_dispatch_guard("pointer_drag", (50, 50, x, y), {}, meta)
    assert drag_verdict.allow is True and drag_verdict.requires_confirmation is True

    # Denied confirmation executes ZERO OS clicks, and voice is rejected.
    def _deny_and_try_voice(req: ConfirmRequest) -> None:
        with pytest.raises(ValueError):
            guard.submit_decision(req.confirm_id, approved=True, source="voice")  # type: ignore[arg-type]
        guard.submit_decision(req.confirm_id, approved=False, source="ui_click")

    denied = await cartridge.dispatch_guarded(
        "pointer_click", x, y, latest_meta=meta, on_confirm_request=_deny_and_try_voice
    )
    assert denied.status is VerifyStatus.REJECTED
    assert driver.events == []


def test_uia_worker_heavy_stderr_does_not_deadlock_and_failed_spawn_cleans_up(
    tmp_path: Path,
) -> None:
    cmd = _write_fake_worker(
        tmp_path,
        """
        import json, sys
        # Exceed Windows anonymous pipe buffer (4KB) on stderr to prove NUL/DEVNULL redirection.
        sys.stderr.write("E" * 80000 + "\\n")
        sys.stderr.flush()
        for line in sys.stdin:
            req = json.loads(line)
            out = {"req_id": req["req_id"], "ok": True, "controls": [], "per_monitor_v2": True}
            sys.stdout.write(json.dumps(out) + "\\n")
            sys.stdout.flush()
        """,
    )
    client = UiaSubprocessClient(worker_command=cmd)
    try:
        assert client.ping()["ok"] is True
        res = client.scan_controls(101)
        assert not res.degraded_visual_only
    finally:
        client.close()

    with pytest.raises(OSError):
        spawn_job_bound_worker(("__nonexistent_lingpaw_worker_binary_xyz__.exe",))


def test_screen_crop_checks_select_object_and_bitblt_and_win32_ctypes_signatures() -> None:
    calls: list[str] = []

    class CropGdiOps:
        def __init__(self, *, fail_select: bool = False) -> None:
            self.fail_select = fail_select

        def get_dc(self, hwnd: int) -> int:
            calls.append("get_dc")
            return 10

        def create_compatible_dc(self, hdc: int) -> int:
            calls.append("create_dc")
            return 20

        def create_compatible_bitmap(self, hdc: int, width: int, height: int) -> int:
            calls.append("create_bmp")
            return 30

        def select_object(self, hdc: int, obj: int) -> int:
            calls.append(f"select:{obj}")
            if self.fail_select:
                return 0
            return 40 if obj == 30 else 30

        def print_window(self, hwnd: int, hdc: int, flags: int) -> bool:
            return False

        def get_dibits_bgr(
            self, hdc: int, hbmp: int, width: int, height: int
        ) -> NDArray[np.uint8] | None:
            calls.append("get_dibits")
            return np.zeros((height, width, 3), dtype=np.uint8)

        def delete_object(self, obj: int) -> None:
            calls.append(f"delete_obj:{obj}")

        def delete_dc(self, hdc: int) -> None:
            calls.append(f"delete_dc:{hdc}")

        def release_dc(self, hwnd: int, hdc: int) -> None:
            calls.append(f"release_dc:{hdc}")

    # 1. Failed SelectObject -> returns None, skips BitBlt/GetDIBits, frees GDI handles.
    res_sel = capture_screen_crop_gdi(
        (0, 0, 16, 16), CropGdiOps(fail_select=True), lambda *_: True
    )
    assert res_sel is None
    assert "get_dibits" not in calls
    assert "delete_obj:30" in calls and "delete_dc:20" in calls and "release_dc:10" in calls

    # 2. Failed BitBlt -> returns None, skips GetDIBits, restores old_bmp & frees GDI handles.
    calls.clear()
    res_blt = capture_screen_crop_gdi((0, 0, 16, 16), CropGdiOps(), lambda *_: False)
    assert res_blt is None
    assert "get_dibits" not in calls
    assert "select:40" in calls and "delete_obj:30" in calls and "delete_dc:20" in calls
    assert "release_dc:10" in calls

    # 3. Verify explicit 64-bit ctypes signatures on Windows.
    if sys.platform == "win32":
        backend = Win32CaptureBackend()
        assert backend._kernel32.OpenProcess.restype is ctypes.c_void_p
        assert backend._user32.GetForegroundWindow.restype is ctypes.c_void_p
        assert backend._user32.WindowFromPoint.restype is ctypes.c_void_p
        assert backend._user32.GetAncestor.restype is ctypes.c_void_p
        assert backend._gdi32.BitBlt.argtypes is not None
        assert backend._advapi32.OpenProcessToken.argtypes is not None
        assert backend._advapi32.GetTokenInformation.argtypes is not None


def test_ptc_toolbox_returns_pure_json_primitives_and_non_nav_fails_closed() -> None:
    stop = StopSignal()
    lease_mgr = PhysicalInputLeaseManager(
        stop, on_mode_change=lambda _m: None, takeover_mode="manual", tail_settle_s=0.30
    )
    driver = RecordingDriver(lease_mgr)
    executor = DualTierEffectExecutor(
        driver=driver, lease_manager=lease_mgr, stop_signal=stop, wait_fn=lambda _s: False
    )
    geom = WindowGeometry(
        hwnd=91, title="Calc", class_name="CalcCls", client_rect=(0, 0, 400, 400)
    )
    capturer = DesktopWindowCapturer(FakeCaptureBackend(geom))
    cartridge = WindowsDesktopCartridge(
        capturer=capturer,
        uia_client=FakeUiaClient(),
        executor=executor,
        stop_signal=stop,
        target_hwnd=91,
        focus_window_fn=lambda _t: True,
    )
    tools = cartridge.get_ptc_toolbox()

    # Read and write toolbox handlers must pass HostToolProxy.sanitize_tool_return directly.
    for result in (
        tools["active_window"].handler(),
        tools["list_controls"].handler(),
        tools["focus_window"].handler("Calc"),
        tools["pointer_click"].handler(500, 500),
        tools["uia_key"].handler("1"),
    ):
        sanitized = sanitize_tool_return(result)
        assert sanitized == result

    # Fail-closed check: non-idempotent_nav effect class never falls back to pointer click.
    driver.events.clear()
    static = np.full((400, 400, 3), 40, dtype=np.uint8)
    ro_outcome = executor.execute_uia_action(
        tool_name="uia_read_probe",
        effect_class="read_only",
        geometry=geom,
        target_norm_xy=(500, 500),
        uia_action=lambda: UiaActionResult(ok=True, action="invoke", aid="x"),
        capture_frame=lambda: static,
        read_uia_state=lambda: {"child_count": 1},
    )
    assert ro_outcome.status is VerifyStatus.UNCERTAIN
    assert ro_outcome.used_pointer_fallback is False
    assert driver.events == []


def test_physical_input_detector_update_cursor_anchor_preserves_wm_input_takeover() -> None:
    from lingpaw.safety.native_input_guard import PhysicalInputDetector

    detector = PhysicalInputDetector(mouse_threshold_px=6.0)
    detector.arm(anchor_pos=(100, 100))

    # Syncing anchor for an authorized synthetic SetCursorPos avoids false-positive poll stop.
    detector.update_cursor_anchor((400, 400))
    assert detector.on_cursor_pos(400, 400) is None
    assert detector.on_cursor_pos(403, 403) is None

    # Any REAL physical mouse drift beyond threshold still stops immediately.
    assert detector.on_mouse_relative(dx=10, dy=0, h_device=12345) == "physical_mouse_move"
    assert detector.on_key_down(0x1B, h_device=12345) == "physical_esc"


@pytest.mark.parametrize("auto_select_companion", [True, False])
async def test_live_runner_roi_changed_ptc_handles_smart_auto_select(
    auto_select_companion: bool,
) -> None:
    from lingpaw.cartridges.windows_desktop.live_runner import (
        MatchedWindow,
        _execute_step_ptc,
    )
    from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime

    geom = WindowGeometry(
        hwnd=99, title="SmartApp", class_name="Chrome_WidgetWin_0", client_rect=(0, 0, 1000, 1000)
    )
    baseline = np.full((200, 200, 3), 40, dtype=np.uint8)
    after_click1 = baseline.copy()
    if auto_select_companion:
        # Simulate smart UI auto-lifting/highlighting companion item #2 around (800, 700).
        after_click1[125:155, 145:175] = 220

    clicked_phys: list[tuple[int, int]] = []

    class _DynamicBackend(FakeCaptureBackend):
        def print_window(self, hwnd: int, width: int, height: int) -> PrintWindowOutcome:
            _ = (hwnd, width, height)
            img = after_click1 if clicked_phys else baseline
            return PrintWindowOutcome(api_ok=True, frame_bgr=img.copy())

    class _SimpleDriver:
        def click(self, x_phys: int, y_phys: int) -> None:
            clicked_phys.append((x_phys, y_phys))

    capturer = DesktopWindowCapturer(_DynamicBackend(geom))
    frame = capturer.capture(99)
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "smart", allowed_windows=("SmartApp",))
        ptc = (
            "ctx.pointer_click(770, 718)\n"
            "ctx.wait_ms(10)\n"
            "if not ctx.roi_changed(800, 700):\n"
            "    ctx.pointer_click(800, 700)\n"
            "    ctx.wait_ms(10)\n"
            "ctx.pointer_click(689, 562)\n"
            'result = {"ok": True}\n'
        )
        clicks, status, err = _execute_step_ptc(
            ptc_src=ptc,
            matched=MatchedWindow(
                hwnd=99, title="SmartApp", class_name="Chrome_WidgetWin_0", pid=1
            ),
            frame=frame,
            capturer=capturer,
            core_runtime=runtime,
            grant_id=grant.grant_id,
            driver=_SimpleDriver(),  # type: ignore[arg-type]
            dry_run=False,
            click_gap_ms=0,
            coord_mode="norm",
            encoded_size=(1000, 1000),
        )
        assert status == "ok" and err is None
        if auto_select_companion:
            # Companion auto-selected -> click #2 skipped (only click #1 + Submit)!
            assert len(clicks) == 2
            assert clicks[-1] == (689, 562)
        else:
            # Companion NOT auto-selected -> click #1 + click #2 + Submit!
            assert len(clicks) == 3
            assert clicks[-1] == (689, 562)
    finally:
        await runtime.stop()


def test_live_runner_grids_parsers_and_payment_guard() -> None:
    from lingpaw.cartridges.windows_desktop.live_runner import (
        PAYMENT_HARD_STOP_PATTERN,
        draw_norm_grid,
        draw_pixel_grid,
        parse_json_reply,
    )

    sample = np.full((300, 500, 3), 80, dtype=np.uint8)
    assert draw_norm_grid(sample).shape == sample.shape
    assert draw_pixel_grid(sample).shape == sample.shape
    assert parse_json_reply('```json\n{"ok": true}\n```') == {"ok": True}
    assert PAYMENT_HARD_STOP_PATTERN.search("请使用微信支付完成确认付款") is not None
    assert PAYMENT_HARD_STOP_PATTERN.search("今日限时特惠弹窗，右上角有关闭按钮") is None
