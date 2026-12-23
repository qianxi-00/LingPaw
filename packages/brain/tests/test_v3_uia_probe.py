"""Offline hermetic tests for Wave 0.5A isolated UIA probe (R-V3-03, R-V3-10)."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from unittest.mock import Mock, call

import numpy as np
import pytest

from lingpaw.probes import uia_probe, uia_worker_proc

# ---------------------------------------------------------------------------
# Worker traversal / normalization (pure, no COM)
# ---------------------------------------------------------------------------


@dataclass
class _FakeElement:
    control_type: int
    name: str = ""
    aid: str = ""
    box: tuple[int, int, int, int] = (0, 0, 10, 10)
    offscreen: bool = False
    is_password: bool = False
    patterns: list[str] = field(default_factory=list)
    children: list[_FakeElement] = field(default_factory=list)


class _FakeAdapter:
    def children(self, element: _FakeElement) -> list[_FakeElement]:
        return element.children

    def control_type(self, element: _FakeElement) -> int:
        return element.control_type

    def name(self, element: _FakeElement) -> str:
        return element.name

    def automation_id(self, element: _FakeElement) -> str:
        return element.aid

    def bounding_rect(self, element: _FakeElement) -> tuple[int, int, int, int]:
        return element.box

    def is_offscreen(self, element: _FakeElement) -> bool:
        return element.offscreen

    def is_password(self, element: _FakeElement) -> bool:
        return element.is_password

    def patterns(self, element: _FakeElement) -> list[str]:
        return element.patterns


def _sample_tree() -> _FakeElement:
    deep_button = _FakeElement(50000, name="Deep", aid="deepBtn", box=(100, 200, 200, 260))
    return _FakeElement(
        50032,
        name="Root",
        box=(0, 0, 400, 300),
        children=[
            _FakeElement(
                50000,
                name="OK",
                aid="okBtn",
                box=(10, 10, 110, 60),
                patterns=["Invoke"],
            ),
            _FakeElement(
                50026,
                name="Form",
                box=(0, 0, 400, 300),
                children=[
                    _FakeElement(
                        50004,
                        name="Name",
                        aid="nameEdit",
                        box=(20, 80, 220, 120),
                        is_password=True,
                        patterns=["Value", "Text"],
                    ),
                    _FakeElement(
                        50002,
                        name="Remember",
                        aid="rememberChk",
                        box=(20, 140, 60, 180),
                        patterns=["Toggle"],
                    ),
                ],
            ),
            _FakeElement(50000, name="Hidden", box=(0, 0, 50, 50), offscreen=True),
            _FakeElement(50000, name="Zero", box=(0, 0, 0, 0)),
            _FakeElement(
                50025,
                name="Custom",
                box=(0, 0, 100, 100),
                children=[deep_button],
            ),
        ],
    )


def test_clamp_limits_and_client_rect_normalization() -> None:
    assert uia_worker_proc.clamp_limits(99, 999) == (4, 40)
    assert uia_worker_proc.clamp_limits(None, None) == (4, 40)
    assert uia_worker_proc.clamp_limits(-3, 0) == (0, 1)
    assert uia_worker_proc.clamp_limits("3", 12.0) == (3, 12)

    client_rect = (100, 200, 500, 600)
    box = (300, 400, 340, 440)
    assert uia_worker_proc.normalize_box(box, client_rect) == (500, 500, 600, 600)
    assert uia_worker_proc.normalize_point(box, client_rect) == (550, 550)
    # Out-of-bounds boxes clamp to 0..1000.
    assert uia_worker_proc.normalize_box((-100, -100, 150, 250), client_rect) == (0, 0, 125, 125)
    # Non-intersecting / zero-size boxes are rejected.
    assert uia_worker_proc.normalize_box((600, 700, 650, 750), client_rect) is None
    assert uia_worker_proc.normalize_box((300, 400, 300, 440), client_rect) is None
    assert uia_worker_proc.normalize_box(box, (0, 0, 0, 0)) is None

    item = uia_worker_proc.build_control_dict(
        aid="okBtn",
        name="OK",
        control_type=50000,
        box=box,
        patterns=["Invoke"],
        is_password=False,
        client_rect=client_rect,
    )
    assert item == {
        "aid": "okBtn",
        "name": "OK",
        "role": "Button",
        "norm_xy": [550, 550],
        "norm_box": [500, 500, 600, 600],
        "patterns": ["Invoke"],
        "is_password": False,
    }


def test_collect_controls_depth_cap_offscreen_and_interactive_filter() -> None:
    adapter = _FakeAdapter()
    root = _sample_tree()
    client_rect = (0, 0, 400, 300)

    controls = uia_worker_proc.collect_controls(
        root, adapter, client_rect, max_depth=4, max_controls=40
    )
    assert [control["aid"] for control in controls] == [
        "okBtn",
        "nameEdit",
        "rememberChk",
        "deepBtn",
    ]
    assert controls[0] == {
        "aid": "okBtn",
        "name": "OK",
        "role": "Button",
        "norm_xy": [150, 117],
        "norm_box": [25, 33, 275, 200],
        "patterns": ["Invoke"],
        "is_password": False,
    }
    assert controls[1]["role"] == "Edit"
    assert controls[1]["patterns"] == ["Value", "Text"]
    assert controls[1]["is_password"] is True
    assert controls[2]["role"] == "CheckBox"
    assert controls[3]["role"] == "Button"

    # max_depth clamps traversal: depth 1 sees only the direct Button.
    shallow = uia_worker_proc.collect_controls(
        root, adapter, client_rect, max_depth=1, max_controls=40
    )
    assert [control["aid"] for control in shallow] == ["okBtn"]

    # max_controls caps collection.
    capped = uia_worker_proc.collect_controls(
        root, adapter, client_rect, max_depth=4, max_controls=2
    )
    assert [control["aid"] for control in capped] == ["okBtn", "nameEdit"]

    # Values above the hard limits are clamped, never exceeded.
    clamped = uia_worker_proc.collect_controls(
        root, adapter, client_rect, max_depth=99, max_controls=999
    )
    assert len(clamped) == 4


def test_worker_handle_request_with_fake_tree_clamps_and_normalizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        uia_worker_proc, "get_effective_dpi_awareness", lambda user: {"per_monitor_v2": True}
    )
    adapter = _FakeAdapter()
    root = _sample_tree()
    response = uia_worker_proc.handle_request(
        {"req_id": 3, "hwnd": 42, "max_depth": 99, "max_controls": 999},
        adapter,
        lambda hwnd: root,
        client_rect_fn=lambda hwnd: (0, 0, 400, 300),
    )
    assert response["req_id"] == 3
    assert response["ok"] is True
    assert response["max_depth"] == 4
    assert response["max_controls"] == 40
    assert response["client_rect"] == [0, 0, 400, 300]
    assert [control["aid"] for control in response["controls"]] == [
        "okBtn",
        "nameEdit",
        "rememberChk",
        "deepBtn",
    ]

    capped = uia_worker_proc.handle_request(
        {"req_id": 4, "hwnd": 42, "max_depth": 4, "max_controls": 1},
        adapter,
        lambda hwnd: root,
        client_rect_fn=lambda hwnd: (0, 0, 400, 300),
    )
    assert capped["max_controls"] == 1
    assert len(capped["controls"]) == 1

    invalid_hwnd = uia_worker_proc.handle_request(
        {"req_id": 5, "hwnd": 0},
        adapter,
        lambda hwnd: root,
    )
    assert invalid_hwnd["ok"] is False
    assert invalid_hwnd["error"] == "invalid_hwnd"
    assert invalid_hwnd["max_depth"] == 4
    assert invalid_hwnd["max_controls"] == 40

    not_object = uia_worker_proc.handle_request([], adapter, lambda hwnd: root)
    assert not_object["ok"] is False
    assert "JSON object" in not_object["error"]

    started = time.perf_counter()
    hung = uia_worker_proc.handle_request(
        {"req_id": 6, "hwnd": 0, "simulate_hang_ms": 80},
        adapter,
        lambda hwnd: root,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert elapsed_ms >= 70.0
    assert hung["ok"] is False
    assert hung["error"] == "invalid_hwnd"


def test_worker_subprocess_protocol_and_exit() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-m", "lingpaw.probes.uia_worker_proc"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        ready_raw = proc.stdout.readline()
        ready = json.loads(ready_raw.decode("utf-8"))
        assert ready["ready"] is True
        assert isinstance(ready["pid"], int) and ready["pid"] > 0
        assert ready["com"] == "MTA"
        assert isinstance(ready["dpi"]["per_monitor_v2"], bool)
        assert ready["dpi"]["per_monitor_v2"] or ready["dpi"]["warning"]
        assert ready["uia"] == "CUIAutomation"

        request = {"req_id": 7, "hwnd": 0, "max_depth": 99, "max_controls": 999}
        proc.stdin.write((json.dumps(request) + "\n").encode("ascii"))
        proc.stdin.flush()
        response = json.loads(proc.stdout.readline().decode("utf-8"))
        assert response["req_id"] == 7
        assert response["ok"] is False
        assert response["error"] == "invalid_hwnd"
        assert response["max_depth"] == 4
        assert response["max_controls"] == 40

        proc.stdin.write(b"not-json\n")
        proc.stdin.flush()
        malformed = json.loads(proc.stdout.readline().decode("utf-8"))
        assert malformed["ok"] is False
        assert malformed["error"].startswith("invalid_json")

        proc.stdin.close()
        assert proc.wait(timeout=5.0) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


# ---------------------------------------------------------------------------
# Job Object + worker lifecycle
# ---------------------------------------------------------------------------


def test_job_object_creation_and_child_cleanup() -> None:
    manager = uia_probe.UiaWorkerManager()
    pid: int | None = None
    try:
        pid = manager.start()
        assert manager.job_handle is not None and manager.job_handle != 0
        assert manager.job_assigned is True
        assert manager.job_error is None
        assert manager.worker_pid == pid
        assert uia_probe.is_pid_alive(pid) is True
    finally:
        manager.close()
    assert manager.job_handle is None
    assert pid is not None
    assert uia_probe.is_pid_alive(pid) is False


def test_parent_crash_leaves_zero_orphan_workers() -> None:
    helper = textwrap.dedent(
        """
        import os
        from lingpaw.probes.uia_probe import UiaWorkerManager

        manager = UiaWorkerManager()
        pid = manager.start()
        print(pid, flush=True)
        os._exit(0)
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", helper],
        capture_output=True,
        text=True,
        timeout=20.0,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    worker_pid = int(result.stdout.strip().splitlines()[-1])
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and uia_probe.is_pid_alive(worker_pid):
        time.sleep(0.05)
    assert uia_probe.is_pid_alive(worker_pid) is False


# ---------------------------------------------------------------------------
# Dual-threshold timeouts
# ---------------------------------------------------------------------------


def test_soft_timeout_degrades_and_caches_hwnd_for_30s() -> None:
    manager = uia_probe.UiaWorkerManager()
    try:
        assert manager.degradation_ttl_s == 30.0
        started = time.perf_counter()
        result = manager.query_controls(0, simulate_hang_ms=1500)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert result.ok is False
        assert result.degraded_visual_only is True
        assert result.from_degraded_cache is False
        assert result.error == "soft_timeout"
        assert 240.0 <= elapsed_ms <= 900.0
        assert 240.0 <= result.latency_ms <= 900.0
        assert 0 in manager._degraded_hwnds
        ttl_remaining = manager._degraded_hwnds[0] - time.monotonic()
        assert 28.0 <= ttl_remaining <= 30.5
        assert manager.is_degraded(0) is True
        assert manager.is_degraded(1) is False

        cached_started = time.perf_counter()
        cached = manager.query_controls(0)
        cached_ms = (time.perf_counter() - cached_started) * 1000.0
        assert cached.ok is False
        assert cached.degraded_visual_only is True
        assert cached.from_degraded_cache is True
        assert cached_ms < 50.0
        assert 1 not in manager._degraded_hwnds

        manager.clear_degradation(0)
        assert manager.is_degraded(0) is False
    finally:
        manager.close()


def test_degradation_cache_expires_after_30s_with_fake_clock() -> None:
    now = [1000.0]
    manager = uia_probe.UiaWorkerManager(clock=lambda: now[0])
    try:
        result = manager.query_controls(0, simulate_hang_ms=1000)
        assert result.degraded_visual_only is True
        assert manager._degraded_hwnds[0] == 1030.0
        now[0] = 1029.9
        assert manager.is_degraded(0) is True
        now[0] = 1030.1
        assert manager.is_degraded(0) is False
        assert 0 not in manager._degraded_hwnds
    finally:
        manager.close()


def test_hard_kill_under_100ms_and_respawn_under_500ms_with_zero_orphans() -> None:
    manager = uia_probe.UiaWorkerManager()
    try:
        pid_before = manager.start()
        warm = manager.query_controls(1)
        assert warm.degraded_visual_only is False
        assert warm.ok is False
        assert warm.error == "invalid_client_rect"

        count_before = manager.respawn_count
        started = time.perf_counter()
        result = manager.query_controls(0, simulate_hang_ms=2500)
        soft_elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert result.degraded_visual_only is True
        assert result.error == "soft_timeout"
        assert soft_elapsed_ms < 600.0
        assert manager.respawn_count == count_before

        assert manager.wait_for_respawn(count_before, timeout=4.0) is True
        respawn_total_ms = (time.perf_counter() - started) * 1000.0
        assert manager.last_respawn_reason == "hard_kill_timeout"
        assert manager.last_kill_ms is not None
        assert manager.last_kill_ms < 100.0
        assert manager.last_respawn_ms is not None
        assert manager.last_respawn_ms < 500.0
        assert respawn_total_ms >= 550.0
        assert respawn_total_ms < 3000.0
        assert manager.worker_pid is not None
        assert manager.worker_pid != pid_before
        assert uia_probe.is_pid_alive(pid_before) is False
        assert manager.job_assigned is True

        after = manager.query_controls(2)
        assert after.degraded_visual_only is False
        assert after.ok is False
        assert after.error == "invalid_client_rect"
        assert after.latency_ms < 250.0
        manager_pid = manager.worker_pid
    finally:
        manager.close()
    assert {pid_before, manager_pid}.issubset(manager.spawned_pids)
    assert not any(uia_probe.is_pid_alive(pid) for pid in manager.spawned_pids)


def test_two_consecutive_soft_timeouts_trigger_kill_and_respawn() -> None:
    manager = uia_probe.UiaWorkerManager()
    try:
        pid_before = manager.start()
        count_before = manager.respawn_count
        first = manager.query_controls(0, simulate_hang_ms=3000)
        assert first.degraded_visual_only is True
        assert first.error == "soft_timeout"
        assert manager.respawn_count == count_before

        started = time.perf_counter()
        second = manager.query_controls(1, simulate_hang_ms=3000)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert 240.0 <= elapsed_ms < 350.0
        assert second.latency_ms == pytest.approx(elapsed_ms, abs=10.0)
        assert second.degraded_visual_only is True
        assert second.error == "soft_timeout"
        assert manager.wait_for_respawn(count_before, timeout=4.0) is True
        assert manager.last_respawn_reason == "consecutive_soft_timeouts"
        assert manager.last_respawn_ms is not None
        assert manager.last_respawn_ms < 500.0
        assert manager.worker_pid is not None
        assert manager.worker_pid != pid_before
        assert uia_probe.is_pid_alive(pid_before) is False
    finally:
        manager.close()


def test_65_concurrent_queries_cannot_block_timeouts_on_a_full_stdin_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with uia_probe.UiaWorkerManager() as manager, ThreadPoolExecutor(max_workers=65) as pool:
        old_pid = manager.start()
        barrier = threading.Barrier(65)
        send = manager._send_request_locked

        def oversized_send(worker: uia_probe._WorkerProcess, payload: dict[str, object]) -> None:
            send(worker, {**payload, "padding": " " * 131072})

        def query(hwnd: int) -> uia_probe.UiaQueryResult:
            barrier.wait(timeout=5.0)
            return manager.query_controls(hwnd, simulate_hang_ms=1400)

        monkeypatch.setattr(manager, "_send_request_locked", oversized_send)
        futures = [pool.submit(query, hwnd) for hwnd in range(65)]
        started = time.monotonic()
        results = [future.result(timeout=0.7) for future in futures]
        rejected = [result for result in results if result.error == "worker_overloaded"]
        assert len(rejected) == 65 - manager.max_in_flight == 57
        assert all(not result.scan_attempted and result.latency_ms < 250 for result in rejected)
        assert any(result.error == "soft_timeout" for result in results)
        assert all(result.degraded_visual_only and result.latency_ms < 700 for result in results)
        deadline = started + 0.7
        while uia_probe.is_pid_alive(old_pid) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not uia_probe.is_pid_alive(old_pid)
        assert manager.wait_for_respawn(0)
        assert manager.last_kill_ms is not None and manager.last_kill_ms < 100
    assert not any(uia_probe.is_pid_alive(pid) for pid in manager.spawned_pids)


def test_hung_first_request_then_65_concurrent_queries_keeps_timeouts_and_rejects_fast() -> None:
    with uia_probe.UiaWorkerManager() as manager, ThreadPoolExecutor(max_workers=66) as pool:
        old_pid = manager.start()
        warm = manager.query_controls(1)
        assert warm.degraded_visual_only is False
        assert warm.error == "invalid_client_rect"

        t0 = time.perf_counter()
        first_future = pool.submit(manager.query_controls, 1000, simulate_hang_ms=1400)
        time.sleep(0.03)

        barrier = threading.Barrier(65)

        def burst_query(hwnd: int) -> uia_probe.UiaQueryResult:
            barrier.wait(timeout=5.0)
            return manager.query_controls(hwnd)

        burst_futures = [pool.submit(burst_query, 2000 + index) for index in range(65)]
        first = first_future.result(timeout=1.0)
        burst_results = [future.result(timeout=1.0) for future in burst_futures]

        assert first.ok is False
        assert first.degraded_visual_only is True
        assert first.error == "soft_timeout"
        assert 240.0 <= first.latency_ms < 500.0

        overloaded = [result for result in burst_results if result.error == "worker_overloaded"]
        assert len(overloaded) >= 65 - (manager.max_in_flight - 1)
        assert all(
            result.ok is False
            and result.degraded_visual_only is True
            and result.scan_attempted is False
            and result.latency_ms < 50.0
            for result in overloaded
        )
        assert all(
            result.degraded_visual_only is True and result.latency_ms < 600.0
            for result in burst_results
        )

        assert manager.wait_for_respawn(0, timeout=1.5) is True
        assert (time.perf_counter() - t0) * 1000.0 < 1200.0
        assert manager.last_kill_ms is not None and manager.last_kill_ms < 100.0
        assert manager.worker_pid is not None and manager.worker_pid != old_pid
        assert uia_probe.is_pid_alive(old_pid) is False
    assert not any(uia_probe.is_pid_alive(pid) for pid in manager.spawned_pids)


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_in_flight_limit_cannot_disable_backpressure(limit: int) -> None:
    with pytest.raises(ValueError, match="max_in_flight"):
        uia_probe.UiaWorkerManager(max_in_flight=limit)


def test_non_pmv2_host_refuses_queries_before_reading_any_coordinates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uia_probe, "get_dpi_awareness", lambda: {"per_monitor_v2": False})
    rect = Mock(side_effect=AssertionError("uncalibrated coordinates must not be read"))
    with uia_probe.UiaWorkerManager(client_rect_fn=rect) as manager:
        result = manager.query_controls(42)
        assert result.error == "dpi_awareness_not_pmv2"
        assert result.degraded_visual_only and not result.controls
        assert result.client_rect is None and not result.scan_attempted
        assert manager.worker_pid is None


def test_non_pmv2_worker_refuses_coordinates_before_uia_or_geometry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        uia_worker_proc, "get_effective_dpi_awareness", lambda user: {"per_monitor_v2": False}
    )
    rect = Mock(side_effect=AssertionError("geometry must not be read"))
    root = Mock(side_effect=AssertionError("UIA must not be called"))
    response = uia_worker_proc.handle_request(
        {"req_id": 1, "hwnd": 42}, _FakeAdapter(), root, client_rect_fn=rect
    )
    assert response["error"] == "dpi_awareness_not_pmv2"
    assert response["degraded_visual_only"] and response["controls"] == []
    assert response["client_rect"] is None


def test_non_pmv2_startup_cannot_be_overridden_by_a_later_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        uia_worker_proc, "get_effective_dpi_awareness", lambda user: {"per_monitor_v2": True}
    )
    response = uia_worker_proc.handle_request(
        {"req_id": 1, "hwnd": 42}, _FakeAdapter(), Mock(), startup_pmv2=False
    )
    assert not response["ok"] and response["error"] == "dpi_awareness_not_pmv2"
    assert not response["controls"] and response["client_rect"] is None


@pytest.mark.parametrize("at_ready", [True, False])
def test_worker_dpi_failure_strips_even_a_valid_host_rect(
    monkeypatch: pytest.MonkeyPatch,
    at_ready: bool,
) -> None:
    with uia_probe.UiaWorkerManager(client_rect_fn=lambda hwnd: (0, 0, 400, 300)) as manager:
        manager.start()
        worker = manager._worker
        assert worker is not None
        if at_ready:
            worker.ready["dpi"] = {"per_monitor_v2": False}
        else:
            dispatch = manager._dispatch_reply

            def reject(source: uia_probe._WorkerProcess, message: dict[str, object]) -> None:
                dispatch(source, {**message, "error": "dpi_awareness_not_pmv2"})

            monkeypatch.setattr(manager, "_dispatch_reply", reject)
        result = manager.query_controls(1)
        assert not result.ok and result.degraded_visual_only and not result.controls
        assert result.error == "dpi_awareness_not_pmv2" and result.client_rect is None
        assert result.scan_attempted is not at_ready


@pytest.mark.parametrize("host_pmv2", [False, True])
def test_live_probe_returns_no_coordinates_for_either_unverified_dpi_context(
    monkeypatch: pytest.MonkeyPatch,
    host_pmv2: bool,
) -> None:
    win = Mock()
    win.enum_visible_windows.return_value = []
    win.get_foreground_window.return_value = 0
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    monkeypatch.setattr(
        uia_probe, "enable_per_monitor_dpi_awareness", lambda: {"per_monitor_v2": host_pmv2}
    )
    monkeypatch.setattr(uia_probe, "_calculator_windows", lambda: [])
    monkeypatch.setattr(uia_probe, "_launch_calculator", lambda: (None, False))
    manager = Mock(worker_dpi={11: {"per_monitor_v2": False}})
    monkeypatch.setattr(uia_probe, "UiaWorkerManager", lambda: manager)
    summary = uia_probe.run_live_probe()
    assert not summary["ok"] and not summary["gate_passed"]
    assert summary["error"] == "dpi_awareness_not_pmv2" and summary["degraded_visual_only"]
    assert summary["controls"] == [] and summary["targets"] == []
    assert manager.close.call_count == int(host_pmv2)
    win.get_client_rect_screen.assert_not_called()


def test_late_replies_do_not_break_timeout_streak_or_block_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with uia_probe.UiaWorkerManager() as manager:
        original_pid = manager.start()
        first = manager.query_controls(0, simulate_hang_ms=310)
        assert first.error == "soft_timeout"
        with manager._condition:
            assert manager._condition.wait_for(lambda: not manager._pending, timeout=1.0)
        assert manager.respawn_count == 0
        assert manager._consecutive_soft_timeouts == 1
        resume = threading.Event()
        spawn = manager._spawn_worker

        def delayed_spawn() -> uia_probe._WorkerProcess:
            resume.wait(timeout=2.0)
            return spawn()

        monkeypatch.setattr(manager, "_spawn_worker", delayed_spawn)
        try:
            started = time.perf_counter()
            second = manager.query_controls(1, simulate_hang_ms=310)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            assert second.degraded_visual_only and second.error == "soft_timeout"
            assert 240.0 <= elapsed_ms < 350.0
            assert second.latency_ms == pytest.approx(elapsed_ms, abs=10.0)
            assert manager.query_controls(1).from_degraded_cache
            assert manager.query_controls(2).error == "worker_restarting"
        finally:
            resume.set()
        assert manager.wait_for_respawn(0)
        assert manager.last_respawn_reason == "consecutive_soft_timeouts"
        assert manager.worker_pid != original_pid
        assert manager.last_kill_ms is not None and manager.last_kill_ms < 100.0


def test_timely_reply_resets_streak_and_late_reply_cancels_only_its_timer() -> None:
    with uia_probe.UiaWorkerManager() as manager:
        pid = manager.start()
        assert manager.query_controls(0, simulate_hang_ms=310).error == "soft_timeout"
        assert manager.query_controls(1).error == "invalid_client_rect"
        assert manager._consecutive_soft_timeouts == 0
        assert manager.query_controls(2, simulate_hang_ms=310).error == "soft_timeout"
        assert not manager.wait_for_respawn(0, timeout=0.45)
        assert manager.worker_pid == pid


def test_concurrent_queries_receive_their_own_reversed_replies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with uia_probe.UiaWorkerManager() as manager, ThreadPoolExecutor(max_workers=2) as pool:
        manager.start()
        send = manager._send_request_locked
        buffered: list[dict[str, int]] = []

        def reverse_send(worker: uia_probe._WorkerProcess, payload: dict[str, int]) -> None:
            buffered.append(payload)
            if len(buffered) == 2:
                for request in reversed(buffered):
                    send(worker, request)

        monkeypatch.setattr(manager, "_send_request_locked", reverse_send)
        results = list(pool.map(manager.query_controls, [0, 1]))
        assert [result.error for result in results] == ["invalid_hwnd", "invalid_client_rect"]
        assert not manager._pending
        assert not manager.wait_for_respawn(0, timeout=0.65)


# ---------------------------------------------------------------------------
# Geometry epoch, capture fallback, occlusion, DPI
# ---------------------------------------------------------------------------


def test_client_rect_epoch_invalidation_on_window_move() -> None:
    tracker = uia_probe.WindowGeometryTracker()
    first = tracker.update(1, (0, 0, 100, 100))
    assert (first.epoch, first.changed) == (1, True)
    same = tracker.update(1, (0, 0, 100, 100))
    assert (same.epoch, same.changed) == (1, False)
    resized = tracker.update(1, (0, 0, 200, 100))
    assert (resized.epoch, resized.changed) == (2, True)
    other = tracker.update(2, (0, 0, 100, 100))
    assert (other.epoch, other.changed) == (1, True)
    missing = tracker.update(1, None)
    assert (missing.epoch, missing.changed) == (3, True)
    still_missing = tracker.update(1, None)
    assert (still_missing.epoch, still_missing.changed) == (3, False)

    rects: dict[int, tuple[int, int, int, int]] = {100: (10, 20, 410, 320)}
    manager = uia_probe.UiaWorkerManager(client_rect_fn=lambda hwnd: rects.get(hwnd))
    try:
        r1 = manager.query_controls(100)
        assert r1.epoch == 1
        assert r1.geometry_changed is True
        assert r1.client_rect == (10, 20, 410, 320)
        r2 = manager.query_controls(100)
        assert r2.epoch == 1
        assert r2.geometry_changed is False
        rects[100] = (50, 60, 450, 360)  # window moved
        r3 = manager.query_controls(100)
        assert r3.epoch == 2
        assert r3.geometry_changed is True
        assert r3.client_rect == (50, 60, 450, 360)
    finally:
        manager.close()


def test_geometry_changes_during_query_invalidate_even_a_warm_epoch() -> None:
    before = (10, 20, 410, 320)
    after = (40, 20, 540, 320)
    rects = iter([before, before, before, after, after, after])
    with uia_probe.UiaWorkerManager(client_rect_fn=lambda hwnd: next(rects)) as manager:
        first = manager.query_controls(1)
        assert first.epoch == 1 and first.geometry_changed
        moved = manager.query_controls(1)
        assert moved.client_rect == after
        assert moved.epoch == 2 and moved.geometry_changed
        settled = manager.query_controls(1)
        assert settled.epoch == 2 and not settled.geometry_changed


def _visibility(occluded: bool) -> uia_probe.OcclusionResult:
    return uia_probe.check_occlusion(
        123,
        client_rect=(0, 0, 16, 12),
        window_from_point_fn=lambda left, top: 456 if occluded else 123,
        get_root_fn=lambda hwnd: hwnd,
    )


def test_black_frame_detection_and_screen_crop_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(uia_probe, "check_occlusion", Mock(return_value=_visibility(False)))
    assert uia_probe.is_black_frame(np.zeros((10, 10, 4), dtype=np.uint8)) is True
    assert uia_probe.is_black_frame(np.full((10, 10, 4), 3, dtype=np.uint8)) is True
    assert uia_probe.is_black_frame(np.zeros((0, 0, 4), dtype=np.uint8)) is True
    assert uia_probe.is_black_frame(np.full((10, 10, 4), 200, dtype=np.uint8)) is False
    dark_ui = np.zeros((10, 10, 4), dtype=np.uint8)
    dark_ui[5, 5, :3] = 180
    assert uia_probe.is_black_frame(dark_ui) is False

    rect = (0, 0, 16, 12)
    screen_frame = np.full((12, 16, 4), 128, dtype=np.uint8)
    fallback = uia_probe.capture_client_frame(
        123,
        client_rect=rect,
        print_window_fn=lambda hwnd: np.zeros((12, 16, 4), dtype=np.uint8),
        screen_crop_fn=lambda client_rect: screen_frame,
    )
    assert fallback.method == "screen_crop"
    assert fallback.print_window_black is True
    assert fallback.fallback_used is True
    assert fallback.frame_black is False
    assert (fallback.width, fallback.height) == (16, 12)
    assert fallback.frame is screen_frame
    assert fallback.error is None

    ok_frame = np.full((12, 16, 4), 200, dtype=np.uint8)

    def _crop_should_not_run(client_rect: tuple[int, int, int, int]) -> np.ndarray | None:
        raise AssertionError("screen crop must not run when PrintWindow is healthy")

    direct = uia_probe.capture_client_frame(
        123,
        client_rect=rect,
        print_window_fn=lambda hwnd: ok_frame,
        screen_crop_fn=_crop_should_not_run,
    )
    assert direct.method == "print_window"
    assert direct.print_window_black is False
    assert direct.fallback_used is False
    assert direct.frame is ok_frame

    both_black = uia_probe.capture_client_frame(
        123,
        client_rect=rect,
        print_window_fn=lambda hwnd: np.zeros((12, 16, 4), dtype=np.uint8),
        screen_crop_fn=lambda client_rect: np.zeros((12, 16, 4), dtype=np.uint8),
    )
    assert both_black.method == "screen_crop"
    assert both_black.fallback_used is True
    assert both_black.frame_black is True
    assert both_black.error == "both_capture_paths_black"

    bad_rect = uia_probe.capture_client_frame(
        123, client_rect=None, client_rect_fn=lambda hwnd: None
    )
    assert bad_rect.method == "none"
    assert bad_rect.error == "invalid_client_rect"


@pytest.mark.parametrize("use_print", [True, False])
@pytest.mark.parametrize(
    "failure", [None, "source", "dc", "bitmap", "select", "draw", "restore", "read"]
)
def test_capture_deselects_before_read_and_releases_gdi_resources(
    use_print: bool,
    failure: str | None,
) -> None:
    win = object.__new__(uia_probe._Win32Api)
    win.user32 = user = Mock()
    win.gdi32 = gdi = Mock()
    rect = (0, 0, 16, 12)
    win.get_window_rect = Mock(return_value=rect)
    win.get_client_rect_screen = Mock(return_value=rect)
    user.GetDC.return_value = user.GetWindowDC.return_value = 0 if failure == "source" else 10
    gdi.CreateCompatibleDC.return_value = 0 if failure == "dc" else 20
    gdi.CreateCompatibleBitmap.return_value = 0 if failure == "bitmap" else 30
    gdi.SelectObject.side_effect = [
        0 if failure == "select" else 40,
        0 if failure == "restore" else 30,
    ]
    user.PrintWindow.return_value = gdi.BitBlt.return_value = failure != "draw"
    gdi.GetDIBits.return_value = 11 if failure == "read" else 12

    frame = win.capture_print_window(123) if use_print else win.capture_screen_crop(rect)
    assert (frame is None) == (failure is not None)
    if failure == "source":
        user.ReleaseDC.assert_not_called()
    else:
        user.ReleaseDC.assert_called_once_with(123 if use_print else 0, 10)
    if failure in {"source", "bitmap"}:
        gdi.DeleteObject.assert_not_called()
    else:
        gdi.DeleteObject.assert_called_once_with(30)
    if failure in {"source", "dc", "bitmap"}:
        gdi.DeleteDC.assert_not_called()
        gdi.GetDIBits.assert_not_called()
        return
    gdi.DeleteDC.assert_called_once_with(20)
    if failure != "select":
        assert gdi.SelectObject.call_args_list == [call(20, 30), call(20, 40)]
    if failure in {None, "read"}:
        calls = gdi.method_calls
        assert calls.index(call.SelectObject(20, 40)) < next(
            index for index, item in enumerate(calls) if item[0] == "GetDIBits"
        )
    else:
        gdi.GetDIBits.assert_not_called()


@pytest.mark.parametrize("failure", [None, np.empty((0, 0, 4)), OSError("GDI failure")])
def test_capture_error_is_not_a_black_frame_or_an_excuse_to_crop(failure: object) -> None:
    capture = Mock(side_effect=[failure])
    crop = Mock()
    result = uia_probe.capture_client_frame(
        123, client_rect=(0, 0, 16, 12), print_window_fn=capture, screen_crop_fn=crop
    )
    assert result.error == "capture_error"
    assert not result.print_window_black and not result.frame_black
    assert not result.fallback_used
    crop.assert_not_called()


@pytest.mark.parametrize("occluded", [True, False])
def test_black_fallback_checks_occlusion_before_any_crop(
    monkeypatch: pytest.MonkeyPatch,
    occluded: bool,
) -> None:
    calls = Mock()
    calls.check.return_value = _visibility(occluded)
    calls.crop.return_value = None
    monkeypatch.setattr(uia_probe, "check_occlusion", calls.check)
    rect = (0, 0, 16, 12)
    result = uia_probe.capture_client_frame(
        123,
        client_rect=rect,
        print_window_fn=lambda hwnd: np.zeros((12, 16, 4)),
        screen_crop_fn=calls.crop,
    )
    assert result.occluded is occluded
    assert result.print_window_black and result.frame is None
    assert calls.method_calls[0] == call.check(123, client_rect=rect)
    if occluded:
        calls.crop.assert_not_called()
        assert not result.fallback_used and result.error == "occluded"
    else:
        calls.crop.assert_called_once_with(rect)
        assert result.error == "capture_error" and not result.frame_black


@pytest.mark.parametrize(
    ("rect", "points"),
    [((0, 0, 0, 12), None), ((0, 0, 16, 12), []), ((0, 0, 16, 12), [(16, 12)])],
)
def test_occlusion_with_no_valid_samples_fails_closed(
    rect: tuple[int, int, int, int],
    points: list[tuple[int, int]] | None,
) -> None:
    result = uia_probe.check_occlusion(123, client_rect=rect, points=points)
    assert result.occluded and not result.samples and result.error == "invalid_client_rect"


def test_occlusion_detection_center_and_quadrant_samples() -> None:
    rect = (100, 100, 300, 200)
    target = 1000

    clear = uia_probe.check_occlusion(
        target,
        client_rect=rect,
        window_from_point_fn=lambda x, y: target,
        get_root_fn=lambda hwnd: hwnd,
    )
    assert clear.occluded is False
    assert len(clear.samples) == 5
    assert clear.occluder_hwnds == ()
    assert clear.error is None

    # Hitting a child window whose root is the target is not occlusion.
    child_hit = uia_probe.check_occlusion(
        target,
        client_rect=rect,
        window_from_point_fn=lambda x, y: 2000,
        get_root_fn=lambda hwnd: target if hwnd in (target, 2000) else hwnd,
    )
    assert child_hit.occluded is False
    assert child_hit.occluder_hwnds == ()

    # One quadrant covered by another top-level window.
    other = 3000
    covered_point = (150, 125)
    occluded = uia_probe.check_occlusion(
        target,
        client_rect=rect,
        window_from_point_fn=lambda x, y: other if (x, y) == covered_point else target,
        get_root_fn=lambda hwnd: hwnd,
    )
    assert occluded.occluded is True
    assert occluded.occluder_hwnds == (other,)
    assert sum(1 for sample in occluded.samples if sample.occluded) == 1

    # WindowFromPoint returning 0 (desktop gap) counts as occluded.
    zero_hit = uia_probe.check_occlusion(
        target,
        client_rect=rect,
        window_from_point_fn=lambda x, y: 0,
        get_root_fn=lambda hwnd: hwnd,
    )
    assert zero_hit.occluded is True

    invalid = uia_probe.check_occlusion(
        target,
        client_rect=None,
        client_rect_fn=lambda hwnd: None,
    )
    assert invalid.occluded is True
    assert invalid.error == "invalid_client_rect"


@pytest.mark.parametrize("set_ok", [True, False])
def test_host_and_worker_verify_effective_dpi_even_if_set_or_denied(
    monkeypatch: pytest.MonkeyPatch,
    set_ok: bool,
) -> None:
    win = object.__new__(uia_probe._Win32Api)
    win.user32 = user = Mock()
    user.SetProcessDpiAwarenessContext.return_value = set_ok
    user.GetThreadDpiAwarenessContext.return_value = 42
    user.GetAwarenessFromDpiAwarenessContext.return_value = 2
    user.AreDpiAwarenessContextsEqual.return_value = False
    monkeypatch.setattr(uia_worker_proc.ctypes, "get_last_error", lambda: 5)
    monkeypatch.setattr(uia_worker_proc, "_user32", lambda: user)
    for status in (win.enable_per_monitor_dpi_awareness(), uia_worker_proc.enable_dpi_awareness()):
        assert status["per_monitor_v2"] is False and status["warning"]
        assert status["current"]["context"] == "per_monitor_aware"
    assert user.AreDpiAwarenessContextsEqual.call_count == 2


def test_dpi_awareness_helper_is_safe_when_called_twice() -> None:
    first = uia_probe.enable_per_monitor_dpi_awareness()
    second = uia_probe.enable_per_monitor_dpi_awareness()
    assert first["requested"] == "per_monitor_aware_v2"
    assert first["status"] in {"set_per_monitor_v2", "already_set"}
    assert second["status"] in {"set_per_monitor_v2", "already_set"}
    if first["set_ok"]:
        assert first["current"]["per_monitor_v2"] is True
    assert second["current"]["awareness"] in {
        "per_monitor_aware",
        "system_aware",
        "unaware",
        "unknown",
    }
    assert uia_probe.get_dpi_awareness()["context"] in {
        "per_monitor_aware_v2",
        "per_monitor_aware",
        "system_aware",
        "unaware",
        "unknown",
    }


def test_latency_statistics_exclude_all_degradation_cache_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def result(latency: float, cached: bool = False) -> Mock:
        return Mock(
            latency_ms=latency,
            from_degraded_cache=cached,
            ok=not cached,
            degraded_visual_only=cached,
            error="cached" if cached else None,
            controls=(),
            epoch=1,
            scan_attempted=not cached,
        )

    manager = Mock()
    manager.query_controls.side_effect = [result(20), result(10), result(0, True), result(30)]
    monkeypatch.setattr(uia_probe, "_window_info", lambda hwnd: {})
    monkeypatch.setattr(
        uia_probe, "capture_client_frame", Mock(return_value=Mock(occlusion=Mock()))
    )
    target = uia_probe._WindowTarget(123, "test", "fake", 456, "calculator")
    stats = uia_probe._probe_target(manager, target, 3)["uia"]
    assert stats["live_scans"] == 2 and stats["cache_hits"] == 1
    assert stats["latency_ms"] == {"p50": 20.0, "p95": 29.0, "max": 30.0, "min": 10.0}


def _calculator(
    hwnd: int = 12,
    pid: int = 123,
    *,
    owned: bool = False,
) -> uia_probe._CalculatorWindow:
    return uia_probe._CalculatorWindow(
        hwnd, 10, pid, owned, 120000000000000000 + pid, 120000000000000010
    )


def test_calculator_launch_never_owns_an_existing_or_reused_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = Mock()
    win.process_parents.return_value = {10: 1, 123: 1}
    win.enum_windows.return_value = []
    win.is_window_visible.return_value = True
    win.is_iconic.return_value = False
    win.get_window_rect.return_value = (0, 0, 320, 532)
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    launch = Mock(return_value=Mock(pid=456, wait=Mock(return_value=0)))
    monkeypatch.setattr(uia_probe.subprocess, "Popen", launch)
    existing = _calculator()
    windows = Mock(return_value=[existing])
    monkeypatch.setattr(uia_probe, "_calculator_windows", windows)
    assert uia_probe._launch_calculator(0.01) == (existing, False)
    launch.assert_not_called()
    windows.side_effect = [[], [existing]]
    assert uia_probe._launch_calculator(0.01) == (existing, False)
    win.enum_windows.return_value = [12]
    reused = _calculator(12, 456)
    windows.side_effect = [[], [reused]]
    assert uia_probe._launch_calculator(0.01) == (reused, False)


def test_calculator_cleanup_requires_new_window_and_verified_unchanged_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = Mock()
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    monkeypatch.setattr(
        uia_probe.subprocess, "Popen", Mock(return_value=Mock(pid=345, wait=Mock(return_value=0)))
    )
    win.get_process_creation_time.side_effect = lambda pid: 120000000000000000 + pid
    created = _calculator(13, 456, owned=True)
    monkeypatch.setattr(
        uia_probe, "_calculator_windows", Mock(side_effect=[[], [_calculator(13, 456)]])
    )
    win.process_parents.side_effect = [{10: 1, 123: 1}, {456: 345}]
    win.enum_windows.return_value = []
    win.is_window_visible.return_value = True
    win.is_iconic.return_value = False
    win.get_window_rect.return_value = (0, 0, 320, 532)
    assert uia_probe._launch_calculator(0.01) == (created, True)
    win.is_window.return_value = True
    win.get_window_pid.return_value = 11
    assert not uia_probe._close_window(created)
    win.get_window_pid.return_value = 10
    win.get_calculator_pid.return_value = 999
    assert not uia_probe._close_window(created)
    assert not uia_probe._close_window(_calculator(13, 456))
    win.post_close.assert_not_called()
    win.get_calculator_pid.return_value = 456
    win.is_window.side_effect = [True, False]
    assert uia_probe._close_window(created)
    win.post_close.assert_called_once_with(13)


def test_uwp_brokered_calculator_without_proven_launcher_identity_is_never_owned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = Mock()
    win.process_parents.return_value = {10: 1, 123: 1}
    win.enum_windows.return_value = []
    win.get_class_name.side_effect = {
        13: "Windows.UI.Core.CoreWindow",
        14: "ApplicationFrameWindow",
        15: "IME",
    }.__getitem__
    win.is_window_visible.side_effect = lambda hwnd: hwnd != 15
    win.is_iconic.return_value = False
    win.get_window_rect.return_value = (0, 0, 320, 532)
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    monkeypatch.setattr(
        uia_probe.subprocess, "Popen", Mock(return_value=Mock(pid=789, wait=Mock(return_value=0)))
    )
    win.get_process_creation_time.return_value = 120000000000000000
    monkeypatch.setattr(uia_probe.time, "sleep", lambda seconds: None)
    core = _calculator(13, 456)
    outer = _calculator(14, 456)
    monkeypatch.setattr(
        uia_probe,
        "_calculator_windows",
        Mock(side_effect=[[], [core, _calculator(15, 456)], [core, _calculator(15, 456), outer]]),
    )
    assert uia_probe._launch_calculator(0.1) == (outer, False)
    assert not uia_probe._close_window(outer)
    win.post_close.assert_not_called()


@pytest.mark.parametrize("failure", ["launch_error", "timeout", "old", "unreadable", "reused"])
def test_calculator_launch_requires_success_and_a_verified_child_birth(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    win = Mock()
    win.process_parents.side_effect = [{10: 1}, {456: 345}]
    win.enum_windows.return_value = []
    win.is_window_visible.return_value = True
    win.is_iconic.return_value = False
    win.get_window_rect.return_value = (0, 0, 320, 532)
    window = _calculator(13, 456)
    creation = window.process_creation_time
    assert creation is not None
    win.get_process_creation_time.side_effect = [
        None if failure == "unreadable" else creation + 1 if failure == "old" else creation - 1,
        creation + 1 if failure == "reused" else creation,
    ]
    proc = Mock(pid=345)
    proc.wait.return_value = 1 if failure == "launch_error" else 0
    if failure == "timeout":
        proc.wait.side_effect = subprocess.TimeoutExpired("calc.exe", timeout=2.0)
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    monkeypatch.setattr(uia_probe.subprocess, "Popen", Mock(return_value=proc))
    monkeypatch.setattr(uia_probe, "_calculator_windows", Mock(side_effect=[[], [window]]))
    candidate, launched = uia_probe._launch_calculator(0.1)
    assert not launched
    if failure == "launch_error":
        assert candidate is None
    else:
        assert candidate is not None and not candidate.owned
        assert not uia_probe._close_window(candidate)
    win.post_close.assert_not_called()


@pytest.mark.parametrize("changed_pid", [10, 456])
def test_calculator_cleanup_rejects_pid_reuse_even_with_unchanged_hwnd(
    monkeypatch: pytest.MonkeyPatch,
    changed_pid: int,
) -> None:
    win = Mock()
    win.is_window.return_value = True
    win.get_window_pid.return_value = 10
    win.get_calculator_pid.return_value = 456
    win.get_process_creation_time.side_effect = lambda pid: (
        120000000000000000 + pid + int(pid == changed_pid)
    )
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    assert not uia_probe._close_window(_calculator(13, 456, owned=True))
    win.post_close.assert_not_called()


def test_calculator_title_cannot_impersonate_a_real_calculator() -> None:
    win = object.__new__(uia_probe._Win32Api)
    win.user32 = Mock()
    win.get_window_pid = Mock(return_value=123)
    win.get_process_name = Mock(return_value="notepad.exe")
    assert win.get_calculator_pid(12) is None
    win.user32.EnumChildWindows.assert_not_called()


def test_protected_hwnd_cli_accepts_hex_and_passes_it_to_live_probe(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    probe = Mock(return_value={"ok": True})
    monkeypatch.setattr(uia_probe, "run_live_probe", probe)
    assert uia_probe.main(["--live", "--protected-hwnd", "0xAB01"]) == 0
    assert probe.call_args.kwargs["protected_hwnd"] == 0xAB01
    assert json.loads(capsys.readouterr().out)["ok"]


@pytest.mark.parametrize("provided", [None, 42])
def test_protected_overlay_measures_both_paths_even_when_print_window_is_not_black(
    monkeypatch: pytest.MonkeyPatch,
    provided: int | None,
) -> None:
    win = Mock()
    win.get_dpi_awareness.return_value = {"per_monitor_v2": True}
    win.enum_visible_windows.return_value = [42]
    win.get_window_display_affinity.return_value = uia_probe.WDA_EXCLUDEFROMCAPTURE
    win.get_client_rect_screen.return_value = (-20, 100, -10, 105)
    win.is_window_visible.return_value = True
    win.is_iconic.return_value = False
    win.get_root_window.return_value = 42
    win.window_from_point.return_value = 42
    win.capture_print_window.return_value = np.full((5, 10, 4), 80, dtype=np.uint8)
    win.capture_screen_crop.return_value = np.zeros((5, 10, 4), dtype=np.uint8)
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    result = uia_probe._measure_protected_overlay(provided)
    assert result["status"] == "tested" and result["hwnd"] == 42
    assert not result["print_window"]["black"] and result["screen_crop"]["black"]
    assert result["paths_differ"] and result["mean_abs_difference"] == 80
    win.capture_print_window.assert_called_once_with(42)
    win.capture_screen_crop.assert_called_once_with((-20, 100, -10, 105))
    json.dumps(result)


@pytest.mark.parametrize(
    "failure", ["window_not_excluded_from_capture", "occluded", "capture_error", "geometry_changed"]
)
def test_protected_overlay_rejects_unverified_or_unmeasurable_windows(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    win = Mock()
    win.get_dpi_awareness.return_value = {"per_monitor_v2": True}
    win.get_window_display_affinity.return_value = (
        0 if failure == "window_not_excluded_from_capture" else uia_probe.WDA_EXCLUDEFROMCAPTURE
    )
    rect = (0, 0, 20, 10)
    win.get_client_rect_screen.side_effect = [
        rect,
        (1, 0, 21, 10) if failure == "geometry_changed" else rect,
        rect,
    ]
    win.is_window_visible.return_value = True
    win.is_iconic.return_value = False
    win.get_root_window.side_effect = lambda hwnd: hwnd
    win.window_from_point.return_value = 99 if failure == "occluded" else 42
    win.capture_print_window.return_value = None
    win.capture_screen_crop.return_value = None
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    result = uia_probe._measure_protected_overlay(42)
    assert result["status"] == "failed" and result["error"] == failure
    if failure != "capture_error":
        win.capture_screen_crop.assert_not_called()


@pytest.mark.parametrize("failure", [None, "dpi", "drift", "monitor"])
def test_multi_monitor_dpi_checks_real_client_mapping_at_both_scalings(
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    win = object.__new__(uia_probe._Win32Api)
    win.user32 = Mock()
    win.get_dpi_awareness = Mock(return_value={"per_monitor_v2": True})
    win.enum_monitors = Mock(
        return_value=[
            {"handle": 1, "rect": [0, 0, 1920, 1080], "dpi": [96, 96], "dpi_hresult": 0},
            {
                "handle": 2,
                "rect": [-2880, 0, 0, 1620],
                "dpi": [144, 144],
                "dpi_hresult": 1 if failure == "dpi" else 0,
            },
        ]
    )
    win.user32.CreateWindowExW.side_effect = [100, 200]
    win.user32.MonitorFromWindow.side_effect = [1, 1 if failure == "monitor" else 2]
    win.user32.GetDpiForWindow.side_effect = [96, 144]
    win.get_client_rect_screen = Mock(
        side_effect=[
            (880, 490, 1040, 590),
            (-1520 + int(failure == "drift"), 760, -1360, 860),
        ]
    )
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    result = uia_probe._measure_multi_monitor_dpi(2)
    assert result["status"] == ("tested" if failure is None else "failed")
    if failure == "dpi":
        assert result["error"] == "invalid_monitor_dpi"
    else:
        assert result["heterogeneous_dpi"]
        assert result["monitors"][1]["scale"] == [1.5, 1.5]
        assert result["monitors"][1]["logical_size"] == [1920.0, 1080.0]
        assert result["monitors"][1]["max_error_px"] == int(failure == "drift")
        assert win.user32.DestroyWindow.call_args_list == [call(100), call(200)]


@pytest.mark.parametrize("failure", [None, "invalid_client_rect", "uia_error", "empty_rect"])
def test_attempted_scans_are_not_coverage_without_valid_geometry_and_success(
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    manager = Mock()
    rect = [1, 0, 1 if failure == "empty_rect" else 100, 100]
    monkeypatch.setattr(uia_probe, "_window_info", lambda hwnd: {"client_rect": rect})
    capture = Mock(occlusion=Mock(), error=None)
    monkeypatch.setattr(uia_probe, "capture_client_frame", lambda hwnd: capture)
    success = Mock(
        ok=True,
        latency_ms=1.0,
        scan_attempted=True,
        from_degraded_cache=False,
        degraded_visual_only=False,
        controls=[],
        epoch=1,
        error=None,
    )
    failed = Mock(
        ok=False,
        latency_ms=2.0,
        scan_attempted=True,
        from_degraded_cache=False,
        degraded_visual_only=False,
        epoch=1,
        error=failure,
    )
    scan = failed if failure in {"invalid_client_rect", "uia_error"} else success
    manager.query_controls.side_effect = [success, success, scan]
    target = uia_probe._WindowTarget(123, "test", "fake", 456, "calculator")
    result = uia_probe._probe_target(manager, target, 2)
    assert result["uia"]["live_scans"] == 2
    assert result["status"] == ("tested" if failure is None else "failed")
    if failure is not None:
        assert result["uia"]["errors"]


def test_live_probe_discards_earlier_coordinates_if_worker_loses_pmv2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = Mock()
    win.enum_visible_windows.return_value = []
    win.get_foreground_window.return_value = 0
    win.get_window_pid.return_value = 10
    win.is_iconic.return_value = False
    win.get_window_rect.return_value = (0, 0, 400, 300)
    win.get_client_rect_screen.return_value = (10, 10, 390, 290)
    manager = Mock(worker_startup_ms=150.0, worker_dpi={11: {"per_monitor_v2": True}})
    manager.query_controls.side_effect = [
        Mock(ok=True, degraded_visual_only=False, error=None),
        Mock(ok=False, degraded_visual_only=True, error="dpi_awareness_not_pmv2"),
    ]
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    monkeypatch.setattr(uia_probe, "_calculator_windows", lambda: [_calculator()])
    monkeypatch.setattr(uia_probe, "UiaWorkerManager", lambda: manager)
    monkeypatch.setattr(
        uia_probe, "enable_per_monitor_dpi_awareness", lambda: {"per_monitor_v2": True}
    )
    summary = uia_probe.run_live_probe(iterations=1)
    assert not summary["ok"] and not summary["targets"] and not summary["controls"]
    assert summary["degraded_visual_only"] and summary["error"] == "dpi_awareness_not_pmv2"
    win.capture_print_window.assert_not_called()
    manager.close.assert_called_once()


@pytest.mark.parametrize("monitor_count", [1, 2])
def test_live_summary_checks_all_generations_and_reports_partial_matrix(
    monkeypatch: pytest.MonkeyPatch,
    monitor_count: int,
) -> None:
    win = Mock()
    win.enum_visible_windows.return_value = []
    win.get_foreground_window.return_value = 0
    win.monitor_count.return_value = monitor_count
    win.enum_monitors.return_value = []
    win.is_pid_alive.side_effect = lambda pid: pid == 22
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    monkeypatch.setattr(uia_probe, "_calculator_windows", lambda: [])
    monkeypatch.setattr(uia_probe, "_launch_calculator", lambda: (None, False))
    monkeypatch.setattr(
        uia_probe, "enable_per_monitor_dpi_awareness", lambda: {"per_monitor_v2": True}
    )
    manager = Mock()
    manager.start.return_value = 11
    manager.worker_pid = 33
    manager.worker_startup_ms = 150.0
    manager.spawned_pids = (11, 22, 33)
    manager.worker_dpi = {pid: {"per_monitor_v2": True} for pid in manager.spawned_pids}
    monkeypatch.setattr(uia_probe, "UiaWorkerManager", lambda: manager)
    monkeypatch.setattr(uia_probe, "_measure_hard_kill", lambda *args, **kwargs: {})
    summary = uia_probe.run_live_probe()
    assert summary["shutdown"]["orphan_workers"] == 1
    assert summary["shutdown"]["orphan_pids"] == [22]
    assert summary["shutdown"]["spawned_pids"] == [11, 22, 33]
    assert not summary["ok"] and not summary["gate_passed"]
    assert summary["matrix_coverage"] == {
        "calculator": "skipped_not_present",
        "edge": "skipped_not_present",
        "vscode": "skipped_not_present",
        "protected_overlay_dual_path": "skipped_not_present",
        "multi_monitor_dpi": ("skipped_single_monitor" if monitor_count == 1 else "failed"),
    }
    manager.close.assert_called_once()


@pytest.mark.parametrize(
    ("respawn_error", "edge_status"),
    [(None, "tested"), ("startup failed", "tested"), (None, "failed")],
)
def test_available_app_scans_are_tested_but_skipped_fixtures_cannot_pass_the_matrix(
    monkeypatch: pytest.MonkeyPatch,
    respawn_error: str | None,
    edge_status: str,
) -> None:
    win = Mock()
    win.enum_visible_windows.return_value = [30, 40]
    win.get_window_pid.side_effect = {12: 10, 30: 300, 40: 400}.__getitem__
    win.get_process_name.side_effect = {
        10: "applicationframehost.exe",
        300: "msedge.exe",
        400: "code.exe",
    }.__getitem__
    win.is_window_visible.return_value = True
    win.is_iconic.return_value = False
    win.get_window_rect.return_value = (0, 0, 800, 600)
    win.get_window_text.return_value = "window"
    win.get_foreground_window.return_value = 0
    win.monitor_count.return_value = 1
    win.is_pid_alive.return_value = False
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    monkeypatch.setattr(uia_probe, "_calculator_windows", lambda: [_calculator()])
    monkeypatch.setattr(
        uia_probe, "enable_per_monitor_dpi_awareness", lambda: {"per_monitor_v2": True}
    )
    manager = Mock(worker_startup_ms=150.0, spawned_pids=(11, 22))
    manager.worker_dpi = {11: {"per_monitor_v2": True}, 22: {"per_monitor_v2": True}}
    monkeypatch.setattr(uia_probe, "UiaWorkerManager", lambda: manager)
    monkeypatch.setattr(
        uia_probe,
        "_probe_target",
        lambda manager, target, iterations: {
            "role": target.role,
            "status": edge_status if target.role == "edge" else "tested",
            "uia": {"live_scans": 1},
        },
    )
    monkeypatch.setattr(
        uia_probe,
        "_measure_hard_kill",
        lambda *args, **kwargs: {
            "soft_timeout": {"elapsed_ms": 251.0, "reported_latency_ms": 250.5},
            "hard_kill": {
                "kill_ms": 4.0,
                "respawned": True,
                "old_pid_alive": False,
                "old_pid": 11,
                "new_pid": 22,
                "respawn_error": respawn_error,
            },
        },
    )
    close = Mock()
    monkeypatch.setattr(uia_probe, "_close_window", close)
    summary = uia_probe.run_live_probe()
    assert summary["ok"] == (respawn_error is None and edge_status == "tested")
    assert not summary["gate_passed"]
    assert summary["matrix_coverage"] == {
        "calculator": "tested",
        "edge": edge_status,
        "vscode": "tested",
        "protected_overlay_dual_path": "skipped_not_present",
        "multi_monitor_dpi": "skipped_single_monitor",
    }
    assert summary["shutdown"]["orphan_workers"] == 0
    close.assert_not_called()


def test_unavailable_workers_and_cached_hits_cannot_report_zero_ms_scan_percentiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = Mock()
    manager.query_controls.return_value = Mock(
        ok=False,
        error="worker_restarting",
        from_degraded_cache=False,
        scan_attempted=False,
        latency_ms=0.01,
        epoch=1,
        degraded_visual_only=True,
    )
    monkeypatch.setattr(uia_probe, "_window_info", lambda hwnd: {})
    monkeypatch.setattr(
        uia_probe, "capture_client_frame", Mock(return_value=Mock(occlusion=Mock()))
    )
    target = uia_probe._WindowTarget(123, "test", "fake", 456, "calculator")
    stats = uia_probe._probe_target(manager, target, 3)["uia"]
    assert stats["live_scans"] == stats["cache_hits"] == 0
    assert stats["unavailable_requests"] == 3
    assert stats["latency_ms"] == {"p50": None, "p95": None, "max": None, "min": None}


@pytest.mark.parametrize("owned", [True, False])
def test_live_failure_cleans_up_only_owned_calculator(
    monkeypatch: pytest.MonkeyPatch,
    owned: bool,
) -> None:
    calculator = _calculator(13, 456, owned=owned)
    win = Mock()
    win.enum_visible_windows.return_value = []
    win.get_foreground_window.return_value = 0
    win.is_window_visible.return_value = False
    monkeypatch.setattr(uia_probe, "_get_win32", lambda: win)
    monkeypatch.setattr(uia_probe, "_calculator_windows", lambda: [] if owned else [calculator])
    monkeypatch.setattr(uia_probe, "_launch_calculator", lambda: (calculator, True))
    monkeypatch.setattr(
        uia_probe, "enable_per_monitor_dpi_awareness", lambda: {"per_monitor_v2": True}
    )
    monkeypatch.setattr(uia_probe.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(uia_probe, "UiaWorkerManager", Mock(side_effect=OSError("startup failed")))
    close = Mock()
    monkeypatch.setattr(uia_probe, "_close_window", close)
    with pytest.raises(OSError, match="startup failed"):
        uia_probe.run_live_probe()
    assert close.call_args_list == ([call(calculator)] if owned else [])


def test_geometry_from_worker_cannot_reuse_epoch_or_return_stale_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = (10, 20, 410, 320)
    after = (30, 50, 530, 350)
    with uia_probe.UiaWorkerManager(client_rect_fn=lambda hwnd: before) as manager:
        manager.start()
        assert manager.query_controls(1).epoch == 1
        dispatch = manager._dispatch_reply

        def moved_reply(worker: uia_probe._WorkerProcess, message: dict[str, object]) -> None:
            dispatch(worker, {**message, "ok": True, "client_rect": list(after), "controls": []})

        monkeypatch.setattr(manager, "_dispatch_reply", moved_reply)
        stale = manager.query_controls(1)
        assert stale.degraded_visual_only and stale.error == "geometry_changed"
        assert stale.epoch > 1 and stale.geometry_changed and not stale.controls


@pytest.mark.parametrize(
    ("values", "pct", "expected"),
    [
        ([], 50, 0.0),
        ([42.0], 95, 42.0),
        ([1.0, 2.0, 3.0, 4.0], 50, 2.5),
        ([1.0, 2.0, 3.0, 4.0], 95, 3.85),
        ([10.0, 20.0, 30.0], 0, 10.0),
        ([10.0, 20.0, 30.0], 100, 30.0),
    ],
)
def test_percentile_linear_interpolation(
    values: list[float],
    pct: float,
    expected: float,
) -> None:
    assert uia_probe.percentile(values, pct) == pytest.approx(expected)
