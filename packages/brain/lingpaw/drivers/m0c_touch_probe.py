"""M0-C controlled non-game surface touch & emergency-stop probe harness.

Mounts the full M0-B safety stack (``StopSignal``, ``NativeInputGuard``,
``SingleMatchGrantManager``, ``IdempotentTouchGuard``, ``SingleConsumerActionExecutor``)
over ``MuMuIpcDriver`` and executes the 5 M0-C empirical experiments strictly on a
verified non-game Android surface with ``pointer_location`` enabled during testing
and unconditionally restored to ``0`` in ``finally``.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import cv2
import numpy as np
from numpy.typing import NDArray

from lingpaw.config import REPO_ROOT, LingPawSettings, get_settings
from lingpaw.drivers.mumu_ipc import MuMuIpcDriver
from lingpaw.drivers.mumu_probe import (
    compute_timing_stats,
    discover_adb_path,
    discover_mumu_ipc_dll,
)
from lingpaw.logging_redaction import configure_logging
from lingpaw.safety.action_executor import SingleConsumerActionExecutor
from lingpaw.safety.models import (
    ActionEnvelope,
    ActionKind,
    EmulatorDriver,
    MatchPhase,
    PerceptionProvider,
    SemanticAction,
    SingleMatchGrantManager,
    StateSnapshot,
    TargetSignature,
    VerifyStatus,
)
from lingpaw.safety.native_input_guard import NativeInputGuard
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import IdempotentTouchGuard

logger = logging.getLogger(__name__)

# Hard foreground safety policy (fail-closed: refuse game/store/payment/unknown surfaces).
FORBIDDEN_FOREGROUND_PACKAGES: Final[frozenset[str]] = frozenset(
    {
        "com.tencent.jkchess",
        "com.mumu.store",
        "com.android.vending",
        "com.tencent.mm",
        "com.eg.android.AlipayGphone",
        "com.tencent.mobileqq",
        "com.android.packageinstaller",
    }
)

FORBIDDEN_PACKAGE_KEYWORDS: Final[tuple[str, ...]] = (
    "chess",
    "game",
    "store",
    "shop",
    "pay",
    "billing",
    "wallet",
    "bank",
    "market",
    "vending",
    "tencent",
    "mihoyo",
    "riot",
)

SAFE_FOREGROUND_PREFIXES: Final[tuple[str, ...]] = (
    "app.lawnchair",
    "com.android.launcher",
    "com.android.launcher3",
    "com.android.settings",
    "com.android.htmlviewer",
    "com.android.chromium",
    "com.android.systemui",
    "com.google.android.apps.nexuslauncher",
    "com.android.deskclock",
)

_FOREGROUND_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"topResumedActivity=ActivityRecord\{[^}]*\s+u\d+\s+([A-Za-z0-9_.]+)/"),
    re.compile(r"mResumedActivity:\s*ActivityRecord\{[^}]*\s+u\d+\s+([A-Za-z0-9_.]+)/"),
    re.compile(r"ResumedActivity:\s*ActivityRecord\{[^}]*\s+u\d+\s+([A-Za-z0-9_.]+)/"),
    re.compile(r"mCurrentFocus=Window\{[^}]*\s+u\d+\s+([A-Za-z0-9_.]+)/"),
    re.compile(r"mFocusedApp=ActivityRecord\{[^}]*\s+u\d+\s+([A-Za-z0-9_.]+)/"),
)


class UnsafeForegroundError(RuntimeError):
    """Raised when Android foreground is a game, store, payment, or non-allowlisted app."""


def parse_foreground_package(dumpsys_output: str) -> str | None:
    """Extract the top resumed Android package name from ``dumpsys`` output."""
    for pattern in _FOREGROUND_PATTERNS:
        match = pattern.search(dumpsys_output)
        if match:
            return match.group(1)
    return None


def is_safe_foreground_package(package: str | None) -> tuple[bool, str]:
    """Evaluate whether an Android foreground package is safe for M0-C touch probes."""
    if package is None or not package.strip():
        return False, "unknown_foreground_package"

    pkg = package.strip()
    pkg_lower = pkg.lower()

    if pkg in FORBIDDEN_FOREGROUND_PACKAGES or pkg_lower in {
        p.lower() for p in FORBIDDEN_FOREGROUND_PACKAGES
    }:
        return False, f"forbidden_package:{pkg}"

    for kw in FORBIDDEN_PACKAGE_KEYWORDS:
        if kw in pkg_lower:
            return False, f"forbidden_keyword:{kw}:{pkg}"

    for prefix in SAFE_FOREGROUND_PREFIXES:
        if pkg_lower == prefix or pkg_lower.startswith(f"{prefix}."):
            return True, f"allowlisted:{prefix}"

    return False, f"not_in_safe_allowlist:{pkg}"


def assert_safe_foreground(package: str | None) -> str:
    """Assert that ``package`` is a verified safe non-game surface, else raise."""
    safe, reason = is_safe_foreground_package(package)
    if not safe:
        raise UnsafeForegroundError(
            f"HARD FOREGROUND SAFETY GUARD blocked touch execution ({reason}). "
            "Switch MuMu away from games/stores (or pass --prepare-safe-surface) before running."
        )
    assert package is not None
    return package.strip()


def _run_adb(
    adb_path: Path,
    adb_addr: str,
    args: list[str],
    *,
    timeout_s: float = 10.0,
) -> subprocess.CompletedProcess[str]:
    cmd = [str(adb_path), "-s", adb_addr, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout_s)
    if proc.returncode != 0:
        subprocess.run(
            [str(adb_path), "connect", adb_addr],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout_s)
    return proc


def query_foreground_package(adb_path: Path, adb_addr: str) -> str | None:
    """Query the currently top resumed Android package via read-only ``dumpsys``."""
    for dumpsys_args in (
        ["shell", "dumpsys", "activity", "activities"],
        ["shell", "dumpsys", "window"],
    ):
        proc = _run_adb(adb_path, adb_addr, dumpsys_args)
        if proc.returncode == 0 and proc.stdout:
            pkg = parse_foreground_package(proc.stdout)
            if pkg:
                return pkg
    return None


def prepare_safe_surface(
    adb_path: Path,
    adb_addr: str,
    *,
    timeout_s: float = 5.0,
) -> str:
    """Switch Android to HOME without ``adb shell input`` and verify safe foreground."""
    proc = _run_adb(
        adb_path,
        adb_addr,
        [
            "shell",
            "am",
            "start",
            "-a",
            "android.intent.action.MAIN",
            "-c",
            "android.intent.category.HOME",
        ],
    )
    if proc.returncode != 0:
        raise UnsafeForegroundError(
            f"Failed to switch MuMu to HOME via am start (rc={proc.returncode}): "
            f"{proc.stderr.strip()}"
        )

    deadline = time.monotonic() + timeout_s
    last_pkg: str | None = None
    while time.monotonic() < deadline:
        last_pkg = query_foreground_package(adb_path, adb_addr)
        safe, _ = is_safe_foreground_package(last_pkg)
        if safe and last_pkg is not None:
            time.sleep(0.4)  # Let launcher transition animation settle.
            return last_pkg
        time.sleep(0.25)

    return assert_safe_foreground(last_pkg)


def set_pointer_location(adb_path: Path, adb_addr: str, enabled: bool) -> None:
    """Toggle Android built-in ``pointer_location`` overlay."""
    val = "1" if enabled else "0"
    proc = _run_adb(
        adb_path, adb_addr, ["shell", "settings", "put", "system", "pointer_location", val]
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Failed to set pointer_location={val} (rc={proc.returncode}): {proc.stderr.strip()}"
        )


def get_pointer_location(adb_path: Path, adb_addr: str) -> str:
    """Read current Android ``pointer_location`` setting value."""
    proc = _run_adb(adb_path, adb_addr, ["shell", "settings", "get", "system", "pointer_location"])
    if proc.returncode != 0:
        return f"error(rc={proc.returncode})"
    return proc.stdout.strip()


@dataclass(frozen=True)
class RecordedTouchCall:
    """Timestamped record of a real MuMu IPC touch call."""

    op: str
    contact: int
    x: int | None
    y: int | None
    rc: int
    started_at: float
    finished_at: float


class InstrumentedDriver(EmulatorDriver):
    """Thin pass-through wrapper around ``MuMuIpcDriver`` for exact M0-C instrumentation."""

    def __init__(self, inner: MuMuIpcDriver) -> None:
        self.inner = inner
        self._lock = threading.Lock()
        self._events: list[RecordedTouchCall] = []
        self._down_count: int = 0
        self._on_after_down: Callable[[int, int, int, int], None] | None = None
        self._down_reached_event = threading.Event()
        self._down_target_count: int = 0

    def set_after_down_hook(
        self,
        hook: Callable[[int, int, int, int], None] | None,
    ) -> None:
        with self._lock:
            self._on_after_down = hook

    def reset_events(self, *, wait_for_down_count: int = 0) -> None:
        with self._lock:
            self._events.clear()
            self._down_count = 0
            self._down_target_count = wait_for_down_count
            self._down_reached_event.clear()

    def wait_until_down_count(self, timeout_s: float = 3.0) -> bool:
        return self._down_reached_event.wait(timeout=timeout_s)

    @property
    def events(self) -> list[RecordedTouchCall]:
        with self._lock:
            return list(self._events)

    def raw_touch_down(self, contact: int, x: int, y: int) -> int:
        t0 = time.monotonic()
        rc = self.inner.raw_touch_down(contact, x, y)
        t1 = time.monotonic()
        with self._lock:
            self._down_count += 1
            call_idx = self._down_count
            self._events.append(RecordedTouchCall("touch_down", contact, x, y, rc, t0, t1))
            if self._down_target_count > 0 and self._down_count >= self._down_target_count:
                self._down_reached_event.set()
            hook = self._on_after_down
        if hook is not None and rc == 0:
            hook(call_idx, contact, x, y)
        return rc

    def raw_touch_up(self, contact: int) -> int:
        t0 = time.monotonic()
        rc = self.inner.raw_touch_up(contact)
        t1 = time.monotonic()
        with self._lock:
            self._events.append(RecordedTouchCall("touch_up", contact, None, None, rc, t0, t1))
        return rc


class _StaticSafePerception(PerceptionProvider):
    """Perception provider supplying fresh safe-surface snapshots for M0-C executor checks."""

    def __init__(self, target: TargetSignature) -> None:
        self._target = target
        self._frame_id = 0

    def _make_snapshot(self) -> StateSnapshot:
        self._frame_id += 1
        return StateSnapshot(
            frame_id=self._frame_id,
            state_revision=self._frame_id,
            phase=MatchPhase.AUTHORIZED,
            captured_at_monotonic=time.monotonic(),
            target_signatures={self._target.label: self._target},
        )

    def get_latest_snapshot(self) -> StateSnapshot:
        return self._make_snapshot()

    def capture_fresh_snapshot(self) -> StateSnapshot:
        return self._make_snapshot()


@dataclass(frozen=True)
class SafeSurfaceGeometry:
    """Quiet empty-background coordinates chosen from a live reference frame."""

    width: int
    height: int
    tap_points: list[tuple[int, int]]
    drag_start: tuple[int, int]
    drag_end: tuple[int, int]
    post_drag_tap: tuple[int, int]


def select_safe_surface_geometry(frame_bgr: NDArray[np.uint8]) -> SafeSurfaceGeometry:
    """Pick low-texture empty-wallpaper coordinates away from launcher icons and edges."""
    h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    grad_x = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    grad_y = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    grad_mag = cv2.magnitude(grad_x, grad_y)

    def pick_quiet_point(x_lo: float, x_hi: float, y_lo: float, y_hi: float) -> tuple[int, int]:
        x0, x1 = max(120, int(w * x_lo)), min(w - 120, int(w * x_hi))
        y0, y1 = max(120, int(h * y_lo)), min(h - 160, int(h * y_hi))
        best_pt = ((x0 + x1) // 2, (y0 + y1) // 2)
        best_score = float("inf")
        half = 36
        for cy in range(y0, max(y0 + 1, y1), 24):
            for cx in range(x0, max(x0 + 1, x1), 24):
                patch = grad_mag[
                    max(0, cy - half) : min(h, cy + half),
                    max(0, cx - half) : min(w, cx + half),
                ]
                score = float(np.mean(patch)) if patch.size else float("inf")
                if score < best_score:
                    best_score = score
                    best_pt = (cx, cy)
        return best_pt

    # Three asymmetric icon-free wallpaper zones (left-lower, center-lower, far-right-upper)
    # to avoid launcher widgets/icons while still proving X/Y orientation cleanly.
    tap_1 = pick_quiet_point(0.16, 0.34, 0.54, 0.76)
    tap_2 = pick_quiet_point(0.44, 0.58, 0.62, 0.78)
    tap_3 = pick_quiet_point(0.84, 0.94, 0.30, 0.46)

    # Pick the quietest horizontal band across x in [20%..62%] in the icon-free lower-mid band.
    dx0, dx1 = int(w * 0.20), int(w * 0.62)
    best_drag_y = int(h * 0.64)
    best_band_score = float("inf")
    for cy in range(max(140, int(h * 0.54)), min(h - 180, int(h * 0.78)), 24):
        strip = grad_mag[max(0, cy - 28) : min(h, cy + 28), dx0:dx1]
        score = float(np.mean(strip)) if strip.size else float("inf")
        if score < best_band_score:
            best_band_score = score
            best_drag_y = cy

    # Pick a post-drag rapid tap point in the far-right upper icon-free zone away from drag end.
    post_tap = pick_quiet_point(0.84, 0.94, 0.30, 0.46)

    return SafeSurfaceGeometry(
        width=w,
        height=h,
        tap_points=[tap_1, tap_2, tap_3],
        drag_start=(dx0, best_drag_y),
        drag_end=(dx1, best_drag_y),
        post_drag_tap=post_tap,
    )


@dataclass(frozen=True)
class CrosshairDetection:
    """Detected Android ``pointer_location`` crosshair coordinates & line confidence."""

    detected_x: int
    detected_y: int
    col_coverage: float
    row_coverage: float
    top_bar_diff_mean: float
    detected: bool


def detect_pointer_crosshair(
    before_bgr: NDArray[np.uint8],
    during_bgr: NDArray[np.uint8],
    *,
    top_bar_height: int = 65,
    pixel_diff_threshold: int = 15,
    min_line_coverage: float = 0.25,
) -> CrosshairDetection:
    """Detect the full-screen ``pointer_location`` crosshair line intersection."""
    diff_full = np.abs(during_bgr.astype(np.int16) - before_bgr.astype(np.int16))
    top_bar_diff_mean = round(float(np.mean(diff_full[: min(55, diff_full.shape[0])])), 4)

    body_diff = diff_full[top_bar_height:].max(axis=2)
    changed_mask = body_diff >= pixel_diff_threshold

    col_coverage_arr = changed_mask.mean(axis=0)
    row_coverage_arr = changed_mask.mean(axis=1)

    best_x = int(np.argmax(col_coverage_arr))
    best_y_rel = int(np.argmax(row_coverage_arr))
    col_cov = round(float(col_coverage_arr[best_x]), 4)
    row_cov = round(float(row_coverage_arr[best_y_rel]), 4)
    detected_y = top_bar_height + best_y_rel

    return CrosshairDetection(
        detected_x=best_x,
        detected_y=detected_y,
        col_coverage=col_cov,
        row_coverage=row_cov,
        top_bar_diff_mean=top_bar_diff_mean,
        detected=(col_cov >= min_line_coverage and row_cov >= min_line_coverage),
    )


def check_crosshair_cleared(
    before_bgr: NDArray[np.uint8],
    after_bgr: NDArray[np.uint8],
    detected_x: int,
    detected_y: int,
    *,
    top_bar_height: int = 65,
    pixel_diff_threshold: int = 15,
    exclude_row_x_span: tuple[int, int] | None = None,
) -> tuple[bool, float, float]:
    """Verify the full-screen crosshair lines disappeared after ``touch_up``.

    When ``exclude_row_x_span=(x0, x1)`` is given (e.g. for a horizontal drag where Android
    ``pointer_location`` intentionally keeps the drawn drag trail between ``x0`` and ``x1``),
    row clearance is evaluated strictly outside the trail span.
    """
    diff_body = np.abs(
        after_bgr[top_bar_height:].astype(np.int16) - before_bgr[top_bar_height:].astype(np.int16)
    ).max(axis=2)
    changed = diff_body >= pixel_diff_threshold

    h_body, w = changed.shape
    cx = min(max(detected_x, 0), w - 1)
    cy = min(max(detected_y - top_bar_height, 0), h_body - 1)
    residual_col_cov = round(float(changed[:, cx].mean()), 4)
    if exclude_row_x_span is not None:
        x0, x1 = exclude_row_x_span
        lo = max(0, min(x0, x1) - 12)
        hi = min(w, max(x0, x1) + 12)
        row_mask = np.ones(w, dtype=bool)
        row_mask[lo:hi] = False
        row_slice = changed[cy, row_mask]
        residual_row_cov = round(float(row_slice.mean()), 4) if row_slice.size else 0.0
    else:
        residual_row_cov = round(float(changed[cy, :].mean()), 4)
    cleared = residual_col_cov < 0.20 and residual_row_cov < 0.20
    return cleared, residual_col_cov, residual_row_cov


def _save_debug_png(out_dir: Path, name: str, frame_bgr: NDArray[np.uint8]) -> str:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / name
    ok, encoded = cv2.imencode(".png", frame_bgr)
    if ok:
        path.write_bytes(encoded.tobytes())
    return str(path.name)


def _make_envelope(
    *,
    action_id: str,
    action: SemanticAction,
    session: int,
    grant_id: str,
    target: TargetSignature,
    ttl_s: float = 15.0,
) -> ActionEnvelope:
    return ActionEnvelope(
        action_id=action_id,
        action=action,
        expected_session=session,
        frame_id=1,
        state_revision=1,
        expected_phase=MatchPhase.AUTHORIZED,
        expires_at_monotonic=time.monotonic() + ttl_s,
        target_identity=target,
        grant_id=grant_id,
    )


def run_m0c_probe(
    settings: LingPawSettings,
    *,
    prepare_surface: bool = False,
    out_path: Path,
    save_frames: bool = True,
) -> dict[str, Any]:
    """Execute all 5 M0-C empirical experiments with full M0-B safety stack mounted."""
    adb_path = discover_adb_path(settings)
    dll_path = discover_mumu_ipc_dll(settings)
    adb_addr = settings.mumu_adb_addr

    if prepare_surface:
        foreground_pkg = prepare_safe_surface(adb_path, adb_addr)
    else:
        foreground_pkg = assert_safe_foreground(query_foreground_package(adb_path, adb_addr))

    logger.info("M0-C foreground safety guard PASSED: %s", foreground_pkg)

    stop_signal = StopSignal()
    grant_manager = SingleMatchGrantManager()
    input_guard = NativeInputGuard(stop_signal, mouse_threshold_px=6.0)
    target_sig = TargetSignature(label="m0c_safe_surface")
    perception = _StaticSafePerception(target_sig)

    driver = MuMuIpcDriver(
        dll_path=dll_path,
        install_dir=settings.mumu_install_dir,
        instance_index=settings.mumu_instance_index,
        post_drag_cooldown_s=0.0,
    )
    inst_driver = InstrumentedDriver(driver)
    touch_guard = IdempotentTouchGuard(inst_driver)
    executor = SingleConsumerActionExecutor(
        touch_guard=touch_guard,
        stop_signal=stop_signal,
        grant_manager=grant_manager,
        perception=perception,
        tap_hold_s=0.09,
    )

    out_dir = out_path.parent
    pointer_location_enabled = False
    pointer_location_after_restore = "unknown"

    try:
        set_pointer_location(adb_path, adb_addr, True)
        pointer_location_enabled = True
        time.sleep(0.3)

        driver.connect()
        input_guard.start()
        executor.start()

        ref_bgr, width, height = driver.capture_bgr()
        geom = select_safe_surface_geometry(ref_bgr)
        if save_frames:
            _save_debug_png(out_dir, "m0c_ref_surface.png", ref_bgr)

        # ------------------------------------------------------------------
        # Experiment (a): Unpressed touch_up contract probe
        # ------------------------------------------------------------------
        assert_safe_foreground(query_foreground_package(adb_path, adb_addr))
        t0 = time.perf_counter()
        unpressed_rc = driver.raw_touch_up(1)
        unpressed_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        exp_a: dict[str, Any] = {
            "contact": 1,
            "dll_return_code": unpressed_rc,
            "latency_ms": unpressed_ms,
            "is_zero_idempotent": unpressed_rc == 0,
            "contract_note": (
                "nemu_input_event_finger_touch_up returns 0 on unpressed contact (safe/idempotent)"
                if unpressed_rc == 0
                else (
                    f"nemu_input_event_finger_touch_up returns non-zero ({unpressed_rc}) on "
                    "unpressed contact; IdempotentTouchGuard active_contacts tracking prevents "
                    "spurious touch_up calls"
                )
            ),
        }

        # ------------------------------------------------------------------
        # Experiment (b): Coordinate & Tap verification (3 asymmetric points)
        # ------------------------------------------------------------------
        assert_safe_foreground(query_foreground_package(adb_path, adb_addr))
        session = stop_signal.reset_for_new_session()
        grant = grant_manager.issue_grant("m0c_exp_b_taps")

        tap_results: list[dict[str, Any]] = []
        for idx, (tx, ty) in enumerate(geom.tap_points, start=1):
            assert_safe_foreground(query_foreground_package(adb_path, adb_addr))
            before_bgr, _, _ = driver.capture_bgr()
            captured_during: list[NDArray[np.uint8]] = []

            def _capture_on_tap(
                _call_idx: int,
                _contact: int,
                _x: int,
                _y: int,
                bucket: list[NDArray[np.uint8]] = captured_during,
            ) -> None:
                time.sleep(0.05)
                frame, _, _ = driver.capture_bgr()
                bucket.append(frame)

            inst_driver.reset_events()
            inst_driver.set_after_down_hook(_capture_on_tap)
            input_guard.arm()
            env = _make_envelope(
                action_id=f"m0c_tap_{idx}",
                action=SemanticAction(kind=ActionKind.TAP, name=f"safe_tap_{idx}", x=tx, y=ty),
                session=session,
                grant_id=grant.grant_id,
                target=target_sig,
            )
            rec = executor.submit(env).result(timeout=5.0)
            input_guard.disarm()
            inst_driver.set_after_down_hook(None)
            time.sleep(0.06)
            after_bgr, _, _ = driver.capture_bgr()

            if not captured_during:
                raise RuntimeError(
                    f"Experiment (b) tap {idx} did not trigger touch_down capture "
                    f"(rec={rec}, stop_reason={stop_signal.last_reason!r}, "
                    f"events={inst_driver.events}, exp_a={exp_a})"
                )
            during_bgr = captured_during[0]
            det = detect_pointer_crosshair(before_bgr, during_bgr)
            cleared, res_col, res_row = check_crosshair_cleared(
                before_bgr, after_bgr, det.detected_x, det.detected_y
            )
            err_x = abs(det.detected_x - tx)
            err_y = abs(det.detected_y - ty)

            if save_frames:
                _save_debug_png(out_dir, f"m0c_tap_{idx}_during.png", during_bgr)

            tap_results.append(
                {
                    "index": idx,
                    "target": [tx, ty],
                    "detected": [det.detected_x, det.detected_y],
                    "error_px": [err_x, err_y],
                    "crosshair_detected": det.detected,
                    "col_coverage": det.col_coverage,
                    "row_coverage": det.row_coverage,
                    "top_bar_diff_mean": det.top_bar_diff_mean,
                    "crosshair_cleared_after_up": cleared,
                    "residual_line_coverage": [res_col, res_row],
                    "status": rec.status.value,
                    "cleanup_clean": rec.cleanup_clean,
                    "residual_active_contacts": len(touch_guard.active_contacts),
                    "dll_rcs": [ev.rc for ev in inst_driver.events],
                }
            )

        input_guard.disarm()
        exp_b: dict[str, Any] = {
            "taps": tap_results,
            "all_detected": all(t["crosshair_detected"] for t in tap_results),
            "all_within_5px": all(
                t["error_px"][0] <= 5 and t["error_px"][1] <= 5 for t in tap_results
            ),
            "all_cleared_after_up": all(t["crosshair_cleared_after_up"] for t in tap_results),
            "max_residual_active_contacts": max(
                t["residual_active_contacts"] for t in tap_results
            ),
            "orientation_confirmed": all(
                t["crosshair_detected"] and t["error_px"][0] <= 5 and t["error_px"][1] <= 5
                for t in tap_results
            ),
        }

        # ------------------------------------------------------------------
        # Experiment (c): 12-step Segmented Drag verification
        # ------------------------------------------------------------------
        assert_safe_foreground(query_foreground_package(adb_path, adb_addr))
        session = stop_signal.reset_for_new_session()
        grant = grant_manager.issue_grant("m0c_exp_c_drag")
        input_guard.arm()

        before_drag_bgr, _, _ = driver.capture_bgr()
        mid_frames: dict[str, NDArray[np.uint8]] = {}

        def _capture_drag_steps(call_idx: int, _contact: int, _x: int, _y: int) -> None:
            # call_idx=1 is initial press; call_idx=7 is step 6 (midpoint); call_idx=13 is step 12.
            # Wait 60ms (~3.5 frames at 60Hz) so Vulkan presents the target step before capture.
            if call_idx == 7:
                time.sleep(0.06)
                mid_frames["mid"], _, _ = driver.capture_bgr()
            elif call_idx == 13:
                time.sleep(0.06)
                mid_frames["end"], _, _ = driver.capture_bgr()

        inst_driver.reset_events()
        inst_driver.set_after_down_hook(_capture_drag_steps)
        sx, sy = geom.drag_start
        ex, ey = geom.drag_end
        mid_expected_x = round(sx + (ex - sx) * (6 / 12))
        mid_expected_y = round(sy + (ey - sy) * (6 / 12))

        drag_env = _make_envelope(
            action_id="m0c_drag_12",
            action=SemanticAction(
                kind=ActionKind.DRAG,
                name="safe_drag_12",
                x=sx,
                y=sy,
                end_x=ex,
                end_y=ey,
                drag_steps=12,
                step_delay_s=0.025,
            ),
            session=session,
            grant_id=grant.grant_id,
            target=target_sig,
        )
        drag_rec = executor.submit(drag_env).result(timeout=5.0)
        inst_driver.set_after_down_hook(None)
        time.sleep(0.06)
        post_drag_bgr, _, _ = driver.capture_bgr()
        input_guard.disarm()

        mid_det = (
            detect_pointer_crosshair(before_drag_bgr, mid_frames["mid"])
            if "mid" in mid_frames
            else None
        )
        end_det = (
            detect_pointer_crosshair(before_drag_bgr, mid_frames["end"])
            if "end" in mid_frames
            else None
        )
        if save_frames:
            if "mid" in mid_frames:
                _save_debug_png(out_dir, "m0c_drag_mid.png", mid_frames["mid"])
            _save_debug_png(out_dir, "m0c_drag_post.png", post_drag_bgr)

        drag_cleared = False
        drag_residual_cov: list[float] = [1.0, 1.0]
        if end_det is not None:
            drag_cleared, res_col, res_row = check_crosshair_cleared(
                before_drag_bgr,
                post_drag_bgr,
                end_det.detected_x,
                end_det.detected_y,
                exclude_row_x_span=(sx, ex),
            )
            drag_residual_cov = [res_col, res_row]
        drag_events = inst_driver.events
        exp_c: dict[str, Any] = {
            "start": [sx, sy],
            "end": [ex, ey],
            "steps": 12,
            "touch_down_calls": sum(1 for e in drag_events if e.op == "touch_down"),
            "touch_up_calls": sum(1 for e in drag_events if e.op == "touch_up"),
            "all_dll_rc_zero": all(e.rc == 0 for e in drag_events),
            "status": drag_rec.status.value,
            "cleanup_clean": drag_rec.cleanup_clean,
            "residual_active_contacts": len(touch_guard.active_contacts),
            "mid_expected": [mid_expected_x, mid_expected_y],
            "mid_detected": (
                [mid_det.detected_x, mid_det.detected_y] if mid_det is not None else None
            ),
            "mid_error_px": (
                [abs(mid_det.detected_x - mid_expected_x), abs(mid_det.detected_y - mid_expected_y)]
                if mid_det is not None
                else None
            ),
            "end_detected": (
                [end_det.detected_x, end_det.detected_y] if end_det is not None else None
            ),
            "end_error_px": (
                [abs(end_det.detected_x - ex), abs(end_det.detected_y - ey)]
                if end_det is not None
                else None
            ),
            "crosshair_cleared_after_up": drag_cleared,
            "residual_line_coverage_outside_trail": drag_residual_cov,
            "continuous_progression_confirmed": (
                mid_det is not None
                and end_det is not None
                and mid_det.detected
                and end_det.detected
                and abs(mid_det.detected_x - mid_expected_x) <= 8
                and abs(end_det.detected_x - ex) <= 8
            ),
        }

        # ------------------------------------------------------------------
        # Experiment (d): Mid-drag Emergency Stop stress (5 consecutive trials)
        # ------------------------------------------------------------------
        stop_trials: list[dict[str, Any]] = []
        inst_driver.set_after_down_hook(None)  # Zero capture overhead during stop timing!

        for trial in range(1, 6):
            assert_safe_foreground(query_foreground_package(adb_path, adb_addr))
            # Respect 340ms rate spacing cleanly before starting each trial.
            time.sleep(0.36)
            session = stop_signal.reset_for_new_session()
            grant = grant_manager.issue_grant(f"m0c_exp_d_trial_{trial}")
            input_guard.arm()
            inst_driver.reset_events(wait_for_down_count=4)

            drag_env_d = _make_envelope(
                action_id=f"m0c_stop_drag_{trial}",
                action=SemanticAction(
                    kind=ActionKind.DRAG,
                    name=f"stop_stress_drag_{trial}",
                    x=sx,
                    y=sy,
                    end_x=ex,
                    end_y=ey,
                    drag_steps=20,
                    step_delay_s=0.025,
                ),
                session=session,
                grant_id=grant.grant_id,
                target=target_sig,
            )
            q1_env = _make_envelope(
                action_id=f"m0c_stop_q1_{trial}",
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name=f"queued_tap_1_{trial}",
                    x=geom.tap_points[0][0],
                    y=geom.tap_points[0][1],
                ),
                session=session,
                grant_id=grant.grant_id,
                target=target_sig,
            )
            q2_env = _make_envelope(
                action_id=f"m0c_stop_q2_{trial}",
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name=f"queued_tap_2_{trial}",
                    x=geom.tap_points[1][0],
                    y=geom.tap_points[1][1],
                ),
                session=session,
                grant_id=grant.grant_id,
                target=target_sig,
            )

            f_drag = executor.submit(drag_env_d)
            f_q1 = executor.submit(q1_env)
            f_q2 = executor.submit(q2_env)

            reached = inst_driver.wait_until_down_count(timeout_s=3.0)
            if not reached:
                rec_diag = f_drag.result(timeout=1.0) if f_drag.done() else None
                raise RuntimeError(
                    f"Experiment (d) trial {trial}: drag did not reach step 4 "
                    f"(stop_reason={stop_signal.last_reason!r}, rec={rec_diag}, "
                    f"events={len(inst_driver.events)})"
                )

            # Small offset so executor is inside step_delay wait when stop fires.
            time.sleep(0.004)
            t_stop = time.monotonic()
            stop_signal.trigger_stop("m0c_simulated_physical_stop")

            rec_drag = f_drag.result(timeout=5.0)
            rec_q1 = f_q1.result(timeout=5.0)
            rec_q2 = f_q2.result(timeout=5.0)
            input_guard.disarm()

            events = inst_driver.events
            touch_ups_after_stop = [
                e for e in events if e.op == "touch_up" and e.finished_at >= t_stop
            ]
            touch_downs_after_stop = [
                e for e in events if e.op == "touch_down" and e.started_at > t_stop
            ]
            if not touch_ups_after_stop:
                raise RuntimeError(f"Experiment (d) trial {trial}: no touch_up recorded after stop")

            stop_to_release_ms = round(
                (touch_ups_after_stop[0].finished_at - t_stop) * 1000.0, 4
            )
            queued_dispatched = sum(1 for r in (rec_q1, rec_q2) if r.dispatched_at is not None)
            post_stop_normal_actions = len(touch_downs_after_stop) + queued_dispatched
            queued_all_cancelled = (
                rec_q1.status is VerifyStatus.CANCELLED
                and rec_q2.status is VerifyStatus.CANCELLED
                and queued_dispatched == 0
            )

            stop_trials.append(
                {
                    "trial": trial,
                    "steps_before_stop": sum(
                        1 for e in events if e.op == "touch_down" and e.started_at <= t_stop
                    ),
                    "stop_to_release_ms": stop_to_release_ms,
                    "release_rc": touch_ups_after_stop[0].rc,
                    "drag_status": rec_drag.status.value,
                    "drag_cancel_reason": rec_drag.cancel_reason,
                    "cleanup_clean": rec_drag.cleanup_clean,
                    "queued_statuses": [rec_q1.status.value, rec_q2.status.value],
                    "queued_all_cancelled": queued_all_cancelled,
                    "post_stop_normal_actions": post_stop_normal_actions,
                    "residual_active_contacts": len(touch_guard.active_contacts),
                }
            )

        latencies = [float(t["stop_to_release_ms"]) for t in stop_trials]
        exp_d: dict[str, Any] = {
            "trial_count": len(stop_trials),
            "trials": stop_trials,
            "stop_to_release_ms_stats": asdict(compute_timing_stats(latencies)),
            "all_under_50ms": all(lat < 50.0 for lat in latencies),
            "total_post_stop_normal_actions": sum(
                int(t["post_stop_normal_actions"]) for t in stop_trials
            ),
            "max_residual_active_contacts": max(
                int(t["residual_active_contacts"]) for t in stop_trials
            ),
            "all_queued_cancelled": all(bool(t["queued_all_cancelled"]) for t in stop_trials),
            "native_input_guard_thread_ident": input_guard.thread_ident,
        }

        # ------------------------------------------------------------------
        # Experiment (e): Post-long-drag rapid tap test (0ms vs 100ms cooldown)
        # ------------------------------------------------------------------
        cooldown_results: dict[str, Any] = {}
        ptx, pty = geom.post_drag_tap

        for cooldown_ms in (0, 100):
            driver.post_drag_cooldown_s = cooldown_ms / 1000.0
            mode_trials: list[dict[str, Any]] = []

            for round_idx in range(1, 4):
                assert_safe_foreground(query_foreground_package(adb_path, adb_addr))
                time.sleep(0.36)
                session = stop_signal.reset_for_new_session()
                grant = grant_manager.issue_grant(f"m0c_exp_e_{cooldown_ms}ms_{round_idx}")
                input_guard.arm()

                before_pair_bgr, _, _ = driver.capture_bgr()
                tap_during_bucket: list[NDArray[np.uint8]] = []
                # 20-step drag issues 21 touch_down calls; the follow-up tap is call_idx == 22.
                expected_tap_call_idx = 22

                def _capture_followup_tap(
                    call_idx: int,
                    _contact: int,
                    _x: int,
                    _y: int,
                    target_idx: int = expected_tap_call_idx,
                    bucket: list[NDArray[np.uint8]] = tap_during_bucket,
                ) -> None:
                    if call_idx == target_idx:
                        time.sleep(0.05)
                        frame, _, _ = driver.capture_bgr()
                        bucket.append(frame)

                inst_driver.reset_events()
                inst_driver.set_after_down_hook(_capture_followup_tap)

                # Long drag (~400ms > 340ms MIN_INTERVAL_SECONDS) so the queued tap fires right
                # after drag touch_up (delayed ONLY by driver.post_drag_cooldown_s).
                long_drag_env = _make_envelope(
                    action_id=f"m0c_long_drag_{cooldown_ms}_{round_idx}",
                    action=SemanticAction(
                        kind=ActionKind.DRAG,
                        name=f"long_drag_{cooldown_ms}_{round_idx}",
                        x=sx,
                        y=sy,
                        end_x=ex,
                        end_y=ey,
                        drag_steps=20,
                        step_delay_s=0.020,
                    ),
                    session=session,
                    grant_id=grant.grant_id,
                    target=target_sig,
                )
                followup_tap_env = _make_envelope(
                    action_id=f"m0c_followup_tap_{cooldown_ms}_{round_idx}",
                    action=SemanticAction(
                        kind=ActionKind.TAP,
                        name=f"followup_tap_{cooldown_ms}_{round_idx}",
                        x=ptx,
                        y=pty,
                    ),
                    session=session,
                    grant_id=grant.grant_id,
                    target=target_sig,
                )

                f_ld = executor.submit(long_drag_env)
                f_ft = executor.submit(followup_tap_env)
                rec_ld = f_ld.result(timeout=6.0)
                rec_ft = f_ft.result(timeout=6.0)
                inst_driver.set_after_down_hook(None)
                input_guard.disarm()

                events = inst_driver.events
                drag_up_events = [e for e in events if e.op == "touch_up"]
                tap_down_events = [e for e in events if e.op == "touch_down"]
                gap_ms = 0.0
                if len(drag_up_events) >= 1 and len(tap_down_events) >= expected_tap_call_idx:
                    # Measure up-to-down completion gap (includes driver post_drag_cooldown_s).
                    gap_ms = round(
                        (
                            tap_down_events[expected_tap_call_idx - 1].finished_at
                            - drag_up_events[0].finished_at
                        )
                        * 1000.0,
                        4,
                    )

                if not tap_during_bucket:
                    raise RuntimeError(
                        f"Experiment (e) cooldown={cooldown_ms}ms round={round_idx}: "
                        f"follow-up tap was not captured "
                        f"(rec_ld={rec_ld}, rec_ft={rec_ft}, "
                        f"stop_reason={stop_signal.last_reason!r}, "
                        f"down_events={len(tap_down_events)})"
                    )
                det = detect_pointer_crosshair(before_pair_bgr, tap_during_bucket[0])
                err_x = abs(det.detected_x - ptx)
                err_y = abs(det.detected_y - pty)
                mode_trials.append(
                    {
                        "round": round_idx,
                        "drag_status": rec_ld.status.value,
                        "tap_status": rec_ft.status.value,
                        "drag_up_to_tap_down_ms": gap_ms,
                        "tap_target": [ptx, pty],
                        "tap_detected": [det.detected_x, det.detected_y],
                        "tap_error_px": [err_x, err_y],
                        "tap_registered": det.detected,
                        "tap_accurate": det.detected and err_x <= 6 and err_y <= 6,
                        "residual_active_contacts": len(touch_guard.active_contacts),
                    }
                )

            cooldown_results[f"cooldown_{cooldown_ms}ms"] = {
                "trials": mode_trials,
                "registered_count": sum(1 for t in mode_trials if t["tap_registered"]),
                "accurate_count": sum(1 for t in mode_trials if t["tap_accurate"]),
                "mean_gap_ms": round(
                    sum(float(t["drag_up_to_tap_down_ms"]) for t in mode_trials) / len(mode_trials),
                    4,
                ),
            }

        driver.post_drag_cooldown_s = 0.0
        zero_ok = cooldown_results["cooldown_0ms"]["accurate_count"] == 3
        hundred_ok = cooldown_results["cooldown_100ms"]["accurate_count"] == 3
        cooldown_verdict = (
            "no_extra_cooldown_required (0ms accurate 3/3; default post_drag_cooldown_s=0.0)"
            if zero_ok
            else (
                "extra_100ms_cooldown_required (0ms dropped/distorted taps; 100ms accurate 3/3)"
                if hundred_ok
                else "inconclusive_requires_manual_inspection"
            )
        )
        exp_e: dict[str, Any] = {
            **cooldown_results,
            "recommended_post_drag_cooldown_s": 0.0 if zero_ok else 0.1,
            "verdict": cooldown_verdict,
        }

        all_passed = bool(
            exp_b["orientation_confirmed"]
            and exp_b["all_cleared_after_up"]
            and exp_b["max_residual_active_contacts"] == 0
            and exp_c["continuous_progression_confirmed"]
            and exp_c["crosshair_cleared_after_up"]
            and exp_c["residual_active_contacts"] == 0
            and exp_d["all_under_50ms"]
            and exp_d["total_post_stop_normal_actions"] == 0
            and exp_d["max_residual_active_contacts"] == 0
            and exp_d["all_queued_cancelled"]
            and (zero_ok or hundred_ok)
        )

        result: dict[str, Any] = {
            "captured_at_utc": datetime.now(UTC).isoformat(),
            "dll_path": str(dll_path),
            "install_dir": str(settings.mumu_install_dir),
            "connect_path_used": driver.connect_path_used,
            "instance_index": settings.mumu_instance_index,
            "display_id": driver.display_id,
            "adb_addr": adb_addr,
            "foreground_package": foreground_pkg,
            "surface_resolution": [width, height],
            "geometry": asdict(geom),
            "safety_stack": {
                "stop_signal": True,
                "native_input_guard_thread_ident": input_guard.thread_ident,
                "action_executor_thread_ident": executor.thread_ident,
                "idempotent_touch_guard_cleanup_calls": touch_guard.cleanup_calls,
                "idempotent_touch_guard_cleanup_retries": touch_guard.cleanup_retries,
            },
            "experiment_a_unpressed_touch_up": exp_a,
            "experiment_b_taps": exp_b,
            "experiment_c_segmented_drag": exp_c,
            "experiment_d_mid_drag_emergency_stop": exp_d,
            "experiment_e_post_drag_cooldown": exp_e,
            "all_gates_passed": all_passed,
            "adr_005_driver_decision": (
                "MuMuIpcDriver confirmed primary" if all_passed else "fallback_evaluation_required"
            ),
        }
    finally:
        inst_driver.set_after_down_hook(None)
        input_guard.disarm()
        grant_manager.revoke("m0c_probe_complete")
        executor.stop(timeout_s=2.0)
        input_guard.stop(timeout=2.0)
        try:
            touch_guard.release_all_active()
        except Exception:
            logger.exception("Final touch_guard release raised an exception")
        driver.disconnect()
        if pointer_location_enabled:
            try:
                set_pointer_location(adb_path, adb_addr, False)
                pointer_location_after_restore = get_pointer_location(adb_path, adb_addr)
            except Exception:
                logger.exception("Failed to restore pointer_location=0 in finally")
                pointer_location_after_restore = "restore_failed"

    result["pointer_location_restored_value"] = pointer_location_after_restore
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result


def _resolve_out_path(path_str: str) -> Path:
    path = Path(path_str)
    if path.is_absolute():
        return path
    return (REPO_ROOT / path).resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="M0-C controlled non-game surface touch & emergency-stop probe harness."
    )
    parser.add_argument(
        "--prepare-safe-surface",
        action="store_true",
        help="Safely switch MuMu to HOME via am start (no adb shell input) before probing.",
    )
    parser.add_argument(
        "--out",
        default="captures/m0c/m0c_probe_result.json",
        help="Output JSON path (default: captures/m0c/m0c_probe_result.json).",
    )
    parser.add_argument(
        "--no-save-frames",
        action="store_true",
        help="Skip saving gitignored debug PNG frames next to the JSON result.",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings)
    out_path = _resolve_out_path(args.out)

    result = run_m0c_probe(
        settings,
        prepare_surface=bool(args.prepare_safe_surface),
        out_path=out_path,
        save_frames=not bool(args.no_save_frames),
    )
    print(
        json.dumps(
            {
                "all_gates_passed": result["all_gates_passed"],
                "foreground_package": result["foreground_package"],
                "surface_resolution": result["surface_resolution"],
                "unpressed_touch_up_rc": result["experiment_a_unpressed_touch_up"][
                    "dll_return_code"
                ],
                "tap_orientation_confirmed": result["experiment_b_taps"]["orientation_confirmed"],
                "drag_continuous_confirmed": result["experiment_c_segmented_drag"][
                    "continuous_progression_confirmed"
                ],
                "stop_latency_ms": result["experiment_d_mid_drag_emergency_stop"][
                    "stop_to_release_ms_stats"
                ],
                "post_stop_normal_actions": result["experiment_d_mid_drag_emergency_stop"][
                    "total_post_stop_normal_actions"
                ],
                "residual_active_contacts": result["experiment_d_mid_drag_emergency_stop"][
                    "max_residual_active_contacts"
                ],
                "cooldown_verdict": result["experiment_e_post_drag_cooldown"]["verdict"],
                "pointer_location_restored_value": result["pointer_location_restored_value"],
                "out_path": str(out_path),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0 if result["all_gates_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
