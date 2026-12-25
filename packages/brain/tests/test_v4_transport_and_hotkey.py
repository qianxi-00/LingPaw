"""Hermetic v4.0 tests for Ctrl+F12 hotkey, zero mouse-move interrupt, grants, safety,
ScreenTransport (MuMu + WindowsDesktop), Win32SendInputDriver, SmartCursorSession,
and IsolatedBrowserController (P0-4, P0-5, P0-6, P1-1, P1-5, P1-6, P1-11).
"""

from __future__ import annotations

import ctypes
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray

from lingpaw.cartridges.windows_desktop.browser_tool import (
    IsolatedBrowserController,
    cmdline_uses_profile_dir,
    normalize_browser_target,
)
from lingpaw.cartridges.windows_desktop.capture import DesktopWindowCapturer, PrintWindowOutcome
from lingpaw.cartridges.windows_desktop.models import WindowGeometry
from lingpaw.cartridges.windows_desktop.pointer_fallback import (
    _INPUT,
    SmartCursorSession,
    Win32SendInputDriver,
    encode_utf16_code_units,
    run_with_physical_lease,
)
from lingpaw.cartridges.windows_desktop.safety_rules import (
    NEGATED_PAYMENT_MENTION_PATTERN,
    REAL_MONEY_PAYMENT_HARD_STOP_PATTERN,
    DesktopSafetyGuard,
    matches_real_money_payment,
)
from lingpaw.cartridges.windows_desktop.transport import WindowsDesktopTransport
from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime
from lingpaw.core.runtime.transport import (
    RollingActionRateLimiter,
    ScreenTransport,
)
from lingpaw.core.safety import ConfirmGate, PhysicalInputLeaseManager, TaskScopeGrantManager
from lingpaw.drivers.mumu_transport import MuMuEmulatorTransport
from lingpaw.safety.models import DriverIoError
from lingpaw.safety.native_input_guard import (
    DEFAULT_ESCAPE_HOTKEY,
    ESCAPE_HOTKEY_ID,
    FALLBACK_ESCAPE_HOTKEY,
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    VK_F12,
    VK_PAUSE,
    WM_HOTKEY,
    NativeInputGuard,
    parse_hotkey_spec,
)
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import IdempotentTouchGuard, MockEmulatorDriver


class _FakeHotKeyUser32:
    def __init__(self, real_u32: Any, *, register_fn: Any, unregister_fn: Any) -> None:
        self._real = real_u32
        self._register_fn = register_fn
        self._unregister_fn = unregister_fn

    def RegisterHotKey(self, hwnd: int, hotkey_id: int, fs_modifiers: int, vk: int) -> int:
        return int(self._register_fn(hwnd, hotkey_id, fs_modifiers, vk))

    def UnregisterHotKey(self, hwnd: int, hotkey_id: int) -> int:
        return int(self._unregister_fn(hwnd, hotkey_id))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


# --- 1. Hotkey Ctrl+F12, Configurable Spec & Fail-Closed CoreSafetyRuntime (P1-1) ---


def test_parse_hotkey_spec_and_defaults() -> None:
    assert DEFAULT_ESCAPE_HOTKEY == "Ctrl+F12"
    assert FALLBACK_ESCAPE_HOTKEY == "Ctrl+Alt+Pause"

    assert parse_hotkey_spec("Ctrl+F12") == (MOD_CONTROL | MOD_NOREPEAT, VK_F12, "Ctrl+F12")
    assert parse_hotkey_spec("control + alt + pause") == (
        MOD_CONTROL | MOD_ALT | MOD_NOREPEAT,
        VK_PAUSE,
        "Ctrl+Alt+Pause",
    )
    assert parse_hotkey_spec("shift+ctrl+f9") == (
        MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT,
        0x78,
        "Ctrl+Shift+F9",
    )
    for bad in ("", "F12", "Ctrl+", "Ctrl+Ctrl+F12", "Ctrl+F12+F11", "Ctrl+UnknownKey"):
        with pytest.raises(ValueError):
            parse_hotkey_spec(bad)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 RegisterHotKey requires Windows")
def test_native_input_guard_configurable_hotkey_and_ctrl_f12_default() -> None:
    stop = StopSignal()
    reg_calls: list[tuple[int, int, int]] = []
    guard = NativeInputGuard(stop, takeover_mode="manual", escape_hotkey="Ctrl+Alt+F10")
    guard._win32.user32 = _FakeHotKeyUser32(
        guard._win32.user32,
        register_fn=lambda _h, hid, mods, vk: (reg_calls.append((hid, mods, vk)) or 1),
        unregister_fn=lambda _h, _hid: 1,
    )
    guard.start()
    try:
        assert guard.configured_escape_hotkey == "Ctrl+Alt+F10"
        assert guard.active_escape_hotkey == "Ctrl+Alt+F10"
        assert reg_calls == [(ESCAPE_HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x79)]
    finally:
        assert guard.stop(timeout=1.0)


def test_physical_lease_default_manual_never_escalates_or_spawns_tail_timer() -> None:
    stop = StopSignal()
    transitions: list[str] = []
    mgr = PhysicalInputLeaseManager(stop, on_mode_change=transitions.append)
    assert mgr.escalates_to_strict is False
    assert mgr.effective_mode == "manual"

    ran = False

    def _work() -> str:
        nonlocal ran
        ran = True
        assert mgr.effective_mode == "manual"
        return "ok"

    assert run_with_physical_lease(mgr, stop, _work) == "ok"
    assert ran is True
    assert transitions == []
    assert mgr.effective_mode == "manual"
    assert mgr._timer is None

    # Stop immediately invalidates an active manual lease and blocks new acquisition.
    lease = mgr.acquire()
    assert lease.active is True
    stop.trigger_stop("escape_hotkey")
    assert lease.active is False
    with pytest.raises(InterruptedError):
        mgr.acquire()
    with pytest.raises(InterruptedError):
        run_with_physical_lease(mgr, stop, lambda: "nope")


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 message pump requires Windows")
async def test_core_runtime_manual_default_has_no_strict_guard_and_fails_closed_on_hotkey_loss(
) -> None:
    # Default manual mode: strict_guard is None, zero mouse-move interrupt, WM_HOTKEY stops <50ms.
    runtime = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    assert runtime.strict_guard is None
    assert runtime.has_strict_guard is False
    assert runtime.strict_guard_armed is False

    await runtime.start()
    try:
        assert runtime.active_escape_hotkey in {"Ctrl+F12", "Ctrl+Alt+Pause"}
        grant = runtime.authorize("window_allowlist", "work", allowed_windows=("Editor",))
        with runtime.physical_input(grant.grant_id, "Editor") as lease:
            assert lease.active is True
            assert runtime.physical_leases.effective_mode == "manual"
            # Mouse move & regular keys never stop manual mode.
            assert runtime.input_guard.dispatch_mouse_relative(500, 500, 0x12345) is None
            assert runtime.input_guard.dispatch_key_down(0x1B, 0x12345) is None
            assert runtime.stop_signal.is_stopped is False

            # WM_HOTKEY stops in <50ms and invalidates active lease immediately.
            assert runtime.input_guard._hwnd is not None
            t0 = time.perf_counter()
            assert runtime.input_guard._win32.user32.PostMessageW(
                runtime.input_guard._hwnd, WM_HOTKEY, ESCAPE_HOTKEY_ID, 0
            )
            assert runtime.stop_signal.event.wait(timeout=0.5)
            assert (time.perf_counter() - t0) * 1000.0 < 50.0
            assert lease.active is False
            assert runtime.stop_signal.last_reason == "escape_hotkey"
    finally:
        await runtime.stop()

    # Fail-closed when both hotkeys fail to register unless allow_stop_button_only=True.
    rt_fail = CoreSafetyRuntime(takeover_mode="manual", heartbeat_timeout_s=30.0)
    rt_fail.input_guard._win32.user32 = _FakeHotKeyUser32(
        rt_fail.input_guard._win32.user32,
        register_fn=lambda _h, _id, _m, _vk: 0,
        unregister_fn=lambda _h, _id: 1,
    )
    await rt_fail.start()
    try:
        assert rt_fail.active_escape_hotkey is None
        with pytest.raises(RuntimeError, match="escape hotkey unavailable"):
            rt_fail.authorize("window_allowlist", "fail", allowed_windows=("Editor",))
    finally:
        await rt_fail.stop()

    # Opt-in allow_stop_button_only permits authorization even when hotkeys are occupied.
    rt_opt = CoreSafetyRuntime(
        takeover_mode="manual",
        allow_stop_button_only=True,
        heartbeat_timeout_s=30.0,
    )
    rt_opt.input_guard._win32.user32 = _FakeHotKeyUser32(
        rt_opt.input_guard._win32.user32,
        register_fn=lambda _h, _id, _m, _vk: 0,
        unregister_fn=lambda _h, _id: 1,
    )
    await rt_opt.start()
    try:
        assert rt_opt.active_escape_hotkey is None
        grant_opt = rt_opt.authorize("window_allowlist", "opt", allowed_windows=("Editor",))
        with rt_opt.physical_input(grant_opt.grant_id, "Editor") as lease_opt:
            assert lease_opt.active is True
    finally:
        await rt_opt.stop()


# --- 2. Session-Scoped Auxiliary Window Registry (P0-4) ---


async def test_auxiliary_window_grant_lifecycle_and_core_runtime_validation() -> None:
    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "primary", allowed_windows=("MainApp",))
        gm = runtime.grant_manager

        with pytest.raises(ValueError):
            gm.attach_owned_auxiliary_window(grant.grant_id, 0, 100)
        with pytest.raises(ValueError):
            gm.attach_owned_auxiliary_window(grant.grant_id, 100, -1)

        assert gm.attach_owned_auxiliary_window("wrong-id", 0x1001, 4242) is False
        assert gm.attach_owned_auxiliary_window(grant.grant_id, 0x1001, 4242) is True
        assert gm.list_auxiliary_windows(grant.grant_id) == ((0x1001, 4242),)

        # Dynamic browser title passes when (hwnd, pid) matches owned aux window.
        assert gm.validate(
            grant.grant_id, window_title="Wikipedia - Edge", hwnd=0x1001, pid=4242
        )
        assert gm.validate(grant.grant_id, hwnd=0x1001, pid=4242)
        with runtime.physical_input(
            grant.grant_id, "Navigated Dynamic Title", hwnd=0x1001, pid=4242
        ) as lease:
            assert lease.active is True

        # Wrong pid, wrong hwnd, or missing pid are strictly rejected!
        assert not gm.validate(grant.grant_id, window_title="Wikipedia", hwnd=0x1001, pid=9999)
        assert not gm.validate(grant.grant_id, window_title="Wikipedia", hwnd=0x9999, pid=4242)
        assert not gm.validate(grant.grant_id, window_title="Wikipedia", hwnd=0x1001, pid=None)
        with pytest.raises(PermissionError):
            runtime.physical_input(grant.grant_id, "Wikipedia", hwnd=0x1001, pid=9999)

        # Emergency stop auto-clears auxiliary windows.
        runtime.trigger_emergency_stop("user_stop")
        assert gm.list_auxiliary_windows() == ()
        assert not gm.validate(grant.grant_id, hwnd=0x1001, pid=4242)

        # Fresh session & grant replacement also auto-clear aux windows.
        grant2 = runtime.authorize("window_allowlist", "g2", allowed_windows=("MainApp",))
        assert gm.attach_owned_auxiliary_window(grant2.grant_id, 0x2002, 5555) is True
        gm.revoke("manual")
        assert gm.list_auxiliary_windows() == ()

        # Session counter bump without stop clears stale aux windows too.
        grant3 = runtime.authorize("window_allowlist", "g3", allowed_windows=("MainApp",))
        assert gm.attach_owned_auxiliary_window(grant3.grant_id, 0x3003, 6666) is True
        runtime.stop_signal.reset_for_new_session()
        assert gm.list_auxiliary_windows() == ()
        assert not gm.validate(grant3.grant_id, hwnd=0x3003, pid=6666)
    finally:
        await runtime.stop()


# --- 3. Unified Real-Money Hard Stop & Negated Mentions (P0-6) ---


@pytest.mark.parametrize(
    "cta",
    [
        "微信支付",
        "支付宝",
        "扫码支付",
        "扫一扫付款",
        "确认付款",
        "立即支付",
        "确认支付",
        "去支付",
        "立即购买",
        "确认购买",
        "去购买",
        "收银台",
        "支付中心",
        "订单支付",
        "付款码",
        "免密支付",
        "自动续费",
        "付款密码",
        "支付密码",
        "银行卡",
        "实付 12.50",
        "应付金额",
        "提交订单",
        "确认订单",
        "人民币充值",
        "点券充值",
        "钻石充值",
        "6元",
        "68.50 元",
        "¥6",
        "￥ 199.00",
        "Proceed to checkout",
        "Place Order now",
        "Pay Now",
        "Credit Card number",
        "Use Alipay",
        "WeChat Pay QR",
    ],
)
def test_real_money_hard_stop_catches_all_ctas_and_wires_into_desktop_guard(cta: str) -> None:
    assert REAL_MONEY_PAYMENT_HARD_STOP_PATTERN.search(cta) is not None
    assert matches_real_money_payment(cta) is not None

    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grants.issue("window_allowlist", "app", allowed_windows=("GameApp",))
    guard = DesktopSafetyGuard(grants, ConfirmGate(stop))

    # Even before allowlist check, real-money CTA hard-stops right after UAC!
    verdict = guard.evaluate(
        "uia_invoke",
        "idempotent_nav",
        ("btn_cta",),
        {},
        {
            "window_title": "GameApp",
            "controls": [{"aid": "btn_cta", "name": cta, "is_password": False}],
        },
    )
    assert verdict.allow is False
    assert verdict.hard_stop is True
    assert verdict.abort_reason == "payment_or_sensitive_screen"


@pytest.mark.parametrize(
    "safe_text",
    [
        "购买",
        "购买经验",
        "购买商店槽位",
        "点击购买按钮升级",
        "Display settings",
        "Refresh list",
    ],
)
def test_bare_virtual_purchase_passes_without_false_hard_stop(safe_text: str) -> None:
    assert matches_real_money_payment(safe_text) is None
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grants.issue("window_allowlist", "app", allowed_windows=("App",))
    guard = DesktopSafetyGuard(grants, ConfirmGate(stop))

    verdict = guard.evaluate(
        "uia_invoke",
        "idempotent_nav",
        ("btn_buy_xp",),
        {},
        {
            "window_title": "App",
            "controls": [{"aid": "btn_buy_xp", "name": safe_text, "is_password": False}],
        },
    )
    assert verdict.allow is True
    assert verdict.hard_stop is False
    assert verdict.requires_confirmation is False


@pytest.mark.parametrize(
    "negated",
    [
        "不点击确认付款，先点右上角关闭",
        "不要去点立即购买按钮",
        "严禁进入收银台页面",
        "避开扫码支付和微信支付入口",
        "切勿点击提交订单或确认订单",
        "避免点券充值与钻石充值按钮",
        "Do not click checkout, click Close instead",
        "Never click pay now or place order",
    ],
)
def test_negated_payment_mentions_exempt_only_when_allowed(negated: str) -> None:
    assert NEGATED_PAYMENT_MENTION_PATTERN.search(negated) is not None
    assert matches_real_money_payment(negated, allow_negated=True) is None
    # Still catches a non-negated real-money screen in the same text!
    mixed = f"{negated}；弹窗标题：收银台 ¥68"
    assert matches_real_money_payment(mixed, allow_negated=True) is not None


def test_desktop_safety_guard_authorizes_attached_auxiliary_hwnd_pid() -> None:
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grant = grants.issue("window_allowlist", "app", allowed_windows=("MainApp",))
    assert grants.attach_owned_auxiliary_window(grant.grant_id, 0x7777, 8888) is True
    guard = DesktopSafetyGuard(grants, ConfirmGate(stop))

    ok = guard.evaluate(
        "pointer_click",
        "idempotent_nav",
        (500, 500),
        {},
        {"window_title": "Dynamic Search Results - Edge", "hwnd": 0x7777, "pid": 8888},
    )
    assert ok.allow is True and ok.hard_stop is False

    bad_pid = guard.evaluate(
        "pointer_click",
        "idempotent_nav",
        (500, 500),
        {},
        {"window_title": "Dynamic Search Results - Edge", "hwnd": 0x7777, "pid": 9999},
    )
    assert bad_pid.allow is False and bad_pid.abort_reason == "window_not_in_allowlist"

    # Real-money page inside aux browser still hard-stops!
    pay = guard.evaluate(
        "pointer_click",
        "idempotent_nav",
        (500, 500),
        {},
        {"window_title": "收银台 - Edge", "hwnd": 0x7777, "pid": 8888},
    )
    assert pay.allow is False and pay.hard_stop is True
    assert pay.abort_reason == "payment_or_sensitive_screen"


# --- 4. Upgraded Win32SendInputDriver & SmartCursorSession (P1-11) ---


def test_win32_send_input_driver_extended_ops_drag_stop_snapback_and_unicode() -> None:
    expected_input_size = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    assert ctypes.sizeof(_INPUT) == expected_input_size
    assert encode_utf16_code_units("A中😀") == (0x0041, 0x4E2D, 0xD83D, 0xDE00)

    cursor_log: list[tuple[int, int]] = []
    mouse_log: list[int] = []
    key_log: list[tuple[int, int]] = []
    unicode_scans: list[tuple[int, int]] = []
    drag_entered_move = threading.Event()

    class _FakeUser32:
        def __init__(self) -> None:
            self.pos = (10, 10)

        def SetCursorPos(self, x: int, y: int) -> int:
            self.pos = (x, y)
            cursor_log.append((x, y))
            if len(cursor_log) >= 2 and x != 100:
                drag_entered_move.set()
            return 1

        def GetCursorPos(self, pt_ptr: Any) -> int:
            pt_ptr._obj.x = self.pos[0]
            pt_ptr._obj.y = self.pos[1]
            return 1

        def mouse_event(
            self, flags: int, dx: int, dy: int, data: int, extra: int
        ) -> None:
            _ = (dx, dy, data, extra)
            mouse_log.append(flags)

        def keybd_event(self, vk: int, scan: int, flags: int, extra: int) -> None:
            _ = (scan, extra)
            key_log.append((vk, flags))

        def VkKeyScanW(self, ch_ord: int) -> int:
            return ch_ord

        def SendInput(self, count: int, inputs_ptr: Any, size: int) -> int:
            assert size == ctypes.sizeof(_INPUT)
            for idx in range(count):
                item = inputs_ptr[idx]
                unicode_scans.append((int(item.ki.wScan), int(item.ki.dwFlags)))
            return count

    stop_event = threading.Event()
    driver = object.__new__(Win32SendInputDriver)
    driver._user32 = _FakeUser32()
    driver._hold_s = 0.005
    driver._move_settle_s = 0.0
    driver._on_synthetic_cursor_move = None
    driver._stop_event = stop_event
    driver._held_lock = threading.Lock()
    driver._held_mouse_up_flags = set()
    driver._held_vks = []

    # right_click & double_click & hover
    driver.right_click(20, 30, hold_ms=1)
    assert mouse_log == [
        Win32SendInputDriver._MOUSEEVENTF_RIGHTDOWN,
        Win32SendInputDriver._MOUSEEVENTF_RIGHTUP,
    ]
    mouse_log.clear()
    driver.double_click(40, 50, interval_ms=1, hold_ms=1)
    assert mouse_log == [
        Win32SendInputDriver._MOUSEEVENTF_LEFTDOWN,
        Win32SendInputDriver._MOUSEEVENTF_LEFTUP,
        Win32SendInputDriver._MOUSEEVENTF_LEFTDOWN,
        Win32SendInputDriver._MOUSEEVENTF_LEFTUP,
    ]
    driver.hover(60, 70, duration_ms=1)
    assert cursor_log[-1] == (60, 70)

    # hotkey releases held keys in reverse order in finally
    key_log.clear()
    driver.hotkey(["ctrl", "shift", "c"], hold_ms=1)
    downs = [vk for vk, flags in key_log if flags == 0]
    ups = [vk for vk, flags in key_log if flags == Win32SendInputDriver._KEYEVENTF_KEYUP]
    assert downs == [0x11, 0x10, ord("c")]
    assert ups == list(reversed(downs))

    # type_text sends UTF-16LE code units including surrogate pairs
    unicode_scans.clear()
    driver.type_text("中😀")
    down_scans = [
        scan
        for scan, flags in unicode_scans
        if flags == Win32SendInputDriver._KEYEVENTF_UNICODE
    ]
    assert down_scans == [
        0x4E2D,
        0xD83D,
        0xDE00,
    ]
    assert len(unicode_scans) == 6

    # Mid-drag stop snaps directly SetCursorPos(start) BEFORE LEFTUP in <50ms!
    cursor_log.clear()
    mouse_log.clear()
    drag_entered_move.clear()

    def _run_drag() -> None:
        driver.drag(100, 100, 500, 500, hold_ms=5, move_ms=600, release_ms=100, steps=12)

    worker = threading.Thread(target=_run_drag)
    worker.start()
    assert drag_entered_move.wait(timeout=1.0)
    t_stop = time.perf_counter()
    stop_event.set()
    worker.join(timeout=1.0)
    assert not worker.is_alive()
    assert (time.perf_counter() - t_stop) * 1000.0 < 50.0
    # Final cursor position before LEFTUP MUST be start (100, 100), not end (500, 500)!
    assert cursor_log[-1] == (100, 100)
    assert mouse_log == [
        Win32SendInputDriver._MOUSEEVENTF_LEFTDOWN,
        Win32SendInputDriver._MOUSEEVENTF_LEFTUP,
    ]


def test_smart_cursor_session_politeness_and_drift_detection() -> None:
    pos = [100, 100]
    restored_to: list[tuple[int, int]] = []
    stop = StopSignal()

    def get_pos() -> tuple[int, int]:
        return (pos[0], pos[1])

    def set_pos(x: int, y: int) -> None:
        pos[0], pos[1] = x, y
        restored_to.append((x, y))

    # 1. User never moves -> restores saved_pos at batch end.
    with SmartCursorSession(
        get_cursor_pos=get_pos, set_cursor_pos=set_pos, stop_signal=stop
    ) as sess:
        sess.before_synthetic_move(400, 400)
        pos[0], pos[1] = 400, 400
    assert sess.user_moved is False
    assert sess.restored is True
    assert restored_to == [(100, 100)]

    # 2. User moves BEFORE first synthetic move -> detected and NOT restored!
    restored_to.clear()
    pos[0], pos[1] = 100, 100
    with SmartCursorSession(
        get_cursor_pos=get_pos, set_cursor_pos=set_pos, stop_signal=stop
    ) as sess2:
        pos[0], pos[1] = 140, 100  # user moved 40px before first click!
        sess2.before_synthetic_move(400, 400)
        pos[0], pos[1] = 400, 400
    assert sess2.user_moved is True
    assert sess2.restored is False
    assert restored_to == []

    # 3. User moves AFTER last synthetic move before finish -> NOT restored!
    restored_to.clear()
    pos[0], pos[1] = 100, 100
    with SmartCursorSession(
        get_cursor_pos=get_pos, set_cursor_pos=set_pos, stop_signal=stop
    ) as sess3:
        sess3.before_synthetic_move(400, 400)
        pos[0], pos[1] = 430, 400  # user drifted 30px before restore
    assert sess3.user_moved is True
    assert sess3.restored is False
    assert restored_to == []

    # 4. StopSignal fired -> never restores cursor!
    restored_to.clear()
    pos[0], pos[1] = 100, 100
    with SmartCursorSession(
        get_cursor_pos=get_pos, set_cursor_pos=set_pos, stop_signal=stop
    ) as sess4:
        sess4.before_synthetic_move(400, 400)
        pos[0], pos[1] = 400, 400
        stop.trigger_stop("escape_hotkey")
    assert sess4.restored is False
    assert restored_to == []


# --- 5. Unified ScreenTransport: MuMuEmulatorTransport & WindowsDesktopTransport (P1-5) ---


class _FakeMuMuCaptureDriver(MockEmulatorDriver):
    def __init__(
        self, width: int = 1920, height: int = 1080, *, fail_capture: bool = False
    ) -> None:
        super().__init__()
        self.width = width
        self.height = height
        self.fail_capture = fail_capture

    def capture_bgr(self) -> tuple[NDArray[np.uint8], int, int]:
        if self.fail_capture:
            raise DriverIoError("ipc_disconnected")
        return np.full((self.height, self.width, 3), 100, dtype=np.uint8), self.width, self.height


def test_mumu_emulator_transport_contract_mapping_apm_stop_and_honest_unsupported() -> None:
    now = [100.0]
    waits: list[float] = []

    def fake_wait(_stop: StopSignal, delay: float) -> bool:
        waits.append(delay)
        now[0] += delay
        return False

    stop = StopSignal()
    driver = _FakeMuMuCaptureDriver(width=1920, height=1080)
    guard = IdempotentTouchGuard(driver)
    limiter = RollingActionRateLimiter(clock=lambda: now[0], wait_fn=fake_wait)
    transport = MuMuEmulatorTransport(
        driver,
        stop_signal=stop,
        touch_guard=guard,
        rate_limiter=limiter,
        clock=lambda: now[0],
    )
    assert isinstance(transport, ScreenTransport)
    assert transport.transport_kind == "mumu_emulator"

    # Capture returns TransportFrame with FrameGeometry; DriverIoError never raises!
    frame = transport.capture()
    assert frame.frame_bgr is not None
    assert frame.geometry.client_rect == (0, 0, 1920, 1080)
    assert frame.error == ""
    driver.fail_capture = True
    err_frame = transport.capture()
    assert err_frame.frame_bgr is None
    assert "ipc_disconnected" in err_frame.error
    driver.fail_capture = False

    # bind_target bumps epoch
    prev_epoch = frame.epoch_id
    transport.bind_target(2)
    assert transport.current_target_id() == 2
    assert transport.capture().epoch_id > prev_epoch

    # Coordinate mapping round(n*(W-1)/1000) + 1-based contacts + APM pacing
    r1 = transport.click(500, 500, hold_ms=1)
    assert r1.ok is True
    assert r1.data == {"x": round(500 * 1919 / 1000), "y": round(500 * 1079 / 1000), "clicks": 1}
    downs = [ev for ev in driver.events if ev[1] == "touch_down"]
    assert downs[0][2] == 1  # 1-based contact!

    # Subsequent actions within window trigger >= 160ms interval pacing (default 6/s).
    assert transport.click(1000, 1000, hold_ms=1).ok is True
    assert transport.click(0, 0, hold_ms=1).ok is True
    assert transport.click(250, 250, hold_ms=1).ok is True
    assert len(waits) >= 3
    assert all(w >= 0.15 for w in waits[:3])

    # Honest unsupported_on_touch_transport for desktop-only actions
    for res in (
        transport.click(500, 500, button="right"),
        transport.hover(500, 500),
        transport.hotkey(["ctrl", "c"]),
        transport.press_key("enter"),
        transport.type_text("hello"),
    ):
        assert res.ok is False
        assert res.code == "unsupported_on_touch_transport"

    # Emergency stop mid-drag releases active contacts in <50ms!
    drag_started = threading.Event()
    orig_down = driver.raw_touch_down

    def _signal_down(contact: int, x: int, y: int) -> int:
        rc = orig_down(contact, x, y)
        drag_started.set()
        return rc

    driver.raw_touch_down = _signal_down  # type: ignore[method-assign]
    result_box: list[Any] = []
    t = threading.Thread(
        target=lambda: result_box.append(
            transport.drag(100, 100, 900, 900, hold_ms=500, move_ms=500, release_ms=100)
        )
    )
    t.start()
    assert drag_started.wait(timeout=1.0)
    t_stop = time.perf_counter()
    stop.trigger_stop("escape_hotkey")
    t.join(timeout=1.0)
    assert (time.perf_counter() - t_stop) * 1000.0 < 50.0
    assert guard.active_contacts == frozenset()
    assert result_box[0].ok is False and result_box[0].code == "stopped"
    transport.close()


async def test_windows_desktop_transport_bind_target_aux_grant_apm_and_politeness() -> None:
    now = [200.0]
    waits: list[float] = []

    def fake_wait(_stop: StopSignal, delay: float) -> bool:
        waits.append(delay)
        now[0] += delay
        return False

    geom_primary = WindowGeometry(
        hwnd=101,
        title="PrimaryApp",
        class_name="PrimaryCls",
        client_rect=(10, 20, 1010, 520),
        window_rect=(0, 0, 1020, 530),
    )
    geom_browser = WindowGeometry(
        hwnd=202,
        title="Search Results - Microsoft Edge",
        class_name="Chrome_WidgetWin_1",
        client_rect=(0, 0, 1280, 720),
        window_rect=(0, 0, 1280, 720),
    )
    geoms = {101: geom_primary, 202: geom_browser}
    pids = {101: 1111, 202: 2222}

    class _Backend:
        def ensure_pmv2(self) -> bool:
            return True

        def get_window_geometry(self, hwnd: int) -> WindowGeometry:
            return geoms[hwnd]

        def get_active_window(self) -> WindowGeometry:
            return geom_primary

        def window_from_point(self, x_phys: int, y_phys: int) -> int:
            _ = (x_phys, y_phys)
            return current_hwnd[0]

        def root_window(self, hwnd: int) -> int:
            return hwnd

        def print_window(self, hwnd: int, width: int, height: int) -> PrintWindowOutcome:
            _ = hwnd
            return PrintWindowOutcome(
                frame_bgr=np.full((max(1, height), max(1, width), 3), 90, dtype=np.uint8),
                api_ok=True,
                is_all_black=False,
            )

        def screen_crop(self, rect: tuple[int, int, int, int]) -> NDArray[np.uint8] | None:
            _ = rect
            return None

    current_hwnd = [101]
    cursor = [50, 50]
    ops: list[tuple[str, Any]] = []
    released = [0]

    class _FakeDesktopDriver:
        def get_cursor_pos(self) -> tuple[int, int]:
            return (cursor[0], cursor[1])

        def set_cursor_pos(self, x: int, y: int) -> None:
            cursor[0], cursor[1] = x, y
            ops.append(("restore_cursor", (x, y)))

        def click(self, x: int, y: int, *, hold_ms: int = 70) -> None:
            cursor[0], cursor[1] = x, y
            ops.append(("click", (x, y, hold_ms)))

        def right_click(self, x: int, y: int, *, hold_ms: int = 70) -> None:
            cursor[0], cursor[1] = x, y
            ops.append(("right_click", (x, y)))

        def double_click(self, x: int, y: int, *, hold_ms: int = 70) -> None:
            cursor[0], cursor[1] = x, y
            ops.append(("double_click", (x, y)))

        def drag(self, x1: int, y1: int, x2: int, y2: int, **_kw: Any) -> None:
            cursor[0], cursor[1] = x2, y2
            ops.append(("drag", (x1, y1, x2, y2)))

        def hover(self, x: int, y: int, *, duration_ms: int = 400) -> None:
            cursor[0], cursor[1] = x, y
            ops.append(("hover", (x, y, duration_ms)))

        def scroll(self, x: int, y: int, delta: int) -> None:
            cursor[0], cursor[1] = x, y
            ops.append(("scroll", (x, y, delta)))

        def press_key(self, key: str) -> None:
            ops.append(("press_key", key))

        def hotkey(self, keys: list[str]) -> None:
            ops.append(("hotkey", tuple(keys)))

        def type_text(self, text: str) -> None:
            ops.append(("type_text", text))

        def release_all(self) -> None:
            released[0] += 1

    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "work", allowed_windows=("PrimaryApp",))
        capturer = DesktopWindowCapturer(_Backend())
        limiter = RollingActionRateLimiter(clock=lambda: now[0], wait_fn=fake_wait)
        transport = WindowsDesktopTransport(
            capturer=capturer,
            driver=_FakeDesktopDriver(),
            core_runtime=runtime,
            grant_id_provider=lambda: grant.grant_id,
            target_hwnd=101,
            rate_limiter=limiter,
            pid_resolver=lambda h: pids.get(h, 0),
            clock=lambda: now[0],
        )
        assert isinstance(transport, ScreenTransport)
        assert transport.transport_kind == "windows_desktop"

        f1 = transport.capture()
        assert f1.frame_bgr is not None
        assert f1.geometry.hwnd == 101 and f1.geometry.pid == 1111

        with transport.cursor_batch() as batch:
            assert transport.click(500, 500).ok is True
            assert transport.drag(100, 100, 900, 900).ok is True
            assert transport.type_text("你好").ok is True
        assert batch.restored is True
        assert cursor == [50, 50]
        assert len(waits) >= 2

        # Switch to isolated browser window without attaching aux grant -> denied!
        current_hwnd[0] = 202
        transport.bind_target(202)
        denied = transport.click(500, 500)
        assert denied.ok is False and denied.code == "grant_denied"

        # Attach aux window (202, 2222) -> click succeeds despite dynamic title!
        assert runtime.grant_manager.attach_owned_auxiliary_window(grant.grant_id, 202, 2222)
        assert transport.click(500, 500).ok is True

        # Stop callback invokes release_all immediately!
        runtime.trigger_emergency_stop("escape_hotkey")
        assert released[0] >= 1
        transport.close()
    finally:
        await runtime.stop()


# --- 6. IsolatedBrowserController (P0-4, P0-5) ---


def test_browser_url_normalization_and_profile_cmdline_matching(tmp_path: Path) -> None:
    assert normalize_browser_target("https://example.com/a?b=1") == "https://example.com/a?b=1"
    assert normalize_browser_target("about:blank") == "about:blank"
    assert normalize_browser_target("python fts5 trigram").startswith("https://")
    for bad in (
        "",
        "   ",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "data:text/html,hi",
    ):
        with pytest.raises(ValueError):
            normalize_browser_target(bad)

    p1 = tmp_path / "session-1"
    p10 = tmp_path / "session-10"
    p1.mkdir()
    p10.mkdir()
    assert cmdline_uses_profile_dir(f'"msedge.exe" --user-data-dir="{p1}" --new-window', p1)
    assert cmdline_uses_profile_dir(f"msedge.exe --user-data-dir={p1} https://a.test", p1)
    # Exact boundary check: session-10 must NOT match session-1!
    assert not cmdline_uses_profile_dir(f"msedge.exe --user-data-dir={p10}", p1)
    assert not cmdline_uses_profile_dir("msedge.exe --new-window", p1)


def test_isolated_browser_controller_job_aux_grant_spoof_rejection_and_stop_cleanup(
    tmp_path: Path,
) -> None:
    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grant = grants.issue("window_allowlist", "research", allowed_windows=("MainApp",))
    fake_exe = tmp_path / "msedge.exe"
    fake_exe.write_bytes(b"fake")

    job_events: list[tuple[str, Any]] = []

    class _FakeJob:
        def assign(self, pid: int) -> None:
            job_events.append(("assign", pid))

        def terminate(self) -> None:
            job_events.append(("terminate", None))

        def close(self) -> None:
            job_events.append(("close", None))

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def poll(self) -> int | None:
            return None

    spawned_cmds: list[list[str]] = []

    def _spawn(cmd: Any) -> _FakeProc:
        spawned_cmds.append(list(cmd))
        return _FakeProc(pid=4321)

    # 1. Mismatched cmdline (simulating Edge reusing existing non-isolated browser) -> rejected!
    spoof_ctrl = IsolatedBrowserController(
        stop_signal=stop,
        grant_manager=grants,
        profiles_root=tmp_path / "profiles",
        browser_executable=fake_exe,
        job_factory=_FakeJob,
        process_spawner=_spawn,
        window_finder=lambda pid, _dir: (0x5555, pid),
        cmdline_reader=lambda _pid: "msedge.exe --user-data-dir=C:\\Users\\RealProfile",
    )
    with pytest.raises(PermissionError, match="command line does not match"):
        spoof_ctrl.open("https://example.com", grant_id=grant.grant_id)
    assert grants.list_auxiliary_windows(grant.grant_id) == ()
    assert ("terminate", None) in job_events
    assert list((tmp_path / "profiles").iterdir()) == []
    spoof_ctrl.shutdown()

    # 2. Valid isolated browser attaches (hwnd, pid) and cleans up <50ms on stop_signal!
    job_events.clear()
    spawned_cmds.clear()
    valid_ctrl = IsolatedBrowserController(
        stop_signal=stop,
        grant_manager=grants,
        profiles_root=tmp_path / "profiles",
        browser_executable=fake_exe,
        job_factory=_FakeJob,
        process_spawner=_spawn,
        window_finder=lambda pid, _dir: (0x6666, pid),
        cmdline_reader=lambda _pid: " ".join(spawned_cmds[-1]),
    )
    session = valid_ctrl.open("python docs", grant_id=grant.grant_id)
    assert session.hwnd == 0x6666 and session.pid == 4321
    assert session.profile_dir.is_dir()
    assert f"--user-data-dir={session.profile_dir}" in spawned_cmds[-1]
    assert grants.validate(grant.grant_id, window_title="Any Title", hwnd=0x6666, pid=4321)
    assert ("assign", 4321) in job_events

    t_stop = time.perf_counter()
    stop.trigger_stop("escape_hotkey")
    assert (time.perf_counter() - t_stop) * 1000.0 < 50.0
    assert ("terminate", None) in job_events
    assert ("close", None) in job_events
    assert not session.profile_dir.exists()
    assert valid_ctrl.active_session is None
    assert grants.list_auxiliary_windows() == ()
    valid_ctrl.shutdown()


def test_isolated_browser_stop_with_locked_profile_dir_stays_under_50ms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-5 regression: locked profile_dir during _on_stop must NOT block trigger_stop()."""
    import shutil

    import lingpaw.cartridges.windows_desktop.browser_tool as browser_mod

    stop = StopSignal()
    grants = TaskScopeGrantManager(stop)
    grant = grants.issue("window_allowlist", "locked", allowed_windows=("MainApp",))
    fake_exe = tmp_path / "msedge.exe"
    fake_exe.write_bytes(b"fake")

    job_events: list[str] = []

    class _FakeJob:
        def assign(self, _pid: int) -> None:
            job_events.append("assign")

        def terminate(self) -> None:
            job_events.append("terminate")

        def close(self) -> None:
            job_events.append("close")

    class _FakeProc:
        pid = 9876

        def poll(self) -> int | None:
            return None

    spawned_cmds: list[list[str]] = []
    ctrl = IsolatedBrowserController(
        stop_signal=stop,
        grant_manager=grants,
        profiles_root=tmp_path / "profiles",
        browser_executable=fake_exe,
        job_factory=_FakeJob,
        process_spawner=lambda cmd: (spawned_cmds.append(list(cmd)) or _FakeProc()),
        window_finder=lambda pid, _dir: (0x8888, pid),
        cmdline_reader=lambda _pid: " ".join(spawned_cmds[-1]),
    )
    session = ctrl.open("https://example.com", grant_id=grant.grant_id)
    marker = session.profile_dir / "lockfile"
    marker.write_text("busy", encoding="utf-8")

    real_rmtree = shutil.rmtree
    rmtree_attempts = [0]

    def _flaky_rmtree(path: Any, ignore_errors: bool = False) -> None:
        rmtree_attempts[0] += 1
        # Simulate Chromium holding a lock during the first 2 rmtree attempts.
        if rmtree_attempts[0] <= 2:
            return
        real_rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(browser_mod.shutil, "rmtree", _flaky_rmtree)

    downstream_called_at: list[float] = []
    stop.register_callback(lambda _r, _s: downstream_called_at.append(time.perf_counter()))

    t0 = time.perf_counter()
    stop.trigger_stop("escape_hotkey")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 50.0, f"trigger_stop stalled on locked profile_dir: {elapsed_ms:.2f}ms"
    assert downstream_called_at and (downstream_called_at[0] - t0) * 1000.0 < 50.0
    assert job_events == ["assign", "terminate", "close"]
    assert grants.list_auxiliary_windows() == ()

    # Background cleanup finishes deleting profile_dir once unlocked.
    deadline = time.monotonic() + 1.0
    while session.profile_dir.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not session.profile_dir.exists()
    ctrl.shutdown()


def test_doudizhu_deleted_and_static_zero_game_keyword_gate_on_owned_paths() -> None:
    brain_root = Path(__file__).resolve().parents[1] / "lingpaw"
    assert not (brain_root / "cartridges" / "doudizhu").exists()
    forbidden = re.compile(
        r"doudizhu|斗地主|地主|王炸|欢乐豆|jcc|hextech|satchel|carousel|金铲铲|海克斯",
        re.IGNORECASE,
    )
    targets = [
        brain_root / "core",
        brain_root / "cartridges" / "windows_desktop",
        brain_root / "drivers" / "mumu_ipc.py",
        brain_root / "drivers" / "mumu_probe.py",
        brain_root / "drivers" / "mumu_transport.py",
    ]
    for target in targets:
        assert target.exists(), f"Missing gate target: {target}"
        files = [target] if target.is_file() else list(target.rglob("*.py"))
        for path in files:
            text = path.read_text(encoding="utf-8")
            assert forbidden.search(text) is None, f"Forbidden game keyword found in {path}"


# --- 7. v4.2 P0-6: Split rate limiter, post-wait TOCTOU, boundary occlusion, hover & shared ---


def test_p06_split_rate_limiter_enforces_spacing_after_120ms_post_wait_check() -> None:
    """Simulated 120ms post-wait check never collapses spacing to 40ms or allows 7/s."""
    now = [100.0]

    def _fake_wait(_stop: StopSignal, delay: float) -> bool:
        now[0] += delay
        return False

    stop = StopSignal()
    limiter = RollingActionRateLimiter(clock=lambda: now[0], wait_fn=_fake_wait)
    dispatches: list[float] = []

    for _ in range(8):
        while True:
            assert limiter.wait_until_ready(stop) is True
            now[0] += 0.120  # simulate 120ms post-wait capture/occlusion check
            if limiter.try_commit_slot(stop):
                dispatches.append(now[0])
                break

    assert len(dispatches) == 8
    for idx in range(1, len(dispatches)):
        assert dispatches[idx] - dispatches[idx - 1] >= 0.160 - 1e-6
    for idx, ts in enumerate(dispatches):
        in_window = sum(1 for prev in dispatches[: idx + 1] if prev > ts - 1.0)
        assert in_window <= 6


async def test_p06_windows_transport_rechecks_after_wait_and_1000_boundary_occlusion() -> None:
    """_prepare_dispatch rechecks geometry/bind_epoch/occlusion after wait; 1000 -> (w-1, h-1)."""
    geom_101 = WindowGeometry(
        hwnd=101,
        title="TargetApp",
        class_name="AppCls",
        client_rect=(0, 0, 1280, 720),
        window_rect=(0, 0, 1280, 720),
    )
    geom_202 = WindowGeometry(
        hwnd=202,
        title="OtherApp",
        class_name="AppCls",
        client_rect=(0, 0, 1280, 720),
        window_rect=(0, 0, 1280, 720),
    )
    geoms = {101: geom_101, 202: geom_202}
    pids = {101: 1111, 202: 2222}
    hit_points: list[tuple[int, int]] = []
    occluded_after_wait = [False]
    rebind_during_wait = [False]
    move_during_wait = [False]
    clicks: list[tuple[int, int]] = []

    class _Backend:
        def ensure_pmv2(self) -> bool:
            return True

        def get_window_geometry(self, hwnd: int) -> WindowGeometry:
            return geoms[hwnd]

        def get_active_window(self) -> WindowGeometry:
            return geom_101

        def window_from_point(self, x_phys: int, y_phys: int) -> int:
            hit_points.append((x_phys, y_phys))
            return 999 if occluded_after_wait[0] else 101

        def root_window(self, hwnd: int) -> int:
            return hwnd

        def print_window(self, hwnd: int, width: int, height: int) -> PrintWindowOutcome:
            _ = hwnd
            return PrintWindowOutcome(
                frame_bgr=np.full((max(1, height), max(1, width), 3), 80, dtype=np.uint8),
                api_ok=True,
                is_all_black=False,
            )

        def screen_crop(self, rect: tuple[int, int, int, int]) -> NDArray[np.uint8] | None:
            _ = rect
            return None

    class _Driver:
        def get_cursor_pos(self) -> tuple[int, int]:
            return (10, 10)

        def set_cursor_pos(self, x: int, y: int) -> None:
            _ = (x, y)

        def click(self, x: int, y: int, *, hold_ms: int = 70) -> None:
            _ = hold_ms
            clicks.append((x, y))

        def right_click(self, x: int, y: int, *, hold_ms: int = 70) -> None:
            _ = (x, y, hold_ms)

        def double_click(self, x: int, y: int, *, hold_ms: int = 70) -> None:
            _ = (x, y, hold_ms)

        def drag(self, x1: int, y1: int, x2: int, y2: int, **_kw: Any) -> None:
            _ = (x1, y1, x2, y2)

        def hover(self, x: int, y: int, *, duration_ms: int = 400) -> None:
            _ = (x, y, duration_ms)

        def scroll(self, x: int, y: int, delta: int) -> None:
            _ = (x, y, delta)

        def press_key(self, key: str) -> None:
            _ = key

        def hotkey(self, keys: list[str]) -> None:
            _ = keys

        def type_text(self, text: str) -> None:
            _ = text

        def release_all(self) -> None:
            pass

    now = [50.0]
    waits: list[float] = []
    transport_ref: list[WindowsDesktopTransport] = []

    def _wait_fn(_stop: StopSignal, delay: float) -> bool:
        waits.append(delay)
        now[0] += delay
        if rebind_during_wait[0] and transport_ref:
            transport_ref[0].bind_target(202)
        if move_during_wait[0]:
            geoms[101] = WindowGeometry(
                hwnd=101,
                title="TargetApp",
                class_name="AppCls",
                client_rect=(100, 100, 1380, 820),
                window_rect=(100, 100, 1380, 820),
            )
            occluded_after_wait[0] = True
        return False

    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "p06", allowed_windows=("TargetApp",))
        capturer = DesktopWindowCapturer(_Backend())
        limiter = RollingActionRateLimiter(clock=lambda: now[0], wait_fn=_wait_fn)
        transport = WindowsDesktopTransport(
            capturer=capturer,
            driver=_Driver(),
            core_runtime=runtime,
            grant_id_provider=lambda: grant.grant_id,
            target_hwnd=101,
            rate_limiter=limiter,
            pid_resolver=lambda h: pids.get(h, 0),
            clock=lambda: now[0],
        )
        transport_ref.append(transport)

        # (1000, 1000) boundary occlusion check must use (1279, 719), NOT (1280, 720)!
        r_edge = transport.click(1000, 1000)
        assert r_edge.ok is True
        assert hit_points[-1] == (1279, 719)
        assert clicks[-1] == (1279, 719)

        # Geometry moved & occluded during wait_until_ready -> rejected with fresh coords checked.
        clicks.clear()
        hit_points.clear()
        move_during_wait[0] = True
        r_occ = transport.click(500, 500)
        assert r_occ.ok is False and r_occ.code == "target_occluded"
        assert hit_points == [(740, 460)]
        assert clicks == []
        move_during_wait[0] = False
        occluded_after_wait[0] = False
        geoms[101] = geom_101

        # Rebound during wait_until_ready -> rejected with target_changed.
        # Commit one clean click first so the next click enters wait_until_ready.
        assert transport.click(100, 100).ok is True
        clicks.clear()
        rebind_during_wait[0] = True
        r_rebind = transport.click(500, 500)
        assert r_rebind.ok is False and r_rebind.code == "target_changed"
        assert clicks == []
        transport.close()
    finally:
        await runtime.stop()


async def test_p06_hover_is_rate_limited() -> None:
    """WindowsDesktopTransport.hover enforces RollingActionRateLimiter (use_rate_limit=True)."""
    now = [300.0]
    waits: list[float] = []

    def _wait_fn(_stop: StopSignal, delay: float) -> bool:
        waits.append(delay)
        now[0] += delay
        return False

    geom = WindowGeometry(
        hwnd=303,
        title="HoverApp",
        class_name="Cls",
        client_rect=(0, 0, 800, 600),
        window_rect=(0, 0, 800, 600),
    )

    class _Backend:
        def ensure_pmv2(self) -> bool:
            return True

        def get_window_geometry(self, _hwnd: int) -> WindowGeometry:
            return geom

        def get_active_window(self) -> WindowGeometry:
            return geom

        def window_from_point(self, _x: int, _y: int) -> int:
            return 303

        def root_window(self, hwnd: int) -> int:
            return hwnd

        def print_window(self, _hwnd: int, width: int, height: int) -> PrintWindowOutcome:
            return PrintWindowOutcome(
                frame_bgr=np.full((max(1, height), max(1, width), 3), 50, dtype=np.uint8),
                api_ok=True,
                is_all_black=False,
            )

        def screen_crop(self, _rect: tuple[int, int, int, int]) -> NDArray[np.uint8] | None:
            return None

    class _Driver:
        def get_cursor_pos(self) -> tuple[int, int]:
            return (0, 0)

        def set_cursor_pos(self, _x: int, _y: int) -> None:
            pass

        def click(self, _x: int, _y: int, *, hold_ms: int = 70) -> None:
            _ = hold_ms

        def hover(self, _x: int, _y: int, *, duration_ms: int = 400) -> None:
            _ = duration_ms

        def release_all(self) -> None:
            pass

    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "hover", allowed_windows=("HoverApp",))
        transport = WindowsDesktopTransport(
            capturer=DesktopWindowCapturer(_Backend()),
            driver=_Driver(),
            core_runtime=runtime,
            grant_id_provider=lambda: grant.grant_id,
            target_hwnd=303,
            rate_limiter=RollingActionRateLimiter(clock=lambda: now[0], wait_fn=_wait_fn),
            pid_resolver=lambda _h: 1234,
            clock=lambda: now[0],
        )
        assert transport.click(100, 100).ok is True
        waits.clear()
        assert transport.hover(200, 200, duration_ms=1).ok is True
        assert waits and waits[0] >= 0.15
        transport.close()
    finally:
        await runtime.stop()


async def test_p06_live_runner_shares_rate_limiter_across_sequential_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LiveGeneralAgentRunner injects one persistent _shared_rate_limiter across commands."""
    import lingpaw.cartridges.windows_desktop.live_runner as lr
    from lingpaw.config import LingPawSettings

    seen_limiters: list[Any] = []

    class _FakeSandbox:
        def __init__(self, *, stop_signal: StopSignal) -> None:
            _ = stop_signal

        async def warmup(self) -> bool:
            return True

        async def aclose(self) -> None:
            pass

    class _FakeTransport:
        transport_kind = "windows_desktop"

        def __init__(self, **kw: Any) -> None:
            seen_limiters.append(kw["rate_limiter"])

        def close(self) -> None:
            pass

    class _FakeAgent:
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
                    "summary": "done",
                    "steps_completed": 1,
                    "actions_executed": 0,
                    "total_llm_calls": 1,
                },
            )()

    monkeypatch.setattr(lr, "WarmComputeSandbox", _FakeSandbox)
    monkeypatch.setattr(lr, "UnifiedGeneralAgent", _FakeAgent)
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

    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        settings = LingPawSettings(
            _env_file=None,
            llm_base_url="https://mock.local/v1",
            llm_api_key="sk-fake-key-12345",
            agent_memory_dir=tmp_path / "mem",
            lingpaw_captures_dir=tmp_path / "caps" / "m0a",
        )
        runner = lr.LiveGeneralAgentRunner(settings=settings, core_runtime=runtime, max_steps=1)

        runtime.authorize("window_allowlist", "cmd1", allowed_windows=("DemoApp",))
        await runner.run_command("Cmd 1", task_id="task-001")
        runtime.authorize("window_allowlist", "cmd2", allowed_windows=("DemoApp",))
        await runner.run_command("Cmd 2", task_id="task-002")
    finally:
        await runtime.stop()

    assert len(seen_limiters) == 2
    assert seen_limiters[0] is runner._shared_rate_limiter
    assert seen_limiters[1] is runner._shared_rate_limiter


# --- 8. v4.2 Slice 2 P0-4/P0-6 edge regressions (#2, #3, #4, #5) ---


def _make_s2_desktop_fakes(
    *,
    hwnd: int = 101,
    title: str = "TargetApp",
    pid_box: list[int] | None = None,
    active_hwnd_box: list[int | None] | None = None,
    get_cursor_hook: Any = None,
    click_ts: list[float] | None = None,
    now_box: list[float] | None = None,
) -> tuple[Any, Any, list[tuple[str, Any]], dict[int, WindowGeometry]]:
    geom = WindowGeometry(
        hwnd=hwnd,
        title=title,
        class_name="AppCls",
        client_rect=(0, 0, 1280, 720),
        window_rect=(0, 0, 1280, 720),
    )
    geoms = {hwnd: geom}
    ops: list[tuple[str, Any]] = []

    class _Backend:
        def ensure_pmv2(self) -> bool:
            return True

        def get_window_geometry(self, h: int) -> WindowGeometry:
            return geoms[h]

        def get_active_window(self) -> WindowGeometry | None:
            active_h = hwnd if active_hwnd_box is None else active_hwnd_box[0]
            if active_h is None:
                return None
            return WindowGeometry(
                hwnd=active_h,
                title=title,
                class_name="AppCls",
                client_rect=(0, 0, 1280, 720),
                window_rect=(0, 0, 1280, 720),
            )

        def window_from_point(self, _x: int, _y: int) -> int:
            return hwnd

        def root_window(self, h: int) -> int:
            return h

        def print_window(self, _h: int, width: int, height: int) -> PrintWindowOutcome:
            return PrintWindowOutcome(
                frame_bgr=np.full((max(1, height), max(1, width), 3), 80, dtype=np.uint8),
                api_ok=True,
                is_all_black=False,
            )

        def screen_crop(self, _rect: tuple[int, int, int, int]) -> NDArray[np.uint8] | None:
            return None

    class _Driver:
        def get_cursor_pos(self) -> tuple[int, int]:
            if get_cursor_hook is not None:
                get_cursor_hook()
            return (10, 10)

        def set_cursor_pos(self, x: int, y: int) -> None:
            _ = (x, y)

        def click(self, x: int, y: int, *, hold_ms: int = 70) -> None:
            _ = hold_ms
            if click_ts is not None and now_box is not None:
                click_ts.append(now_box[0])
            ops.append(("click", (x, y)))

        def press_key(self, key: str) -> None:
            ops.append(("press_key", key))

        def hotkey(self, keys: list[str]) -> None:
            ops.append(("hotkey", tuple(keys)))

        def type_text(self, text: str) -> None:
            ops.append(("type_text", text))

        def release_all(self) -> None:
            pass

    _ = pid_box
    return _Backend(), _Driver(), ops, geoms


async def test_s2_02_batch_scope_blocks_stale_dispatch_after_session_reset() -> None:
    """batch_scope(cancel_event, expected_session) blocks dispatch even after stop reset."""
    backend, driver, ops, _ = _make_s2_desktop_fakes()
    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "s202", allowed_windows=("TargetApp",))
        transport = WindowsDesktopTransport(
            capturer=DesktopWindowCapturer(backend),
            driver=driver,
            core_runtime=runtime,
            grant_id_provider=lambda: grant.grant_id,
            target_hwnd=101,
            pid_resolver=lambda _h: 1111,
        )
        old_session = runtime.stop_signal.session_counter
        cancel_ev = threading.Event()
        cancel_ev.set()
        runtime.stop_signal.reset_for_new_session()
        assert runtime.stop_signal.session_counter > old_session
        assert runtime.stop_signal.is_stopped is False

        with transport.batch_scope(cancel_event=cancel_ev, expected_session=old_session):
            assert transport.click(500, 500).code == "stopped"
            assert transport.press_key("enter").code == "stopped"
            assert transport.type_text("stale").code == "stopped"

        # Even with unset cancel_event, mismatched expected_session must block dispatch.
        fresh_ev = threading.Event()
        with transport.batch_scope(cancel_event=fresh_ev, expected_session=old_session):
            assert transport.click(500, 500).code == "stopped"

        assert ops == []
        transport.close()
    finally:
        await runtime.stop()


async def test_s2_03_keyboard_ops_require_matching_active_window_hwnd() -> None:
    """press_key/hotkey/type_text verify get_active_window().hwnd and reject mismatch/0/None."""
    active_hwnd_box: list[int | None] = [202]
    backend, driver, ops, _ = _make_s2_desktop_fakes(active_hwnd_box=active_hwnd_box)
    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "s203", allowed_windows=("TargetApp",))
        now = [100.0]

        def _fast_wait(_stop: StopSignal, delay: float) -> bool:
            now[0] += delay
            return False

        transport = WindowsDesktopTransport(
            capturer=DesktopWindowCapturer(backend),
            driver=driver,
            core_runtime=runtime,
            grant_id_provider=lambda: grant.grant_id,
            target_hwnd=101,
            rate_limiter=RollingActionRateLimiter(clock=lambda: now[0], wait_fn=_fast_wait),
            pid_resolver=lambda _h: 1111,
            clock=lambda: now[0],
        )

        for bad_fg in (202, 0, None):
            active_hwnd_box[0] = bad_fg
            assert transport.press_key("enter").code == "window_not_foreground"
            assert transport.hotkey(["ctrl", "c"]).code == "window_not_foreground"
            assert transport.type_text("hi").code == "window_not_foreground"
        assert ops == []

        active_hwnd_box[0] = 101
        assert transport.press_key("enter").ok is True
        assert transport.hotkey(["ctrl", "c"]).ok is True
        assert transport.type_text("hi").ok is True
        assert [name for name, _ in ops] == ["press_key", "hotkey", "type_text"]
        transport.close()
    finally:
        await runtime.stop()


async def test_s2_04_rate_limit_commits_after_120ms_cursor_drift_check() -> None:
    """120ms GetCursorPos drift check runs before try_commit_slot; real spacing stays >=160ms."""
    now = [200.0]
    click_ts: list[float] = []

    def _wait_fn(_stop: StopSignal, delay: float) -> bool:
        now[0] += delay
        return False

    def _slow_cursor_probe() -> None:
        now[0] += 0.120

    backend, driver, _ops, _ = _make_s2_desktop_fakes(
        get_cursor_hook=_slow_cursor_probe,
        click_ts=click_ts,
        now_box=now,
    )
    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "s204", allowed_windows=("TargetApp",))
        transport = WindowsDesktopTransport(
            capturer=DesktopWindowCapturer(backend),
            driver=driver,
            core_runtime=runtime,
            grant_id_provider=lambda: grant.grant_id,
            target_hwnd=101,
            rate_limiter=RollingActionRateLimiter(clock=lambda: now[0], wait_fn=_wait_fn),
            pid_resolver=lambda _h: 1111,
            clock=lambda: now[0],
        )
        for idx in range(8):
            res = transport.click(100 + idx * 50, 300)
            assert res.ok is True

        assert len(click_ts) == 8
        for idx in range(1, len(click_ts)):
            assert click_ts[idx] - click_ts[idx - 1] >= 0.160 - 1e-6
        for idx, ts in enumerate(click_ts):
            in_win = sum(1 for prev in click_ts[: idx + 1] if prev > ts - 1.0)
            assert in_win <= 6
        transport.close()
    finally:
        await runtime.stop()


async def test_s2_04b_try_commit_slot_contention_rolls_back_cursor_and_releases_lease() -> None:
    """First try_commit_slot failure rolls back cursor state without clicking, then retries."""
    now = [250.0]
    events: list[str] = []
    rolled_back_states: list[tuple[tuple[int, int] | None, bool]] = []

    def _wait_fn(_stop: StopSignal, delay: float) -> bool:
        now[0] += delay
        return False

    backend, driver, ops, _ = _make_s2_desktop_fakes()
    orig_driver_click = driver.click

    def _traced_click(x: int, y: int, *, hold_ms: int = 70) -> None:
        events.append("driver.click")
        orig_driver_click(x, y, hold_ms=hold_ms)

    driver.click = _traced_click  # type: ignore[method-assign]

    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "s204b", allowed_windows=("TargetApp",))
        limiter = RollingActionRateLimiter(clock=lambda: now[0], wait_fn=_wait_fn)
        orig_try_commit = limiter.try_commit_slot
        commit_attempts = [0]

        def _contended_try_commit(stop: StopSignal) -> bool:
            commit_attempts[0] += 1
            if commit_attempts[0] == 1:
                events.append("try_commit_slot:false")
                return False
            ok = orig_try_commit(stop)
            events.append(f"try_commit_slot:{str(ok).lower()}")
            return ok

        limiter.try_commit_slot = _contended_try_commit  # type: ignore[method-assign]

        transport = WindowsDesktopTransport(
            capturer=DesktopWindowCapturer(backend),
            driver=driver,
            core_runtime=runtime,
            grant_id_provider=lambda: grant.grant_id,
            target_hwnd=101,
            rate_limiter=limiter,
            pid_resolver=lambda _h: 1111,
            clock=lambda: now[0],
        )

        orig_notify = transport._notify_cursor_move
        orig_rollback = transport._rollback_cursor_move
        notified_states: list[tuple[tuple[int, int] | None, bool]] = []

        def _traced_notify(px: int, py: int, local_session: Any) -> Any:
            events.append("notify_cursor_move")
            state = orig_notify(px, py, local_session)
            active = state[0]
            assert active is not None
            notified_states.append((active._expected_pos, active._synthetic_moved))
            return state

        def _traced_rollback(
            active: Any,
            prev_expected: tuple[int, int] | None,
            prev_moved: bool,
        ) -> None:
            events.append("rollback_cursor_move")
            orig_rollback(active, prev_expected, prev_moved)
            assert active is not None
            rolled_back_states.append((active._expected_pos, active._synthetic_moved))

        transport._notify_cursor_move = _traced_notify  # type: ignore[method-assign]
        transport._rollback_cursor_move = _traced_rollback  # type: ignore[method-assign]

        res = transport.click(400, 300)
        assert res.ok is True
        assert events == [
            "notify_cursor_move",
            "try_commit_slot:false",
            "rollback_cursor_move",
            "notify_cursor_move",
            "try_commit_slot:true",
            "driver.click",
        ]
        # Before rollback, _notify_cursor_move updated expected_pos & _synthetic_moved=True;
        # rollback restored initial saved cursor pos (10, 10) and _synthetic_moved=False.
        assert len(notified_states) == 2
        assert notified_states[0][1] is True and notified_states[0][0] != (10, 10)
        assert rolled_back_states == [((10, 10), False)]
        assert len(ops) == 1 and ops[0][0] == "click"
        assert len(runtime.physical_leases._leases) == 0
        assert transport._active_cursor_session is None
        transport.close()
    finally:
        await runtime.stop()


async def test_s2_05_same_hwnd_title_pid_swap_rejected() -> None:
    """PID swapping 1111->2222 on same HWND & title during wait rejects target_pid_changed."""
    pid_box = [1111]
    now = [300.0]
    swap_on_wait = [False]

    def _wait_fn(_stop: StopSignal, delay: float) -> bool:
        now[0] += delay
        if swap_on_wait[0]:
            pid_box[0] = 2222
        return False

    backend, driver, ops, _ = _make_s2_desktop_fakes(pid_box=pid_box)
    runtime = CoreSafetyRuntime(
        takeover_mode="manual", allow_stop_button_only=True, heartbeat_timeout_s=30.0
    )
    await runtime.start()
    try:
        grant = runtime.authorize("window_allowlist", "s205", allowed_windows=("TargetApp",))
        transport = WindowsDesktopTransport(
            capturer=DesktopWindowCapturer(backend),
            driver=driver,
            core_runtime=runtime,
            grant_id_provider=lambda: grant.grant_id,
            target_hwnd=101,
            rate_limiter=RollingActionRateLimiter(clock=lambda: now[0], wait_fn=_wait_fn),
            pid_resolver=lambda _h: pid_box[0],
            clock=lambda: now[0],
        )
        assert transport.click(200, 200).ok is True
        ops.clear()
        swap_on_wait[0] = True
        res = transport.click(500, 500)
        assert res.ok is False and res.code == "target_pid_changed"
        assert ops == []
        transport.close()
    finally:
        await runtime.stop()
