"""v2 1..6-step batch translator and safe single-consumer batch runner (R-V2-01/02/05/06/08/10)."""

from __future__ import annotations

import asyncio
import inspect
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Final

import numpy as np

from lingpaw.perception.grid_overlay import (
    detect_shop_slot_emptied,
    detect_stage_or_modal_shift,
)
from lingpaw.perception.models import (
    BatchStepOp,
    BatchStepSpec,
    CompactObservation,
    NormalizedPoint,
    RulesSnapshot,
    ShopCard,
    SlotMap,
    phase_target_signature,
    shop_target_signature,
)
from lingpaw.perception.observer import _hits_compact_sensitive_keyword
from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.action_executor import ExecutionRecord
from lingpaw.safety.models import (
    ActionEnvelope,
    ActionKind,
    MatchPhase,
    SemanticAction,
    StateSnapshot,
    TargetSignature,
    VerifyStatus,
)

MAX_BATCH_STEPS: Final[int] = 6
T_REM_NO_REFRESH_S: Final[float] = 10.0
T_REM_FREEZE_S: Final[float] = 4.0

# Unity 60FPS touch physics defaults (plan §4.1, R-V2-05)
UNITY_TAP_HOLD_MS: Final[float] = 70.0
UNITY_DRAG_PICKUP_HOLD_MS: Final[float] = 130.0
UNITY_DRAG_STEPS: Final[int] = 18
UNITY_DRAG_DURATION_MS: Final[float] = 380.0
UNITY_DRAG_STEP_DELAY_S: Final[float] = UNITY_DRAG_DURATION_MS / UNITY_DRAG_STEPS / 1000.0
UNITY_DRAG_DROP_HOVER_MS: Final[float] = 100.0
UNITY_EQUIP_DROP_HOVER_MS: Final[float] = 250.0
MAX_ITEM_DRAG_MATCH_DIST_NORM: Final[float] = 0.065
SATCHEL_BUTTON_EXCLUSION_RADIUS_NORM: Final[float] = 0.040

# Clamping boxes in 0..1000 normalized coordinates (R-V2-02, R-V2-10)
CHOICE_CLAMP_1000: Final[tuple[float, float, float, float]] = (80.0, 250.0, 920.0, 460.0)
ORB_CLAMP_1000: Final[tuple[float, float, float, float]] = (160.0, 240.0, 840.0, 720.0)
INSPECT_CLAMP_1000: Final[tuple[float, float, float, float]] = (20.0, 180.0, 880.0, 940.0)
CAROUSEL_CLAMP_1000: Final[tuple[float, float, float, float]] = (240.0, 260.0, 760.0, 720.0)
POPUP_CLAMP_1000: Final[tuple[float, float, float, float]] = (120.0, 180.0, 880.0, 880.0)

_BOARD_CENTER_1000: Final[tuple[float, float]] = (505.0, 490.0)
_CAROUSEL_CENTER_1000: Final[tuple[float, float]] = (500.0, 500.0)
_CAROUSEL_MIN_R_1000: Final[float] = 75.0
_CAROUSEL_MAX_R_1000: Final[float] = 180.0

BARRIER_SLOT_TARGETS: Final[frozenset[str]] = frozenset(
    {
        "refresh_shop",
        "satchel",
        "start_match",
        "accept_queue",
        "end_return_lobby",
        "confirm_reconnect",
        "close_known_popup",
        "toggle_shop",
    }
)

_SHOP_TARGETS: Final[dict[str, int]] = {f"shop_{i}": i for i in range(5)}

_WAIT_ONLY_PHASES: Final[frozenset[MatchPhase]] = frozenset(
    {
        MatchPhase.IDLE,
        MatchPhase.LOADING,
        MatchPhase.QUEUE_SEARCHING,
    }
)

_PREP_PHASES: Final[frozenset[MatchPhase]] = frozenset(
    {
        MatchPhase.PVE_PREP,
        MatchPhase.PVP_PREP,
    }
)

_CHOICE_PHASES: Final[frozenset[MatchPhase]] = frozenset(
    {
        MatchPhase.AUGMENT_OR_ANVIL,
        MatchPhase.ENCOUNTER_OR_PORTAL,
    }
)


def compute_batch_ttl(t_rem: float | None) -> float:
    """Compute v2 batch TTL: ``min(8.0, max(2.5, t_rem - 1.0))`` (R-V2-05)."""
    raw = (t_rem - 1.0) if t_rem is not None else 6.0
    return min(8.0, max(2.5, raw))


def _clamp_1000(
    x: float,
    y: float,
    box: tuple[float, float, float, float],
) -> tuple[float, float]:
    x1, y1, x2, y2 = box
    return (min(x2, max(x1, x)), min(y2, max(y1, y)))


def _norm1000_to_pixels(x: float, y: float, width: int, height: int) -> tuple[int, int]:
    pt = NormalizedPoint(
        nx=min(1.0, max(0.0, x / 1000.0)),
        ny=min(1.0, max(0.0, y / 1000.0)),
    )
    return pt.to_pixels(width, height)


def apply_orb_overshoot(
    x: float,
    y: float,
    *,
    overshoot_norm: float = 35.0,
) -> tuple[float, float]:
    """Clamp orb to ``[160, 840] x [240, 720]`` and apply ``+overshoot`` toward board center."""
    cx, cy = _clamp_1000(x, y, ORB_CLAMP_1000)
    if overshoot_norm <= 0.0:
        return (cx, cy)
    dx = _BOARD_CENTER_1000[0] - cx
    dy = _BOARD_CENTER_1000[1] - cy
    dist = math.hypot(dx, dy)
    if dist < 1e-3:
        ox, oy = cx + overshoot_norm, cy
    else:
        ox = cx + (dx / dist) * overshoot_norm
        oy = cy + (dy / dist) * overshoot_norm
    return _clamp_1000(ox, oy, ORB_CLAMP_1000)


def apply_carousel_tangential_lead(
    x: float,
    y: float,
    *,
    lead_deg: float = 35.0,
) -> tuple[float, float]:
    """Compute inner-ring carousel tap point rotated by ``+lead_deg`` along the ring (R-V2-10)."""
    cx, cy = _CAROUSEL_CENTER_1000
    dx = x - cx
    dy = y - cy
    raw_r = math.hypot(dx, dy)
    if raw_r < 1e-3:
        angle = 0.0
        radius = 110.0
    else:
        angle = math.atan2(dy, dx)
        radius = min(_CAROUSEL_MAX_R_1000, max(_CAROUSEL_MIN_R_1000, raw_r))
    new_angle = angle + math.radians(lead_deg)
    tx = cx + radius * math.cos(new_angle)
    ty = cy + radius * math.sin(new_angle)
    return _clamp_1000(tx, ty, CAROUSEL_CLAMP_1000)


def _is_forbidden_item_name(name: str, rules: RulesSnapshot) -> bool:
    cleaned = name.strip()
    if not cleaned:
        return True
    if any(kw and kw in cleaned for kw in rules.consumable_keywords):
        return True
    return any(kw and kw in cleaned for kw in rules.thief_gloves_keywords)


@dataclass(frozen=True)
class PlannedBatchStep:
    """One validated, safety-clamped step inside an ``ExecutableBatch``."""

    action: SemanticAction
    expected_phase: MatchPhase
    target_identity: TargetSignature
    op_key: str
    expected_gold_delta: int = 0
    shop_slot_index: int | None = None
    is_barrier: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutableBatch:
    """Safe, split-validated 0..6-step batch ready for ``BatchRunner``."""

    steps: tuple[PlannedBatchStep, ...] = ()
    batch_ttl_s: float = 6.0
    hard_stop: bool = False
    pause_unknown: bool = False
    needs_recalibration: bool = False
    revoke_grant_after_batch: bool = False
    dropped_steps: int = 0
    reason: str = ""
    summary_label: str = ""


@dataclass(frozen=True)
class StepExecutionTrace:
    """Execution record and optional 12ms local visual feature evidence for one step."""

    step_index: int
    planned: PlannedBatchStep
    record: ExecutionRecord
    action_id: str
    shop_slot_emptied: bool | None = None


@dataclass(frozen=True)
class BatchExecutionTrace:
    """Complete execution trace returned by ``BatchRunner.execute_batch``."""

    batch: ExecutableBatch
    step_traces: tuple[StepExecutionTrace, ...]
    aborted_mid_batch: bool = False
    abort_reason: str | None = None
    started_at_monotonic: float = 0.0
    finished_at_monotonic: float = 0.0


def _build_batch_label(steps: list[PlannedBatchStep]) -> str:
    if not steps:
        return ""
    names = [s.action.name for s in steps]
    if len(set(names)) == 1:
        if len(names) == 1:
            return names[0][:64]
        return f"{len(names)}x {names[0]}"[:64]
    return f"{len(names)} steps: {names[0]}"[:64]


class BatchTranslator:
    """Translates ``CompactObservation.steps`` into a safe ``ExecutableBatch``.

    Enforces:
    - Strict phase allowlist & single-match grant gates;
    - ``t_rem <= 4.0s`` freeze (except emergency deploy) and ``t_rem <= 10.0s`` no refresh;
    - 3 hard batch-splitting rules (``R-V2-08``) + ``satchel_open`` gate (``R-V2-01``);
    - Clamping for choice (``y in [250, 460]``), orb (safe clamp, optional overshoot),
      carousel (``+35 deg``), and inspect (excluding top-right corner);
    - Unity 60FPS touch physics (``70ms`` tap, ``130/380/100`` or ``250ms`` drag, ``WAIT``).
    """

    def __init__(
        self,
        slot_map: SlotMap,
        rules: RulesSnapshot,
        *,
        orb_overshoot_norm: float = 0.0,
        carousel_lead_deg: float = 35.0,
    ) -> None:
        if orb_overshoot_norm < 0.0:
            raise ValueError(f"orb_overshoot_norm must be >= 0, got {orb_overshoot_norm}")
        self._slot_map = slot_map
        self._rules = rules
        self._orb_overshoot_norm = orb_overshoot_norm
        self._carousel_lead_deg = carousel_lead_deg

    @property
    def slot_map(self) -> SlotMap:
        return self._slot_map

    @property
    def rules(self) -> RulesSnapshot:
        return self._rules

    def _button_pixels(self, name: str, width: int, height: int) -> tuple[int, int]:
        btn = self._slot_map.buttons[name]
        return btn.point.to_pixels(width, height)

    def _make_button_step(
        self,
        *,
        button_name: str,
        action_name: str,
        phase: MatchPhase,
        width: int,
        height: int,
        is_resource: bool,
        is_barrier: bool,
        expected_gold_delta: int = 0,
        op_key: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> PlannedBatchStep:
        x, y = self._button_pixels(button_name, width, height)
        return PlannedBatchStep(
            action=SemanticAction(
                kind=ActionKind.TAP,
                name=action_name,
                x=x,
                y=y,
                hold_ms=UNITY_TAP_HOLD_MS,
                is_resource_or_irreversible=is_resource,
            ),
            expected_phase=phase,
            target_identity=phase_target_signature(phase),
            op_key=op_key or f"{action_name}:{button_name}",
            expected_gold_delta=expected_gold_delta,
            is_barrier=is_barrier,
            meta=meta or {"button": button_name},
        )

    def _resolve_item_for_drag(
        self,
        obs: CompactObservation,
        spec: BatchStepSpec,
    ) -> tuple[int, str, float, float] | None:
        """Resolve an observed satchel item slot, name, and 0..1000 drag start coordinate."""
        if not obs.items:
            return None

        if spec.item_slot is not None:
            slot_idx = spec.item_slot
            if slot_idx < 0 or slot_idx >= len(obs.items):
                return None
            if slot_idx >= len(self._slot_map.item_slots):
                return None
            item_name = obs.items[slot_idx].strip()
            if not item_name:
                return None
            slot_pt = self._slot_map.item_slots[slot_idx]
            return (slot_idx, item_name, slot_pt.nx * 1000.0, slot_pt.ny * 1000.0)

        if spec.x1 is None or spec.y1 is None:
            return None

        nx = spec.x1 / 1000.0
        ny = spec.y1 / 1000.0
        satchel_btn = self._slot_map.buttons.get("satchel")
        if satchel_btn is not None:
            satchel_dist = math.hypot(satchel_btn.point.nx - nx, satchel_btn.point.ny - ny)
            if satchel_dist < SATCHEL_BUTTON_EXCLUSION_RADIUS_NORM:
                return None

        candidates = self._slot_map.item_slots[: len(obs.items)]
        best_idx = -1
        best_dist = float("inf")
        for idx, pt in enumerate(candidates):
            dist = math.hypot(pt.nx - nx, pt.ny - ny)
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        if best_idx < 0 or best_dist > MAX_ITEM_DRAG_MATCH_DIST_NORM:
            return None
        item_name = obs.items[best_idx].strip()
        if not item_name:
            return None
        slot_pt = self._slot_map.item_slots[best_idx]
        return (best_idx, item_name, slot_pt.nx * 1000.0, slot_pt.ny * 1000.0)

    def _finalize_steps(
        self,
        steps: list[PlannedBatchStep],
        *,
        ttl_s: float,
        dropped_steps: int = 0,
        reason: str = "",
        needs_recalibration: bool = False,
        revoke_grant_after_batch: bool = False,
    ) -> ExecutableBatch:
        indexed = tuple(
            replace(st, action=replace(st.action, batch_step_index=idx))
            for idx, st in enumerate(steps[:MAX_BATCH_STEPS])
        )
        return ExecutableBatch(
            steps=indexed,
            batch_ttl_s=ttl_s,
            needs_recalibration=needs_recalibration,
            revoke_grant_after_batch=revoke_grant_after_batch,
            dropped_steps=dropped_steps,
            reason=reason,
            summary_label=_build_batch_label(list(indexed)),
        )

    def translate(
        self,
        obs: CompactObservation,
        *,
        grant_active: bool = False,
        blocked_op_keys: frozenset[str] = frozenset(),
    ) -> ExecutableBatch:
        """Translate ``obs`` into a safe ``ExecutableBatch`` obeying all R-V2 guardrails."""
        ttl_s = compute_batch_ttl(obs.t_rem)
        phase = obs.phase

        # 1. Hard-stop guard (sensitive UI / payment / store / disenchant)
        if (
            phase is MatchPhase.HARD_STOPPED
            or obs.sensitive
            or _hits_compact_sensitive_keyword(obs, self._rules)
        ):
            return ExecutableBatch(
                batch_ttl_s=ttl_s,
                hard_stop=True,
                reason="hard_stopped_sensitive_ui",
            )

        if phase is MatchPhase.STOPPED:
            return ExecutableBatch(batch_ttl_s=ttl_s, reason="stopped")

        # 2. Unknown / low-confidence -> zero-click pause
        if phase is MatchPhase.PAUSED_UNKNOWN:
            return ExecutableBatch(
                batch_ttl_s=ttl_s,
                pause_unknown=True,
                reason="paused_unknown",
            )

        # 3. Wait-only phases
        if phase in _WAIT_ONLY_PHASES:
            return ExecutableBatch(batch_ttl_s=ttl_s, reason=f"wait:{phase.value}")

        w, h = obs.frame_width, obs.frame_height

        # 4. Lobby / Authorized -> grant-gated single Barrier Op start_match
        if phase in (MatchPhase.LOBBY, MatchPhase.AUTHORIZED):
            if not grant_active:
                return ExecutableBatch(batch_ttl_s=ttl_s, reason="lobby_no_active_grant")
            step = self._make_button_step(
                button_name="start_match",
                action_name="click_start_match",
                phase=phase,
                width=w,
                height=h,
                is_resource=True,
                is_barrier=True,
            )
            if step.op_key in blocked_op_keys:
                return ExecutableBatch(batch_ttl_s=ttl_s, reason="blocked_uncertain:start_match")
            return self._finalize_steps([step], ttl_s=ttl_s, reason="start_match")

        # 5. Queue accept -> grant-gated single Barrier Op accept_queue
        if phase is MatchPhase.QUEUE_ACCEPT:
            if not grant_active:
                return ExecutableBatch(batch_ttl_s=ttl_s, reason="queue_accept_no_active_grant")
            step = self._make_button_step(
                button_name="accept_queue",
                action_name="click_accept_queue",
                phase=phase,
                width=w,
                height=h,
                is_resource=True,
                is_barrier=True,
            )
            if step.op_key in blocked_op_keys:
                return ExecutableBatch(batch_ttl_s=ttl_s, reason="blocked_uncertain:accept_queue")
            return self._finalize_steps([step], ttl_s=ttl_s, reason="accept_queue")

        # 6. Known allowlisted popup
        if phase is MatchPhase.KNOWN_POPUP:
            step = self._make_button_step(
                button_name="close_known_popup",
                action_name="close_known_popup",
                phase=phase,
                width=w,
                height=h,
                is_resource=False,
                is_barrier=True,
            )
            return self._finalize_steps([step], ttl_s=ttl_s, reason="close_known_popup")

        # 7. Disconnected modal -> confirm_reconnect + recalibration
        if phase is MatchPhase.DISCONNECTED:
            step = self._make_button_step(
                button_name="confirm_reconnect",
                action_name="confirm_reconnect",
                phase=phase,
                width=w,
                height=h,
                is_resource=False,
                is_barrier=True,
            )
            return self._finalize_steps(
                [step],
                ttl_s=ttl_s,
                reason="confirm_reconnect",
                needs_recalibration=True,
            )

        # 8. End screen -> return_lobby ONLY (NEVER requeue!), revoke grant after batch
        if phase is MatchPhase.END_SCREEN:
            step = self._make_button_step(
                button_name="end_return_lobby",
                action_name="end_return_lobby",
                phase=phase,
                width=w,
                height=h,
                is_resource=True,
                is_barrier=True,
            )
            return self._finalize_steps(
                [step],
                ttl_s=ttl_s,
                reason="end_return_lobby",
                revoke_grant_after_batch=True,
            )

        # 9. COMBAT -> allow ONLY safe clamped inspect_point (never gameplay/economy actions)
        if phase is MatchPhase.COMBAT:
            return self._translate_combat_steps(obs, ttl_s=ttl_s)

        # 10. AUGMENT_OR_ANVIL / ENCOUNTER_OR_PORTAL -> single clamped choice Barrier Op (R-V2-02)
        if phase in _CHOICE_PHASES:
            return self._translate_choice_steps(
                obs,
                ttl_s=ttl_s,
                blocked_op_keys=blocked_op_keys,
            )

        # 11. CAROUSEL -> inner-ring tangential +35 deg lead tap (R-V2-10)
        if phase is MatchPhase.CAROUSEL:
            return self._translate_carousel_steps(obs, ttl_s=ttl_s)

        # 12. PVE_PREP / PVP_PREP -> 1..6 step batch with 3 hard splitting rules
        if phase in _PREP_PHASES:
            return self._translate_prep_steps(
                obs,
                ttl_s=ttl_s,
                blocked_op_keys=blocked_op_keys,
            )

        return ExecutableBatch(
            batch_ttl_s=ttl_s,
            pause_unknown=True,
            reason=f"unhandled_phase:{phase.value}",
        )

    def _translate_combat_steps(
        self,
        obs: CompactObservation,
        *,
        ttl_s: float,
    ) -> ExecutableBatch:
        w, h = obs.frame_width, obs.frame_height
        for spec in obs.steps:
            if spec.op is BatchStepOp.TAP and spec.purpose == "inspect":
                if spec.x is None or spec.y is None:
                    continue
                cx, cy = _clamp_1000(spec.x, spec.y, INSPECT_CLAMP_1000)
                px, py = _norm1000_to_pixels(cx, cy, w, h)
                step = PlannedBatchStep(
                    action=SemanticAction(
                        kind=ActionKind.TAP,
                        name="inspect_point",
                        x=px,
                        y=py,
                        hold_ms=float(spec.hold_ms or UNITY_TAP_HOLD_MS),
                        is_resource_or_irreversible=False,
                    ),
                    expected_phase=obs.phase,
                    target_identity=phase_target_signature(obs.phase),
                    op_key=f"inspect_point:{round(cx)},{round(cy)}",
                    is_barrier=True,
                    meta={"nx1000": cx, "ny1000": cy},
                )
                return self._finalize_steps(
                    [step],
                    ttl_s=ttl_s,
                    dropped_steps=max(0, len(obs.steps) - 1),
                    reason="combat_inspect",
                )
        return ExecutableBatch(batch_ttl_s=ttl_s, reason="wait:combat")

    def _translate_choice_steps(
        self,
        obs: CompactObservation,
        *,
        ttl_s: float,
        blocked_op_keys: frozenset[str],
    ) -> ExecutableBatch:
        w, h = obs.frame_width, obs.frame_height
        box_roi = self._slot_map.rois.get("choice_upper_box")
        choice_box = (
            (
                box_roi.x1 * 1000.0,
                box_roi.y1 * 1000.0,
                box_roi.x2 * 1000.0,
                box_roi.y2 * 1000.0,
            )
            if box_roi is not None
            else CHOICE_CLAMP_1000
        )
        # Ensure hard R-V2-02 floor/ceiling regardless of profile tweaks
        effective_box = (
            max(CHOICE_CLAMP_1000[0], choice_box[0]),
            max(CHOICE_CLAMP_1000[1], choice_box[1]),
            min(CHOICE_CLAMP_1000[2], choice_box[2]),
            min(CHOICE_CLAMP_1000[3], choice_box[3]),
        )

        for idx, spec in enumerate(obs.steps):
            if spec.op is BatchStepOp.TAP and spec.x is not None and spec.y is not None:
                cx, cy = _clamp_1000(spec.x, spec.y, effective_box)
                op_key = f"pick_choice:{round(cx)},{round(cy)}"
                if op_key in blocked_op_keys:
                    continue
                px, py = _norm1000_to_pixels(cx, cy, w, h)
                step = PlannedBatchStep(
                    action=SemanticAction(
                        kind=ActionKind.TAP,
                        name="pick_choice",
                        x=px,
                        y=py,
                        hold_ms=float(spec.hold_ms or UNITY_TAP_HOLD_MS),
                        is_resource_or_irreversible=True,
                    ),
                    expected_phase=obs.phase,
                    target_identity=phase_target_signature(obs.phase),
                    op_key=op_key,
                    is_barrier=True,
                    meta={"nx1000": cx, "ny1000": cy, "purpose": "choice"},
                )
                return self._finalize_steps(
                    [step],
                    ttl_s=ttl_s,
                    dropped_steps=max(0, len(obs.steps) - (idx + 1)),
                    reason="pick_choice",
                )
        return ExecutableBatch(batch_ttl_s=ttl_s, reason=f"wait:{obs.phase.value}")

    def _translate_carousel_steps(
        self,
        obs: CompactObservation,
        *,
        ttl_s: float,
    ) -> ExecutableBatch:
        w, h = obs.frame_width, obs.frame_height
        for idx, spec in enumerate(obs.steps):
            if spec.op is BatchStepOp.TAP and spec.x is not None and spec.y is not None:
                lx, ly = apply_carousel_tangential_lead(
                    spec.x,
                    spec.y,
                    lead_deg=self._carousel_lead_deg,
                )
                px, py = _norm1000_to_pixels(lx, ly, w, h)
                step = PlannedBatchStep(
                    action=SemanticAction(
                        kind=ActionKind.TAP,
                        name="carousel_move",
                        x=px,
                        y=py,
                        hold_ms=float(spec.hold_ms or UNITY_TAP_HOLD_MS),
                        is_resource_or_irreversible=False,
                    ),
                    expected_phase=obs.phase,
                    target_identity=phase_target_signature(obs.phase),
                    op_key=f"carousel_move:{round(lx)},{round(ly)}",
                    is_barrier=True,
                    meta={
                        "raw_x1000": spec.x,
                        "raw_y1000": spec.y,
                        "lead_x1000": lx,
                        "lead_y1000": ly,
                        "lead_deg": self._carousel_lead_deg,
                    },
                )
                return self._finalize_steps(
                    [step],
                    ttl_s=ttl_s,
                    dropped_steps=max(0, len(obs.steps) - (idx + 1)),
                    reason="carousel_move",
                )
        return ExecutableBatch(batch_ttl_s=ttl_s, reason="wait:carousel")

    def _translate_prep_steps(
        self,
        obs: CompactObservation,
        *,
        ttl_s: float,
        blocked_op_keys: frozenset[str],
    ) -> ExecutableBatch:
        w, h = obs.frame_width, obs.frame_height
        t_rem = obs.t_rem
        t_rem_frozen = t_rem is not None and t_rem <= T_REM_FREEZE_S
        no_refresh = t_rem is not None and t_rem <= T_REM_NO_REFRESH_S
        remaining_gold: int | None = obs.gold
        level = obs.lvl
        board_cnt = obs.board_cnt

        parsed_shop: dict[int, ShopCard] = {c.slot: c for c in obs.parsed_shop_cards()}
        planned: list[PlannedBatchStep] = []
        used_shop_slots: set[int] = set()
        seen_buy_shop = False
        dropped_steps = 0

        for idx, spec in enumerate(obs.steps):
            if len(planned) >= MAX_BATCH_STEPS:
                dropped_steps += len(obs.steps) - idx
                break

            # Under t_rem <= 4.0s freeze: ONLY emergency bench -> board deploy is legal!
            if t_rem_frozen:
                can_emergency_deploy = (
                    level is not None and board_cnt is not None and board_cnt < level
                )
                if (
                    can_emergency_deploy
                    and spec.op is BatchStepOp.DRAG
                    and spec.purpose == "move_unit"
                    and spec.x1 is not None
                    and spec.y1 is not None
                    and spec.x2 is not None
                    and spec.y2 is not None
                    and spec.y1 >= 620.0
                    and spec.y2 <= 640.0
                ):
                    step = self._build_drag_step(obs, spec, w, h, blocked_op_keys)
                    if step is not None:
                        planned.append(step)
                        dropped_steps += len(obs.steps) - (idx + 1)
                        break
                dropped_steps += 1
                continue

            if spec.op is BatchStepOp.SLOT_TAP:
                target = (spec.target or "").strip().lower()
                if not target:
                    dropped_steps += 1
                    continue

                # Rule 2: Barrier Ops end batch immediately after adding (drop trailing steps)
                if target in BARRIER_SLOT_TARGETS:
                    if target == "refresh_shop":
                        if no_refresh or not obs.shop_open:
                            dropped_steps += 1
                            continue
                        if remaining_gold is not None and remaining_gold < self._rules.refresh_cost:
                            dropped_steps += 1
                            continue
                        op_key = "refresh_shop:refresh_shop"
                        if op_key in blocked_op_keys:
                            dropped_steps += 1
                            continue
                        step = self._make_button_step(
                            button_name="refresh_shop",
                            action_name="refresh_shop",
                            phase=obs.phase,
                            width=w,
                            height=h,
                            is_resource=True,
                            is_barrier=True,
                            expected_gold_delta=-self._rules.refresh_cost,
                            op_key=op_key,
                            meta={"cost": self._rules.refresh_cost},
                        )
                        planned.append(step)
                        dropped_steps += len(obs.steps) - (idx + 1)
                        break

                    if target == "satchel":
                        step = self._make_button_step(
                            button_name="satchel",
                            action_name="toggle_satchel",
                            phase=obs.phase,
                            width=w,
                            height=h,
                            is_resource=False,
                            is_barrier=True,
                            op_key="toggle_satchel:satchel",
                            meta={"button": "satchel", "satchel_open_before": obs.satchel_open},
                        )
                        planned.append(step)
                        dropped_steps += len(obs.steps) - (idx + 1)
                        break

                    if target == "toggle_shop":
                        step = self._make_button_step(
                            button_name="toggle_shop",
                            action_name="toggle_shop",
                            phase=obs.phase,
                            width=w,
                            height=h,
                            is_resource=False,
                            is_barrier=True,
                            op_key="toggle_shop:toggle_shop",
                        )
                        planned.append(step)
                        dropped_steps += len(obs.steps) - (idx + 1)
                        break

                    # Other barrier targets (start_match/accept_queue/end_return_lobby/etc.)
                    # are illegal in PREP phases.
                    dropped_steps += 1
                    continue

                if target == "buy_xp":
                    if level is not None and level >= self._rules.max_level:
                        dropped_steps += 1
                        continue
                    op_key = "buy_xp:buy_xp"
                    if op_key in blocked_op_keys:
                        dropped_steps += 1
                        continue
                    repeat = min(MAX_BATCH_STEPS - len(planned), max(1, spec.repeat))
                    added = 0
                    for _ in range(repeat):
                        if remaining_gold is not None and remaining_gold < self._rules.xp_cost:
                            break
                        if remaining_gold is not None:
                            remaining_gold -= self._rules.xp_cost
                        planned.append(
                            self._make_button_step(
                                button_name="buy_xp",
                                action_name="buy_xp",
                                phase=obs.phase,
                                width=w,
                                height=h,
                                is_resource=True,
                                is_barrier=False,
                                expected_gold_delta=-self._rules.xp_cost,
                                op_key=op_key,
                                meta={"cost": self._rules.xp_cost},
                            )
                        )
                        added += 1
                    if added == 0:
                        dropped_steps += 1
                    continue

                if target in _SHOP_TARGETS:
                    slot_idx = _SHOP_TARGETS[target]
                    if not obs.shop_open or slot_idx in used_shop_slots:
                        dropped_steps += 1
                        continue
                    card = parsed_shop.get(slot_idx)
                    if card is None or card.empty or not card.name.strip():
                        dropped_steps += 1
                        continue
                    cost = card.cost
                    if remaining_gold is not None and cost > 0 and remaining_gold < cost:
                        dropped_steps += 1
                        continue
                    op_key = f"buy_shop_slot:{target}"
                    if op_key in blocked_op_keys:
                        dropped_steps += 1
                        continue
                    px, py = self._slot_map.shop_slots[slot_idx].to_pixels(w, h)
                    if remaining_gold is not None and cost > 0:
                        remaining_gold -= cost
                    used_shop_slots.add(slot_idx)
                    seen_buy_shop = True
                    planned.append(
                        PlannedBatchStep(
                            action=SemanticAction(
                                kind=ActionKind.TAP,
                                name="buy_shop_slot",
                                x=px,
                                y=py,
                                hold_ms=UNITY_TAP_HOLD_MS,
                                is_resource_or_irreversible=True,
                            ),
                            expected_phase=obs.phase,
                            target_identity=shop_target_signature(card),
                            op_key=op_key,
                            expected_gold_delta=-cost,
                            shop_slot_index=slot_idx,
                            is_barrier=False,
                            meta={"slot": slot_idx, "name": card.name, "cost": cost},
                        )
                    )
                    continue

                dropped_steps += 1
                continue

            if spec.op is BatchStepOp.DRAG:
                purpose = (spec.purpose or "move_unit").strip().lower()
                # Rule 3 (R-V2-08): buy_shop_slot truncates following move_unit / equip_item!
                if seen_buy_shop and purpose in {"move_unit", "equip_item"}:
                    dropped_steps += len(obs.steps) - idx
                    break
                # R-V2-01: satchel_open == False hard-blocks equip_item!
                if purpose == "equip_item" and not obs.satchel_open:
                    dropped_steps += 1
                    continue
                step = self._build_drag_step(obs, spec, w, h, blocked_op_keys)
                if step is None:
                    dropped_steps += 1
                    continue
                planned.append(step)
                continue

            if spec.op is BatchStepOp.TAP:
                step = self._build_prep_tap_step(obs, spec, w, h, blocked_op_keys)
                if step is None:
                    dropped_steps += 1
                    continue
                planned.append(step)
                if step.is_barrier:
                    dropped_steps += len(obs.steps) - (idx + 1)
                    break
                continue

            if spec.op is BatchStepOp.WAIT_MS:
                wait_ms = float(min(2500, max(200, spec.ms)))
                planned.append(
                    PlannedBatchStep(
                        action=SemanticAction(
                            kind=ActionKind.WAIT,
                            name="wait_ms",
                            x=0,
                            y=0,
                            wait_ms=wait_ms,
                            is_resource_or_irreversible=False,
                        ),
                        expected_phase=obs.phase,
                        target_identity=phase_target_signature(obs.phase),
                        op_key=f"wait_ms:{int(wait_ms)}",
                        is_barrier=False,
                        meta={"wait_ms": wait_ms},
                    )
                )
                continue

            dropped_steps += 1

        reason = "t_rem_freeze" if (t_rem_frozen and not planned) else (
            "batch_ready" if planned else "prep_no_valid_steps"
        )
        return self._finalize_steps(
            planned,
            ttl_s=ttl_s,
            dropped_steps=dropped_steps,
            reason=reason,
        )

    def _build_prep_tap_step(
        self,
        obs: CompactObservation,
        spec: BatchStepSpec,
        w: int,
        h: int,
        blocked_op_keys: frozenset[str],
    ) -> PlannedBatchStep | None:
        if spec.x is None or spec.y is None:
            return None
        purpose = (spec.purpose or "orb").strip().lower()
        hold_ms = float(spec.hold_ms if spec.hold_ms > 0 else UNITY_TAP_HOLD_MS)

        if purpose == "orb":
            ox, oy = apply_orb_overshoot(
                spec.x,
                spec.y,
                overshoot_norm=self._orb_overshoot_norm,
            )
            px, py = _norm1000_to_pixels(ox, oy, w, h)
            return PlannedBatchStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="collect_orb",
                    x=px,
                    y=py,
                    hold_ms=hold_ms,
                    is_resource_or_irreversible=False,
                ),
                expected_phase=obs.phase,
                target_identity=phase_target_signature(obs.phase),
                op_key=f"collect_orb:{round(ox)},{round(oy)}",
                is_barrier=False,
                meta={
                    "raw_x1000": spec.x,
                    "raw_y1000": spec.y,
                    "overshoot_x1000": ox,
                    "overshoot_y1000": oy,
                },
            )

        if purpose == "inspect":
            cx, cy = _clamp_1000(spec.x, spec.y, INSPECT_CLAMP_1000)
            px, py = _norm1000_to_pixels(cx, cy, w, h)
            return PlannedBatchStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="inspect_point",
                    x=px,
                    y=py,
                    hold_ms=hold_ms,
                    is_resource_or_irreversible=False,
                ),
                expected_phase=obs.phase,
                target_identity=phase_target_signature(obs.phase),
                op_key=f"inspect_point:{round(cx)},{round(cy)}",
                is_barrier=False,
                meta={"nx1000": cx, "ny1000": cy},
            )

        if purpose == "popup":
            cx, cy = _clamp_1000(spec.x, spec.y, POPUP_CLAMP_1000)
            px, py = _norm1000_to_pixels(cx, cy, w, h)
            op_key = f"close_known_popup:{round(cx)},{round(cy)}"
            if op_key in blocked_op_keys:
                return None
            return PlannedBatchStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="close_known_popup",
                    x=px,
                    y=py,
                    hold_ms=hold_ms,
                    is_resource_or_irreversible=False,
                ),
                expected_phase=obs.phase,
                target_identity=phase_target_signature(obs.phase),
                op_key=op_key,
                is_barrier=True,
                meta={"nx1000": cx, "ny1000": cy},
            )

        return None

    def _build_drag_step(
        self,
        obs: CompactObservation,
        spec: BatchStepSpec,
        w: int,
        h: int,
        blocked_op_keys: frozenset[str],
    ) -> PlannedBatchStep | None:
        purpose = (spec.purpose or "move_unit").strip().lower()
        if purpose not in {"move_unit", "equip_item", "sell_unit"}:
            return None
        if spec.x2 is None or spec.y2 is None:
            return None

        if purpose == "equip_item":
            if not obs.satchel_open:
                return None
            resolved = self._resolve_item_for_drag(obs, spec)
            if resolved is None:
                return None
            resolved_slot_idx, item_name, x1_1000, y1_1000 = resolved
            if _is_forbidden_item_name(item_name, self._rules):
                return None
            meta: dict[str, Any] = {
                "x1_1000": x1_1000,
                "y1_1000": y1_1000,
                "x2_1000": spec.x2,
                "y2_1000": spec.y2,
                "purpose": purpose,
                "item_slot": resolved_slot_idx,
                "item_name": item_name,
            }
            drop_hover_ms = float(
                spec.drop_hover_ms
                if spec.drop_hover_ms >= UNITY_EQUIP_DROP_HOVER_MS
                else UNITY_EQUIP_DROP_HOVER_MS
            )
            is_resource = True
            op_key = f"equip_item:{item_name}:{round(spec.x2)},{round(spec.y2)}"
        else:
            if spec.x1 is None or spec.y1 is None:
                return None
            x1_1000 = spec.x1
            y1_1000 = spec.y1
            meta = {
                "x1_1000": x1_1000,
                "y1_1000": y1_1000,
                "x2_1000": spec.x2,
                "y2_1000": spec.y2,
                "purpose": purpose,
            }
            if purpose == "sell_unit":
                drop_hover_ms = float(
                    spec.drop_hover_ms if spec.drop_hover_ms > 0 else UNITY_DRAG_DROP_HOVER_MS
                )
                is_resource = True
                op_key = f"sell_unit:{round(x1_1000)},{round(y1_1000)}"
            else:
                drop_hover_ms = float(
                    spec.drop_hover_ms if spec.drop_hover_ms > 0 else UNITY_DRAG_DROP_HOVER_MS
                )
                is_resource = False
                op_key = (
                    f"move_unit:{round(x1_1000)},{round(y1_1000)}"
                    f"->{round(spec.x2)},{round(spec.y2)}"
                )

        if op_key in blocked_op_keys:
            return None

        sx, sy = _norm1000_to_pixels(x1_1000, y1_1000, w, h)
        ex, ey = _norm1000_to_pixels(spec.x2, spec.y2, w, h)
        duration_ms = float(spec.duration_ms if spec.duration_ms > 0 else UNITY_DRAG_DURATION_MS)
        step_delay_s = duration_ms / float(UNITY_DRAG_STEPS) / 1000.0
        pickup_hold_ms = float(
            spec.pickup_hold_ms if spec.pickup_hold_ms > 0 else UNITY_DRAG_PICKUP_HOLD_MS
        )

        return PlannedBatchStep(
            action=SemanticAction(
                kind=ActionKind.DRAG,
                name=purpose,
                x=sx,
                y=sy,
                end_x=ex,
                end_y=ey,
                drag_steps=UNITY_DRAG_STEPS,
                step_delay_s=step_delay_s,
                pickup_hold_ms=pickup_hold_ms,
                drop_hover_ms=drop_hover_ms,
                is_resource_or_irreversible=is_resource,
            ),
            expected_phase=obs.phase,
            target_identity=phase_target_signature(obs.phase),
            op_key=op_key,
            is_barrier=False,
            meta=meta,
        )


StepProgressCallback = Callable[[int, int, str], Awaitable[None] | None]


class BatchRunner:
    """Dispatches ``ExecutableBatch`` steps strictly through ``BrainRuntime.planner``.

    - Step 0 uses full snapshot validation; steps 1..N invoke ``LocalPreDispatchCheck``
      (``detect_stage_or_modal_shift``) on live 12ms IPC frames (``R-V2-06``).
    - Captures pre/post 12ms local shop-slot emptiness (``detect_shop_slot_emptied``)
      for every ``buy_shop_slot`` step to feed ``BatchLedgerVerifier`` (``R-V2-04``).
    - Zero bypasses of ``SingleConsumerActionExecutor`` or ``IdempotentTouchGuard``.
    """

    def __init__(
        self,
        runtime: BrainRuntime,
        slot_map: SlotMap,
        *,
        capture_bgr: Callable[[], np.ndarray] | None = None,
        shop_post_capture_delay_s: float = 0.0,
    ) -> None:
        if shop_post_capture_delay_s < 0.0:
            raise ValueError(
                f"shop_post_capture_delay_s must be >= 0, got {shop_post_capture_delay_s}"
            )
        self._runtime = runtime
        self._slot_map = slot_map
        self._capture_bgr = capture_bgr
        self._shop_post_capture_delay_s = shop_post_capture_delay_s

    async def execute_batch(
        self,
        batch: ExecutableBatch,
        *,
        initial_snapshot: StateSnapshot,
        reference_bgr: np.ndarray | None = None,
        on_step_progress: StepProgressCallback | None = None,
    ) -> BatchExecutionTrace:
        started_at = time.monotonic()
        if not batch.steps:
            return BatchExecutionTrace(
                batch=batch,
                step_traces=(),
                started_at_monotonic=started_at,
                finished_at_monotonic=started_at,
            )

        # Install 12ms LocalPreDispatchCheck for batch steps 2..N (batch_step_index > 0).
        installed_check = False
        if reference_bgr is not None and self._capture_bgr is not None:
            capture_fn = self._capture_bgr
            slot_map = self._slot_map

            def _local_check(_env: ActionEnvelope) -> str | None:
                live_bgr = capture_fn()
                return detect_stage_or_modal_shift(reference_bgr, live_bgr, slot_map)

            self._runtime.executor.set_local_pre_dispatch_check(_local_check)
            installed_check = True

        traces: list[StepExecutionTrace] = []
        aborted_mid_batch = False
        abort_reason: str | None = None
        batch_deadline = started_at + batch.batch_ttl_s
        total_steps = len(batch.steps)

        try:
            for idx, planned in enumerate(batch.steps):
                if self._runtime.stop_signal.is_stopped:
                    aborted_mid_batch = True
                    abort_reason = self._runtime.stop_signal.last_reason or "stopped"
                    break

                if on_step_progress is not None:
                    maybe_awaitable = on_step_progress(idx + 1, total_steps, planned.action.name)
                    if inspect.isawaitable(maybe_awaitable):
                        await maybe_awaitable

                pre_bgr: np.ndarray | None = None
                if planned.shop_slot_index is not None and self._capture_bgr is not None:
                    pre_bgr = await asyncio.to_thread(self._capture_bgr)

                action_id = f"act-{uuid.uuid4().hex[:12]}"
                grant = self._runtime.grant_manager.current_grant()
                session_counter = self._runtime.stop_signal.session_counter
                step_action = replace(planned.action, batch_step_index=idx)

                env = ActionEnvelope(
                    action_id=action_id,
                    action=step_action,
                    expected_session=session_counter,
                    frame_id=initial_snapshot.frame_id,
                    state_revision=initial_snapshot.state_revision,
                    expected_phase=planned.expected_phase,
                    expires_at_monotonic=batch_deadline,
                    target_identity=planned.target_identity,
                    grant_id=grant.grant_id if grant is not None else None,
                )
                record = await self._runtime.planner.submit_envelope(env)

                emptied: bool | None = None
                if (
                    planned.shop_slot_index is not None
                    and pre_bgr is not None
                    and self._capture_bgr is not None
                    and record.status is not VerifyStatus.CANCELLED
                ):
                    aborted_delay = False
                    if self._shop_post_capture_delay_s > 0.0:
                        aborted_delay = await asyncio.to_thread(
                            self._runtime.stop_signal.event.wait,
                            self._shop_post_capture_delay_s,
                        )
                    if not aborted_delay and not self._runtime.stop_signal.is_stopped:
                        post_bgr = await asyncio.to_thread(self._capture_bgr)
                        emptied = detect_shop_slot_emptied(
                            pre_bgr,
                            post_bgr,
                            planned.shop_slot_index,
                            self._slot_map,
                        )

                traces.append(
                    StepExecutionTrace(
                        step_index=idx,
                        planned=replace(planned, action=step_action),
                        record=record,
                        action_id=action_id,
                        shop_slot_emptied=emptied,
                    )
                )

                if record.status is VerifyStatus.CANCELLED:
                    aborted_mid_batch = True
                    abort_reason = record.cancel_reason or "cancelled"
                    break
        finally:
            if installed_check:
                self._runtime.executor.set_local_pre_dispatch_check(None)

        return BatchExecutionTrace(
            batch=batch,
            step_traces=tuple(traces),
            aborted_mid_batch=aborted_mid_batch,
            abort_reason=abort_reason,
            started_at_monotonic=started_at,
            finished_at_monotonic=time.monotonic(),
        )


__all__ = [
    "BARRIER_SLOT_TARGETS",
    "BatchExecutionTrace",
    "BatchRunner",
    "BatchTranslator",
    "CAROUSEL_CLAMP_1000",
    "CHOICE_CLAMP_1000",
    "ExecutableBatch",
    "INSPECT_CLAMP_1000",
    "MAX_BATCH_STEPS",
    "ORB_CLAMP_1000",
    "PlannedBatchStep",
    "StepExecutionTrace",
    "T_REM_FREEZE_S",
    "T_REM_NO_REFRESH_S",
    "UNITY_DRAG_DROP_HOVER_MS",
    "UNITY_DRAG_DURATION_MS",
    "UNITY_DRAG_PICKUP_HOLD_MS",
    "UNITY_DRAG_STEPS",
    "UNITY_DRAG_STEP_DELAY_S",
    "UNITY_EQUIP_DROP_HOVER_MS",
    "UNITY_TAP_HOLD_MS",
    "apply_carousel_tangential_lead",
    "apply_orb_overshoot",
    "compute_batch_ttl",
]
