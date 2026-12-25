"""Hermetic unit tests for v4.1 Wave 1 runtime components:
- TurnReadyWaitSpec & run_turn_ready_wait (idle_gate.py)
- IdlePonderer (ponderer.py)
- Updated RollingActionRateLimiter defaults (6/s, 0.16s interval)
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any

import httpx
import numpy as np
import pytest
from numpy.typing import NDArray

from lingpaw.core.orchestrator.ponderer import (
    IdlePonderer,
    PonderNote,
    PonderSnapshot,
    parse_ponder_response,
)
from lingpaw.core.runtime.transport import (
    DEFAULT_MAX_ACTIONS_PER_WINDOW,
    DEFAULT_MIN_ACTION_INTERVAL_S,
    DEFAULT_RATE_WINDOW_S,
    RollingActionRateLimiter,
)
from lingpaw.core.vision_cache.idle_gate import (
    GeometryToken,
    TurnReadyWaitSpec,
    VisualIdleGate,
    run_turn_ready_wait,
)
from lingpaw.safety.stop_signal import StopSignal


class _FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> None:
        self.now += delta_s


def _paint_single_cell_dot(
    frame: NDArray[np.uint8],
    col: int,
    row: int,
    value: int,
    *,
    cols: int = 64,
    rows: int = 36,
) -> None:
    h, w = frame.shape[:2]
    tx = int(col * 160 / cols) + 1
    ty = int(row * 90 / rows) + 1
    x1 = round(tx * w / 160)
    x2 = max(x1 + 1, round((tx + 1) * w / 160))
    y1 = round(ty * h / 90)
    y2 = max(y1 + 1, round((ty + 1) * h / 90))
    frame[y1:y2, x1:x2] = value


def _paint_block(
    frame: NDArray[np.uint8],
    col_start: int,
    col_end: int,
    row: int,
    value: int,
    *,
    cols: int = 64,
    rows: int = 36,
) -> None:
    h, w = frame.shape[:2]
    y1 = round(row * h / rows)
    y2 = max(y1 + 1, round((row + 1) * h / rows))
    for col in range(col_start, col_end):
        x1 = round(col * w / cols)
        x2 = max(x1 + 1, round((col + 1) * w / cols))
        frame[y1:y2, x1:x2] = value


# ---------------------------------------------------------------------------
# 1. RollingActionRateLimiter v4.1 defaults (6 / 1.0s, >= 0.16s interval)
# ---------------------------------------------------------------------------


def test_rate_limiter_v41_defaults_six_per_window_and_160ms_pacing() -> None:
    assert DEFAULT_MAX_ACTIONS_PER_WINDOW == 6
    assert DEFAULT_RATE_WINDOW_S == 1.0
    assert DEFAULT_MIN_ACTION_INTERVAL_S == 0.16

    clock = _FakeClock(100.0)
    waits: list[float] = []

    def fake_wait(stop: StopSignal, delay: float) -> bool:
        if stop.is_stopped:
            return True
        waits.append(delay)
        clock.advance(delay)
        return False

    stop = StopSignal()
    limiter = RollingActionRateLimiter(clock=clock, wait_fn=fake_wait)
    assert limiter.max_actions_per_window == 6
    assert limiter.window_s == 1.0
    assert limiter.min_interval_s == 0.16

    grant_times: list[float] = []
    for _ in range(8):
        assert limiter.acquire_slot(stop) is True
        grant_times.append(clock.now)

    # First slot is immediate; slots 2..6 wait >= 0.16s each (at t=100.00..100.80).
    assert grant_times[0] == pytest.approx(100.0)
    for idx in range(1, 6):
        assert grant_times[idx] - grant_times[idx - 1] == pytest.approx(0.16, abs=1e-6)

    # 7th action waits for the 1.0s rolling window to expire (t=100.80 -> 101.00 = 0.20s).
    assert grant_times[6] == pytest.approx(101.0, abs=1e-6)
    assert waits[5] == pytest.approx(0.20, abs=1e-6)

    # Every 1.0s window holds <= 6 actions.
    for i, t_start in enumerate(grant_times):
        in_window = [t for t in grant_times[i:] if t < t_start + 1.0 - 1e-9]
        assert len(in_window) <= 6

    # Emergency stop cancels waiting immediately.
    stop.trigger_stop("escape_hotkey")
    assert limiter.acquire_slot(stop) is False


# ---------------------------------------------------------------------------
# 2. TurnReadyWaitSpec & run_turn_ready_wait
# ---------------------------------------------------------------------------


def test_turn_ready_spec_validation() -> None:
    spec = TurnReadyWaitSpec()
    assert spec.watch_controls_appear is False
    assert spec.min_control_count == 1
    assert spec.prev_control_signature == frozenset()
    assert spec.max_wait_s == 8.0
    assert spec.settle_polls == 2
    assert spec.poll_interval_s == 0.18

    with pytest.raises(ValueError):
        TurnReadyWaitSpec(min_control_count=0)
    with pytest.raises(ValueError):
        TurnReadyWaitSpec(max_wait_s=0.0)
    with pytest.raises(ValueError):
        TurnReadyWaitSpec(settle_polls=0)
    with pytest.raises(ValueError):
        TurnReadyWaitSpec(poll_interval_s=-0.1)


def test_turn_ready_controls_appear_settle_ignores_background_motion_and_flicker() -> None:
    tok: GeometryToken = (1, (0, 0, 320, 180), (0, 0, 320, 180))
    base = np.full((180, 320, 3), 40, dtype=np.uint8)
    anim_a = base.copy()
    _paint_block(anim_a, 10, 22, 10, 210)
    anim_b = base.copy()
    _paint_block(anim_b, 24, 36, 12, 180)
    ready_frame = base.copy()
    _paint_block(ready_frame, 20, 34, 28, 235)

    # Sequence of (frame, detected_controls):
    # Polls 1-3: heavy surface motion while controls are absent -> MUST NOT wake.
    # Poll 4: flicker single control -> absent on poll 5 -> MUST NOT wake.
    # Poll 6: controls {"B1", "B2"} (streak 1) -> Poll 7: settled (streak 2) -> controls_ready.
    schedule: list[tuple[NDArray[np.uint8], frozenset[str]]] = [
        (anim_a, frozenset()),
        (anim_b, frozenset()),
        (anim_b, frozenset()),
        (ready_frame, frozenset({"B1"})),
        (anim_a, frozenset()),
        (ready_frame, frozenset({"B1", "B2"})),
        (ready_frame, frozenset({"B1", "B2"})),
    ]
    idx = [0]
    clock = _FakeClock(10.0)
    gate = VisualIdleGate(max_idle_wait_s=4.5)

    def capture_fn() -> tuple[NDArray[np.uint8] | None, GeometryToken | None]:
        pos = min(idx[0], len(schedule) - 1)
        idx[0] += 1
        return schedule[pos][0], tok

    def probe_fn(_frame: NDArray[np.uint8]) -> frozenset[str]:
        return schedule[min(idx[0] - 1, len(schedule) - 1)][1]

    def stop_wait(dt: float) -> bool:
        clock.advance(dt)
        return False

    outcome = run_turn_ready_wait(
        gate,
        baseline_bgr=base,
        capture_fn=capture_fn,
        stop_wait_fn=stop_wait,
        geometry_token=tok,
        spec=TurnReadyWaitSpec(
            watch_controls_appear=True,
            min_control_count=1,
            prev_control_signature=frozenset(),
            max_wait_s=8.0,
            settle_polls=2,
            poll_interval_s=0.18,
        ),
        control_probe_fn=probe_fn,
        clock_fn=clock,
    )
    assert outcome.wakeup_reason == "controls_ready"
    assert outcome.idle_polls == 7
    assert outcome.control_signature == frozenset({"B1", "B2"})


def test_turn_ready_controls_reappear_after_absence_and_signature_change() -> None:
    tok: GeometryToken = (1, (0, 0, 320, 180), (0, 0, 320, 180))
    base = np.full((180, 320, 3), 50, dtype=np.uint8)

    # Case 1: Controls present -> disappear -> reappear with IDENTICAL signature -> wakes!
    sigs_reappear = [
        frozenset({"B1", "B2"}),
        frozenset(),
        frozenset({"B1", "B2"}),
        frozenset({"B1", "B2"}),
    ]
    i = [0]

    def probe_reappear(_f: NDArray[np.uint8]) -> frozenset[str]:
        val = sigs_reappear[min(i[0], len(sigs_reappear) - 1)]
        i[0] += 1
        return val

    clock = _FakeClock(0.0)
    out1 = run_turn_ready_wait(
        VisualIdleGate(),
        baseline_bgr=base,
        capture_fn=lambda: (base, tok),
        stop_wait_fn=lambda dt: (clock.advance(dt), False)[1],
        geometry_token=tok,
        spec=TurnReadyWaitSpec(
            watch_controls_appear=True,
            prev_control_signature=frozenset({"B1", "B2"}),
            settle_polls=2,
            poll_interval_s=0.18,
        ),
        control_probe_fn=probe_reappear,
        clock_fn=clock,
    )
    assert out1.wakeup_reason == "controls_ready"
    assert out1.idle_polls == 4

    # Case 2: Controls change signature while remaining present -> settles -> wakes!
    sigs_change = [
        frozenset({"B1"}),
        frozenset({"B1", "B3"}),
        frozenset({"B1", "B3"}),
    ]
    j = [0]

    def probe_change(_f: NDArray[np.uint8]) -> frozenset[str]:
        val = sigs_change[min(j[0], len(sigs_change) - 1)]
        j[0] += 1
        return val

    clock2 = _FakeClock(0.0)
    out2 = run_turn_ready_wait(
        VisualIdleGate(),
        baseline_bgr=base,
        capture_fn=lambda: (base, tok),
        stop_wait_fn=lambda dt: (clock2.advance(dt), False)[1],
        geometry_token=tok,
        spec=TurnReadyWaitSpec(
            watch_controls_appear=True,
            prev_control_signature=frozenset({"B1"}),
            settle_polls=2,
            poll_interval_s=0.18,
        ),
        control_probe_fn=probe_change,
        clock_fn=clock2,
    )
    assert out2.wakeup_reason == "controls_ready"
    assert out2.idle_polls == 3
    assert out2.control_signature == frozenset({"B1", "B3"})

    # Case 3: Transient control_probe_fn exception must NOT flip saw_controls_absent or
    # cause a spurious controls_ready on subsequent unchanged controls.
    probe_calls = [0]

    def flaky_probe(_f: NDArray[np.uint8]) -> frozenset[str]:
        probe_calls[0] += 1
        if probe_calls[0] == 2:
            raise RuntimeError("transient cv failure")
        return frozenset({"B1", "B2"})

    clock3 = _FakeClock(0.0)
    out3 = run_turn_ready_wait(
        VisualIdleGate(),
        baseline_bgr=base,
        capture_fn=lambda: (base, tok),
        stop_wait_fn=lambda dt: (clock3.advance(dt), False)[1],
        geometry_token=tok,
        spec=TurnReadyWaitSpec(
            watch_controls_appear=True,
            prev_control_signature=frozenset({"B1", "B2"}),
            max_wait_s=1.0,
            settle_polls=2,
            poll_interval_s=0.2,
        ),
        control_probe_fn=flaky_probe,
        clock_fn=clock3,
    )
    assert out3.wakeup_reason == "max_wait_timeout"
    assert out3.control_signature == frozenset({"B1", "B2"})


def test_turn_ready_oscillation_ignored_and_visual_fallback_wakeup() -> None:
    tok: GeometryToken = (1, (0, 0, 320, 180), (0, 0, 320, 180))
    base = np.full((180, 320, 3), 40, dtype=np.uint8)
    timer_alt = base.copy()
    _paint_single_cell_dot(timer_alt, 10, 6, 140)
    board_moved = base.copy()
    _paint_block(board_moved, 30, 36, 20, 225)

    # First 16 polls: only 1Hz-style oscillating timer ticks -> ignored.
    # Polls 17-19: non-oscillating surface block changes and settles -> ui_changed_stable!
    poll_num = [0]
    clock = _FakeClock(0.0)
    cur_frame = [base]

    def capture_fn() -> tuple[NDArray[np.uint8] | None, GeometryToken | None]:
        poll_num[0] += 1
        if poll_num[0] <= 16:
            if poll_num[0] % 2 == 0:
                cur_frame[0] = timer_alt if cur_frame[0] is base else base
            return cur_frame[0], tok
        return board_moved, tok

    def stop_wait(dt: float) -> bool:
        clock.advance(dt)
        return False

    gate = VisualIdleGate(max_idle_wait_s=4.5)
    out = run_turn_ready_wait(
        gate,
        baseline_bgr=base,
        capture_fn=capture_fn,
        stop_wait_fn=stop_wait,
        geometry_token=tok,
        spec=TurnReadyWaitSpec(
            watch_controls_appear=False,
            max_wait_s=8.0,
            poll_interval_s=0.2,
        ),
        control_probe_fn=lambda _f: frozenset(),
        clock_fn=clock,
    )
    assert out.wakeup_reason == "ui_changed_stable"
    assert out.idle_polls >= 18
    assert out.oscillating_cells_masked > 0


def test_turn_ready_stop_immediate_geometry_changed_and_max_wait_timeout() -> None:
    tok: GeometryToken = (1, (0, 0, 320, 180), (0, 0, 320, 180))
    tok2: GeometryToken = (2, (10, 0, 330, 180), (10, 0, 330, 180))
    base = np.full((180, 320, 3), 40, dtype=np.uint8)

    # 1. Immediate stop mid-wait wakes in <50ms.
    stop = StopSignal()
    captured = threading.Event()
    result_box: list[Any] = []

    def _cap_block() -> tuple[NDArray[np.uint8] | None, GeometryToken | None]:
        captured.set()
        return base, tok

    worker = threading.Thread(
        target=lambda: result_box.append(
            run_turn_ready_wait(
                VisualIdleGate(),
                baseline_bgr=base,
                capture_fn=_cap_block,
                stop_wait_fn=stop.event.wait,
                geometry_token=tok,
                spec=TurnReadyWaitSpec(
                    watch_controls_appear=True,
                    max_wait_s=8.0,
                    poll_interval_s=0.5,
                ),
                control_probe_fn=lambda _f: frozenset(),
            )
        )
    )
    worker.start()
    assert captured.wait(timeout=1.0)
    t_stop = time.perf_counter()
    stop.trigger_stop("escape_hotkey")
    worker.join(timeout=1.0)
    assert not worker.is_alive()
    assert (time.perf_counter() - t_stop) * 1000.0 < 50.0
    assert result_box[0].wakeup_reason == "stopped"

    # 2. Geometry change wakes immediately even in watch_controls_appear=True mode.
    clock_g = _FakeClock(0.0)
    out_geo = run_turn_ready_wait(
        VisualIdleGate(),
        baseline_bgr=base,
        capture_fn=lambda: (base, tok2),
        stop_wait_fn=lambda dt: (clock_g.advance(dt), False)[1],
        geometry_token=tok,
        spec=TurnReadyWaitSpec(watch_controls_appear=True, max_wait_s=8.0),
        control_probe_fn=lambda _f: frozenset(),
        clock_fn=clock_g,
    )
    assert out_geo.wakeup_reason == "geometry_changed"

    # 3. Timeout respects spec.max_wait_s (8.0s) even when VisualIdleGate default is 4.5s!
    clock_t = _FakeClock(0.0)
    out_to = run_turn_ready_wait(
        VisualIdleGate(max_idle_wait_s=4.5),
        baseline_bgr=base,
        capture_fn=lambda: (base, tok),
        stop_wait_fn=lambda dt: (clock_t.advance(dt), False)[1],
        geometry_token=tok,
        spec=TurnReadyWaitSpec(
            watch_controls_appear=True,
            max_wait_s=8.0,
            poll_interval_s=0.5,
        ),
        control_probe_fn=lambda _f: frozenset(),
        clock_fn=clock_t,
    )
    assert out_to.wakeup_reason == "max_wait_timeout"
    assert out_to.idle_elapsed_ms == pytest.approx(8000.0, abs=1.0)


# ---------------------------------------------------------------------------
# 3. IdlePonderer: read-only, hash match/mismatch, TTL, <50ms stop, single-flight
# ---------------------------------------------------------------------------


def test_ponderer_strictly_read_only_and_json_fallback_parsing() -> None:
    stop = StopSignal()
    ponderer = IdlePonderer(stop_signal=stop)
    forbidden_attrs = ("transport", "driver", "grant", "capturer", "_transport", "_driver")
    for attr in forbidden_attrs:
        assert not hasattr(ponderer, attr)

    with pytest.raises(ValueError):
        IdlePonderer(stop_signal=stop, reasoning_effort="max")  # type: ignore[arg-type]

    assert parse_ponder_response(
        '{"strategic_note": "Keep combo", "tactical_hint": "Click B1", "skill_patch_idea": "fix"}'
    ) == ("Keep combo", "Click B1", "fix")
    assert parse_ponder_response(
        '```json\n{"strategic_note": "Hold", "tactical_hint": "Play S3"}\n```'
    ) == ("Hold", "Play S3", "")
    assert parse_ponder_response(
        'Summary: {"strategic_note": "Protect reserve", "tactical_hint": "Click B2"} done'
    ) == ("Protect reserve", "Click B2", "")
    # Plain prose fallback never invents a tactical hint.
    strat, tact, patch = parse_ponder_response("Keep core resources intact for late stage.")
    assert "Keep core resources intact" in strat
    assert tact == ""
    assert patch == ""


async def test_ponderer_hash_match_vs_mismatch_drop_and_ttl_expiry() -> None:
    clock = _FakeClock(100.0)
    stop = StopSignal()

    async def _infer(snap: PonderSnapshot) -> dict[str, Any]:
        clock.advance(0.4)
        return {
            "strategic_note": f"Keep intact sets ({snap.goal})",
            "tactical_hint": "Click S4 then B1",
            "skill_patch_idea": "validate group sizes",
        }

    ponderer = IdlePonderer(stop_signal=stop, infer_fn=_infer, clock_fn=clock)
    try:
        assert ponderer.consume_fresh("hash-a") == (None, "empty")

        # 1. Exact hash match -> returns strategic + tactical + patch.
        snap1 = PonderSnapshot(
            source_scene_hash="hash-a",
            scene_text="controls=[B1,B2]",
            history_tail="step=1 ok",
            feedback_or_error="",
            goal="win cleanly",
            created_at_mono=clock.now,
        )
        assert ponderer.start(snap1) is True
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        text, reason = ponderer.consume_fresh("hash-a", ttl_s=15.0)
        assert reason == "matched"
        assert text is not None
        assert "Keep intact sets" in text
        assert "Click S4 then B1" in text
        assert "validate group sizes" in text
        # Consumed once -> second consume is empty.
        assert ponderer.consume_fresh("hash-a") == (None, "empty")

        # 2. Hash mismatch -> drops tactical_hint, returns only strategic/patch!
        snap2 = PonderSnapshot(
            source_scene_hash="hash-a",
            scene_text="controls=[B1]",
            history_tail="",
            feedback_or_error="",
            goal="preserve assets",
            created_at_mono=clock.now,
        )
        assert ponderer.start(snap2) is True
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        text2, reason2 = ponderer.consume_fresh("hash-b", ttl_s=15.0)
        assert reason2 == "hash_mismatch_tactical_dropped"
        assert text2 is not None
        assert "Keep intact sets" in text2
        assert "Click S4 then B1" not in text2

        # 3. Hash mismatch when note only had tactical_hint -> returns (None, reason).
        async def _tactical_only(_s: PonderSnapshot) -> PonderNote:
            return PonderNote(
                source_scene_hash="hash-x",
                strategic_note="",
                tactical_hint="Click B9 now",
                skill_patch_idea="",
                created_at_mono=clock.now,
                latency_ms=50.0,
            )

        p_tact = IdlePonderer(stop_signal=stop, infer_fn=_tactical_only, clock_fn=clock)
        try:
            assert p_tact.start(
                PonderSnapshot("hash-x", "s", "", "", "g", clock.now)
            ) is True
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert p_tact.consume_fresh("hash-y", ttl_s=15.0) == (
                None,
                "hash_mismatch_tactical_dropped",
            )
        finally:
            await p_tact.aclose()

        # 4. TTL expiry (> 15.0s since snapshot created_at_mono) -> returns (None, "expired").
        snap3 = PonderSnapshot(
            source_scene_hash="hash-c",
            scene_text="scene",
            history_tail="",
            feedback_or_error="",
            goal="goal",
            created_at_mono=clock.now,
        )
        assert ponderer.start(snap3) is True
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        clock.advance(15.1)
        assert ponderer.consume_fresh("hash-c", ttl_s=15.0) == (None, "expired")

        # 5. StopSignal clears already-completed note so pre-stop advice never leaks on resume.
        snap4 = PonderSnapshot(
            source_scene_hash="hash-pre-stop",
            scene_text="scene",
            history_tail="",
            feedback_or_error="",
            goal="pre-stop goal",
            created_at_mono=clock.now,
        )
        assert ponderer.start(snap4) is True
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert ponderer.latest_note is not None
        stop.trigger_stop("escape_hotkey")
        assert ponderer.latest_note is None
        stop.reset_for_new_session()
        assert ponderer.consume_fresh("hash-pre-stop", ttl_s=15.0) == (None, "empty")
    finally:
        await ponderer.aclose()


async def test_ponderer_single_flight_replacement_and_stop_cancel_under_50ms() -> None:
    stop = StopSignal()
    started_hashes: list[str] = []
    cancelled_hashes: list[str] = []
    first_entered = asyncio.Event()
    second_entered = asyncio.Event()
    second_cancelled = asyncio.Event()

    async def _slow_infer(snap: PonderSnapshot) -> dict[str, Any]:
        started_hashes.append(snap.source_scene_hash)
        if snap.source_scene_hash == "h1":
            first_entered.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                cancelled_hashes.append("h1")
                raise
        elif snap.source_scene_hash == "h2":
            second_entered.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                cancelled_hashes.append("h2")
                second_cancelled.set()
                raise
        return {"strategic_note": f"ok:{snap.source_scene_hash}", "tactical_hint": "go"}

    ponderer = IdlePonderer(stop_signal=stop, infer_fn=_slow_infer)
    try:
        # Start task 1, then replace it via single-flight start(snap2).
        assert ponderer.start(PonderSnapshot("h1", "s1", "", "", "g", time.monotonic())) is True
        await first_entered.wait()
        assert ponderer.is_running is True

        assert ponderer.start(PonderSnapshot("h2", "s2", "", "", "g", time.monotonic())) is True
        await second_entered.wait()
        assert "h1" in cancelled_hashes
        assert started_hashes == ["h1", "h2"]

        # Trigger StopSignal from another OS thread -> cancels in-flight task in <50ms!
        t_stop_box: list[float] = []

        def _bg_stop() -> None:
            t_stop_box.append(time.perf_counter())
            stop.trigger_stop("escape_hotkey")

        thread = threading.Thread(target=_bg_stop)
        thread.start()
        await asyncio.wait_for(second_cancelled.wait(), timeout=0.5)
        elapsed_ms = (time.perf_counter() - t_stop_box[0]) * 1000.0
        thread.join(timeout=1.0)

        assert elapsed_ms < 50.0, f"Stop cancellation took {elapsed_ms:.2f}ms"
        assert "h2" in cancelled_hashes
        assert ponderer.consume_fresh("h2") == (None, "empty")
        assert ponderer.start(PonderSnapshot("h3", "s3", "", "", "g", time.monotonic())) is False
    finally:
        await ponderer.aclose()

    # Explicit cancel_current() cancels active task cleanly without tripping StopSignal.
    stop2 = StopSignal()
    entered_c = asyncio.Event()
    cancelled_c = asyncio.Event()

    async def _cancellable(_snap: PonderSnapshot) -> dict[str, Any]:
        entered_c.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled_c.set()
            raise
        return {}

    p2 = IdlePonderer(stop_signal=stop2, infer_fn=_cancellable)
    try:
        assert p2.start(PonderSnapshot("hc", "sc", "", "", "g", time.monotonic())) is True
        await entered_c.wait()
        assert p2.cancel_current() is True
        assert p2.cancel_current() is False
        await asyncio.wait_for(cancelled_c.wait(), timeout=0.5)
        assert stop2.is_stopped is False
        assert p2.is_running is False
    finally:
        await p2.aclose()


async def test_ponderer_http_payload_contract_and_secret_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    captured_payloads: list[dict[str, Any]] = []
    secret_key = "sk-super-secret-ponder-token-9999"

    def _handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("Authorization") == f"Bearer {secret_key}"
        body = json.loads(req.content.decode("utf-8"))
        captured_payloads.append(body)
        if body["model"] == "fail-model":
            raise httpx.ConnectError(f"gateway failed with Bearer {secret_key}")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "strategic_note": "Save strong group",
                                    "tactical_hint": "Select S1+S2",
                                    "skill_patch_idea": "",
                                }
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        # 1. Verify default medium effort & max_tokens=1024 on HTTP request.
        ponderer = IdlePonderer(
            stop_signal=StopSignal(),
            endpoint_url="https://mock.local/v1",
            api_key=secret_key,
            model="auto/deepseek-v4.1-flash",
            client=client,
        )
        try:
            assert ponderer.start(
                PonderSnapshot("hash-http", "B1 B2", "step=1", "", "finish task", time.monotonic())
            ) is True
            for _ in range(20):
                if ponderer.calls_succeeded >= 1:
                    break
                await asyncio.sleep(0.01)
            assert ponderer.calls_succeeded == 1
            assert captured_payloads[0]["model"] == "auto/deepseek-v4.1-flash"
            assert captured_payloads[0]["reasoning_effort"] == "medium"
            assert captured_payloads[0]["max_tokens"] == 1600

            note_text, reason = ponderer.consume_fresh("hash-http")
            assert reason == "matched"
            assert note_text is not None and "Select S1+S2" in note_text
        finally:
            await ponderer.aclose()
        # External client must NOT be closed by aclose().
        assert client.is_closed is False

        # 2. Verify error logging redacts API key completely.
        caplog.set_level(logging.WARNING)
        failing = IdlePonderer(
            stop_signal=StopSignal(),
            endpoint_url="https://mock.local/v1",
            api_key=secret_key,
            model="fail-model",
            client=client,
        )
        try:
            assert failing.start(
                PonderSnapshot("hash-err", "scene", "", "err", "goal", time.monotonic())
            ) is True
            for _ in range(20):
                if failing.calls_failed >= 1:
                    break
                await asyncio.sleep(0.01)
            assert failing.calls_failed == 1
            assert failing.last_error is not None
            assert secret_key not in failing.last_error
            assert "[REDACTED]" in failing.last_error
            assert secret_key not in caplog.text
        finally:
            await failing.aclose()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_ponderer_cross_turn_strategy_reuse_multimodal_and_static_fallback() -> None:
    now = [100.0]

    def clock() -> float:
        return now[0]

    stop = StopSignal()
    captured: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "strategic_note": "Keep highest control reserve until clear.",
                                    "tactical_hint": "Click S1 only on hash-1",
                                    "skill_patch_idea": "",
                                }
                            )
                        }
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        ponderer = IdlePonderer(
            stop_signal=stop,
            endpoint_url="https://mock.local/v1",
            api_key="sk-test",
            model="auto/kimi-k3.2-flash",
            client=client,
            clock_fn=clock,
        )
        try:
            snap = PonderSnapshot(
                source_scene_hash="hash-1",
                scene_text="Strip S1..S4",
                goal="Complete round",
                created_at_mono=clock(),
                source_step=4,
                frame_b64="AAAA",
            )
            assert ponderer.start_if_idle(snap) is True
            for _ in range(30):
                if ponderer.calls_succeeded >= 1:
                    break
                await asyncio.sleep(0.01)
            assert ponderer.calls_succeeded == 1
            # Multimodal image attached when frame_b64 is provided
            user_content = captured[0]["messages"][1]["content"]
            assert isinstance(user_content, list)
            assert any(p.get("type") == "image_url" for p in user_content)

            # Turn A (hash changed): tactical dropped, strategic returned
            txt1, r1 = ponderer.consume_or_reuse_strategy("hash-2")
            assert r1 == "hash_mismatch_tactical_dropped"
            assert txt1 is not None and "highest control reserve" in txt1
            assert "Click S1" not in txt1

            # Turn B (10s later, another hash): persistent cross-turn strategy reused!
            now[0] += 10.0
            txt2, r2 = ponderer.consume_or_reuse_strategy("hash-3", strategic_ttl_s=45.0)
            assert r2 == "strategic_active"
            assert txt2 is not None and "[STRATEGIC_SLOW_BRAIN" in txt2
            assert "from_step=4" in txt2

            # Emergency stop clears persistent strategy immediately
            stop.trigger_stop("ctrl_f12")
            assert ponderer.consume_or_reuse_strategy("hash-4") == (None, "empty")
        finally:
            await ponderer.aclose()

    # Verify static_fallback_s wakes cleanly on static non-control screens (e.g. settlement)
    wait_clock = [0.0]

    def _wclock() -> float:
        return wait_clock[0]

    def _stop_wait(sec: float) -> bool:
        wait_clock[0] += sec
        return False

    static_frame = np.full((120, 200, 3), 80, dtype=np.uint8)
    gate = VisualIdleGate()
    out = run_turn_ready_wait(
        gate,
        baseline_bgr=static_frame,
        capture_fn=lambda: (static_frame, (1, (0, 0, 200, 120), (0, 0, 200, 120))),
        stop_wait_fn=_stop_wait,
        geometry_token=(1, (0, 0, 200, 120), (0, 0, 200, 120)),
        spec=TurnReadyWaitSpec(
            watch_controls_appear=True,
            max_wait_s=10.0,
            poll_interval_s=0.2,
            static_fallback_s=1.0,
        ),
        control_probe_fn=lambda _f: frozenset(),
        clock_fn=_wclock,
    )
    assert out.wakeup_reason == "controls_absent_static"
    assert out.idle_elapsed_ms < 2000.0
