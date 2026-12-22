"""Tightened four-state, batch-ledger verifier, and single-action Uncertain guards (R-V2-04)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from lingpaw.agent.rule_engine import PlannedStep
from lingpaw.perception.models import CompactObservation, ObservedGameState
from lingpaw.safety.action_executor import ExecutionRecord
from lingpaw.safety.models import ActionKind, MatchPhase, SemanticAction, VerifyStatus

if TYPE_CHECKING:
    from lingpaw.agent.batch_runner import BatchExecutionTrace, StepExecutionTrace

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
        if name == "collect_orb":
            gold_gained = gold_delta is not None and gold_delta > 0
            items_gained = len(after.item_slots) > len(before.item_slots)
            bench_gained = len(after.bench_units) > len(before.bench_units)
            if gold_gained or items_gained or bench_gained:
                return VerifyStatus.VERIFIED
            return VerifyStatus.UNCERTAIN
        if name == "carousel_move":
            if after.phase != before.phase:
                return VerifyStatus.VERIFIED
            return VerifyStatus.UNCERTAIN
        if name == "inspect_point":
            if after.popup_text != before.popup_text:
                return VerifyStatus.VERIFIED
            return VerifyStatus.UNCERTAIN
        if name in _PHASE_TRANSITION_ACTIONS:
            return self._verify_phase_transition(name, before, after)
        # R-V2-04: ZERO unconditional VERIFIED fallbacks for unknown actions!
        return VerifyStatus.UNCERTAIN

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


@dataclass(frozen=True)
class StepVerification:
    """Per-step attribution result inside a verified batch."""

    step_index: int
    op_key: str
    action_name: str
    status: VerifyStatus
    is_resource: bool


@dataclass(frozen=True)
class BatchVerificationResult:
    """Structured outcome returned by ``BatchLedgerVerifier.verify_batch``."""

    steps: tuple[StepVerification, ...]
    overall_status: VerifyStatus
    expected_gold_delta: int
    actual_gold_delta: int | None
    cross_round_skipped: bool
    feedback_line: str


def _summarize_overall_status(steps: list[StepVerification]) -> VerifyStatus:
    if not steps:
        return VerifyStatus.CANCELLED
    statuses = [s.status for s in steps]
    if all(st is VerifyStatus.CANCELLED for st in statuses):
        return VerifyStatus.CANCELLED
    non_wait = [s.status for s in steps if s.action_name != "wait_ms"]
    target = non_wait if non_wait else statuses
    if any(st is VerifyStatus.VERIFIED for st in target) and all(
        st in (VerifyStatus.VERIFIED, VerifyStatus.CANCELLED) for st in target
    ):
        return VerifyStatus.VERIFIED
    if all(st is VerifyStatus.REJECTED for st in target):
        return VerifyStatus.REJECTED
    if any(st is VerifyStatus.REJECTED for st in target) and not any(
        st is VerifyStatus.VERIFIED for st in target
    ):
        return VerifyStatus.REJECTED
    return VerifyStatus.UNCERTAIN


def _compact_shop_slot_emptied(
    slot_idx: int,
    before: CompactObservation,
    after: CompactObservation,
) -> bool:
    before_cards = {c.slot: c for c in before.parsed_shop_cards()}
    after_cards = {c.slot: c for c in after.parsed_shop_cards()}
    b_card = before_cards.get(slot_idx)
    a_card = after_cards.get(slot_idx)
    if a_card is None or a_card.empty:
        return True
    return bool(b_card is not None and b_card.name and a_card.name != b_card.name)


class BatchLedgerVerifier:
    """Zero-false-positive batch verifier aligning cumulative ``ΣΔgold`` & local ROI (R-V2-04)."""

    def __init__(self, *, min_confidence: float = MIN_VERIFICATION_CONFIDENCE) -> None:
        self._min_confidence = min_confidence

    @staticmethod
    def _is_visually_unexecuted_paid_step(
        st: StepExecutionTrace,
        before: CompactObservation,
        after: CompactObservation,
    ) -> bool:
        name = st.planned.action.name
        if name == "buy_shop_slot":
            compact_emptied = (
                st.planned.shop_slot_index is not None
                and _compact_shop_slot_emptied(st.planned.shop_slot_index, before, after)
            )
            return st.shop_slot_emptied is not True and not compact_emptied
        if name == "refresh_shop":
            return bool(before.shop) and before.shop == after.shop
        return False

    def verify_batch(
        self,
        trace: BatchExecutionTrace,
        before: CompactObservation,
        after: CompactObservation,
    ) -> BatchVerificationResult:
        """Verify all executed batch steps against ``(before, after)`` without fake VERIFIED."""
        cross_round = bool(before.round and after.round and after.round != before.round)
        actual_gold_delta: int | None = (
            after.gold - before.gold
            if before.gold is not None and after.gold is not None
            else None
        )
        active_traces = [
            st for st in trace.step_traces if st.record.status is not VerifyStatus.CANCELLED
        ]
        expected_gold_delta = sum(st.planned.expected_gold_delta for st in active_traces)
        effective_expected_gold_delta = sum(
            st.planned.expected_gold_delta
            for st in active_traces
            if not self._is_visually_unexecuted_paid_step(st, before, after)
        )
        has_gold_gain_op = any(
            st.planned.action.name in {"sell_unit", "collect_orb"} for st in active_traces
        )
        low_conf = after.conf < self._min_confidence

        verified_steps: list[StepVerification] = []
        for st in trace.step_traces:
            status = self._verify_single_step(
                st,
                before=before,
                after=after,
                expected_batch_gold_delta=expected_gold_delta,
                effective_expected_gold_delta=effective_expected_gold_delta,
                has_gold_gain_op=has_gold_gain_op,
                actual_gold_delta=actual_gold_delta,
                cross_round=cross_round,
                low_conf=low_conf,
            )
            verified_steps.append(
                StepVerification(
                    step_index=st.step_index,
                    op_key=st.planned.op_key,
                    action_name=st.planned.action.name,
                    status=status,
                    is_resource=(
                        st.planned.action.is_resource_or_irreversible
                        or st.planned.action.name in RESOURCE_SPENDING_ACTIONS
                    ),
                )
            )

        overall = _summarize_overall_status(verified_steps)
        summary_parts = [f"{sv.action_name}:{sv.status.value}" for sv in verified_steps]
        gold_note = (
            f"cross_round({before.round}->{after.round})"
            if cross_round
            else f"dG={actual_gold_delta}(exp {expected_gold_delta})"
        )
        feedback = f"batch[{overall.value}] {gold_note} " + ",".join(summary_parts)
        return BatchVerificationResult(
            steps=tuple(verified_steps),
            overall_status=overall,
            expected_gold_delta=expected_gold_delta,
            actual_gold_delta=actual_gold_delta,
            cross_round_skipped=cross_round,
            feedback_line=feedback[:240],
        )

    def _verify_single_step(
        self,
        st: StepExecutionTrace,
        *,
        before: CompactObservation,
        after: CompactObservation,
        expected_batch_gold_delta: int,
        effective_expected_gold_delta: int,
        has_gold_gain_op: bool,
        actual_gold_delta: int | None,
        cross_round: bool,
        low_conf: bool,
    ) -> VerifyStatus:
        if st.record.status is VerifyStatus.CANCELLED:
            return VerifyStatus.CANCELLED
        if st.record.status is VerifyStatus.REJECTED:
            return VerifyStatus.REJECTED

        action = st.planned.action
        if action.kind is ActionKind.WAIT:
            return VerifyStatus.VERIFIED

        if low_conf:
            return VerifyStatus.UNCERTAIN

        name = action.name

        if name == "buy_shop_slot":
            slot = st.planned.shop_slot_index
            compact_emptied = (
                _compact_shop_slot_emptied(slot, before, after) if slot is not None else False
            )
            local_emptied = st.shop_slot_emptied is True
            slot_emptied = local_emptied or compact_emptied
            if cross_round:
                # Never emit false REJECTED on cross-round income jump!
                return VerifyStatus.VERIFIED if local_emptied else VerifyStatus.UNCERTAIN
            cost_expected = st.planned.expected_gold_delta < 0
            ledger_exact = actual_gold_delta is not None and (
                (
                    expected_batch_gold_delta < 0
                    and actual_gold_delta == expected_batch_gold_delta
                )
                or (
                    effective_expected_gold_delta < 0
                    and actual_gold_delta == effective_expected_gold_delta
                )
            )
            gold_decreased = actual_gold_delta is not None and actual_gold_delta < 0
            gold_compatible = (
                ledger_exact
                or gold_decreased
                or (not cost_expected)
                or (has_gold_gain_op and actual_gold_delta is not None)
            )
            if slot_emptied and gold_compatible:
                return VerifyStatus.VERIFIED
            if (
                not slot_emptied
                and st.shop_slot_emptied is not True
                and actual_gold_delta is not None
                and (
                    actual_gold_delta == 0
                    or (
                        not has_gold_gain_op
                        and actual_gold_delta == effective_expected_gold_delta
                    )
                )
            ):
                return VerifyStatus.REJECTED
            return VerifyStatus.UNCERTAIN

        if name == "buy_xp":
            level_increased = (
                before.lvl is not None and after.lvl is not None and after.lvl > before.lvl
            )
            if cross_round:
                return VerifyStatus.VERIFIED if level_increased else VerifyStatus.UNCERTAIN
            ledger_matched = actual_gold_delta is not None and (
                (
                    expected_batch_gold_delta < 0
                    and actual_gold_delta == expected_batch_gold_delta
                )
                or (
                    effective_expected_gold_delta < 0
                    and actual_gold_delta == effective_expected_gold_delta
                )
            )
            if ledger_matched or (
                level_increased
                and (actual_gold_delta is None or actual_gold_delta < 0 or has_gold_gain_op)
            ):
                return VerifyStatus.VERIFIED
            if actual_gold_delta == 0 and not level_increased and not has_gold_gain_op:
                return VerifyStatus.REJECTED
            return VerifyStatus.UNCERTAIN

        if name == "refresh_shop":
            cards_changed = before.shop != after.shop and bool(after.shop)
            if cross_round:
                return VerifyStatus.VERIFIED if cards_changed else VerifyStatus.UNCERTAIN
            gold_paid = actual_gold_delta is not None and (
                (
                    expected_batch_gold_delta < 0
                    and actual_gold_delta == expected_batch_gold_delta
                )
                or (
                    effective_expected_gold_delta < 0
                    and actual_gold_delta == effective_expected_gold_delta
                )
                or (has_gold_gain_op and actual_gold_delta is not None)
            )
            if cards_changed and gold_paid:
                return VerifyStatus.VERIFIED
            if actual_gold_delta == 0 and before.shop == after.shop:
                return VerifyStatus.REJECTED
            return VerifyStatus.UNCERTAIN

        if name == "toggle_satchel":
            return (
                VerifyStatus.VERIFIED
                if after.satchel_open != before.satchel_open
                else VerifyStatus.REJECTED
            )

        if name == "toggle_shop":
            return (
                VerifyStatus.VERIFIED
                if after.shop_open != before.shop_open
                else VerifyStatus.REJECTED
            )

        if name == "equip_item":
            if before.satchel_open and len(after.items) < len(before.items):
                return VerifyStatus.VERIFIED
            if before.satchel_open and after.satchel_open and after.items == before.items:
                return VerifyStatus.REJECTED
            return VerifyStatus.UNCERTAIN

        if name == "move_unit":
            if (
                before.board_cnt is not None
                and after.board_cnt is not None
                and after.board_cnt != before.board_cnt
            ):
                return VerifyStatus.VERIFIED
            return VerifyStatus.UNCERTAIN

        if name == "sell_unit":
            if cross_round:
                return VerifyStatus.UNCERTAIN
            if actual_gold_delta is not None and actual_gold_delta >= 1:
                return VerifyStatus.VERIFIED
            if actual_gold_delta == 0 and before.board_cnt == after.board_cnt:
                return VerifyStatus.REJECTED
            return VerifyStatus.UNCERTAIN

        if name == "collect_orb":
            gold_gained = (
                not cross_round and actual_gold_delta is not None and actual_gold_delta > 0
            )
            items_gained = (
                before.satchel_open == after.satchel_open
                and len(after.items) > len(before.items)
            )
            bench_gained = (
                before.bench_cnt is not None
                and after.bench_cnt is not None
                and after.bench_cnt > before.bench_cnt
            )
            board_gained = (
                not cross_round
                and before.board_cnt is not None
                and after.board_cnt is not None
                and after.board_cnt > before.board_cnt
            )
            if gold_gained or items_gained or bench_gained or board_gained:
                return VerifyStatus.VERIFIED
            return VerifyStatus.UNCERTAIN

        if name == "carousel_move":
            return VerifyStatus.VERIFIED if after.phase != before.phase else VerifyStatus.UNCERTAIN

        if name == "inspect_point":
            return (
                VerifyStatus.VERIFIED
                if after.popup_text != before.popup_text
                else VerifyStatus.UNCERTAIN
            )

        if name in _PHASE_TRANSITION_ACTIONS:
            if after.phase != before.phase:
                return VerifyStatus.VERIFIED
            if name == "pick_choice" and before.choices and not after.choices:
                return VerifyStatus.VERIFIED
            if name == "close_known_popup" and after.phase is not MatchPhase.KNOWN_POPUP:
                return VerifyStatus.VERIFIED
            return VerifyStatus.REJECTED

        # R-V2-04: ZERO unconditional VERIFIED fallback for unknown actions!
        return VerifyStatus.UNCERTAIN


_REOBSERVE_UNLOCKABLE_PREFIXES: Final[tuple[str, ...]] = (
    "buy_xp:",
    "refresh_shop:",
    "buy_shop_slot:",
    "equip_item:",
)


class SingleActionUncertainGuard:
    """Single-action UNCERTAIN guard preventing blind retries without paralyzing the round.

    - Records at most 1 UNCERTAIN batch count per batch;
    - Blocks repeating the exact same ``(op, target)`` (``op_key``) resource action while
      ``UNCERTAIN`` (zero blind retries), while NEVER locking out other distinct actions;
    - Releases temporary resource locks once a newer, high-confidence prep observation arrives;
    - Signals recalibration pause ONLY after ``max_consecutive_distinct_batches`` (default 3)
      consecutive *distinct* all-uncertain batches containing resource/irreversible actions.
    """

    def __init__(self, *, max_consecutive_distinct_batches: int = 3) -> None:
        if max_consecutive_distinct_batches < 1:
            raise ValueError(
                "max_consecutive_distinct_batches must be >= 1, "
                f"got {max_consecutive_distinct_batches}"
            )
        self._max_distinct = max_consecutive_distinct_batches
        self._blocked_keys: dict[str, int] = {}
        self._distinct_uncertain_batches: list[frozenset[str]] = []

    @property
    def max_consecutive_distinct_batches(self) -> int:
        return self._max_distinct

    @property
    def consecutive_distinct_uncertain_batches(self) -> int:
        return len(self._distinct_uncertain_batches)

    @property
    def needs_recalibration(self) -> bool:
        return len(self._distinct_uncertain_batches) >= self._max_distinct

    def blocked_op_keys(self) -> frozenset[str]:
        """Return currently blocked ``op_key``s (only exact UNCERTAIN resource actions)."""
        return frozenset(self._blocked_keys.keys())

    def is_blocked(self, op_key: str, *, is_resource: bool = True) -> bool:
        """Return True iff repeating this exact resource ``op_key`` is currently blocked."""
        return is_resource and op_key in self._blocked_keys

    def on_fresh_confident_observation(
        self,
        obs: CompactObservation,
        *,
        state_revision: int | None = None,
        min_conf: float = 0.80,
    ) -> int:
        """Release temporary resource locks once a fresh high-confidence prep state is observed."""
        if (
            obs.conf < min_conf
            or obs.phase not in (MatchPhase.PVE_PREP, MatchPhase.PVP_PREP)
            or obs.gold is None
        ):
            return 0

        to_release = [
            key
            for key, locked_rev in self._blocked_keys.items()
            if key.startswith(_REOBSERVE_UNLOCKABLE_PREFIXES)
            and (state_revision is None or state_revision > locked_rev)
        ]
        for key in to_release:
            self._blocked_keys.pop(key, None)
        return len(to_release)

    def record_batch(
        self,
        result: BatchVerificationResult,
        *,
        state_revision: int = 0,
    ) -> bool:
        """Record at most 1 batch outcome; return True iff recalibration pause is required."""
        non_cancelled = [
            sv
            for sv in result.steps
            if sv.status is not VerifyStatus.CANCELLED and sv.action_name != "wait_ms"
        ]
        if not non_cancelled:
            return self.needs_recalibration

        any_definitive = False
        uncertain_resource_keys: set[str] = set()
        for sv in non_cancelled:
            if sv.status is VerifyStatus.UNCERTAIN:
                if sv.is_resource:
                    self._blocked_keys[sv.op_key] = state_revision
                    uncertain_resource_keys.add(sv.op_key)
            elif sv.status in (VerifyStatus.VERIFIED, VerifyStatus.REJECTED):
                any_definitive = True
                self._blocked_keys.pop(sv.op_key, None)

        if any_definitive:
            self._distinct_uncertain_batches.clear()
        elif uncertain_resource_keys:
            # All non-cancelled steps in this batch were UNCERTAIN and at least one involved
            # a resource/irreversible op -> count ONLY distinct resource signatures toward
            # recalibration (non-resource board repositions/orbs never trip PAUSED_UNKNOWN).
            sig = frozenset(uncertain_resource_keys)
            if sig not in self._distinct_uncertain_batches:
                self._distinct_uncertain_batches.append(sig)

        return self.needs_recalibration

    def clear_blocked_key(self, op_key: str) -> None:
        """Unblock a specific ``op_key`` once re-observed or resolved."""
        self._blocked_keys.pop(op_key, None)

    def reset(self) -> None:
        """Reset blocked keys and consecutive distinct uncertain batch streak (e.g. new round)."""
        self._blocked_keys.clear()
        self._distinct_uncertain_batches.clear()


__all__ = [
    "BatchLedgerVerifier",
    "BatchVerificationResult",
    "FourStateVerifier",
    "MIN_VERIFICATION_CONFIDENCE",
    "RESOURCE_SPENDING_ACTIONS",
    "SingleActionUncertainGuard",
    "StepVerification",
    "UncertainTracker",
]
