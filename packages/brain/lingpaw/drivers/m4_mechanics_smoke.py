"""Step 2 live hand-and-foot physics smoke harness (offline-testable, R-V2-01/02/04/05/10/11).

Mounts ``BrainRuntime`` with ``SingleConsumerActionExecutor(min_post_release_gap_s=0.13)``
and ``manual`` ``Ctrl+Shift+F12`` escape hotkey guard to validate all 5 physical mechanics:
1. ``xp_burst``: 4x ``buy_xp`` batch (``< 2.0s`` target, cumulative ``ΣΔgold`` ledger verified);
2. ``drag_unit``: 3-stage ``130/380/100ms`` bench -> board drag using calibrated base dots;
3. ``satchel_equip``: ``satchel_open`` check -> Barrier Op toggle -> re-observe -> ``250ms`` equip;
4. ``orb_pickup``: ``+35`` norm overshoot tap + ``wait_ms(1600)`` (zero rate-quota wait);
5. ``choice_upper``: 3/4/5-choose-1 upper-card ``y in [250, 460]`` tap (never hits ``y=520``).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

import httpx
import numpy as np

from lingpaw.agent.batch_runner import (
    UNITY_DRAG_DURATION_MS,
    UNITY_DRAG_PICKUP_HOLD_MS,
    UNITY_EQUIP_DROP_HOVER_MS,
    UNITY_TAP_HOLD_MS,
    BatchRunner,
    BatchTranslator,
)
from lingpaw.agent.match_loop import LatestObservationHolder
from lingpaw.agent.v2_loop import (
    DEFAULT_LIVE_CHOICE_SETTLE_S,
    DEFAULT_LIVE_POST_RELEASE_GAP_S,
    DEFAULT_LIVE_SHOP_POST_CAPTURE_DELAY_S,
    LiveV2ObservationSource,
    V2ObservationSource,
    v2_cli_heartbeat_loop,
)
from lingpaw.agent.verifier import BatchLedgerVerifier
from lingpaw.config import REPO_ROOT, get_settings
from lingpaw.drivers.mumu_ipc import MuMuIpcDriver
from lingpaw.logging_redaction import configure_logging, redact_text
from lingpaw.perception.change_gate import ChangeGate
from lingpaw.perception.models import (
    BatchStepOp,
    BatchStepSpec,
    CompactObservation,
    RulesSnapshot,
    SlotMap,
    load_rules_snapshot,
    load_slot_map,
)
from lingpaw.perception.observer import MatchPlaybookMemory, V2FastObserver
from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.models import MatchPhase, VerifyStatus
from lingpaw.safety.native_input_guard import TakeoverMode
from lingpaw.server.six_clocks import utc_now_iso

logger = logging.getLogger(__name__)

SmokeTestName = Literal[
    "xp_burst",
    "drag_unit",
    "satchel_equip",
    "orb_pickup",
    "choice_upper",
    "all",
]

ALL_SMOKE_CASES: Final[tuple[str, ...]] = (
    "xp_burst",
    "drag_unit",
    "satchel_equip",
    "orb_pickup",
    "choice_upper",
)


@dataclass(frozen=True)
class SmokeCaseResult:
    """Measured outcome of one Step 2 mechanics smoke test."""

    case_name: str
    passed: bool
    overall_status: str
    steps_executed: int
    duration_ms: float
    expected_gold_delta: int
    actual_gold_delta: int | None
    details: str


@dataclass(frozen=True)
class SmokeSuiteReport:
    """Structured JSON report persisted after a Step 2 smoke run."""

    started_at_utc: str
    finished_at_utc: str
    takeover_mode: str
    min_post_release_gap_s: float
    all_passed: bool
    results: tuple[SmokeCaseResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at_utc": self.started_at_utc,
            "finished_at_utc": self.finished_at_utc,
            "takeover_mode": self.takeover_mode,
            "min_post_release_gap_s": self.min_post_release_gap_s,
            "all_passed": self.all_passed,
            "results": [asdict(r) for r in self.results],
        }


def _parse_xy_1000(raw: str | None) -> tuple[float, float] | None:
    if raw is None:
        return None
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 2:
        raise ValueError(f"Expected 'x,y' in 0..1000, got: {raw!r}")
    x, y = float(parts[0]), float(parts[1])
    if not (0.0 <= x <= 1000.0 and 0.0 <= y <= 1000.0):
        raise ValueError(f"Coordinates out of 0..1000 range: {raw!r}")
    return (x, y)


def _parse_drag_coords_1000(raw: str | None) -> tuple[float, float, float, float] | None:
    if raw is None:
        return None
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(f"Expected 'x1,y1,x2,y2' in 0..1000, got: {raw!r}")
    vals = tuple(float(p) for p in parts)
    if not all(0.0 <= v <= 1000.0 for v in vals):
        raise ValueError(f"Drag coordinates out of 0..1000 range: {raw!r}")
    return (vals[0], vals[1], vals[2], vals[3])


def _validate_choice_x(raw: float | None) -> float | None:
    if raw is None:
        return None
    if not (0.0 <= raw <= 1000.0):
        raise ValueError(f"choice_x out of 0..1000 range: {raw!r}")
    return float(raw)


def _find_first_equippable_slot(obs: CompactObservation, rules: RulesSnapshot) -> int | None:
    for idx, item_name in enumerate(obs.items):
        cleaned = item_name.strip()
        if not cleaned:
            continue
        if any(kw and kw in cleaned for kw in rules.consumable_keywords):
            continue
        if any(kw and kw in cleaned for kw in rules.thief_gloves_keywords):
            continue
        return idx
    return None


def _build_smoke_steps_for_case(
    case_name: str,
    before: CompactObservation,
    slot_map: SlotMap,
    rules: RulesSnapshot,
    *,
    orb_xy: tuple[float, float] | None = None,
    drag_coords: tuple[float, float, float, float] | None = None,
    choice_x: float | None = None,
) -> list[BatchStepSpec]:
    validated_choice_x = _validate_choice_x(choice_x)
    if case_name == "xp_burst":
        return [BatchStepSpec(op=BatchStepOp.SLOT_TAP, target="buy_xp", repeat=4)]

    if case_name == "drag_unit":
        if drag_coords is not None:
            x1, y1, x2, y2 = drag_coords
        else:
            suggested = next(
                (
                    st
                    for st in before.steps
                    if st.op is BatchStepOp.DRAG
                    and (st.purpose or "").strip().lower() == "move_unit"
                    and st.x1 is not None
                    and st.y1 is not None
                    and st.x2 is not None
                    and st.y2 is not None
                ),
                None,
            )
            if suggested is not None:
                assert (
                    suggested.x1 is not None
                    and suggested.y1 is not None
                    and suggested.x2 is not None
                    and suggested.y2 is not None
                )
                x1, y1, x2, y2 = suggested.x1, suggested.y1, suggested.x2, suggested.y2
            else:
                bench0 = slot_map.bench_slots[0]
                board_mid = slot_map.board_grid[1][3]
                x1, y1 = bench0.nx * 1000.0, bench0.ny * 1000.0
                x2, y2 = board_mid.nx * 1000.0, board_mid.ny * 1000.0
                logger.warning(
                    "drag_unit smoke falling back to default coordinates "
                    "(%.1f, %.1f) -> (%.1f, %.1f) (no --drag-coords or observer move_unit step)",
                    x1,
                    y1,
                    x2,
                    y2,
                )
        return [
            BatchStepSpec(
                op=BatchStepOp.DRAG,
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                pickup_hold_ms=int(UNITY_DRAG_PICKUP_HOLD_MS),
                duration_ms=int(UNITY_DRAG_DURATION_MS),
                drop_hover_ms=100,
                purpose="move_unit",
            )
        ]

    if case_name == "satchel_equip":
        if not before.satchel_open:
            return [BatchStepSpec(op=BatchStepOp.SLOT_TAP, target="satchel")]
        item_idx = _find_first_equippable_slot(before, rules)
        if item_idx is None or item_idx >= len(slot_map.item_slots):
            return []
        src_pt = slot_map.item_slots[item_idx]
        suggested_equip = next(
            (
                st
                for st in before.steps
                if st.op is BatchStepOp.DRAG
                and (st.purpose or "").strip().lower() == "equip_item"
                and st.x2 is not None
                and st.y2 is not None
            ),
            None,
        )
        if (
            suggested_equip is not None
            and suggested_equip.x2 is not None
            and suggested_equip.y2 is not None
        ):
            dst_x, dst_y = suggested_equip.x2, suggested_equip.y2
        else:
            dst_pt = slot_map.board_grid[1][3]
            dst_x, dst_y = dst_pt.nx * 1000.0, dst_pt.ny * 1000.0
            logger.warning(
                "satchel_equip smoke falling back to default target coordinate "
                "(%.1f, %.1f) (no observer equip_item step)",
                dst_x,
                dst_y,
            )
        return [
            BatchStepSpec(
                op=BatchStepOp.DRAG,
                item_slot=item_idx,
                x1=src_pt.nx * 1000.0,
                y1=src_pt.ny * 1000.0,
                x2=dst_x,
                y2=dst_y,
                pickup_hold_ms=int(UNITY_DRAG_PICKUP_HOLD_MS),
                duration_ms=int(UNITY_DRAG_DURATION_MS),
                drop_hover_ms=int(UNITY_EQUIP_DROP_HOVER_MS),
                purpose="equip_item",
            )
        ]

    if case_name == "orb_pickup":
        if orb_xy is not None:
            ox, oy = orb_xy
        else:
            suggested_orb = next(
                (
                    st
                    for st in before.steps
                    if st.op is BatchStepOp.TAP
                    and (st.purpose or "").strip().lower() == "orb"
                    and st.x is not None
                    and st.y is not None
                ),
                None,
            )
            if (
                suggested_orb is not None
                and suggested_orb.x is not None
                and suggested_orb.y is not None
            ):
                ox, oy = suggested_orb.x, suggested_orb.y
            else:
                ox, oy = 380.0, 480.0
                logger.warning(
                    "orb_pickup smoke falling back to default coordinate (%.1f, %.1f) "
                    "(no --orb-xy or observer orb step)",
                    ox,
                    oy,
                )
        return [
            BatchStepSpec(
                op=BatchStepOp.TAP,
                x=ox,
                y=oy,
                hold_ms=int(UNITY_TAP_HOLD_MS),
                purpose="orb",
            ),
            BatchStepSpec(op=BatchStepOp.WAIT_MS, ms=1600),
        ]

    if case_name == "choice_upper":
        # Priority: explicit --choice-x -> first choice tap in before.steps ->
        # 405.0 (4-choose-1 avoids x=500 gap) -> 500.0. Always pass y=520.0 so
        # translator clamping to [250, 460] is verified end-to-end!
        if validated_choice_x is not None:
            cx = validated_choice_x
        else:
            suggested_choice = next(
                (
                    st
                    for st in before.steps
                    if st.op is BatchStepOp.TAP
                    and (st.purpose or "").strip().lower() == "choice"
                    and st.x is not None
                ),
                None,
            )
            if suggested_choice is not None and suggested_choice.x is not None:
                cx = suggested_choice.x
            elif len(before.choices) == 4:
                cx = 405.0
            else:
                cx = 500.0
        return [
            BatchStepSpec(
                op=BatchStepOp.TAP,
                x=cx,
                y=520.0,
                hold_ms=int(UNITY_TAP_HOLD_MS),
                purpose="choice",
            )
        ]

    raise ValueError(f"Unsupported smoke test case: {case_name}")


async def run_smoke_case(
    case_name: str,
    *,
    runtime: BrainRuntime,
    observer: V2ObservationSource,
    slot_map: SlotMap,
    rules: RulesSnapshot,
    snapshot_holder: LatestObservationHolder | None = None,
    capture_bgr: Callable[[], np.ndarray] | None = None,
    settle_s: float = 0.0,
    shop_post_capture_delay_s: float = 0.0,
    orb_xy: tuple[float, float] | None = None,
    drag_coords: tuple[float, float, float, float] | None = None,
    choice_x: float | None = None,
    ensure_satchel_for_orb: bool = False,
) -> SmokeCaseResult:
    """Execute one mechanics smoke case through ``BatchTranslator -> BatchRunner -> Verifier``."""
    validated_choice_x = _validate_choice_x(choice_x)
    if shop_post_capture_delay_s < 0.0:
        raise ValueError(
            f"shop_post_capture_delay_s must be >= 0, got {shop_post_capture_delay_s}"
        )
    translator = BatchTranslator(slot_map, rules)
    runner = BatchRunner(
        runtime,
        slot_map,
        capture_bgr=capture_bgr,
        shop_post_capture_delay_s=shop_post_capture_delay_s,
    )
    verifier = BatchLedgerVerifier()
    playbook = MatchPlaybookMemory()

    t0 = time.perf_counter()
    before_obs, before_bgr = await observer.observe(playbook=playbook, force=True)
    if snapshot_holder is not None:
        snapshot_holder.update(before_obs.to_observed_game_state())
    snap = await runtime.visual_pool.capture_async()

    # Special two-phase flow for satchel_equip when satchel starts closed (R-V2-01)!
    total_steps = 0
    if case_name == "satchel_equip" and not before_obs.satchel_open:
        open_steps = _build_smoke_steps_for_case("satchel_equip", before_obs, slot_map, rules)
        open_obs = before_obs.model_copy(update={"steps": open_steps})
        open_batch = translator.translate(
            open_obs,
            grant_active=runtime.grant_manager.current_grant() is not None,
        )
        open_trace = await runner.execute_batch(
            open_batch,
            initial_snapshot=snap,
            reference_bgr=before_bgr,
        )
        total_steps += len(open_trace.step_traces)
        if settle_s > 0.0 and not runtime.stop_signal.is_stopped:
            await asyncio.to_thread(runtime.stop_signal.event.wait, settle_s)
        reobs, reobs_bgr = await observer.observe(playbook=playbook, force=True)
        open_ver = verifier.verify_batch(open_trace, before_obs, reobs)
        if open_ver.overall_status is not VerifyStatus.VERIFIED or not reobs.satchel_open:
            dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return SmokeCaseResult(
                case_name=case_name,
                passed=False,
                overall_status=open_ver.overall_status.value,
                steps_executed=total_steps,
                duration_ms=dur_ms,
                expected_gold_delta=0,
                actual_gold_delta=open_ver.actual_gold_delta,
                details=f"satchel_open failed before equip: {open_ver.feedback_line}",
            )
        before_obs, before_bgr = reobs, reobs_bgr
        if snapshot_holder is not None:
            snapshot_holder.update(before_obs.to_observed_game_state())
        snap = await runtime.visual_pool.capture_async()

    # Optional live pre-open of satchel for orb_pickup so item-orb drops verify via items growth
    if (
        case_name == "orb_pickup"
        and ensure_satchel_for_orb
        and not before_obs.satchel_open
        and before_obs.phase in (MatchPhase.PVE_PREP, MatchPhase.PVP_PREP)
        and "satchel" in slot_map.buttons
    ):
        open_obs = before_obs.model_copy(
            update={"steps": [BatchStepSpec(op=BatchStepOp.SLOT_TAP, target="satchel")]}
        )
        open_batch = translator.translate(
            open_obs,
            grant_active=runtime.grant_manager.current_grant() is not None,
        )
        if open_batch.steps:
            open_trace = await runner.execute_batch(
                open_batch,
                initial_snapshot=snap,
                reference_bgr=before_bgr,
            )
            total_steps += len(open_trace.step_traces)
            if settle_s > 0.0 and not runtime.stop_signal.is_stopped:
                await asyncio.to_thread(runtime.stop_signal.event.wait, settle_s)
            reobs, reobs_bgr = await observer.observe(playbook=playbook, force=True)
            open_ver = verifier.verify_batch(open_trace, before_obs, reobs)
            if open_ver.overall_status is not VerifyStatus.VERIFIED or not reobs.satchel_open:
                dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return SmokeCaseResult(
                    case_name=case_name,
                    passed=False,
                    overall_status=open_ver.overall_status.value,
                    steps_executed=total_steps,
                    duration_ms=dur_ms,
                    expected_gold_delta=0,
                    actual_gold_delta=open_ver.actual_gold_delta,
                    details=f"satchel_open failed before orb_pickup: {open_ver.feedback_line}",
                )
            before_obs, before_bgr = reobs, reobs_bgr
            if snapshot_holder is not None:
                snapshot_holder.update(before_obs.to_observed_game_state())
            snap = await runtime.visual_pool.capture_async()

    proposed_steps = _build_smoke_steps_for_case(
        case_name,
        before_obs,
        slot_map,
        rules,
        orb_xy=orb_xy,
        drag_coords=drag_coords,
        choice_x=validated_choice_x,
    )
    enriched_obs = before_obs.model_copy(update={"steps": proposed_steps})
    batch = translator.translate(
        enriched_obs,
        grant_active=runtime.grant_manager.current_grant() is not None,
    )
    if not batch.steps:
        dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return SmokeCaseResult(
            case_name=case_name,
            passed=False,
            overall_status=VerifyStatus.CANCELLED.value,
            steps_executed=total_steps,
            duration_ms=dur_ms,
            expected_gold_delta=0,
            actual_gold_delta=None,
            details=f"batch empty (phase={before_obs.phase.value}, reason={batch.reason})",
        )

    trace = await runner.execute_batch(
        batch,
        initial_snapshot=snap,
        reference_bgr=before_bgr,
    )
    total_steps += len(trace.step_traces)
    if settle_s > 0.0 and not runtime.stop_signal.is_stopped:
        wait_s = (
            max(settle_s, DEFAULT_LIVE_CHOICE_SETTLE_S)
            if case_name == "choice_upper"
            else settle_s
        )
        await asyncio.to_thread(runtime.stop_signal.event.wait, wait_s)
    after_obs, _after_bgr = await observer.observe(playbook=playbook, force=True)
    ver = verifier.verify_batch(trace, before_obs, after_obs)
    dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    passed = ver.overall_status is VerifyStatus.VERIFIED
    details = ver.feedback_line
    if (
        case_name == "drag_unit"
        and ver.overall_status is VerifyStatus.UNCERTAIN
        and before_obs.lvl is not None
        and before_obs.board_cnt is not None
        and before_obs.board_cnt >= before_obs.lvl
    ):
        details += (
            " [hint: board_cnt >= lvl before drag; vacate 1 board slot so deploy increases"
            " board_cnt]"
        )
    elif (
        case_name == "drag_unit"
        and ver.overall_status is VerifyStatus.UNCERTAIN
        and before_obs.lvl is not None
        and before_obs.board_cnt is not None
        and before_obs.board_cnt < before_obs.lvl
        and after_obs.board_cnt == before_obs.board_cnt
    ):
        details += (
            " [hint: board_cnt unchanged despite board_cnt < lvl; check source bench slot"
            " had a unit and target hex was empty rather than a swap]"
        )
    return SmokeCaseResult(
        case_name=case_name,
        passed=passed,
        overall_status=ver.overall_status.value,
        steps_executed=total_steps,
        duration_ms=dur_ms,
        expected_gold_delta=ver.expected_gold_delta,
        actual_gold_delta=ver.actual_gold_delta,
        details=details,
    )


async def run_mechanics_smoke(
    cases: Sequence[str],
    *,
    runtime: BrainRuntime,
    observer: V2ObservationSource,
    slot_map: SlotMap,
    rules: RulesSnapshot,
    snapshot_holder: LatestObservationHolder | None = None,
    capture_bgr: Callable[[], np.ndarray] | None = None,
    settle_s: float = 0.0,
    shop_post_capture_delay_s: float = 0.0,
    min_post_release_gap_s: float = DEFAULT_LIVE_POST_RELEASE_GAP_S,
    orb_xy: tuple[float, float] | None = None,
    drag_coords: tuple[float, float, float, float] | None = None,
    choice_x: float | None = None,
    ensure_satchel_for_orb: bool = False,
) -> SmokeSuiteReport:
    """Run one or more Step 2 mechanics smoke cases and return a structured report."""
    validated_choice_x = _validate_choice_x(choice_x)
    if shop_post_capture_delay_s < 0.0:
        raise ValueError(
            f"shop_post_capture_delay_s must be >= 0, got {shop_post_capture_delay_s}"
        )
    started = utc_now_iso()
    results: list[SmokeCaseResult] = []
    for case in cases:
        if runtime.stop_signal.is_stopped:
            results.append(
                SmokeCaseResult(
                    case_name=case,
                    passed=False,
                    overall_status=VerifyStatus.CANCELLED.value,
                    steps_executed=0,
                    duration_ms=0.0,
                    expected_gold_delta=0,
                    actual_gold_delta=None,
                    details=f"aborted_on_stop:{runtime.stop_signal.last_reason}",
                )
            )
            continue
        res = await run_smoke_case(
            case,
            runtime=runtime,
            observer=observer,
            slot_map=slot_map,
            rules=rules,
            snapshot_holder=snapshot_holder,
            capture_bgr=capture_bgr,
            settle_s=settle_s,
            shop_post_capture_delay_s=shop_post_capture_delay_s,
            orb_xy=orb_xy,
            drag_coords=drag_coords,
            choice_x=validated_choice_x,
            ensure_satchel_for_orb=ensure_satchel_for_orb,
        )
        results.append(res)

    return SmokeSuiteReport(
        started_at_utc=started,
        finished_at_utc=utc_now_iso(),
        takeover_mode=runtime.takeover_mode,
        min_post_release_gap_s=min_post_release_gap_s,
        all_passed=bool(results) and all(r.passed for r in results),
        results=tuple(results),
    )


def save_smoke_report(
    report: SmokeSuiteReport,
    output_path: Path | None = None,
    *,
    secrets: Sequence[str] = (),
) -> Path:
    """Write redacted JSON report to ``captures/m4a/m4_mechanics_smoke_<ts>.json``."""
    if output_path is None:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        output_path = REPO_ROOT / "captures" / "m4a" / f"m4_mechanics_smoke_{stamp}.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
    output_path.write_text(redact_text(rendered, secrets) + "\n", encoding="utf-8")
    return output_path


async def _run_live_smoke_cli(args: argparse.Namespace) -> int:
    settings = get_settings()
    configure_logging(settings)

    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    holder = LatestObservationHolder()

    driver = MuMuIpcDriver.from_settings(settings)
    driver.connect()

    takeover_mode: TakeoverMode = args.takeover_mode
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=holder.produce_snapshot,
        takeover_mode=takeover_mode,
        min_post_release_gap_s=DEFAULT_LIVE_POST_RELEASE_GAP_S,
    )
    shared_http = httpx.AsyncClient(
        timeout=settings.llm_timeout_seconds,
        limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
    )
    observer = LiveV2ObservationSource(
        driver=driver,
        observer=V2FastObserver(
            settings=settings,
            rules=rules,
            slot_map=slot_map,
            model=args.model,
            client=shared_http,
        ),
        change_gate=ChangeGate(),
    )

    def _capture_live_bgr() -> np.ndarray:
        bgr, _w, _h = driver.capture_bgr()
        return bgr

    cases = list(ALL_SMOKE_CASES) if args.test == "all" else [args.test]
    heartbeat_task: asyncio.Task[None] | None = None
    try:
        await runtime.start()
        runtime.authorize_single_match("m4_mechanics_smoke")
        runtime.on_phase_observed(MatchPhase.PVP_PREP)
        heartbeat_task = asyncio.create_task(
            v2_cli_heartbeat_loop(runtime, interval_s=0.5),
            name="lingpaw-smoke-heartbeat",
        )
        report = await run_mechanics_smoke(
            cases,
            runtime=runtime,
            observer=observer,
            slot_map=slot_map,
            rules=rules,
            snapshot_holder=holder,
            capture_bgr=_capture_live_bgr,
            settle_s=0.35,
            shop_post_capture_delay_s=DEFAULT_LIVE_SHOP_POST_CAPTURE_DELAY_S,
            min_post_release_gap_s=DEFAULT_LIVE_POST_RELEASE_GAP_S,
            orb_xy=_parse_xy_1000(args.orb_xy),
            drag_coords=_parse_drag_coords_1000(args.drag_coords),
            choice_x=_validate_choice_x(args.choice_x),
            ensure_satchel_for_orb=True,
        )
        out_path = save_smoke_report(
            report,
            Path(args.output) if args.output else None,
            secrets=settings.secret_values(),
        )
        print(
            redact_text(
                json.dumps(
                    {"report_path": str(out_path), **report.to_dict()},
                    ensure_ascii=False,
                    indent=2,
                ),
                settings.secret_values(),
            ),
            flush=True,
        )
        return 0 if report.all_passed else 1
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
        with contextlib.suppress(Exception):
            await shared_http.aclose()
        await runtime.stop()
        driver.disconnect()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lingpaw.drivers.m4_mechanics_smoke",
        description="LingPaw v2 Step 2 live hand-and-foot physics smoke suite.",
    )
    parser.add_argument(
        "--test",
        choices=(*ALL_SMOKE_CASES, "all"),
        required=True,
        help="Mechanics smoke test case to run.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Explicitly confirm live MuMu 12 IPC execution (refuses without --live).",
    )
    parser.add_argument(
        "--takeover-mode",
        choices=("manual", "strict"),
        default="manual",
        help="Stop guard mode: manual (Ctrl+Shift+F12) or strict (WM_INPUT).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Optional V2FastObserver model override.",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Optional output JSON report path.",
    )
    parser.add_argument(
        "--orb-xy",
        type=str,
        default=None,
        help="Optional 'x,y' (0..1000) coordinate override for orb_pickup smoke test.",
    )
    parser.add_argument(
        "--drag-coords",
        type=str,
        default=None,
        help="Optional 'x1,y1,x2,y2' (0..1000) coordinate override for drag_unit smoke test.",
    )
    parser.add_argument(
        "--choice-x",
        type=float,
        default=None,
        help="Optional x coordinate (0..1000) override for choice_upper smoke test.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not args.live:
        parser.error(
            "Refusing to touch live emulator without --live (use pytest for offline tests)."
        )
    return asyncio.run(_run_live_smoke_cli(args))


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(main())


__all__ = [
    "ALL_SMOKE_CASES",
    "SmokeCaseResult",
    "SmokeSuiteReport",
    "SmokeTestName",
    "build_arg_parser",
    "main",
    "run_mechanics_smoke",
    "run_smoke_case",
    "save_smoke_report",
]
