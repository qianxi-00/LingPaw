"""Tightened four-state post-action feedback verifier and UncertainTracker (plan §3.2 B, R10)."""

from __future__ import annotations

from typing import Final

from lingpaw.agent.rule_engine import PlannedStep
from lingpaw.perception.models import ObservedGameState
from lingpaw.safety.action_executor import ExecutionRecord
from lingpaw.safety.models import MatchPhase, SemanticAction, VerifyStatus

MIN_VERIFICATION_CONFIDENCE: Final[float] = 0.65

RESOURCE_SPENDING_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "buy_shop_slot",
        "refresh_shop",
        "buy_xp",
        "equip_item",
        "sell_unit",
        "pick_choice",
    }
)

_PHASE_TRANSITION_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "pick_choice",
        "close_known_popup",
        "click_start_match",
        "click_accept_queue",
        "end_return_lobby",
        "confirm_reconnect",
    }
)


def _unit_star_signature(obs: ObservedGameState, name: str) -> tuple[int, int]:
    """Return `(max_star, count_star_ge_2)` for all owned copies of `name`."""
    stars = [u.star for u in obs.board_units if u.name == name] + [
        u.star for u in obs.bench_units if u.name == name
    ]
    if not stars:
        return (0, 0)
    return (max(stars), sum(1 for s in stars if s >= 2))


def _board_occupancy(obs: ObservedGameState) -> set[tuple[int, int, str, int]]:
    return {(u.row, u.col, u.name, u.star) for u in obs.board_units}


def _bench_occupancy(obs: ObservedGameState) -> set[tuple[int, str, int]]:
    return {(u.slot, u.name, u.star) for u in obs.bench_units}


class UncertainTracker:
    """Tracks consecutive UNCERTAIN outcomes and blocks blind retries on resource actions."""

    def __init__(self, *, max_consecutive: int = 2) -> None:
        if max_consecutive < 1:
            raise ValueError(f"max_consecutive must be >= 1, got {max_consecutive}")
        self._max_consecutive = max_consecutive
        self._consecutive_uncertain = 0

    @property
    def max_consecutive(self) -> int:
        return self._max_consecutive

    @property
    def consecutive_uncertain(self) -> int:
        return self._consecutive_uncertain

    @property
    def should_abort_batch(self) -> bool:
        return self._consecutive_uncertain >= self._max_consecutive

    def is_blocked(self, action: SemanticAction) -> bool:
        """Return True when a resource-spending action is blocked due to active UNCERTAIN state."""
        if self._consecutive_uncertain <= 0:
            return False
        return action.is_resource_or_irreversible or action.name in RESOURCE_SPENDING_ACTIONS

    def record(self, status: VerifyStatus) -> bool:
        """Update tracker with a verification outcome; return True if batch must abort."""
        if status is VerifyStatus.UNCERTAIN:
            self._consecutive_uncertain += 1
            return self.should_abort_batch
        self._consecutive_uncertain = 0
        return False

    def reset(self) -> None:
        """Reset consecutive uncertain counter (e.g. on new round or full recalibration)."""
        self._consecutive_uncertain = 0


class FourStateVerifier:
    """Four-state verifier enforcing tightened conjunction evidence (plan §3.2 B, R10)."""

    def __init__(self, *, min_confidence: float = MIN_VERIFICATION_CONFIDENCE) -> None:
        self._min_confidence = min_confidence

    def verify(
        self,
        step: PlannedStep,
        before: ObservedGameState,
        after: ObservedGameState,
        exec_record: ExecutionRecord,
    ) -> VerifyStatus:
        """Classify post-action state delta into VERIFIED / REJECTED / UNCERTAIN / CANCELLED."""
        if exec_record.status is VerifyStatus.CANCELLED:
            return VerifyStatus.CANCELLED
        if exec_record.status is VerifyStatus.REJECTED:
            return VerifyStatus.REJECTED

        if after.confidence < self._min_confidence:
            return VerifyStatus.UNCERTAIN

        gold_delta: int | None = (
            after.gold - before.gold
            if before.gold is not None and after.gold is not None
            else None
        )
        name = step.action.name

        if name == "buy_shop_slot":
            return self._verify_buy_shop_slot(step, before, after, gold_delta)
        if name == "refresh_shop":
            return self._verify_refresh_shop(step, before, after, gold_delta)
        if name == "buy_xp":
            return self._verify_buy_xp(step, before, after, gold_delta)
        if name == "move_unit":
            return self._verify_move_unit(step, before, after)
        if name == "sell_unit":
            return self._verify_sell_unit(step, before, after, gold_delta)
        if name == "equip_item":
            return self._verify_equip_item(step, before, after)
        if name == "toggle_shop":
            return (
                VerifyStatus.VERIFIED
                if after.shop_open != before.shop_open
                else VerifyStatus.REJECTED
            )
        if name in _PHASE_TRANSITION_ACTIONS:
            return self._verify_phase_transition(name, before, after)
        return VerifyStatus.VERIFIED

    def _verify_buy_shop_slot(
        self,
        step: PlannedStep,
        before: ObservedGameState,
        after: ObservedGameState,
        gold_delta: int | None,
    ) -> VerifyStatus:
        cost = int(step.meta.get("cost", step.target_identity.expected_cost or 0))
        slot = int(step.meta.get("slot", step.target_identity.slot_index or 0))
        card_name = str(step.meta.get("name", step.target_identity.expected_text or ""))

        after_card = next((c for c in after.shop_cards if c.slot == slot), None)
        slot_emptied = (
            after_card is None
            or after_card.empty
            or (bool(card_name) and after_card.name != card_name)
        )
        card_still_present = (
            after_card is not None
            and not after_card.empty
            and (not card_name or after_card.name == card_name)
        )
        bench_increased = len(after.bench_units) > len(before.bench_units)
        star_increased = (
            bool(card_name)
            and _unit_star_signature(after, card_name) > _unit_star_signature(before, card_name)
        )

        gold_paid = gold_delta == -cost
        if gold_paid and (slot_emptied or bench_increased or star_increased):
            return VerifyStatus.VERIFIED

        gold_unchanged = gold_delta == 0 if cost > 0 else False
        if gold_unchanged and card_still_present and not bench_increased and not star_increased:
            return VerifyStatus.REJECTED

        return VerifyStatus.UNCERTAIN

    def _verify_refresh_shop(
        self,
        step: PlannedStep,
        before: ObservedGameState,
        after: ObservedGameState,
        gold_delta: int | None,
    ) -> VerifyStatus:
        free_refresh = bool(step.meta.get("free_refresh", before.free_refresh_available))
        cost = int(step.meta.get("cost", 0 if free_refresh else 2))

        before_cards = [(c.slot, c.name, c.cost, c.empty) for c in before.shop_cards]
        after_cards = [(c.slot, c.name, c.cost, c.empty) for c in after.shop_cards]
        cards_changed = before_cards != after_cards and bool(after.shop_cards)
        cards_identical = before_cards == after_cards

        if free_refresh:
            paid = not after.free_refresh_available
            unchanged_cost = after.free_refresh_available
        else:
            paid = gold_delta == -cost
            unchanged_cost = gold_delta == 0

        if paid and cards_changed:
            return VerifyStatus.VERIFIED
        if unchanged_cost and cards_identical:
            return VerifyStatus.REJECTED
        return VerifyStatus.UNCERTAIN

    def _verify_buy_xp(
        self,
        step: PlannedStep,
        before: ObservedGameState,
        after: ObservedGameState,
        gold_delta: int | None,
    ) -> VerifyStatus:
        cost = int(step.meta.get("cost", 4))
        level_increased = (
            before.level is not None and after.level is not None and after.level > before.level
        )
        xp_changed = (
            before.xp_progress is not None
            and after.xp_progress is not None
            and after.xp_progress != before.xp_progress
        )
        progress_unchanged = before.level == after.level and before.xp_progress == after.xp_progress

        if gold_delta == -cost and (level_increased or xp_changed):
            return VerifyStatus.VERIFIED
        if gold_delta == 0 and progress_unchanged:
            return VerifyStatus.REJECTED
        return VerifyStatus.UNCERTAIN

    def _verify_move_unit(
        self,
        step: PlannedStep,
        before: ObservedGameState,
        after: ObservedGameState,
    ) -> VerifyStatus:
        board_changed = _board_occupancy(before) != _board_occupancy(after)
        bench_changed = _bench_occupancy(before) != _bench_occupancy(after)
        if not board_changed and not bench_changed:
            return VerifyStatus.REJECTED

        dst_kind = step.meta.get("dst_kind")
        unit_name = step.meta.get("unit_name")
        if dst_kind == "board":
            dst_row = step.meta.get("dst_row")
            dst_col = step.meta.get("dst_col")
            if isinstance(dst_row, int) and isinstance(dst_col, int):
                dest_unit = next(
                    (u for u in after.board_units if u.row == dst_row and u.col == dst_col),
                    None,
                )
                if dest_unit is not None and (not unit_name or dest_unit.name == unit_name):
                    return VerifyStatus.VERIFIED
                return VerifyStatus.UNCERTAIN
        elif dst_kind == "bench":
            dst_slot = step.meta.get("dst_slot")
            if isinstance(dst_slot, int):
                dest_bench = next((u for u in after.bench_units if u.slot == dst_slot), None)
                if dest_bench is not None and (not unit_name or dest_bench.name == unit_name):
                    return VerifyStatus.VERIFIED
                return VerifyStatus.UNCERTAIN

        return VerifyStatus.VERIFIED

    def _verify_sell_unit(
        self,
        step: PlannedStep,
        before: ObservedGameState,
        after: ObservedGameState,
        gold_delta: int | None,
    ) -> VerifyStatus:
        src_kind = step.meta.get("src_kind")
        slot_emptied: bool
        if src_kind == "board":
            src_row = step.meta.get("src_row")
            src_col = step.meta.get("src_col")
            slot_emptied = not any(
                u.row == src_row and u.col == src_col for u in after.board_units
            )
        elif src_kind == "bench":
            src_slot = step.meta.get("src_slot")
            slot_emptied = not any(u.slot == src_slot for u in after.bench_units)
        else:
            before_total = len(before.board_units) + len(before.bench_units)
            after_total = len(after.board_units) + len(after.bench_units)
            slot_emptied = after_total < before_total

        if slot_emptied and gold_delta is not None and gold_delta >= 1:
            return VerifyStatus.VERIFIED
        if not slot_emptied and gold_delta == 0:
            return VerifyStatus.REJECTED
        return VerifyStatus.UNCERTAIN

    def _verify_equip_item(
        self,
        step: PlannedStep,
        before: ObservedGameState,
        after: ObservedGameState,
    ) -> VerifyStatus:
        item_slot = step.meta.get("item_slot")
        item_name = step.meta.get("item_name")
        target_row = step.meta.get("target_row")
        target_col = step.meta.get("target_col")

        if len(after.item_slots) < len(before.item_slots):
            item_consumed = True
        elif isinstance(item_slot, int):
            after_item = next((it for it in after.item_slots if it.slot == item_slot), None)
            item_consumed = after_item is None or (
                isinstance(item_name, str) and bool(item_name) and after_item.name != item_name
            )
        else:
            item_consumed = False

        if isinstance(target_row, int) and isinstance(target_col, int):
            before_unit = next(
                (u for u in before.board_units if u.row == target_row and u.col == target_col),
                None,
            )
            after_unit = next(
                (u for u in after.board_units if u.row == target_row and u.col == target_col),
                None,
            )
            unit_items_increased = (
                before_unit is not None
                and after_unit is not None
                and after_unit.item_count > before_unit.item_count
            )
        else:
            before_sum = sum(u.item_count for u in before.board_units)
            after_sum = sum(u.item_count for u in after.board_units)
            unit_items_increased = after_sum > before_sum

        if item_consumed and unit_items_increased:
            return VerifyStatus.VERIFIED
        if not item_consumed and not unit_items_increased:
            return VerifyStatus.REJECTED
        return VerifyStatus.UNCERTAIN

    def _verify_phase_transition(
        self,
        action_name: str,
        before: ObservedGameState,
        after: ObservedGameState,
    ) -> VerifyStatus:
        if after.phase != before.phase:
            return VerifyStatus.VERIFIED
        if action_name == "pick_choice" and before.choice_cards and not after.choice_cards:
            return VerifyStatus.VERIFIED
        if action_name == "close_known_popup" and after.phase is not MatchPhase.KNOWN_POPUP:
            return VerifyStatus.VERIFIED
        return VerifyStatus.REJECTED


__all__ = [
    "FourStateVerifier",
    "MIN_VERIFICATION_CONFIDENCE",
    "RESOURCE_SPENDING_ACTIONS",
    "UncertainTracker",
]
