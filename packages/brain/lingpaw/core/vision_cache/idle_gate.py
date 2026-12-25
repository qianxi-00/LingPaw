"""Pure in-memory visual idle gating and dual-stage click-delta classification."""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import cv2
import numpy as np
from numpy.typing import NDArray

_LOG = logging.getLogger(__name__)

GeometryToken = tuple[int, tuple[int, int, int, int], tuple[int, int, int, int]]
IdleDecision = Literal["continue", "ui_changed_stable", "max_wait_timeout", "geometry_changed"]
IdleWakeupReason = Literal[
    "controls_ready",
    "controls_absent_static",
    "ui_changed_stable",
    "max_wait_timeout",
    "stopped",
    "geometry_changed",
    "capture_error",
]
ControlProbeFn = Callable[[NDArray[np.uint8]], frozenset[str]]
DeltaClass = Literal[
    "no_click_executed",
    "unchanged",
    "change_only_before_last_click",
    "major_change_after_last_click",
    "local_change_only",
]


def thumb_signature(
    frame_bgr: NDArray[np.uint8], *, cols: int = 64, rows: int = 36
) -> NDArray[np.float32]:
    """Compute a (2, rows, cols) float32 gray+edge signature via a 160x90 Laplacian pass."""
    if cols < 1 or rows < 1:
        raise ValueError("Grid dimensions must be positive")
    if frame_bgr.size == 0 or frame_bgr.dtype != np.uint8:
        raise ValueError("Expected a nonempty uint8 frame")
    if frame_bgr.ndim == 2:
        gray = frame_bgr
    elif frame_bgr.ndim == 3 and frame_bgr.shape[2] in (3, 4):
        gray = np.asarray(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY), dtype=np.uint8)
    else:
        raise ValueError("Expected gray, BGR, or BGRA pixels")
    thumb = cv2.resize(gray, (160, 90), interpolation=cv2.INTER_AREA)
    edges = cv2.convertScaleAbs(cv2.Laplacian(thumb, cv2.CV_16S))
    gray_grid = cv2.resize(thumb, (cols, rows), interpolation=cv2.INTER_AREA)
    edge_grid = cv2.resize(edges, (cols, rows), interpolation=cv2.INTER_AREA)
    return np.stack((gray_grid, edge_grid)).astype(np.float32)


@dataclass(frozen=True, slots=True)
class IdleGateObservation:
    decision: IdleDecision
    changed_non_osc_cells: int
    oscillating_cells_masked: int
    settle_streak: int
    elapsed_ms: float
    frame_motion_cells: int = 0


@dataclass(frozen=True, slots=True)
class IdleWaitOutcome:
    wakeup_reason: IdleWakeupReason
    idle_polls: int
    idle_elapsed_ms: float
    changed_non_osc_cells: int
    oscillating_cells_masked: int
    latest_frame: Any | None
    capture_ms_samples: tuple[float, ...]
    control_signature: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class TurnReadyWaitSpec:
    """Configuration for local zero-LLM turn-ready gating."""

    watch_controls_appear: bool = False
    min_control_count: int = 1
    prev_control_signature: frozenset[str] = frozenset()
    max_wait_s: float = 8.0
    settle_polls: int = 2
    poll_interval_s: float = 0.18
    static_fallback_s: float = 0.0

    def __post_init__(self) -> None:
        if self.min_control_count < 1:
            raise ValueError("min_control_count must be >= 1")
        if self.max_wait_s <= 0.0:
            raise ValueError("max_wait_s must be > 0.0")
        if self.settle_polls < 1:
            raise ValueError("settle_polls must be >= 1")
        if self.poll_interval_s < 0.0:
            raise ValueError("poll_interval_s must be >= 0.0")
        if self.static_fallback_s < 0.0:
            raise ValueError("static_fallback_s must be >= 0.0")


class VisualIdleGate:
    """In-memory state machine with persistent oscillation masking and area-tiered settling."""

    def __init__(
        self,
        *,
        grid_cols: int = 64,
        grid_rows: int = 36,
        history_window: int = 20,
        osc_jump_threshold: float = 8.0,
        osc_min_jumps: int = 3,
        osc_recovery_quiet_polls: int = 10,
        base_diff_threshold: float = 14.0,
        single_cell_gray_threshold: float = 24.0,
        single_cell_edge_threshold: float = 12.0,
        settle_diff_threshold: float = 3.0,
        multi_cell_min_count: int = 3,
        multi_cell_settle_polls: int = 2,
        single_cell_settle_polls: int = 6,
        min_wakeup_interval_ms: float = 500.0,
        max_idle_wait_s: float = 4.5,
    ) -> None:
        if grid_cols < 1 or grid_rows < 1 or history_window < 1:
            raise ValueError("Grid and history dimensions must be positive")
        if osc_min_jumps < 1 or osc_recovery_quiet_polls < 1:
            raise ValueError("Oscillation thresholds must be positive")
        if multi_cell_min_count < 1 or multi_cell_settle_polls < 1 or single_cell_settle_polls < 1:
            raise ValueError("Settle poll thresholds must be positive")
        self._grid_cols = grid_cols
        self._grid_rows = grid_rows
        self._history_window = history_window
        self._osc_jump_threshold = osc_jump_threshold
        self._osc_min_jumps = osc_min_jumps
        self._osc_recovery_quiet_polls = osc_recovery_quiet_polls
        self._base_diff_threshold = base_diff_threshold
        self._single_cell_gray_threshold = single_cell_gray_threshold
        self._single_cell_edge_threshold = single_cell_edge_threshold
        self._settle_diff_threshold = settle_diff_threshold
        self._multi_cell_min_count = multi_cell_min_count
        self._multi_cell_settle_polls = multi_cell_settle_polls
        self._single_cell_settle_polls = single_cell_settle_polls
        self._min_wakeup_interval_ms = min_wakeup_interval_ms
        self._max_idle_wait_s = max_idle_wait_s

        self._geometry_token: GeometryToken | None = None
        self._jump_history: deque[NDArray[np.bool_]] = deque(maxlen=history_window)
        self._osc_mask: NDArray[np.bool_] = np.zeros((grid_rows, grid_cols), dtype=bool)
        self._quiet_counts: NDArray[np.int32] = np.zeros((grid_rows, grid_cols), dtype=np.int32)
        self._base_sig: NDArray[np.float32] | None = None
        self._prev_sig: NDArray[np.float32] | None = None
        self._wait_start_mono = 0.0
        self._polls_in_wait = 0
        self._settle_streak = 0
        self._pending_wakeup = False

    @property
    def oscillating_cell_count(self) -> int:
        return int(np.count_nonzero(self._osc_mask))

    def reset(self) -> None:
        """Clear all active wait and persistent oscillation state."""
        self._geometry_token = None
        self._jump_history.clear()
        self._osc_mask.fill(False)
        self._quiet_counts.fill(0)
        self._base_sig = None
        self._prev_sig = None
        self._wait_start_mono = 0.0
        self._polls_in_wait = 0
        self._settle_streak = 0
        self._pending_wakeup = False

    def begin_wait(
        self,
        baseline_bgr: NDArray[np.uint8],
        *,
        now_mono: float,
        geometry_token: GeometryToken,
    ) -> None:
        """Start a new wait window; retain oscillation state unless window geometry changed."""
        if geometry_token != self._geometry_token:
            self._jump_history.clear()
            self._osc_mask.fill(False)
            self._quiet_counts.fill(0)
            self._geometry_token = geometry_token
        sig = thumb_signature(baseline_bgr, cols=self._grid_cols, rows=self._grid_rows)
        self._base_sig = sig.copy()
        self._prev_sig = sig.copy()
        self._wait_start_mono = now_mono
        self._polls_in_wait = 0
        self._settle_streak = 0
        self._pending_wakeup = False

    def observe(
        self,
        frame_bgr: NDArray[np.uint8],
        *,
        now_mono: float,
        geometry_token: GeometryToken,
    ) -> IdleGateObservation:
        """Evaluate one sampled frame against the active baseline and persistent mask."""
        if self._base_sig is None or self._prev_sig is None:
            raise RuntimeError("begin_wait must be called before observe")
        elapsed_ms = max(0.0, (now_mono - self._wait_start_mono) * 1000.0)
        if geometry_token != self._geometry_token:
            return IdleGateObservation(
                decision="geometry_changed",
                changed_non_osc_cells=0,
                oscillating_cells_masked=self.oscillating_cell_count,
                settle_streak=0,
                elapsed_ms=elapsed_ms,
                frame_motion_cells=0,
            )

        curr_sig = thumb_signature(frame_bgr, cols=self._grid_cols, rows=self._grid_rows)
        is_first_poll = self._polls_in_wait == 0
        step_max = np.maximum(
            np.abs(curr_sig[0] - self._prev_sig[0]),
            np.abs(curr_sig[1] - self._prev_sig[1]),
        )

        if is_first_poll:
            frame_motion_cells = int(
                np.count_nonzero((~self._osc_mask) & (step_max >= self._osc_jump_threshold))
            )
            base_gray = np.abs(curr_sig[0] - self._base_sig[0])
            base_edge = np.abs(curr_sig[1] - self._base_sig[1])
            base_max = np.maximum(base_gray, base_edge)
            non_osc_multi_count = int(
                np.count_nonzero((~self._osc_mask) & (base_max >= self._base_diff_threshold))
            )
            active_pre = (~self._osc_mask) & (
                (base_max >= self._base_diff_threshold)
                | (base_gray >= self._single_cell_gray_threshold)
                | (base_edge >= self._single_cell_edge_threshold)
            )
            k_pre = int(np.count_nonzero(active_pre))
            self._prev_sig = curr_sig
            self._polls_in_wait += 1
            if non_osc_multi_count >= self._multi_cell_min_count:
                return IdleGateObservation(
                    decision="ui_changed_stable",
                    changed_non_osc_cells=non_osc_multi_count,
                    oscillating_cells_masked=self.oscillating_cell_count,
                    settle_streak=0,
                    elapsed_ms=elapsed_ms,
                    frame_motion_cells=frame_motion_cells,
                )
            decision: IdleDecision = (
                "max_wait_timeout" if elapsed_ms >= self._max_idle_wait_s * 1000.0 else "continue"
            )
            return IdleGateObservation(
                decision=decision,
                changed_non_osc_cells=k_pre,
                oscillating_cells_masked=self.oscillating_cell_count,
                settle_streak=0,
                elapsed_ms=elapsed_ms,
                frame_motion_cells=frame_motion_cells,
            )

        # Track frame-to-frame jumps only from the second observation onward.
        jumped = step_max >= self._osc_jump_threshold
        self._jump_history.append(jumped)
        self._quiet_counts[jumped] = 0
        self._quiet_counts[~jumped] += 1

        jump_counts = np.count_nonzero(self._jump_history, axis=0)
        self._osc_mask |= jump_counts >= self._osc_min_jumps

        recovered = self._osc_mask & (self._quiet_counts >= self._osc_recovery_quiet_polls)
        if np.any(recovered):
            self._osc_mask[recovered] = False
            self._base_sig[:, recovered] = curr_sig[:, recovered]
            # Drop stale jumps for recovered cells so they are not re-masked on the next poll.
            for past in self._jump_history:
                past[recovered] = False

        frame_motion_cells = int(
            np.count_nonzero((~self._osc_mask) & (step_max >= self._osc_jump_threshold))
        )

        base_gray = np.abs(curr_sig[0] - self._base_sig[0])
        base_edge = np.abs(curr_sig[1] - self._base_sig[1])
        base_max = np.maximum(base_gray, base_edge)

        stepped = (~self._osc_mask) & (base_max >= self._base_diff_threshold)
        strong_single = (~self._osc_mask) & (
            (base_gray >= self._single_cell_gray_threshold)
            | (base_edge >= self._single_cell_edge_threshold)
        )
        active_stepped = stepped | strong_single
        k = int(np.count_nonzero(active_stepped))

        decision = "continue"
        if k == 0:
            self._settle_streak = 0
            self._pending_wakeup = False
        else:
            region_settled = float(np.max(step_max[active_stepped])) <= self._settle_diff_threshold
            if region_settled:
                self._settle_streak += 1
            else:
                self._settle_streak = 0
                self._pending_wakeup = False
            multi_count = int(np.count_nonzero(stepped))
            needed = (
                self._multi_cell_settle_polls
                if multi_count >= self._multi_cell_min_count
                else self._single_cell_settle_polls
            )
            if self._settle_streak >= needed or self._pending_wakeup:
                if elapsed_ms >= self._min_wakeup_interval_ms:
                    decision = "ui_changed_stable"
                else:
                    self._pending_wakeup = True

        if decision == "continue" and elapsed_ms >= self._max_idle_wait_s * 1000.0:
            decision = "max_wait_timeout"

        self._prev_sig = curr_sig
        self._polls_in_wait += 1
        return IdleGateObservation(
            decision=decision,
            changed_non_osc_cells=k,
            oscillating_cells_masked=self.oscillating_cell_count,
            settle_streak=self._settle_streak,
            elapsed_ms=elapsed_ms,
            frame_motion_cells=frame_motion_cells,
        )


def run_idle_wait(
    gate: VisualIdleGate,
    *,
    baseline_bgr: NDArray[np.uint8],
    capture_fn: Callable[[], tuple[NDArray[np.uint8] | None, GeometryToken | None]],
    stop_wait_fn: Callable[[float], bool],
    geometry_token: GeometryToken,
    clock_fn: Callable[[], float] = time.monotonic,
    poll_interval_s: float = 0.2,
) -> IdleWaitOutcome:
    """Blocking visual idle wait loop (intended to run via asyncio.to_thread)."""
    start_mono = clock_fn()
    gate.begin_wait(baseline_bgr, now_mono=start_mono, geometry_token=geometry_token)
    capture_ms_samples: list[float] = []
    idle_polls = 0
    latest_frame: Any | None = None
    last_changed = 0
    last_masked = gate.oscillating_cell_count

    if stop_wait_fn(0.0):
        return IdleWaitOutcome(
            wakeup_reason="stopped",
            idle_polls=0,
            idle_elapsed_ms=max(0.0, (clock_fn() - start_mono) * 1000.0),
            changed_non_osc_cells=0,
            oscillating_cells_masked=last_masked,
            latest_frame=None,
            capture_ms_samples=(),
        )

    first_pass = True
    while True:
        if not first_pass:
            interval_s = poll_interval_s
            if capture_ms_samples:
                p95_ms = float(np.percentile(capture_ms_samples, 95))
                if p95_ms > 40.0:
                    interval_s = max(poll_interval_s, (p95_ms / 1000.0) * 2.0)
            if stop_wait_fn(interval_s):
                return IdleWaitOutcome(
                    wakeup_reason="stopped",
                    idle_polls=idle_polls,
                    idle_elapsed_ms=max(0.0, (clock_fn() - start_mono) * 1000.0),
                    changed_non_osc_cells=last_changed,
                    oscillating_cells_masked=last_masked,
                    latest_frame=latest_frame,
                    capture_ms_samples=tuple(capture_ms_samples),
                )
        first_pass = False

        t0 = clock_fn()
        frame_bgr, frame_token = capture_fn()
        cap_ms = max(0.0, (clock_fn() - t0) * 1000.0)
        capture_ms_samples.append(cap_ms)

        if frame_bgr is None or frame_token is None:
            return IdleWaitOutcome(
                wakeup_reason="capture_error",
                idle_polls=idle_polls,
                idle_elapsed_ms=max(0.0, (clock_fn() - start_mono) * 1000.0),
                changed_non_osc_cells=last_changed,
                oscillating_cells_masked=last_masked,
                latest_frame=latest_frame,
                capture_ms_samples=tuple(capture_ms_samples),
            )

        latest_frame = frame_bgr
        idle_polls += 1
        obs = gate.observe(frame_bgr, now_mono=clock_fn(), geometry_token=frame_token)
        last_changed = obs.changed_non_osc_cells
        last_masked = obs.oscillating_cells_masked
        if obs.decision != "continue":
            return IdleWaitOutcome(
                wakeup_reason=obs.decision,
                idle_polls=idle_polls,
                idle_elapsed_ms=obs.elapsed_ms,
                changed_non_osc_cells=last_changed,
                oscillating_cells_masked=last_masked,
                latest_frame=latest_frame,
                capture_ms_samples=tuple(capture_ms_samples),
            )


def _probe_controls_safe(
    control_probe_fn: ControlProbeFn,
    frame_bgr: NDArray[np.uint8],
) -> frozenset[str] | None:
    try:
        return frozenset(control_probe_fn(frame_bgr))
    except Exception as exc:
        _LOG.warning("Turn-ready control probe failed (%s: %s)", type(exc).__name__, exc)
        return None


def run_turn_ready_wait(
    gate: VisualIdleGate,
    *,
    baseline_bgr: NDArray[np.uint8],
    capture_fn: Callable[[], tuple[NDArray[np.uint8] | None, GeometryToken | None]],
    stop_wait_fn: Callable[[float], bool],
    geometry_token: GeometryToken,
    spec: TurnReadyWaitSpec | None = None,
    control_probe_fn: ControlProbeFn | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> IdleWaitOutcome:
    """Blocking local Turn-Ready wait loop (zero LLM calls; run via asyncio.to_thread).

    When ``control_probe_fn`` is provided, wakes with ``"controls_ready"`` once interactive
    controls transition from absent -> present (``len >= spec.min_control_count``) or change
    signature relative to ``spec.prev_control_signature`` and remain settled for
    ``spec.settle_polls`` consecutive polls. When ``spec.watch_controls_appear`` is ``False``
    (or no ``control_probe_fn`` is provided), also falls back to ``VisualIdleGate`` settled
    non-oscillating surface changes (``"ui_changed_stable"``).
    """
    active_spec = spec if spec is not None else TurnReadyWaitSpec()
    max_wait_ms = active_spec.max_wait_s * 1000.0
    start_mono = clock_fn()
    gate.begin_wait(baseline_bgr, now_mono=start_mono, geometry_token=geometry_token)

    capture_ms_samples: list[float] = []
    idle_polls = 0
    latest_frame: Any | None = None
    last_changed = 0
    last_masked = gate.oscillating_cell_count
    last_control_sig: frozenset[str] = active_spec.prev_control_signature

    saw_controls_absent = len(active_spec.prev_control_signature) < active_spec.min_control_count
    controls_confirmed_absent = False
    candidate_sig: frozenset[str] | None = None
    control_settle_streak = 0
    controls_only_mode = active_spec.watch_controls_appear and control_probe_fn is not None
    last_motion_mono = start_mono

    if stop_wait_fn(0.0):
        return IdleWaitOutcome(
            wakeup_reason="stopped",
            idle_polls=0,
            idle_elapsed_ms=max(0.0, (clock_fn() - start_mono) * 1000.0),
            changed_non_osc_cells=0,
            oscillating_cells_masked=last_masked,
            latest_frame=None,
            capture_ms_samples=(),
            control_signature=last_control_sig,
        )

    first_pass = True
    while True:
        if not first_pass:
            elapsed_s = max(0.0, clock_fn() - start_mono)
            remaining_s = active_spec.max_wait_s - elapsed_s
            if remaining_s <= 0.0:
                return IdleWaitOutcome(
                    wakeup_reason="max_wait_timeout",
                    idle_polls=idle_polls,
                    idle_elapsed_ms=elapsed_s * 1000.0,
                    changed_non_osc_cells=last_changed,
                    oscillating_cells_masked=last_masked,
                    latest_frame=latest_frame,
                    capture_ms_samples=tuple(capture_ms_samples),
                    control_signature=last_control_sig,
                )

            interval_s = active_spec.poll_interval_s
            if capture_ms_samples:
                p95_ms = float(np.percentile(capture_ms_samples, 95))
                if p95_ms > 40.0:
                    interval_s = max(interval_s, (p95_ms / 1000.0) * 2.0)
            sleep_s = min(interval_s, remaining_s)
            if stop_wait_fn(sleep_s):
                return IdleWaitOutcome(
                    wakeup_reason="stopped",
                    idle_polls=idle_polls,
                    idle_elapsed_ms=max(0.0, (clock_fn() - start_mono) * 1000.0),
                    changed_non_osc_cells=last_changed,
                    oscillating_cells_masked=last_masked,
                    latest_frame=latest_frame,
                    capture_ms_samples=tuple(capture_ms_samples),
                    control_signature=last_control_sig,
                )
        first_pass = False

        t0 = clock_fn()
        frame_bgr, frame_token = capture_fn()
        cap_ms = max(0.0, (clock_fn() - t0) * 1000.0)
        capture_ms_samples.append(cap_ms)

        if frame_bgr is None or frame_token is None:
            return IdleWaitOutcome(
                wakeup_reason="capture_error",
                idle_polls=idle_polls,
                idle_elapsed_ms=max(0.0, (clock_fn() - start_mono) * 1000.0),
                changed_non_osc_cells=last_changed,
                oscillating_cells_masked=last_masked,
                latest_frame=latest_frame,
                capture_ms_samples=tuple(capture_ms_samples),
                control_signature=last_control_sig,
            )

        latest_frame = frame_bgr
        idle_polls += 1
        now_mono = clock_fn()
        elapsed_ms = max(0.0, (now_mono - start_mono) * 1000.0)

        obs = gate.observe(frame_bgr, now_mono=now_mono, geometry_token=frame_token)
        last_changed = obs.changed_non_osc_cells
        last_masked = obs.oscillating_cells_masked
        if obs.frame_motion_cells > 0:
            last_motion_mono = now_mono

        if obs.decision == "geometry_changed":
            return IdleWaitOutcome(
                wakeup_reason="geometry_changed",
                idle_polls=idle_polls,
                idle_elapsed_ms=elapsed_ms,
                changed_non_osc_cells=last_changed,
                oscillating_cells_masked=last_masked,
                latest_frame=latest_frame,
                capture_ms_samples=tuple(capture_ms_samples),
                control_signature=last_control_sig,
            )

        if control_probe_fn is not None:
            curr_sig = _probe_controls_safe(control_probe_fn, frame_bgr)
            if curr_sig is None:
                controls_confirmed_absent = False
                candidate_sig = None
                control_settle_streak = 0
            else:
                last_control_sig = curr_sig
                controls_confirmed_absent = len(curr_sig) < active_spec.min_control_count
                if controls_confirmed_absent:
                    saw_controls_absent = True
                    candidate_sig = None
                    control_settle_streak = 0
                else:
                    transitioned = saw_controls_absent or (
                        curr_sig != active_spec.prev_control_signature
                    )
                    if transitioned:
                        if curr_sig == candidate_sig:
                            control_settle_streak += 1
                        else:
                            candidate_sig = curr_sig
                            control_settle_streak = 1
                        if control_settle_streak >= active_spec.settle_polls:
                            return IdleWaitOutcome(
                                wakeup_reason="controls_ready",
                                idle_polls=idle_polls,
                                idle_elapsed_ms=elapsed_ms,
                                changed_non_osc_cells=last_changed,
                                oscillating_cells_masked=last_masked,
                                latest_frame=latest_frame,
                                capture_ms_samples=tuple(capture_ms_samples),
                                control_signature=curr_sig,
                            )
                    else:
                        candidate_sig = None
                        control_settle_streak = 0
                if control_settle_streak > 0:
                    last_motion_mono = now_mono

        if (
            controls_only_mode
            and active_spec.static_fallback_s > 0.0
            and control_settle_streak == 0
            and controls_confirmed_absent
            and (now_mono - last_motion_mono) >= active_spec.static_fallback_s
        ):
            return IdleWaitOutcome(
                wakeup_reason="controls_absent_static",
                idle_polls=idle_polls,
                idle_elapsed_ms=elapsed_ms,
                changed_non_osc_cells=last_changed,
                oscillating_cells_masked=last_masked,
                latest_frame=latest_frame,
                capture_ms_samples=tuple(capture_ms_samples),
                control_signature=last_control_sig,
            )

        if (
            not controls_only_mode
            and control_settle_streak == 0
            and obs.decision == "ui_changed_stable"
        ):
            return IdleWaitOutcome(
                wakeup_reason="ui_changed_stable",
                idle_polls=idle_polls,
                idle_elapsed_ms=elapsed_ms,
                changed_non_osc_cells=last_changed,
                oscillating_cells_masked=last_masked,
                latest_frame=latest_frame,
                capture_ms_samples=tuple(capture_ms_samples),
                control_signature=last_control_sig,
            )

        if elapsed_ms >= max_wait_ms:
            return IdleWaitOutcome(
                wakeup_reason="max_wait_timeout",
                idle_polls=idle_polls,
                idle_elapsed_ms=elapsed_ms,
                changed_non_osc_cells=last_changed,
                oscillating_cells_masked=last_masked,
                latest_frame=latest_frame,
                capture_ms_samples=tuple(capture_ms_samples),
                control_signature=last_control_sig,
            )


def _mask_3x3_norm(mask: NDArray[np.bool_], norm_xy: tuple[int, int] | None) -> None:
    if norm_xy is None:
        return
    rows, cols = mask.shape
    cx = max(0, min(cols - 1, round(max(0, min(1000, norm_xy[0])) * (cols - 1) / 1000)))
    cy = max(0, min(rows - 1, round(max(0, min(1000, norm_xy[1])) * (rows - 1) / 1000)))
    r0, r1 = max(0, cy - 1), min(rows, cy + 2)
    c0, c1 = max(0, cx - 1), min(cols, cx + 2)
    mask[r0:r1, c0:c1] = False


def _local_roi_mae(
    before_bgr: NDArray[np.uint8] | None,
    after_bgr: NDArray[np.uint8] | None,
    norm_xy: tuple[int, int] | None,
    *,
    half_size_px: int = 24,
) -> float | None:
    if before_bgr is None or after_bgr is None or norm_xy is None:
        return None
    if before_bgr.shape != after_bgr.shape or before_bgr.size == 0:
        return None
    height, width = before_bgr.shape[:2]
    cx = max(0, min(width - 1, round(max(0, min(1000, norm_xy[0])) * (width - 1) / 1000)))
    cy = max(0, min(height - 1, round(max(0, min(1000, norm_xy[1])) * (height - 1) / 1000)))
    x1 = max(0, cx - half_size_px)
    y1 = max(0, cy - half_size_px)
    x2 = min(width, cx + half_size_px + 1)
    y2 = min(height, cy + half_size_px + 1)
    if x2 <= x1 or y2 <= y1:
        return None
    diff = np.abs(
        before_bgr[y1:y2, x1:x2].astype(np.float32) - after_bgr[y1:y2, x1:x2].astype(np.float32)
    )
    return float(np.mean(diff))


@dataclass(frozen=True, slots=True)
class DualStageDeltaResult:
    delta_class: DeltaClass
    batch_changed_cells: int
    final_click_changed_cells: int
    last_click_roi_mae: float | None
    has_batch_change: bool
    has_major_final_change: bool

    @property
    def recovery_needed(self) -> bool:
        return self.delta_class in ("unchanged", "change_only_before_last_click")


def compute_dual_stage_delta(
    *,
    step_baseline_bgr: NDArray[np.uint8],
    pre_last_click_bgr: NDArray[np.uint8] | None,
    post_batch_bgr: NDArray[np.uint8],
    click_count: int,
    last_click_norm: tuple[int, int] | None = None,
    prev_click_norm: tuple[int, int] | None = None,
    cursor_before_batch_norm: tuple[int, int] | None = None,
    cols: int = 64,
    rows: int = 36,
    cell_diff_threshold: float = 14.0,
    major_change_min_cells: int = 3,
    roi_mae_threshold: float = 6.0,
    roi_half_size_px: int = 24,
) -> DualStageDeltaResult:
    """Classify a click batch into one of five mutually exclusive visual delta categories."""
    if click_count <= 0:
        return DualStageDeltaResult(
            delta_class="no_click_executed",
            batch_changed_cells=0,
            final_click_changed_cells=0,
            last_click_roi_mae=None,
            has_batch_change=False,
            has_major_final_change=False,
        )

    base_sig = thumb_signature(step_baseline_bgr, cols=cols, rows=rows)
    post_sig = thumb_signature(post_batch_bgr, cols=cols, rows=rows)
    pre_sig = (
        thumb_signature(pre_last_click_bgr, cols=cols, rows=rows)
        if pre_last_click_bgr is not None
        else base_sig
    )

    batch_mask = np.ones((rows, cols), dtype=bool)
    _mask_3x3_norm(batch_mask, cursor_before_batch_norm)

    batch_diff = np.maximum(
        np.abs(post_sig[0] - base_sig[0]),
        np.abs(post_sig[1] - base_sig[1]),
    )
    batch_changed_cells = int(np.count_nonzero(batch_mask & (batch_diff >= cell_diff_threshold)))
    has_batch_change = batch_changed_cells >= major_change_min_cells

    final_mask = np.ones((rows, cols), dtype=bool)
    _mask_3x3_norm(final_mask, cursor_before_batch_norm)
    _mask_3x3_norm(final_mask, prev_click_norm)
    _mask_3x3_norm(final_mask, last_click_norm)

    final_diff = np.maximum(
        np.abs(post_sig[0] - pre_sig[0]),
        np.abs(post_sig[1] - pre_sig[1]),
    )
    final_click_changed_cells = int(
        np.count_nonzero(final_mask & (final_diff >= cell_diff_threshold))
    )
    has_major_final_change = final_click_changed_cells >= major_change_min_cells

    roi_ref = pre_last_click_bgr if pre_last_click_bgr is not None else step_baseline_bgr
    last_click_roi_mae = _local_roi_mae(
        roi_ref,
        post_batch_bgr,
        last_click_norm,
        half_size_px=roi_half_size_px,
    )
    roi_changed = last_click_roi_mae is not None and last_click_roi_mae >= roi_mae_threshold

    prior_changed_cells = 0
    if click_count >= 2 and pre_last_click_bgr is not None:
        prior_diff = np.maximum(
            np.abs(pre_sig[0] - base_sig[0]),
            np.abs(pre_sig[1] - base_sig[1]),
        )
        prior_changed_cells = int(
            np.count_nonzero(batch_mask & (prior_diff >= cell_diff_threshold))
        )

    if batch_changed_cells == 0 and final_click_changed_cells == 0 and not roi_changed:
        delta_class: DeltaClass = "unchanged"
    elif has_major_final_change:
        delta_class = "major_change_after_last_click"
    elif (
        has_batch_change
        and final_click_changed_cells <= 2
        and not roi_changed
        and prior_changed_cells >= major_change_min_cells
    ):
        delta_class = "change_only_before_last_click"
    else:
        delta_class = "local_change_only"

    return DualStageDeltaResult(
        delta_class=delta_class,
        batch_changed_cells=batch_changed_cells,
        final_click_changed_cells=final_click_changed_cells,
        last_click_roi_mae=last_click_roi_mae,
        has_batch_change=has_batch_change,
        has_major_final_change=has_major_final_change,
    )


__all__ = [
    "ControlProbeFn",
    "DeltaClass",
    "DualStageDeltaResult",
    "GeometryToken",
    "IdleDecision",
    "IdleGateObservation",
    "IdleWaitOutcome",
    "IdleWakeupReason",
    "TurnReadyWaitSpec",
    "VisualIdleGate",
    "compute_dual_stage_delta",
    "run_idle_wait",
    "run_turn_ready_wait",
    "thumb_signature",
]
