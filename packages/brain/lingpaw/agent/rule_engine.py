"""Deterministic local rule engine enforcing state allowlist, over-cap safety, and t_rem pruning."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, runtime_checkable

from lingpaw.perception.models import (
    BoardUnit,
    ItemCategory,
    ItemSlot,
    ObservedGameState,
    RulesSnapshot,
    ShopCard,
    SlotMap,
    SlotUnit,
    bench_target_signature,
    board_target_signature,
    choice_target_signature,
    item_target_signature,
    phase_target_signature,
    shop_target_signature,
)
from lingpaw.perception.observer import SafeAnchorResolver
from lingpaw.safety.models import ActionKind, MatchPhase, SemanticAction, TargetSignature
from lingpaw.schemas.turn_directive import TurnDirective

T_REM_NO_REFRESH_S: Final[float] = 10.0
T_REM_FREEZE_S: Final[float] = 4.0

_WAIT_ONLY_PHASES: Final[frozenset[MatchPhase]] = frozenset(
    {
        MatchPhase.IDLE,
        MatchPhase.LOADING,
        MatchPhase.QUEUE_SEARCHING,
        MatchPhase.COMBAT,
    }
)

_DEFAULT_BOARD_ORDER: Final[tuple[tuple[int, int], ...]] = (
    (0, 3),
    (0, 2),
    (0, 4),
    (0, 1),
    (0, 5),
    (0, 0),
    (0, 6),
    (1, 3),
    (1, 2),
    (1, 4),
    (1, 1),
    (1, 5),
    (1, 0),
    (1, 6),
    (2, 3),
    (2, 2),
    (2, 4),
    (2, 1),
    (2, 5),
    (2, 0),
    (2, 6),
    (3, 3),
    (3, 2),
    (3, 4),
    (3, 1),
    (3, 5),
    (3, 0),
    (3, 6),
)


@runtime_checkable
class AnchorResolver(Protocol):
    """Coordinate resolver protocol implemented by M2 ``SafeAnchorResolver``."""

    def button(
        self,
        name: str,
        width: int,
        height: int,
        *,
        obs: ObservedGameState | None = None,
    ) -> tuple[int, int]: ...

    def shop_slot(self, index: int, width: int, height: int) -> tuple[int, int]: ...

    def bench_slot(self, index: int, width: int, height: int) -> tuple[int, int]: ...

    def board_cell(self, row: int, col: int, width: int, height: int) -> tuple[int, int]: ...

    def item_slot(self, index: int, width: int, height: int) -> tuple[int, int]: ...

    def choice_slot(
        self,
        index: int,
        width: int,
        height: int,
        *,
        obs: ObservedGameState | None = None,
    ) -> tuple[int, int]: ...

    def carousel_ring(self, index: int, width: int, height: int) -> tuple[int, int]: ...


@dataclass(frozen=True)
class PlannedStep:
    """Single deterministic action planned by LocalRuleEngine for Safe Executor dispatch."""

    action: SemanticAction
    expected_phase: MatchPhase
    target_identity: TargetSignature
    ttl_s: float
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuleDecision:
    """Structured outcome of one LocalRuleEngine evaluation tick."""

    steps: tuple[PlannedStep, ...] = ()
    hard_stop: bool = False
    pause_unknown: bool = False
    needs_recalibration: bool = False
    revoke_grant_after_action: bool = False
    reason: str = ""


class LocalRuleEngine:
    """Strict state-allowlist local tactical engine for JCC preparation & match flow."""

    def __init__(
        self,
        slot_map: SlotMap,
        rules: RulesSnapshot,
        *,
        anchor_resolver: AnchorResolver | None = None,
    ) -> None:
        self._slot_map = slot_map
        self._rules = rules
        self._anchors: AnchorResolver = (
            anchor_resolver if anchor_resolver is not None else SafeAnchorResolver(slot_map)
        )

    @property
    def slot_map(self) -> SlotMap:
        return self._slot_map

    @property
    def rules(self) -> RulesSnapshot:
        return self._rules

    def _has_sensitive_signal(self, obs: ObservedGameState) -> bool:
        if obs.phase is MatchPhase.HARD_STOPPED or obs.sensitive_detected:
            return True
        haystack = f"{obs.popup_text or ''} {obs.summary or ''}"
        if not haystack.strip():
            return False
        return any(kw and kw in haystack for kw in self._rules.sensitive_ui_keywords)

    def _is_equippable_item(self, item: ItemSlot) -> bool:
        if item.category not in (ItemCategory.COMPONENT, ItemCategory.COMPLETED):
            return False
        if any(kw and kw in item.name for kw in self._rules.consumable_keywords):
            return False
        return not any(kw and kw in item.name for kw in self._rules.thief_gloves_keywords)

    def decide(
        self,
        obs: ObservedGameState,
        directive: TurnDirective | None = None,
        *,
        grant_active: bool = False,
        choice_index: int = 0,
        carousel_index: int = 0,
    ) -> RuleDecision:
        """Evaluate current observation against strict allowlist and emit 0 or 1 PlannedStep."""
        # 1. Hard-stop guard (sensitive UI / payment / disenchant)
        if self._has_sensitive_signal(obs):
            return RuleDecision(steps=(), hard_stop=True, reason="hard_stopped_sensitive_ui")

        phase = obs.phase

        if phase is MatchPhase.STOPPED:
            return RuleDecision(steps=(), reason="stopped")

        # 2. Unknown / low-confidence UI -> strict zero-click pause
        if phase is MatchPhase.PAUSED_UNKNOWN:
            return RuleDecision(steps=(), pause_unknown=True, reason="paused_unknown")

        # 3. Wait/observe-only phases
        if phase in _WAIT_ONLY_PHASES:
            return RuleDecision(steps=(), reason=f"wait:{phase.value}")

        # 4. Lobby / Authorized -> start match ONLY when grant_active is True
        if phase in (MatchPhase.AUTHORIZED, MatchPhase.LOBBY):
            if not grant_active:
                return RuleDecision(steps=(), reason="lobby_no_active_grant")
            x, y = self._anchors.button("start_match", obs.frame_width, obs.frame_height, obs=obs)
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="click_start_match",
                    x=x,
                    y=y,
                    is_resource_or_irreversible=True,
                ),
                expected_phase=phase,
                target_identity=phase_target_signature(phase),
                ttl_s=3.0,
                meta={"button": "start_match"},
            )
            return RuleDecision(steps=(step,), reason="start_match")

        # 5. Queue accept modal
        if phase is MatchPhase.QUEUE_ACCEPT:
            if not grant_active:
                return RuleDecision(steps=(), reason="queue_accept_no_active_grant")
            x, y = self._anchors.button("accept_queue", obs.frame_width, obs.frame_height, obs=obs)
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="click_accept_queue",
                    x=x,
                    y=y,
                    is_resource_or_irreversible=True,
                ),
                expected_phase=phase,
                target_identity=phase_target_signature(phase),
                ttl_s=3.0,
                meta={"button": "accept_queue"},
            )
            return RuleDecision(steps=(step,), reason="accept_queue")

        # 6. Known allowlisted system popup
        if phase is MatchPhase.KNOWN_POPUP:
            x, y = self._anchors.button(
                "close_known_popup", obs.frame_width, obs.frame_height, obs=obs
            )
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="close_known_popup",
                    x=x,
                    y=y,
                    is_resource_or_irreversible=False,
                ),
                expected_phase=phase,
                target_identity=phase_target_signature(phase),
                ttl_s=2.5,
                meta={"button": "close_known_popup"},
            )
            return RuleDecision(steps=(step,), reason="close_known_popup")

        # 7. Known disconnect modal -> confirm reconnect + trigger FullRecalibration
        if phase is MatchPhase.DISCONNECTED:
            x, y = self._anchors.button(
                "confirm_reconnect", obs.frame_width, obs.frame_height, obs=obs
            )
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="confirm_reconnect",
                    x=x,
                    y=y,
                    is_resource_or_irreversible=False,
                ),
                expected_phase=phase,
                target_identity=phase_target_signature(phase),
                ttl_s=3.0,
                meta={"button": "confirm_reconnect"},
            )
            return RuleDecision(
                steps=(step,),
                needs_recalibration=True,
                reason="confirm_reconnect",
            )

        # 8. End screen -> return to lobby ONLY (NEVER requeue!), caller revokes grant
        if phase is MatchPhase.END_SCREEN:
            x, y = self._anchors.button(
                "end_return_lobby", obs.frame_width, obs.frame_height, obs=obs
            )
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="end_return_lobby",
                    x=x,
                    y=y,
                    is_resource_or_irreversible=True,
                ),
                expected_phase=phase,
                target_identity=phase_target_signature(phase),
                ttl_s=3.0,
                meta={"button": "end_return_lobby"},
            )
            return RuleDecision(
                steps=(step,),
                revoke_grant_after_action=True,
                reason="end_return_lobby",
            )

        # 9. Augment / Anvil / Encounter / Portal choice
        if phase in (MatchPhase.AUGMENT_OR_ANVIL, MatchPhase.ENCOUNTER_OR_PORTAL):
            max_slot = len(self._slot_map.choice_slots) - 1
            idx = max(0, min(choice_index, max_slot))
            matched_card = next((c for c in obs.choice_cards if c.index == idx), None)
            if matched_card is None and obs.choice_cards:
                matched_card = obs.choice_cards[0]
                idx = max(0, min(matched_card.index, max_slot))
            sig = (
                choice_target_signature(matched_card)
                if matched_card is not None
                else phase_target_signature(phase)
            )
            x, y = self._anchors.choice_slot(idx, obs.frame_width, obs.frame_height, obs=obs)
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="pick_choice",
                    x=x,
                    y=y,
                    is_resource_or_irreversible=True,
                ),
                expected_phase=phase,
                target_identity=sig,
                ttl_s=3.0,
                meta={"choice_index": idx},
            )
            return RuleDecision(steps=(step,), reason=f"pick_choice:{idx}")

        # 10. Carousel -> safe ring tap
        if phase is MatchPhase.CAROUSEL:
            ring_idx = carousel_index % len(self._slot_map.carousel_ring)
            x, y = self._anchors.carousel_ring(ring_idx, obs.frame_width, obs.frame_height)
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="carousel_move",
                    x=x,
                    y=y,
                    is_resource_or_irreversible=False,
                ),
                expected_phase=phase,
                target_identity=phase_target_signature(phase),
                ttl_s=1.5,
                meta={"ring_index": ring_idx},
            )
            return RuleDecision(steps=(step,), reason="carousel_move")

        # 11. Preparation phases (PVE_PREP / PVP_PREP)
        if phase in (MatchPhase.PVE_PREP, MatchPhase.PVP_PREP):
            return self._decide_prep(obs, directive)

        return RuleDecision(steps=(), pause_unknown=True, reason=f"unhandled_phase:{phase.value}")

    def _decide_prep(
        self,
        obs: ObservedGameState,
        directive: TurnDirective | None,
    ) -> RuleDecision:
        t_rem = obs.t_rem_seconds
        level = obs.level if obs.level is not None else 1
        board_count = obs.board_count if obs.board_count is not None else len(obs.board_units)
        gold = obs.gold if obs.gold is not None else 0

        target_units = set(directive.target_units) if directive is not None else set()
        planned_units = {p.unit for p in directive.board_plan} if directive is not None else set()
        core_units = target_units | planned_units
        gold_floor = directive.gold_floor if directive is not None else 0
        target_level = directive.target_level if directive is not None else level

        # A. t_rem <= 4.0s freeze: ONLY emergency empty-board deploy is allowed!
        if t_rem is not None and t_rem <= T_REM_FREEZE_S:
            if board_count < level and obs.bench_units:
                deploy_step = self._plan_deploy_step(obs, directive, core_units)
                if deploy_step is not None:
                    return RuleDecision(steps=(deploy_step,), reason="emergency_deploy_t_rem")
            return RuleDecision(steps=(), reason="t_rem_freeze")

        # B. Over-cap safety (board_count > level): retreat non-core unit to empty bench slot;
        # NEVER blindly sell protected core units!
        if board_count > level:
            return self._plan_overcap_recovery(obs, core_units)

        # C. Deploy empty board slots (highest priority in prep to avoid fighting down a unit)
        if board_count < level and obs.bench_units:
            deploy_step = self._plan_deploy_step(obs, directive, core_units)
            if deploy_step is not None:
                return RuleDecision(steps=(deploy_step,), reason="deploy_board_slot")

        # D. Buy matching shop cards (open shop first if collapsed)
        if not obs.shop_open:
            if gold >= 1 or obs.free_refresh_available:
                x, y = self._anchors.button(
                    "toggle_shop", obs.frame_width, obs.frame_height, obs=obs
                )
                step = PlannedStep(
                    action=SemanticAction(
                        kind=ActionKind.TAP,
                        name="toggle_shop",
                        x=x,
                        y=y,
                        is_resource_or_irreversible=False,
                    ),
                    expected_phase=obs.phase,
                    target_identity=phase_target_signature(obs.phase),
                    ttl_s=2.0,
                    meta={"button": "toggle_shop"},
                )
                return RuleDecision(steps=(step,), reason="open_shop")
        else:
            buy_step = self._plan_buy_step(obs, target_units, gold)
            if buy_step is not None:
                return RuleDecision(steps=(buy_step,), reason="buy_shop_card")

        # E. Safe item equipping (ONLY COMPONENT / COMPLETED; skip CONSUMABLE & THIEF_GLOVES)
        equip_step = self._plan_equip_step(obs, directive, core_units)
        if equip_step is not None:
            return RuleDecision(steps=(equip_step,), reason="equip_item")

        # F. Buy XP when below target_level and gold stays >= gold_floor
        max_lvl = min(target_level, self._rules.max_level)
        if level < max_lvl and (gold - self._rules.xp_cost) >= gold_floor:
            x, y = self._anchors.button("buy_xp", obs.frame_width, obs.frame_height, obs=obs)
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="buy_xp",
                    x=x,
                    y=y,
                    is_resource_or_irreversible=True,
                ),
                expected_phase=obs.phase,
                target_identity=phase_target_signature(obs.phase),
                ttl_s=2.0,
                meta={"cost": self._rules.xp_cost},
            )
            return RuleDecision(steps=(step,), reason="buy_xp")

        # G. Refresh shop (strictly blocked when t_rem <= 10.0s!)
        can_time_refresh = t_rem is None or t_rem > T_REM_NO_REFRESH_S
        can_afford_refresh = obs.free_refresh_available or (
            gold - self._rules.refresh_cost >= gold_floor
        )
        has_roll_goal = bool(target_units or obs.board_units or obs.bench_units)
        if (
            can_time_refresh
            and obs.shop_open
            and not obs.shop_locked
            and can_afford_refresh
            and (has_roll_goal or obs.free_refresh_available)
        ):
            x, y = self._anchors.button("refresh_shop", obs.frame_width, obs.frame_height, obs=obs)
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.TAP,
                    name="refresh_shop",
                    x=x,
                    y=y,
                    is_resource_or_irreversible=True,
                ),
                expected_phase=obs.phase,
                target_identity=phase_target_signature(obs.phase),
                ttl_s=2.0,
                meta={
                    "cost": 0 if obs.free_refresh_available else self._rules.refresh_cost,
                    "free_refresh": obs.free_refresh_available,
                },
            )
            return RuleDecision(steps=(step,), reason="refresh_shop")

        return RuleDecision(steps=(), reason="prep_idle")

    def _plan_overcap_recovery(
        self,
        obs: ObservedGameState,
        core_units: set[str],
    ) -> RuleDecision:
        if not obs.board_units:
            return RuleDecision(steps=(), reason="overcap_no_board_units")

        occupied_bench = {u.slot for u in obs.bench_units}
        free_bench = [
            slot for slot in range(self._rules.max_bench_slots) if slot not in occupied_bench
        ]

        # Sort board candidates: prefer non-core, then lowest star, then fewest items.
        candidates = sorted(
            obs.board_units,
            key=lambda u: (u.name in core_units, u.star, u.item_count, u.row, u.col),
        )

        if free_bench:
            retreat_unit = candidates[0]
            dst_slot = free_bench[0]
            sx, sy = self._anchors.board_cell(
                retreat_unit.row, retreat_unit.col, obs.frame_width, obs.frame_height
            )
            dx, dy = self._anchors.bench_slot(dst_slot, obs.frame_width, obs.frame_height)
            step = PlannedStep(
                action=SemanticAction(
                    kind=ActionKind.DRAG,
                    name="move_unit",
                    x=sx,
                    y=sy,
                    end_x=dx,
                    end_y=dy,
                    is_resource_or_irreversible=False,
                ),
                expected_phase=obs.phase,
                target_identity=board_target_signature(retreat_unit),
                ttl_s=2.5,
                meta={
                    "src_kind": "board",
                    "src_row": retreat_unit.row,
                    "src_col": retreat_unit.col,
                    "dst_kind": "bench",
                    "dst_slot": dst_slot,
                    "unit_name": retreat_unit.name,
                },
            )
            return RuleDecision(steps=(step,), reason="overcap_retreat_to_bench")

        # Bench is completely full: NEVER blindly sell protected core units!
        non_core_disposable = [
            u
            for u in candidates
            if u.name not in core_units and u.star == 1 and u.item_count == 0
        ]
        if not non_core_disposable:
            return RuleDecision(steps=(), reason="overcap_full_bench_core_protected")

        sell_target = non_core_disposable[0]
        sx, sy = self._anchors.board_cell(
            sell_target.row, sell_target.col, obs.frame_width, obs.frame_height
        )
        dx, dy = self._anchors.button("sell_zone", obs.frame_width, obs.frame_height, obs=obs)
        step = PlannedStep(
            action=SemanticAction(
                kind=ActionKind.DRAG,
                name="sell_unit",
                x=sx,
                y=sy,
                end_x=dx,
                end_y=dy,
                is_resource_or_irreversible=True,
            ),
            expected_phase=obs.phase,
            target_identity=board_target_signature(sell_target),
            ttl_s=2.5,
            meta={
                "src_kind": "board",
                "src_row": sell_target.row,
                "src_col": sell_target.col,
                "unit_name": sell_target.name,
            },
        )
        return RuleDecision(steps=(step,), reason="overcap_sell_non_core")

    def _plan_deploy_step(
        self,
        obs: ObservedGameState,
        directive: TurnDirective | None,
        core_units: set[str],
    ) -> PlannedStep | None:
        if not obs.bench_units:
            return None
        occupied_board = {(u.row, u.col) for u in obs.board_units}

        ranked_bench: list[SlotUnit] = sorted(
            obs.bench_units,
            key=lambda u: (u.name not in core_units, -u.star, -u.item_count, u.slot),
        )
        unit = ranked_bench[0]

        dst_coord: tuple[int, int] | None = None
        if directive is not None:
            for placement in directive.board_plan:
                coord = (placement.row, placement.col)
                if placement.unit == unit.name and coord not in occupied_board:
                    dst_coord = coord
                    break
            if dst_coord is None:
                for placement in directive.board_plan:
                    coord = (placement.row, placement.col)
                    if coord not in occupied_board:
                        dst_coord = coord
                        break
        if dst_coord is None:
            for coord in _DEFAULT_BOARD_ORDER:
                if coord not in occupied_board:
                    dst_coord = coord
                    break
        if dst_coord is None:
            return None

        dst_row, dst_col = dst_coord
        sx, sy = self._anchors.bench_slot(unit.slot, obs.frame_width, obs.frame_height)
        dx, dy = self._anchors.board_cell(dst_row, dst_col, obs.frame_width, obs.frame_height)
        return PlannedStep(
            action=SemanticAction(
                kind=ActionKind.DRAG,
                name="move_unit",
                x=sx,
                y=sy,
                end_x=dx,
                end_y=dy,
                is_resource_or_irreversible=False,
            ),
            expected_phase=obs.phase,
            target_identity=bench_target_signature(unit),
            ttl_s=2.5,
            meta={
                "src_kind": "bench",
                "src_slot": unit.slot,
                "dst_kind": "board",
                "dst_row": dst_row,
                "dst_col": dst_col,
                "unit_name": unit.name,
            },
        )

    def _plan_buy_step(
        self,
        obs: ObservedGameState,
        target_units: set[str],
        gold: int,
    ) -> PlannedStep | None:
        owned_names = {u.name for u in obs.board_units} | {u.name for u in obs.bench_units}
        star1_counts: Counter[str] = Counter()
        for board_u in obs.board_units:
            if board_u.star == 1:
                star1_counts[board_u.name] += 1
        for bench_u in obs.bench_units:
            if bench_u.star == 1:
                star1_counts[bench_u.name] += 1

        bench_has_space = len(obs.bench_units) < self._rules.max_bench_slots
        needed_for_star_up = self._rules.star_up_copies - 1

        candidates: list[tuple[tuple[int, int, int], ShopCard, bool]] = []
        for card in obs.shop_cards:
            name = card.name.strip()
            if card.empty or not name or card.cost <= 0 or gold < card.cost:
                continue
            is_target = name in target_units
            is_owned = name in owned_names
            if not (is_target or is_owned):
                continue
            auto_star_up = star1_counts[name] >= needed_for_star_up
            if not bench_has_space and not auto_star_up:
                continue
            priority = (0 if auto_star_up else 1, 0 if is_target else 1, card.slot)
            candidates.append((priority, card, auto_star_up))

        if not candidates:
            return None

        candidates.sort(key=lambda item: item[0])
        _, chosen, auto_star_up = candidates[0]
        x, y = self._anchors.shop_slot(chosen.slot, obs.frame_width, obs.frame_height)
        return PlannedStep(
            action=SemanticAction(
                kind=ActionKind.TAP,
                name="buy_shop_slot",
                x=x,
                y=y,
                is_resource_or_irreversible=True,
            ),
            expected_phase=obs.phase,
            target_identity=shop_target_signature(chosen),
            ttl_s=2.0,
            meta={
                "slot": chosen.slot,
                "name": chosen.name,
                "cost": chosen.cost,
                "auto_star_up": auto_star_up,
            },
        )

    def _plan_equip_step(
        self,
        obs: ObservedGameState,
        directive: TurnDirective | None,
        core_units: set[str],
    ) -> PlannedStep | None:
        equippable_items = [it for it in obs.item_slots if self._is_equippable_item(it)]
        if not equippable_items:
            return None

        eligible_units: list[BoardUnit] = [
            u
            for u in obs.board_units
            if u.item_count < self._rules.max_items_per_unit and not u.has_thief_gloves
        ]
        if not eligible_units:
            return None

        chosen_item: ItemSlot | None = None
        chosen_unit: BoardUnit | None = None

        if directive is not None and directive.item_plan:
            for assignment in sorted(directive.item_plan, key=lambda a: a.priority):
                matching_item = next(
                    (it for it in equippable_items if it.name == assignment.item), None
                )
                matching_unit = next(
                    (u for u in eligible_units if u.name == assignment.unit), None
                )
                if matching_item is not None and matching_unit is not None:
                    chosen_item = matching_item
                    chosen_unit = matching_unit
                    break

        if chosen_item is None or chosen_unit is None:
            # Prefer completed items first, then components, onto highest-priority eligible unit.
            ranked_items = sorted(
                equippable_items,
                key=lambda it: (it.category is not ItemCategory.COMPLETED, it.slot),
            )
            ranked_units = sorted(
                eligible_units,
                key=lambda u: (u.name not in core_units, -u.star, u.item_count, u.row, u.col),
            )
            chosen_item = ranked_items[0]
            chosen_unit = ranked_units[0]

        sx, sy = self._anchors.item_slot(chosen_item.slot, obs.frame_width, obs.frame_height)
        dx, dy = self._anchors.board_cell(
            chosen_unit.row, chosen_unit.col, obs.frame_width, obs.frame_height
        )
        return PlannedStep(
            action=SemanticAction(
                kind=ActionKind.DRAG,
                name="equip_item",
                x=sx,
                y=sy,
                end_x=dx,
                end_y=dy,
                is_resource_or_irreversible=True,
            ),
            expected_phase=obs.phase,
            target_identity=item_target_signature(chosen_item),
            ttl_s=2.5,
            meta={
                "item_slot": chosen_item.slot,
                "item_name": chosen_item.name,
                "target_row": chosen_unit.row,
                "target_col": chosen_unit.col,
                "target_unit": chosen_unit.name,
            },
        )


__all__ = [
    "AnchorResolver",
    "LocalRuleEngine",
    "PlannedStep",
    "RuleDecision",
    "T_REM_FREEZE_S",
    "T_REM_NO_REFRESH_S",
]
