"""M3 offline replay and unit tests for planner, rule engine, verifier, and MatchOrchestrator."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from lingpaw.agent.match_loop import (
    LatestObservationHolder,
    MatchOrchestrator,
)
from lingpaw.agent.planner import (
    ChoiceDecision,
    TurnDirectivePlanner,
    fallback_turn_directive,
)
from lingpaw.agent.rule_engine import LocalRuleEngine, PlannedStep
from lingpaw.agent.verifier import FourStateVerifier, UncertainTracker
from lingpaw.config import LingPawSettings
from lingpaw.perception.models import (
    BoardUnit,
    ChoiceCard,
    ItemCategory,
    ItemSlot,
    ObservedGameState,
    ShopCard,
    SlotUnit,
    load_rules_snapshot,
    load_slot_map,
    phase_target_signature,
    shop_target_signature,
)
from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.action_executor import ExecutionRecord
from lingpaw.safety.models import ActionKind, MatchPhase, SemanticAction, VerifyStatus
from lingpaw.safety.native_input_guard import NativeInputGuard
from lingpaw.safety.stop_signal import StopSignal
from lingpaw.safety.touch_guard import MockEmulatorDriver
from lingpaw.schemas.turn_directive import BoardPlacement, ItemAssignment, TurnDirective
from lingpaw.server.six_clocks import SixClocksLogger


class _NoopInputGuard(NativeInputGuard):
    """Deterministic test input guard immune to host physical mouse movement during pytest."""

    def __init__(self, stop_signal: StopSignal) -> None:
        super().__init__(stop_signal, cursor_pos_getter=lambda: (640, 360))
        self._noop_armed = False
        self._noop_tid = threading.get_ident()

    @property
    def is_armed(self) -> bool:
        return self._noop_armed

    @property
    def thread_ident(self) -> int | None:
        return self._noop_tid

    def start(self) -> None:
        return None

    def arm(self) -> None:
        self._noop_armed = True

    def disarm(self) -> None:
        self._noop_armed = False

    def stop(self, timeout: float = 2.0) -> None:
        self._noop_armed = False


class _ScriptedObserver:
    """Deterministic scripted ObservationSource for offline replay."""

    def __init__(self, states: list[ObservedGameState]) -> None:
        assert states, "ScriptedObserver requires at least one state"
        self._states = list(states)
        self._index = 0
        self.observe_calls = 0

    async def observe(self, *, force: bool = False) -> ObservedGameState:
        self.observe_calls += 1
        idx = min(self._index, len(self._states) - 1)
        state = self._states[idx]
        if self._index < len(self._states) - 1:
            self._index += 1
        return state


def _obs(
    phase: MatchPhase = MatchPhase.PVP_PREP,
    *,
    confidence: float = 0.95,
    stage_round: str | None = "3-2",
    t_rem_seconds: float | None = 22.0,
    gold: int | None = 20,
    hp: int | None = 85,
    level: int | None = 5,
    xp_progress: str | None = "4/20",
    board_count: int | None = None,
    shop_open: bool = True,
    shop_locked: bool = False,
    free_refresh_available: bool = False,
    shop_cards: list[ShopCard] | None = None,
    bench_units: list[SlotUnit] | None = None,
    board_units: list[BoardUnit] | None = None,
    item_slots: list[ItemSlot] | None = None,
    choice_cards: list[ChoiceCard] | None = None,
    popup_text: str | None = None,
    sensitive_detected: bool = False,
    summary: str = "",
) -> ObservedGameState:
    b_units = board_units or []
    return ObservedGameState(
        phase=phase,
        confidence=confidence,
        frame_width=1920,
        frame_height=1080,
        stage_round=stage_round,
        t_rem_seconds=t_rem_seconds,
        gold=gold,
        hp=hp,
        level=level,
        xp_progress=xp_progress,
        board_count=len(b_units) if board_count is None else board_count,
        shop_open=shop_open,
        shop_locked=shop_locked,
        free_refresh_available=free_refresh_available,
        shop_cards=shop_cards or [],
        bench_units=bench_units or [],
        board_units=b_units,
        item_slots=item_slots or [],
        choice_cards=choice_cards or [],
        popup_text=popup_text,
        sensitive_detected=sensitive_detected,
        summary=summary,
    )


def _offline_settings(
    *,
    base_url: str = "",
    api_key: str | None = None,
    fast_model: str = "auto/deepseek-v4.1-flash",
) -> LingPawSettings:
    return LingPawSettings(
        _env_file=None,  # type: ignore[call-arg]
        llm_base_url=base_url,
        llm_api_key=SecretStr(api_key) if api_key else None,
        fast_model=fast_model,
    )


def _make_runtime(
    driver: MockEmulatorDriver,
    holder: LatestObservationHolder,
) -> BrainRuntime:
    stop_signal = StopSignal()
    return BrainRuntime(
        driver=driver,
        snapshot_producer=holder.produce_snapshot,
        heartbeat_timeout_s=30.0,
        tap_hold_s=0.0,
        stop_signal=stop_signal,
        input_guard=_NoopInputGuard(stop_signal),
    )


def _ok_record(action_id: str = "act-1") -> ExecutionRecord:
    return ExecutionRecord(
        action_id=action_id,
        status=VerifyStatus.VERIFIED,
        cancel_reason=None,
        enqueued_at=1.0,
        dispatched_at=1.01,
        finished_at=1.02,
        fresh_capture_triggered=False,
        cleanup_clean=True,
        executor_thread_ident=1,
    )


# ---------------------------------------------------------------------------
# 1. Buy failure (Rejected) clears dependent plan without mutating tracker
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_buy_rejected_clears_plan_without_mutating_tracker(tmp_path: Path) -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    driver = MockEmulatorDriver()
    holder = LatestObservationHolder()
    runtime = _make_runtime(driver, holder)

    # Same state before and after click: gold unchanged (10 -> 10), card still in slot 0.
    shop_state = _obs(
        MatchPhase.PVP_PREP,
        stage_round="2-1",
        gold=10,
        level=3,
        board_units=[
            BoardUnit(row=0, col=3, name="贾克斯", star=1),
            BoardUnit(row=0, col=2, name="瑟提", star=1),
            BoardUnit(row=3, col=0, name="拉克丝", star=1),
        ],
        shop_cards=[ShopCard(slot=0, name="贾克斯", cost=2, empty=False)],
    )
    observer = _ScriptedObserver([shop_state, shop_state])
    planner = TurnDirectivePlanner(_offline_settings())
    engine = LocalRuleEngine(slot_map, rules)
    six_clocks = SixClocksLogger(tmp_path / "runs")

    orch = MatchOrchestrator(
        runtime=runtime,
        observer=observer,
        planner=planner,
        rule_engine=engine,
        six_clocks=six_clocks,
        match_id="test-reject",
        snapshot_holder=holder,
        uncertain_wait_s=0.0,
    )

    await runtime.start()
    try:
        runtime.authorize_single_match("replay")
        runtime.heartbeat_watchdog.disarm()

        # Pre-seed verified tracker snapshot to prove REJECTED does not mutate it.
        orch.board_tracker.commit_verified(
            _obs(MatchPhase.PVP_PREP, stage_round="2-1", gold=10, level=3)
        )
        before_verified_actions = orch.board_tracker.verified_actions

        outcome = await orch.step_once()
        assert outcome.action_name == "buy_shop_slot"
        assert outcome.verify_status is VerifyStatus.REJECTED
        assert orch.plan_clear_count == 1
        assert orch.board_tracker.verified_actions == before_verified_actions
        assert orch.board_tracker.gold == 10
    finally:
        await runtime.stop()


# ---------------------------------------------------------------------------
# 2. Uncertain NEVER blind-retries resource-spending actions; waits, re-observes,
#    and aborts after 2 consecutive Uncertains
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_uncertain_never_blind_retries_and_aborts_after_two(tmp_path: Path) -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    driver = MockEmulatorDriver()
    holder = LatestObservationHolder()
    runtime = _make_runtime(driver, holder)

    before_state = _obs(
        MatchPhase.PVP_PREP,
        stage_round="3-1",
        gold=12,
        level=4,
        board_units=[
            BoardUnit(row=0, col=3, name="贾克斯", star=1),
            BoardUnit(row=0, col=2, name="瑟提", star=1),
            BoardUnit(row=0, col=4, name="扎克", star=1),
            BoardUnit(row=3, col=0, name="拉克丝", star=1),
        ],
        shop_cards=[ShopCard(slot=0, name="贾克斯", cost=2, empty=False)],
    )
    # Ambiguous star-up flash / low confidence right after buy, and still low on re-observe
    uncertain_flash = _obs(
        MatchPhase.PVP_PREP,
        confidence=0.45,
        stage_round="3-1",
        gold=10,
        level=4,
        board_units=before_state.board_units,
        shop_cards=[ShopCard(slot=0, name="贾克斯", cost=2, empty=False)],
    )
    observer = _ScriptedObserver([before_state, uncertain_flash, uncertain_flash, before_state])
    planner = TurnDirectivePlanner(_offline_settings())
    engine = LocalRuleEngine(slot_map, rules)

    orch = MatchOrchestrator(
        runtime=runtime,
        observer=observer,
        planner=planner,
        rule_engine=engine,
        six_clocks=SixClocksLogger(tmp_path / "runs"),
        match_id="test-uncertain",
        snapshot_holder=holder,
        uncertain_wait_s=0.01,
    )

    await runtime.start()
    try:
        runtime.authorize_single_match("replay")
        runtime.heartbeat_watchdog.disarm()

        # First step dispatches 1 touch, sees UNCERTAIN -> waits & re-observes (NO retry touch!)
        # Re-observe is still UNCERTAIN -> 2nd consecutive UNCERTAIN -> aborts batch!
        outcome1 = await orch.step_once()
        assert outcome1.action_name == "buy_shop_slot"
        assert outcome1.verify_status is VerifyStatus.UNCERTAIN
        assert outcome1.aborted_batch is True
        assert orch.uncertain_tracker.consecutive_uncertain == 2
        assert orch.uncertain_tracker.should_abort_batch is True

        # Exactly ONE touch-down occurred (zero blind retries!).
        touch_downs = [ev for ev in driver.events if ev[1] == "touch_down"]
        assert len(touch_downs) == 1
        assert observer.observe_calls == 3  # before + after + re-observe

        # A follow-up tick on the same round MUST NOT emit another resource-spending buy/refresh/xp.
        outcome2 = await orch.step_once()
        assert outcome2.aborted_batch is True
        assert outcome2.action_name is None
        assert len([ev for ev in driver.events if ev[1] == "touch_down"]) == 1
    finally:
        await runtime.stop()


def test_uncertain_tracker_blocks_all_resource_spending_actions() -> None:
    tracker = UncertainTracker(max_consecutive=2)
    buy_act = SemanticAction(
        ActionKind.TAP, "buy_shop_slot", 100, 100, is_resource_or_irreversible=True
    )
    roll_act = SemanticAction(
        ActionKind.TAP, "refresh_shop", 100, 100, is_resource_or_irreversible=True
    )
    xp_act = SemanticAction(
        ActionKind.TAP, "buy_xp", 100, 100, is_resource_or_irreversible=True
    )
    move_act = SemanticAction(
        ActionKind.DRAG,
        "move_unit",
        100,
        100,
        end_x=200,
        end_y=200,
        is_resource_or_irreversible=False,
    )

    assert not tracker.is_blocked(buy_act)
    assert tracker.record(VerifyStatus.UNCERTAIN) is False
    assert tracker.is_blocked(buy_act) is True
    assert tracker.is_blocked(roll_act) is True
    assert tracker.is_blocked(xp_act) is True
    assert tracker.is_blocked(move_act) is False
    assert tracker.record(VerifyStatus.UNCERTAIN) is True
    assert tracker.should_abort_batch is True


# ---------------------------------------------------------------------------
# 3. Versioned 3-copy auto-star-up allows buying 3rd copy even with full 9-slot bench
# ---------------------------------------------------------------------------


def test_versioned_auto_star_up_allows_buy_with_full_bench() -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    assert rules.star_up_copies == 3
    assert rules.max_bench_slots == 9
    engine = LocalRuleEngine(slot_map, rules)

    # Full 9-slot bench containing 2 one-star copies of 贾克斯 + 7 other units.
    full_bench = [
        SlotUnit(slot=0, name="贾克斯", star=1),
        SlotUnit(slot=1, name="贾克斯", star=1),
        SlotUnit(slot=2, name="瑟提", star=1),
        SlotUnit(slot=3, name="扎克", star=1),
        SlotUnit(slot=4, name="波比", star=1),
        SlotUnit(slot=5, name="劫", star=1),
        SlotUnit(slot=6, name="拉克丝", star=1),
        SlotUnit(slot=7, name="妮蔻", star=1),
        SlotUnit(slot=8, name="艾克", star=1),
    ]
    obs = _obs(
        MatchPhase.PVP_PREP,
        gold=10,
        level=2,
        board_units=[
            BoardUnit(row=0, col=3, name="俄洛伊", star=1),
            BoardUnit(row=0, col=4, name="约里克", star=1),
        ],
        bench_units=full_bench,
        shop_cards=[
            # target with 0 owned -> blocked on full bench
            ShopCard(slot=0, name="萨勒芬妮", cost=1, empty=False),
            # 2 owned 1-stars -> auto star-up allowed even on full bench
            ShopCard(slot=1, name="贾克斯", cost=2, empty=False),
        ],
    )
    directive = TurnDirective(
        target_units=["萨勒芬妮", "贾克斯"],
        gold_floor=0,
        target_level=2,
        pet_comment="追二星贾克斯！",
    )

    decision = engine.decide(obs, directive, grant_active=True)
    assert len(decision.steps) == 1
    step = decision.steps[0]
    assert step.action.name == "buy_shop_slot"
    assert step.meta["slot"] == 1
    assert step.meta["name"] == "贾克斯"
    assert step.meta["auto_star_up"] is True

    # Without 2 owned 1-star copies (only 1 owned), full bench blocks buying.
    obs_no_starup = obs.model_copy(
        update={
            "bench_units": [
                SlotUnit(slot=0, name="贾克斯", star=1),
                *full_bench[1:9],
            ][:9],
        }
    )
    # Replace slot 1 so only 1 copy of 贾克斯 exists.
    fixed_bench = [
        SlotUnit(slot=1, name="阿狸", star=1) if u.slot == 1 else u
        for u in obs_no_starup.bench_units
    ]
    obs_no_starup = obs.model_copy(update={"bench_units": fixed_bench})
    dec2 = engine.decide(obs_no_starup, directive, grant_active=True)
    assert not any(s.action.name == "buy_shop_slot" for s in dec2.steps)


# ---------------------------------------------------------------------------
# 4. Over-cap retreats non-core unit to bench; full bench + core-only NEVER sells core units
# ---------------------------------------------------------------------------


def test_overcap_retreats_non_core_and_never_blind_sells_core() -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    engine = LocalRuleEngine(slot_map, rules)

    directive = TurnDirective(
        target_units=["贾克斯", "拉克丝", "瑟提"],
        gold_floor=10,
        target_level=3,
        pet_comment="保护核心卡！",
    )

    # Case A: board_count=4 > level=3, bench has empty slot -> retreat non-core 亚索 to bench.
    obs_retreat = _obs(
        MatchPhase.PVP_PREP,
        level=3,
        board_count=4,
        board_units=[
            BoardUnit(row=0, col=2, name="贾克斯", star=2),
            BoardUnit(row=0, col=3, name="瑟提", star=2),
            BoardUnit(row=3, col=0, name="拉克丝", star=1),
            BoardUnit(row=1, col=5, name="亚索", star=1),  # non-core!
        ],
        bench_units=[SlotUnit(slot=0, name="波比", star=1)],
    )
    dec_a = engine.decide(obs_retreat, directive, grant_active=True)
    assert len(dec_a.steps) == 1
    assert dec_a.steps[0].action.name == "move_unit"
    assert dec_a.steps[0].meta["src_kind"] == "board"
    assert dec_a.steps[0].meta["dst_kind"] == "bench"
    assert dec_a.steps[0].meta["unit_name"] == "亚索"

    # Case B: board_count=4 > level=3, bench FULL (9/9) & all core -> ZERO sell!
    full_bench = [SlotUnit(slot=i, name=f"备战{i}", star=1) for i in range(9)]
    obs_core_only = _obs(
        MatchPhase.PVP_PREP,
        level=3,
        board_count=4,
        board_units=[
            BoardUnit(row=0, col=2, name="贾克斯", star=2),
            BoardUnit(row=0, col=3, name="瑟提", star=1),
            BoardUnit(row=3, col=0, name="拉克丝", star=1),
            BoardUnit(row=0, col=4, name="贾克斯", star=1),
        ],
        bench_units=full_bench,
    )
    dec_b = engine.decide(obs_core_only, directive, grant_active=True)
    assert dec_b.steps == ()
    assert "core_protected" in dec_b.reason


# ---------------------------------------------------------------------------
# 5. Consumable (装备拆卸器) & 窃贼手套 units strictly skipped by equip_item
# ---------------------------------------------------------------------------


def test_equip_item_skips_consumables_and_thief_gloves_units() -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    engine = LocalRuleEngine(slot_map, rules)

    directive = TurnDirective(
        target_units=["贾克斯", "瑟提"],
        gold_floor=50,
        target_level=2,
        item_plan=[
            ItemAssignment(item="装备拆卸器", unit="贾克斯", priority=1),
            ItemAssignment(item="正义之手", unit="瑟提", priority=2),
        ],
        pet_comment="安全穿装！",
    )

    # Consumable + Thief's Gloves item + unit wearing Thief's Gloves -> skipped;
    # only completed 正义之手 equipped onto eligible unit 贾克斯.
    obs = _obs(
        MatchPhase.PVP_PREP,
        gold=10,
        level=2,
        board_units=[
            BoardUnit(row=0, col=2, name="瑟提", star=2, item_count=1, has_thief_gloves=True),
            BoardUnit(row=0, col=3, name="贾克斯", star=2, item_count=0, has_thief_gloves=False),
        ],
        item_slots=[
            ItemSlot(slot=0, name="装备拆卸器", category=ItemCategory.CONSUMABLE),
            ItemSlot(slot=1, name="窃贼手套", category=ItemCategory.THIEF_GLOVES),
            ItemSlot(slot=2, name="正义之手", category=ItemCategory.COMPLETED),
        ],
    )
    dec = engine.decide(obs, directive, grant_active=True)
    assert len(dec.steps) == 1
    step = dec.steps[0]
    assert step.action.name == "equip_item"
    assert step.meta["item_name"] == "正义之手"
    assert step.meta["target_unit"] == "贾克斯"

    # When ONLY consumables exist or all board units have Thief's Gloves -> zero equip_item!
    obs_no_valid = obs.model_copy(
        update={
            "item_slots": [
                ItemSlot(slot=0, name="装备拆卸器", category=ItemCategory.CONSUMABLE),
                ItemSlot(slot=1, name="窃贼手套", category=ItemCategory.THIEF_GLOVES),
            ]
        }
    )
    dec_none = engine.decide(obs_no_valid, directive, grant_active=True)
    assert not any(s.action.name == "equip_item" for s in dec_none.steps)


# ---------------------------------------------------------------------------
# 6. t_rem <= 10.0s blocks refresh_shop; t_rem <= 4.0s freezes except empty-board deploy
# ---------------------------------------------------------------------------


def test_t_rem_pruning_blocks_refresh_and_freezes_except_emergency_deploy() -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    engine = LocalRuleEngine(slot_map, rules)
    directive = TurnDirective(
        target_units=["贾克斯"],
        gold_floor=10,
        target_level=5,
        pet_comment="倒计时剪枝！",
    )

    # t_rem = 9.5s (<= 10.0s): no matching shop card, plenty of gold -> NEVER emit refresh_shop!
    obs_le10 = _obs(
        MatchPhase.PVP_PREP,
        t_rem_seconds=9.5,
        gold=30,
        level=5,
        board_units=[BoardUnit(row=0, col=i, name=f"棋子{i}", star=1) for i in range(5)],
        shop_cards=[ShopCard(slot=0, name="无关卡", cost=1, empty=False)],
    )
    dec_le10 = engine.decide(obs_le10, directive, grant_active=True)
    assert dec_le10.steps == ()

    # t_rem = 15.0s (> 10.0s): same state allows refresh_shop!
    dec_gt10 = engine.decide(
        obs_le10.model_copy(update={"t_rem_seconds": 15.0}),
        directive,
        grant_active=True,
    )
    assert len(dec_gt10.steps) == 1
    assert dec_gt10.steps[0].action.name == "refresh_shop"

    # t_rem = 3.5s (<= 4.0s) with FULL board -> freezes ALL actions (including buying!)
    obs_freeze = _obs(
        MatchPhase.PVP_PREP,
        t_rem_seconds=3.5,
        gold=30,
        level=2,
        board_units=[
            BoardUnit(row=0, col=2, name="瑟提", star=1),
            BoardUnit(row=0, col=3, name="扎克", star=1),
        ],
        shop_cards=[ShopCard(slot=0, name="贾克斯", cost=2, empty=False)],
    )
    dec_freeze = engine.decide(obs_freeze, directive, grant_active=True)
    assert dec_freeze.steps == ()
    assert dec_freeze.reason == "t_rem_freeze"

    # t_rem = 3.5s (<= 4.0s) with EMPTY board slot -> allows emergency bench->board deploy!
    obs_emergency = obs_freeze.model_copy(
        update={
            "level": 3,
            "board_count": 2,
            "bench_units": [SlotUnit(slot=0, name="贾克斯", star=2)],
        }
    )
    dec_emg = engine.decide(obs_emergency, directive, grant_active=True)
    assert len(dec_emg.steps) == 1
    assert dec_emg.steps[0].action.name == "move_unit"
    assert dec_emg.steps[0].meta["src_kind"] == "bench"
    assert dec_emg.steps[0].meta["dst_kind"] == "board"


# ---------------------------------------------------------------------------
# 7. DISCONNECTED -> confirm_reconnect -> FullRecalibration clears old TurnDirective
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disconnected_reconnect_triggers_full_recalibration(tmp_path: Path) -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    driver = MockEmulatorDriver()
    holder = LatestObservationHolder()
    runtime = _make_runtime(driver, holder)

    prep_round = _obs(
        MatchPhase.PVP_PREP,
        stage_round="3-2",
        gold=20,
        level=5,
        board_units=[BoardUnit(row=0, col=i, name=f"棋子{i}", star=1) for i in range(5)],
    )
    disconnected = _obs(MatchPhase.DISCONNECTED, stage_round="3-2", popup_text="连接已断开，请重连")
    reconnected_combat = _obs(MatchPhase.COMBAT, stage_round="3-2")

    observer = _ScriptedObserver(
        [
            prep_round,  # Step 1: gets TurnDirective for 3-2
            disconnected,  # Step 2 before: DISCONNECTED -> confirm_reconnect
            reconnected_combat,  # Step 2 after: verifies reconnect transitioned phase
            reconnected_combat,  # Step 3: triggers FullRecalibration clearing old directive!
        ]
    )

    plan_calls = 0

    class _CountingPlanner(TurnDirectivePlanner):
        async def plan_turn(self, obs: ObservedGameState, r: Any) -> TurnDirective:
            nonlocal plan_calls
            plan_calls += 1
            return TurnDirective(
                target_units=["贾克斯"],
                gold_floor=50,
                target_level=5,
                pet_comment=f"第{plan_calls}次规划",
            )

    orch = MatchOrchestrator(
        runtime=runtime,
        observer=observer,
        planner=_CountingPlanner(_offline_settings()),
        rule_engine=LocalRuleEngine(slot_map, rules),
        six_clocks=SixClocksLogger(tmp_path / "runs"),
        match_id="test-reconnect",
        snapshot_holder=holder,
        uncertain_wait_s=0.0,
    )

    await runtime.start()
    try:
        runtime.authorize_single_match("replay")
        runtime.heartbeat_watchdog.disarm()

        # Step 1: prep round acquires directive.
        await orch.step_once()
        assert orch.current_directive is not None
        assert plan_calls == 1

        # Step 2: DISCONNECTED emits confirm_reconnect and flags pending recalibration.
        out_disc = await orch.step_once()
        assert out_disc.action_name == "confirm_reconnect"
        assert out_disc.verify_status is VerifyStatus.VERIFIED

        # Step 3: returning to normal phase executes FullRecalibration & clears old directive!
        out_recal = await orch.step_once()
        assert out_recal.recalibrated is True
        assert orch.recalibration_count == 1
        assert orch.current_directive is None
    finally:
        await runtime.stop()


# ---------------------------------------------------------------------------
# 8. PAUSED_UNKNOWN emits 0 actions & waits for resume; HARD_STOPPED stops & revokes grant
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paused_unknown_and_hard_stopped_safety_gates(tmp_path: Path) -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    driver = MockEmulatorDriver()
    holder = LatestObservationHolder()
    runtime = _make_runtime(driver, holder)

    unknown_state = _obs(MatchPhase.PAUSED_UNKNOWN, confidence=0.30, summary="unknown modal")
    combat_state = _obs(MatchPhase.COMBAT, stage_round="2-3")
    payment_state = _obs(
        MatchPhase.HARD_STOPPED,
        confidence=0.98,
        popup_text="购买点券 微信支付",
        sensitive_detected=True,
    )

    observer = _ScriptedObserver([unknown_state, combat_state, combat_state, payment_state])
    orch = MatchOrchestrator(
        runtime=runtime,
        observer=observer,
        planner=TurnDirectivePlanner(_offline_settings()),
        rule_engine=LocalRuleEngine(slot_map, rules),
        six_clocks=SixClocksLogger(tmp_path / "runs"),
        match_id="test-safety",
        snapshot_holder=holder,
        uncertain_wait_s=0.0,
    )

    await runtime.start()
    try:
        runtime.authorize_single_match("replay")
        runtime.heartbeat_watchdog.disarm()

        # PAUSED_UNKNOWN -> 0 actions emitted!
        out1 = await orch.step_once()
        assert out1.paused is True
        assert out1.action_name is None
        assert orch.is_paused is True
        assert len(driver.events) == 0

        # Still paused even when next frame arrives until human explicitly resumes.
        out2 = await orch.step_once()
        assert out2.paused is True
        assert len(driver.events) == 0

        # Human resumes -> normal observation resumes.
        orch.resume_from_pause("human_confirmed")
        out3 = await orch.step_once()
        assert out3.paused is False
        assert out3.phase is MatchPhase.COMBAT

        # HARD_STOPPED -> immediate StopSignal + SingleMatchGrant revoked + 0 actions!
        out4 = await orch.step_once()
        assert out4.hard_stopped is True
        assert out4.stopped is True
        assert runtime.stop_signal.is_stopped is True
        assert runtime.grant_manager.current_grant() is None
        assert runtime.current_phase is MatchPhase.HARD_STOPPED
        assert len(driver.events) == 0
    finally:
        await runtime.stop()


# ---------------------------------------------------------------------------
# 9. pet_comment > 120 chars clamped & validated; LLM timeout -> deterministic fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_planner_clamps_long_pet_comment_and_falls_back_on_timeout() -> None:
    rules = load_rules_snapshot()
    obs = _obs(
        MatchPhase.PVP_PREP,
        stage_round="3-2",
        gold=34,
        level=6,
        board_units=[BoardUnit(row=0, col=3, name="贾克斯", star=2)],
    )
    captured_payloads: list[dict[str, Any]] = []
    secret_key = "sk-super-secret-do-not-leak-987654"

    # A. Overlong pet_comment (> 120 chars) is clamped cleanly before strict validation.
    long_comment = "灵爪全力冲刺！" * 40  # 280 chars > 120

    def _long_comment_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "target_units": ["贾克斯", "拉克丝"],
                                    "gold_floor": 30,
                                    "target_level": 7,
                                    "board_plan": [{"unit": "贾克斯", "row": 0, "col": 3}],
                                    "item_plan": [],
                                    "pet_comment": long_comment,
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    settings = _offline_settings(base_url="http://127.0.0.1:18080/v1", api_key=secret_key)
    planner = TurnDirectivePlanner(
        settings,
        timeout_s=4.0,
        transport=httpx.MockTransport(_long_comment_handler),
    )
    directive = await planner.plan_turn(obs, rules)
    assert len(directive.pet_comment) <= 120
    assert directive.target_units == ["贾克斯", "拉克丝"]
    assert captured_payloads[0]["reasoning_effort"] == "none"

    # B. Timeout triggers deterministic fallback without raising!
    async def _slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.3)
        return httpx.Response(200, json={})

    slow_planner = TurnDirectivePlanner(
        settings,
        timeout_s=0.05,
        transport=httpx.MockTransport(_slow_handler),
    )
    fallback = await slow_planner.plan_turn(obs, rules)
    expected = fallback_turn_directive(obs, rules)
    assert fallback.target_units == expected.target_units
    assert fallback.gold_floor == expected.gold_floor
    assert len(fallback.pet_comment) <= 120

    # C. plan_choice falls back deterministically to index 0 on timeout.
    choice_obs = _obs(
        MatchPhase.AUGMENT_OR_ANVIL,
        choice_cards=[
            ChoiceCard(index=0, title="珠光莲花", description="技能可暴击"),
            ChoiceCard(index=1, title="升级咯", description="升级送经验"),
            ChoiceCard(index=2, title="利滚利", description="利息上限提高"),
        ],
    )
    choice = await slow_planner.plan_choice(choice_obs, rules)
    assert isinstance(choice, ChoiceDecision)
    assert choice.choice_index == 0
    assert len(choice.reason) <= 120


# ---------------------------------------------------------------------------
# 10. End-to-end synthetic single-match replay:
#     AUTHORIZED -> LOBBY -> QUEUE_ACCEPT -> AUGMENT -> PVE_PREP -> PVP_PREP
#     -> COMBAT -> END_SCREEN -> IDLE (SixClocks JSONL + grant revoked + no requeue!)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_end_to_end_synthetic_single_match_replay(tmp_path: Path) -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    driver = MockEmulatorDriver()
    holder = LatestObservationHolder()
    runtime = _make_runtime(driver, holder)
    six_clocks = SixClocksLogger(tmp_path / "runs")

    # Scripted state transitions for each observe() call (before/after each action):
    lobby = _obs(MatchPhase.LOBBY, stage_round="lobby")
    searching = _obs(MatchPhase.QUEUE_SEARCHING, stage_round="queue")
    accept = _obs(MatchPhase.QUEUE_ACCEPT, stage_round="queue")
    loading = _obs(MatchPhase.LOADING, stage_round="loading")
    augment = _obs(
        MatchPhase.AUGMENT_OR_ANVIL,
        stage_round="2-1",
        choice_cards=[
            ChoiceCard(index=0, title="舞者之徽", description="获得舞者纹章"),
            ChoiceCard(index=1, title="黄金门票", description="刷新有几率免费"),
            ChoiceCard(index=2, title="治疗法球", description="击杀回复生命"),
        ],
    )
    pve_before = _obs(
        MatchPhase.PVE_PREP,
        stage_round="1-2",
        t_rem_seconds=20.0,
        gold=6,
        level=1,
        board_units=[],
        bench_units=[SlotUnit(slot=0, name="贾克斯", star=1)],
        shop_cards=[ShopCard(slot=0, name="贾克斯", cost=2, empty=False)],
    )
    pve_after_deploy = _obs(
        MatchPhase.PVE_PREP,
        stage_round="1-2",
        t_rem_seconds=18.0,
        gold=6,
        level=1,
        board_units=[BoardUnit(row=0, col=3, name="贾克斯", star=1)],
        bench_units=[],
        shop_cards=[ShopCard(slot=0, name="贾克斯", cost=2, empty=False)],
    )
    pvp_before_buy = _obs(
        MatchPhase.PVP_PREP,
        stage_round="2-1",
        t_rem_seconds=22.0,
        gold=10,
        level=1,
        board_units=[BoardUnit(row=0, col=3, name="贾克斯", star=1)],
        bench_units=[],
        shop_cards=[ShopCard(slot=0, name="贾克斯", cost=2, empty=False)],
    )
    pvp_after_buy = _obs(
        MatchPhase.PVP_PREP,
        stage_round="2-1",
        t_rem_seconds=20.0,
        gold=8,
        level=1,
        board_units=[BoardUnit(row=0, col=3, name="贾克斯", star=1)],
        bench_units=[SlotUnit(slot=0, name="贾克斯", star=1)],
        shop_cards=[ShopCard(slot=0, name="", cost=0, empty=True)],
    )
    combat = _obs(MatchPhase.COMBAT, stage_round="2-1")
    end_screen = _obs(MatchPhase.END_SCREEN, stage_round="end")
    returned_lobby = _obs(MatchPhase.LOBBY, stage_round="lobby")

    scripted_states = [
        lobby,  # step 1 before -> click_start_match
        searching,  # step 1 after -> VERIFIED
        accept,  # step 2 before -> click_accept_queue
        loading,  # step 2 after -> VERIFIED
        augment,  # step 3 before -> pick_choice
        pve_before,  # step 3 after -> VERIFIED
        pve_before,  # step 4 before -> move_unit (bench -> board)
        pve_after_deploy,  # step 4 after -> VERIFIED
        pvp_before_buy,  # step 5 before -> buy_shop_slot
        pvp_after_buy,  # step 5 after -> VERIFIED
        combat,  # step 6: COMBAT wait (0 actions)
        end_screen,  # step 7 before -> end_return_lobby
        returned_lobby,  # step 7 after -> VERIFIED + grant revoked -> IDLE!
        returned_lobby,  # step 8 (explicit extra check): LOBBY without grant -> refuses requeue!
    ]

    observer = _ScriptedObserver(scripted_states)
    orch = MatchOrchestrator(
        runtime=runtime,
        observer=observer,
        planner=TurnDirectivePlanner(_offline_settings()),
        rule_engine=LocalRuleEngine(slot_map, rules),
        six_clocks=six_clocks,
        match_id="synthetic-e2e-001",
        snapshot_holder=holder,
        uncertain_wait_s=0.0,
    )

    await runtime.start()
    try:
        runtime.authorize_single_match("e2e_replay")
        runtime.heartbeat_watchdog.disarm()
        assert runtime.current_phase is MatchPhase.AUTHORIZED

        summary = await orch.run_match(max_steps=20, max_minutes=2.0)
        assert summary.completed is True
        assert summary.stopped is False
        assert summary.hard_stopped is False
        assert summary.final_phase is MatchPhase.IDLE
        assert summary.actions_dispatched == 6
        assert summary.verify_counts.get("verified") == 6

        # SingleMatchGrant MUST be revoked on END_SCREEN!
        assert runtime.grant_manager.current_grant() is None
        assert runtime.current_phase is MatchPhase.IDLE

        # Verify SixClocksLogger JSONL output has all 6 actions and valid structure.
        log_file = six_clocks.log_path("synthetic-e2e-001")
        assert log_file.exists()
        lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert len(lines) == 6
        assert [row["action_name"] for row in lines] == [
            "click_start_match",
            "click_accept_queue",
            "pick_choice",
            "move_unit",
            "buy_shop_slot",
            "end_return_lobby",
        ]
        assert all(row["verify_status"] == "verified" for row in lines)
        assert all(row["t_verified_ms"] is not None for row in lines)

        # Post-match LOBBY check: refuses to requeue because grant is revoked!
        downs_before = len([ev for ev in driver.events if ev[1] == "touch_down"])
        post_outcome = await orch.step_once()
        assert post_outcome.action_name is None
        assert len([ev for ev in driver.events if ev[1] == "touch_down"]) == downs_before
        assert runtime.touch_guard.active_contacts == frozenset()
    finally:
        await runtime.stop()


# ---------------------------------------------------------------------------
# Extra unit tests: FourStateVerifier tightened conjunctions across all action types
# ---------------------------------------------------------------------------


def test_four_state_verifier_tightened_conjunctions() -> None:
    verifier = FourStateVerifier()
    rec = _ok_record()

    # refresh_shop: gold -2 AND cards changed -> VERIFIED; unchanged -> REJECTED
    refresh_step = PlannedStep(
        action=SemanticAction(
            ActionKind.TAP, "refresh_shop", 100, 100, is_resource_or_irreversible=True
        ),
        expected_phase=MatchPhase.PVP_PREP,
        target_identity=phase_target_signature(MatchPhase.PVP_PREP),
        ttl_s=2.0,
        meta={"cost": 2, "free_refresh": False},
    )
    b_roll = _obs(gold=10, shop_cards=[ShopCard(slot=0, name="A", cost=1)])
    a_roll_ok = _obs(gold=8, shop_cards=[ShopCard(slot=0, name="B", cost=2)])
    a_roll_partial = _obs(gold=8, shop_cards=[ShopCard(slot=0, name="A", cost=1)])
    assert verifier.verify(refresh_step, b_roll, a_roll_ok, rec) is VerifyStatus.VERIFIED
    assert verifier.verify(refresh_step, b_roll, b_roll, rec) is VerifyStatus.REJECTED
    assert verifier.verify(refresh_step, b_roll, a_roll_partial, rec) is VerifyStatus.UNCERTAIN

    # buy_xp: gold -4 AND (level+1 OR xp changed) -> VERIFIED
    xp_step = PlannedStep(
        action=SemanticAction(ActionKind.TAP, "buy_xp", 100, 100, is_resource_or_irreversible=True),
        expected_phase=MatchPhase.PVP_PREP,
        target_identity=phase_target_signature(MatchPhase.PVP_PREP),
        ttl_s=2.0,
        meta={"cost": 4},
    )
    b_xp = _obs(gold=10, level=4, xp_progress="4/10")
    a_xp_prog = _obs(gold=6, level=4, xp_progress="8/10")
    a_xp_lvl = _obs(gold=6, level=5, xp_progress="0/20")
    assert verifier.verify(xp_step, b_xp, a_xp_prog, rec) is VerifyStatus.VERIFIED
    assert verifier.verify(xp_step, b_xp, a_xp_lvl, rec) is VerifyStatus.VERIFIED
    assert verifier.verify(xp_step, b_xp, b_xp, rec) is VerifyStatus.REJECTED

    # sell_unit: slot emptied AND gold_delta >= 1 -> VERIFIED
    sell_step = PlannedStep(
        action=SemanticAction(
            ActionKind.DRAG,
            "sell_unit",
            100,
            100,
            end_x=500,
            end_y=900,
            is_resource_or_irreversible=True,
        ),
        expected_phase=MatchPhase.PVP_PREP,
        target_identity=phase_target_signature(MatchPhase.PVP_PREP),
        ttl_s=2.0,
        meta={"src_kind": "board", "src_row": 0, "src_col": 1},
    )
    b_sell = _obs(gold=5, board_units=[BoardUnit(row=0, col=1, name="亚索", star=1)])
    a_sell = _obs(gold=6, board_units=[])
    assert verifier.verify(sell_step, b_sell, a_sell, rec) is VerifyStatus.VERIFIED
    assert verifier.verify(sell_step, b_sell, b_sell, rec) is VerifyStatus.REJECTED

    # equip_item: item count decreased AND target item_count increased -> VERIFIED
    equip_step = PlannedStep(
        action=SemanticAction(
            ActionKind.DRAG,
            "equip_item",
            50,
            200,
            end_x=500,
            end_y=500,
            is_resource_or_irreversible=True,
        ),
        expected_phase=MatchPhase.PVP_PREP,
        target_identity=phase_target_signature(MatchPhase.PVP_PREP),
        ttl_s=2.0,
        meta={"item_slot": 0, "item_name": "正义之手", "target_row": 0, "target_col": 3},
    )
    b_eq = _obs(
        board_units=[BoardUnit(row=0, col=3, name="贾克斯", star=2, item_count=0)],
        item_slots=[ItemSlot(slot=0, name="正义之手", category=ItemCategory.COMPLETED)],
    )
    a_eq = _obs(
        board_units=[BoardUnit(row=0, col=3, name="贾克斯", star=2, item_count=1)],
        item_slots=[],
    )
    assert verifier.verify(equip_step, b_eq, a_eq, rec) is VerifyStatus.VERIFIED
    assert verifier.verify(equip_step, b_eq, b_eq, rec) is VerifyStatus.REJECTED

    # buy_shop_slot: CANCELLED execution record always returns CANCELLED
    buy_step = PlannedStep(
        action=SemanticAction(
            ActionKind.TAP, "buy_shop_slot", 100, 100, is_resource_or_irreversible=True
        ),
        expected_phase=MatchPhase.PVP_PREP,
        target_identity=shop_target_signature(ShopCard(slot=0, name="贾克斯", cost=2)),
        ttl_s=2.0,
        meta={"slot": 0, "name": "贾克斯", "cost": 2},
    )
    cancelled_rec = ExecutionRecord(
        action_id="act-c",
        status=VerifyStatus.CANCELLED,
        cancel_reason="stale_target",
        enqueued_at=1.0,
        dispatched_at=None,
        finished_at=1.01,
        fresh_capture_triggered=True,
        cleanup_clean=True,
        executor_thread_ident=1,
    )
    assert verifier.verify(buy_step, b_roll, a_roll_ok, cancelled_rec) is VerifyStatus.CANCELLED


def test_board_placement_preference_on_deploy() -> None:
    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    engine = LocalRuleEngine(slot_map, rules)
    directive = TurnDirective(
        target_units=["拉克丝"],
        gold_floor=10,
        target_level=2,
        board_plan=[BoardPlacement(unit="拉克丝", row=3, col=6)],
        pet_comment="后排站角！",
    )
    obs = _obs(
        MatchPhase.PVP_PREP,
        level=2,
        board_units=[BoardUnit(row=0, col=3, name="贾克斯", star=1)],
        bench_units=[SlotUnit(slot=0, name="拉克丝", star=1)],
    )
    dec = engine.decide(obs, directive, grant_active=True)
    assert len(dec.steps) == 1
    assert dec.steps[0].action.name == "move_unit"
    assert dec.steps[0].meta["dst_row"] == 3
    assert dec.steps[0].meta["dst_col"] == 6
