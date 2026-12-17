"""M3/M4A single-match orchestrator wiring BrainRuntime, perception, planner, and verifier."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

import uvicorn

from lingpaw.agent.planner import TurnDirectivePlanner
from lingpaw.agent.rule_engine import LocalRuleEngine, PlannedStep
from lingpaw.agent.verifier import FourStateVerifier, UncertainTracker
from lingpaw.config import LingPawSettings, get_settings
from lingpaw.drivers.mumu_ipc import MuMuIpcDriver
from lingpaw.logging_redaction import configure_logging
from lingpaw.perception.change_gate import ChangeGate
from lingpaw.perception.models import (
    ObservedGameState,
    build_state_snapshot,
    load_rules_snapshot,
    load_slot_map,
)
from lingpaw.perception.observer import HybridGameObserver, SafeAnchorResolver
from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.models import (
    ActionEnvelope,
    MatchPhase,
    StateSnapshot,
    VerifyStatus,
)
from lingpaw.schemas.turn_directive import TurnDirective
from lingpaw.server.six_clocks import SixClocksEntry, SixClocksLogger, monotonic_ms
from lingpaw.server.ws_server import BrainApp, create_brain_app

logger = logging.getLogger(__name__)


@runtime_checkable
class ObservationSource(Protocol):
    """Async observation source returning structured `ObservedGameState` frames."""

    async def observe(self, *, force: bool = False) -> ObservedGameState: ...


class LatestObservationHolder:
    """Thread-safe bridge turning the latest ObservedGameState into a StateSnapshot."""

    def __init__(self, initial: ObservedGameState | None = None) -> None:
        self._lock = threading.Lock()
        self._latest: ObservedGameState | None = initial

    def update(self, obs: ObservedGameState) -> None:
        with self._lock:
            self._latest = obs

    def get(self) -> ObservedGameState | None:
        with self._lock:
            return self._latest

    def produce_snapshot(self, frame_id: int, state_revision: int) -> StateSnapshot:
        obs = self.get()
        now = time.monotonic()
        if obs is None:
            return StateSnapshot(
                frame_id=frame_id,
                state_revision=state_revision,
                phase=MatchPhase.IDLE,
                captured_at_monotonic=now,
            )
        return build_state_snapshot(
            obs,
            frame_id=frame_id,
            state_revision=state_revision,
            captured_at_monotonic=now,
        )


class LiveObservationSource:
    """Live MuMu 12 IPC frame capture + ChangeGate + HybridGameObserver source."""

    def __init__(
        self,
        driver: MuMuIpcDriver,
        observer: HybridGameObserver,
        *,
        change_gate: ChangeGate | None = None,
    ) -> None:
        self._driver = driver
        self._observer = observer
        self._gate = change_gate if change_gate is not None else ChangeGate()
        self._cached_obs: ObservedGameState | None = None

    async def observe(self, *, force: bool = False) -> ObservedGameState:
        bgr, _width, _height = await asyncio.to_thread(self._driver.capture_bgr)
        should_obs, _mae = self._gate.should_observe(bgr, force=force or self._cached_obs is None)
        if not should_obs and self._cached_obs is not None:
            return self._cached_obs
        obs = await self._observer.observe_frame(bgr)
        self._cached_obs = obs
        return obs


@dataclass
class BoardTracker:
    """Verified-state tracker updated ONLY on VERIFIED outcomes (never mutated on REJECTED)."""

    last_verified_obs: ObservedGameState | None = None
    verified_actions: int = 0
    gold: int | None = None
    level: int | None = None
    owned_units: tuple[str, ...] = ()

    def commit_verified(self, obs: ObservedGameState) -> None:
        self.last_verified_obs = obs
        self.verified_actions += 1
        self.gold = obs.gold
        self.level = obs.level
        self.owned_units = tuple(
            [u.name for u in obs.board_units] + [u.name for u in obs.bench_units]
        )

    def clear(self) -> None:
        self.last_verified_obs = None
        self.gold = None
        self.level = None
        self.owned_units = ()


@dataclass(frozen=True)
class StepOutcome:
    """Result of one MatchOrchestrator.step_once() tick."""

    phase: MatchPhase
    action_name: str | None = None
    verify_status: VerifyStatus | None = None
    paused: bool = False
    stopped: bool = False
    hard_stopped: bool = False
    match_completed: bool = False
    aborted_batch: bool = False
    recalibrated: bool = False


@dataclass(frozen=True)
class MatchRunSummary:
    """Summary returned by MatchOrchestrator.run_match()."""

    match_id: str
    steps_executed: int
    actions_dispatched: int
    completed: bool
    stopped: bool
    hard_stopped: bool
    final_phase: MatchPhase
    verify_counts: dict[str, int] = field(default_factory=dict)


def _default_match_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"match-{stamp}-{uuid.uuid4().hex[:6]}"


class MatchOrchestrator:
    """Coordinates BrainRuntime, perception, LLM TurnDirective, rule engine, and verifier.

    100% of touch actions flow through ``BrainRuntime.planner.submit_envelope`` ->
    ``SingleConsumerActionExecutor`` -> ``IdempotentTouchGuard`` (zero bypasses).
    """

    def __init__(
        self,
        *,
        runtime: BrainRuntime,
        observer: ObservationSource,
        planner: TurnDirectivePlanner,
        rule_engine: LocalRuleEngine,
        verifier: FourStateVerifier | None = None,
        six_clocks: SixClocksLogger | None = None,
        ws_app: BrainApp | None = None,
        match_id: str | None = None,
        snapshot_holder: LatestObservationHolder | None = None,
        uncertain_wait_s: float = 0.2,
        post_action_settle_s: float = 0.0,
        max_consecutive_uncertain: int = 2,
    ) -> None:
        if uncertain_wait_s < 0.0:
            raise ValueError(f"uncertain_wait_s must be >= 0.0, got {uncertain_wait_s}")
        if post_action_settle_s < 0.0:
            raise ValueError(f"post_action_settle_s must be >= 0.0, got {post_action_settle_s}")

        self._runtime = runtime
        self._observer = observer
        self._planner = planner
        self._rule_engine = rule_engine
        self._verifier = verifier if verifier is not None else FourStateVerifier()
        self._six_clocks = six_clocks
        self._ws_app = ws_app
        self._match_id = match_id or _default_match_id()
        self._snapshot_holder = snapshot_holder
        self._uncertain_wait_s = uncertain_wait_s
        self._post_action_settle_s = post_action_settle_s

        self._uncertain_tracker = UncertainTracker(max_consecutive=max_consecutive_uncertain)
        self._board_tracker = BoardTracker()
        self._current_directive: TurnDirective | None = None
        self._directive_round_id: str | None = None
        self._round_id: str = "init"
        self._paused = False
        self._pending_recalibration = False
        self._recalibration_count = 0
        self._plan_clear_count = 0
        self._aborted_batch_round_id: str | None = None
        self._pending_dependent_steps: list[PlannedStep] = []
        self._carousel_tick = 0
        self._last_broadcast_phase: MatchPhase | None = None

    @property
    def match_id(self) -> str:
        return self._match_id

    @property
    def round_id(self) -> str:
        return self._round_id

    @property
    def current_directive(self) -> TurnDirective | None:
        return self._current_directive

    @property
    def board_tracker(self) -> BoardTracker:
        return self._board_tracker

    @property
    def uncertain_tracker(self) -> UncertainTracker:
        return self._uncertain_tracker

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def recalibration_count(self) -> int:
        return self._recalibration_count

    @property
    def plan_clear_count(self) -> int:
        return self._plan_clear_count

    def resume_from_pause(self, note: str = "") -> None:
        """Resume match routing after human intervention clears PAUSED_UNKNOWN."""
        logger.info("Resuming from PAUSED_UNKNOWN (note=%s)", note or "human_resume")
        self._paused = False
        self._uncertain_tracker.reset()

    def _clear_dependent_plan(self) -> None:
        self._pending_dependent_steps.clear()
        self._plan_clear_count += 1

    def _run_full_recalibration(self) -> None:
        """Clear stale BoardTracker & TurnDirective after DISCONNECTED reconnect (plan §3.3)."""
        self._current_directive = None
        self._directive_round_id = None
        self._aborted_batch_round_id = None
        self._pending_dependent_steps.clear()
        self._board_tracker.clear()
        self._uncertain_tracker.reset()
        self._pending_recalibration = False
        self._recalibration_count += 1

    async def _observe_and_sync(
        self, *, force: bool = False
    ) -> tuple[ObservedGameState, StateSnapshot]:
        obs = await self._observer.observe(force=force)
        if self._snapshot_holder is not None:
            self._snapshot_holder.update(obs)
        snap = await self._runtime.visual_pool.capture_async()
        return obs, snap

    async def _broadcast_state_if_changed(self, force: bool = False) -> None:
        if self._ws_app is None:
            return
        cur = self._runtime.current_phase
        if force or cur != self._last_broadcast_phase:
            self._last_broadcast_phase = cur
            await self._ws_app.broadcast_state()

    async def _handle_hard_stop(self, reason: str, description: str) -> StepOutcome:
        self._runtime.trigger_emergency_stop(reason)
        self._runtime.on_phase_observed(MatchPhase.HARD_STOPPED)
        self._current_directive = None
        self._directive_round_id = None
        self._pending_dependent_steps.clear()
        if self._ws_app is not None:
            await self._ws_app.broadcast_safety_alert(
                severity="hard_stopped",
                reason=reason,
                description=description,
                requires_manual_reset=True,
                phase=MatchPhase.HARD_STOPPED.value,
            )
            await self._broadcast_state_if_changed(force=True)
        return StepOutcome(
            phase=MatchPhase.HARD_STOPPED,
            stopped=True,
            hard_stopped=True,
        )

    async def _handle_pause_unknown(self, description: str) -> StepOutcome:
        newly_paused = not self._paused
        self._paused = True
        self._runtime.on_phase_observed(MatchPhase.PAUSED_UNKNOWN)
        if newly_paused and self._ws_app is not None:
            await self._ws_app.broadcast_safety_alert(
                severity="paused_unknown",
                reason="unknown_or_low_confidence_screen",
                description=description or "Unrecognized screen or low confidence; awaiting human.",
                requires_manual_reset=False,
                phase=MatchPhase.PAUSED_UNKNOWN.value,
            )
            await self._broadcast_state_if_changed(force=True)
        return StepOutcome(phase=MatchPhase.PAUSED_UNKNOWN, paused=True)

    async def _record_action_log_and_event(
        self,
        *,
        entry: SixClocksEntry,
    ) -> None:
        if self._ws_app is not None:
            await self._ws_app.broadcast_action_event(
                match_id=entry.match_id,
                action_id=entry.action_id,
                action_name=entry.action_name,
                verify_status=entry.verify_status,
                cancel_reason=entry.cancel_reason,
                session_counter=entry.session_counter,
                six_clocks_entry=entry,
            )
            if self._six_clocks is not None and self._ws_app.hub.six_clocks is not self._six_clocks:
                self._six_clocks.append(entry)
        elif self._six_clocks is not None:
            self._six_clocks.append(entry)

    async def step_once(self) -> StepOutcome:
        """Run one Observe -> Plan -> Rule -> SafeExecute -> FourStateVerify cycle."""
        if self._runtime.stop_signal.is_stopped:
            return StepOutcome(phase=self._runtime.current_phase, stopped=True)

        t_observed_ms = monotonic_ms()
        before_obs, snap = await self._observe_and_sync(force=False)
        phase = before_obs.phase

        # 1. Hard-stop check (sensitive UI / payment / store / disenchant)
        if phase is MatchPhase.HARD_STOPPED or before_obs.sensitive_detected:
            return await self._handle_hard_stop(
                "hard_stopped_sensitive_ui",
                before_obs.popup_text or before_obs.summary or "Sensitive UI detected.",
            )

        # 2. Unknown / low-confidence pause (ZERO free-coordinate clicking!)
        if phase is MatchPhase.PAUSED_UNKNOWN:
            return await self._handle_pause_unknown(
                before_obs.summary or before_obs.popup_text or "Paused on unknown screen."
            )

        if self._paused:
            return StepOutcome(phase=MatchPhase.PAUSED_UNKNOWN, paused=True)

        # 3. FullRecalibration upon returning from DISCONNECTED to any normal phase
        recalibrated = False
        if self._pending_recalibration and phase is not MatchPhase.DISCONNECTED:
            self._run_full_recalibration()
            recalibrated = True

        # Track round identifier
        round_id = before_obs.stage_round or phase.value
        if round_id != self._round_id:
            self._round_id = round_id
            if self._aborted_batch_round_id != round_id:
                self._aborted_batch_round_id = None
                self._uncertain_tracker.reset()

        # Sync non-terminal phases into BrainRuntime (defer END_SCREEN revocation until after tap)
        if phase not in (
            MatchPhase.END_SCREEN,
            MatchPhase.IDLE,
            MatchPhase.STOPPED,
            MatchPhase.HARD_STOPPED,
        ):
            self._runtime.on_phase_observed(phase)
            await self._broadcast_state_if_changed()

        # 4. Turn-level LLM planning (1x per new prep round, 4.0s timeout + fallback)
        t_llm_first_ms: float | None = None
        t_llm_done_ms: float | None = None
        choice_index = 0

        if phase in (MatchPhase.PVE_PREP, MatchPhase.PVP_PREP):
            if self._current_directive is None or self._directive_round_id != round_id:
                self._current_directive = await self._planner.plan_turn(
                    before_obs, self._rule_engine.rules
                )
                self._directive_round_id = round_id
                self._uncertain_tracker.reset()
                t_llm_first_ms, t_llm_done_ms = self._planner.last_llm_timing_ms
        elif phase in (MatchPhase.AUGMENT_OR_ANVIL, MatchPhase.ENCOUNTER_OR_PORTAL):
            choice_decision = await self._planner.plan_choice(before_obs, self._rule_engine.rules)
            choice_index = choice_decision.choice_index
            t_llm_first_ms, t_llm_done_ms = self._planner.last_llm_timing_ms

        # 5. Deterministic LocalRuleEngine evaluation
        grant = self._runtime.grant_manager.current_grant()
        decision = self._rule_engine.decide(
            before_obs,
            self._current_directive,
            grant_active=grant is not None,
            choice_index=choice_index,
            carousel_index=self._carousel_tick,
        )

        if decision.hard_stop:
            return await self._handle_hard_stop(
                decision.reason or "hard_stopped_rule_engine",
                before_obs.popup_text
                or before_obs.summary
                or "Sensitive UI blocked by rule engine.",
            )

        if decision.pause_unknown:
            return await self._handle_pause_unknown(decision.reason or "Paused by rule engine.")

        if decision.needs_recalibration:
            self._pending_recalibration = True

        if not decision.steps:
            if phase is MatchPhase.END_SCREEN:
                self._runtime.on_phase_observed(MatchPhase.END_SCREEN)
                self._current_directive = None
                self._directive_round_id = None
                self._board_tracker.clear()
                await self._broadcast_state_if_changed(force=True)
                return StepOutcome(
                    phase=MatchPhase.IDLE,
                    match_completed=True,
                    recalibrated=recalibrated,
                )
            return StepOutcome(phase=phase, recalibrated=recalibrated)

        step = decision.steps[0]

        # 6. Uncertain batch/resource guard: NEVER blindly retry resource-spending actions!
        if self._aborted_batch_round_id == round_id and step.action.is_resource_or_irreversible:
            return StepOutcome(phase=phase, aborted_batch=True, recalibrated=recalibrated)

        if self._uncertain_tracker.is_blocked(step.action):
            if self._uncertain_wait_s > 0.0:
                await asyncio.sleep(self._uncertain_wait_s)
            await self._observe_and_sync(force=True)
            aborted = self._uncertain_tracker.record(VerifyStatus.UNCERTAIN)
            if aborted:
                self._aborted_batch_round_id = round_id
            return StepOutcome(
                phase=phase,
                verify_status=VerifyStatus.UNCERTAIN,
                aborted_batch=aborted,
                recalibrated=recalibrated,
            )

        # 7. Dispatch strictly through BrainRuntime -> SingleConsumerActionExecutor -> TouchGuard
        action_id = f"act-{uuid.uuid4().hex[:12]}"
        decision_id = f"dec-{uuid.uuid4().hex[:12]}"
        session_counter = self._runtime.stop_signal.session_counter
        env = ActionEnvelope(
            action_id=action_id,
            action=step.action,
            expected_session=session_counter,
            frame_id=snap.frame_id,
            state_revision=snap.state_revision,
            expected_phase=step.expected_phase,
            expires_at_monotonic=time.monotonic() + step.ttl_s,
            target_identity=step.target_identity,
            grant_id=grant.grant_id if grant is not None else None,
        )
        record = await self._runtime.planner.submit_envelope(env)

        # 8. Post-action observation & Four-State Verification
        aborted_batch = False
        if record.status is VerifyStatus.CANCELLED:
            verify_status = VerifyStatus.CANCELLED
            after_obs = before_obs
        else:
            if self._post_action_settle_s > 0.0:
                await asyncio.sleep(self._post_action_settle_s)
            after_obs, _after_snap = await self._observe_and_sync(force=True)
            verify_status = self._verifier.verify(step, before_obs, after_obs, record)

        if verify_status is VerifyStatus.UNCERTAIN:
            # NEVER blind-retry resource-spending actions; wait 200ms and re-observe to calibrate.
            first_abort = self._uncertain_tracker.record(VerifyStatus.UNCERTAIN)
            if first_abort:
                aborted_batch = True
                self._aborted_batch_round_id = round_id
            else:
                if self._uncertain_wait_s > 0.0:
                    await asyncio.sleep(self._uncertain_wait_s)
                reobs, _reobs_snap = await self._observe_and_sync(force=True)
                recheck = self._verifier.verify(step, before_obs, reobs, record)
                if recheck is VerifyStatus.UNCERTAIN:
                    aborted_batch = self._uncertain_tracker.record(VerifyStatus.UNCERTAIN)
                    if aborted_batch:
                        self._aborted_batch_round_id = round_id
                else:
                    verify_status = recheck
                    after_obs = reobs
                    self._uncertain_tracker.record(verify_status)

        if verify_status is VerifyStatus.VERIFIED:
            self._uncertain_tracker.record(VerifyStatus.VERIFIED)
            self._board_tracker.commit_verified(after_obs)
            if step.action.name == "carousel_move":
                self._carousel_tick += 1
        elif verify_status is VerifyStatus.REJECTED:
            self._uncertain_tracker.record(VerifyStatus.REJECTED)
            # Clear dependent plan without mutating BoardTracker.
            self._clear_dependent_plan()
        elif verify_status is VerifyStatus.CANCELLED:
            self._uncertain_tracker.record(VerifyStatus.CANCELLED)

        t_verified_ms = monotonic_ms()

        # 9. Six Clocks JSONL log + optional Stage action_event broadcast
        entry = SixClocksEntry(
            match_id=self._match_id,
            round_id=round_id,
            frame_id=snap.frame_id,
            state_revision=snap.state_revision,
            decision_id=decision_id,
            action_id=action_id,
            action_name=step.action.name,
            session_counter=session_counter,
            verify_status=verify_status,
            cancel_reason=record.cancel_reason,
            t_observed_ms=t_observed_ms,
            t_llm_first_token_ms=t_llm_first_ms,
            t_llm_done_ms=t_llm_done_ms,
            t_enqueued_ms=round(record.enqueued_at * 1000.0, 3),
            t_reverified_ms=(
                round(record.dispatched_at * 1000.0, 3)
                if record.dispatched_at is not None
                else None
            ),
            t_dispatch_start_ms=(
                round(record.dispatched_at * 1000.0, 3)
                if record.dispatched_at is not None
                else None
            ),
            t_dispatch_end_ms=round(record.finished_at * 1000.0, 3),
            t_verified_ms=t_verified_ms,
        )
        await self._record_action_log_and_event(entry=entry)

        # 10. EndScreen -> return_lobby -> automatic SingleMatchGrant revocation -> IDLE
        if decision.revoke_grant_after_action:
            self._runtime.on_phase_observed(MatchPhase.END_SCREEN)
            self._current_directive = None
            self._directive_round_id = None
            self._board_tracker.clear()
            await self._broadcast_state_if_changed(force=True)
            return StepOutcome(
                phase=MatchPhase.IDLE,
                action_name=step.action.name,
                verify_status=verify_status,
                match_completed=True,
                aborted_batch=aborted_batch,
                recalibrated=recalibrated,
            )

        return StepOutcome(
            phase=after_obs.phase,
            action_name=step.action.name,
            verify_status=verify_status,
            aborted_batch=aborted_batch,
            recalibrated=recalibrated,
        )

    async def run_match(
        self,
        *,
        max_steps: int | None = None,
        max_minutes: float = 45.0,
        loop_interval_s: float = 0.0,
    ) -> MatchRunSummary:
        """Run ticks until single match completes, stops, hits max_steps, or times out."""
        deadline = time.monotonic() + (max_minutes * 60.0)
        steps_executed = 0
        actions_dispatched = 0
        verify_counts: dict[str, int] = {}
        completed = False
        stopped = False
        hard_stopped = False
        last_phase = self._runtime.current_phase

        while time.monotonic() < deadline:
            if max_steps is not None and steps_executed >= max_steps:
                break
            outcome = await self.step_once()
            steps_executed += 1
            last_phase = outcome.phase

            if outcome.action_name is not None:
                actions_dispatched += 1
            if outcome.verify_status is not None:
                key = outcome.verify_status.value
                verify_counts[key] = verify_counts.get(key, 0) + 1

            if outcome.match_completed:
                completed = True
                break
            if outcome.hard_stopped:
                hard_stopped = True
                stopped = True
                break
            if outcome.stopped:
                stopped = True
                break
            if loop_interval_s > 0.0:
                await asyncio.sleep(loop_interval_s)

        return MatchRunSummary(
            match_id=self._match_id,
            steps_executed=steps_executed,
            actions_dispatched=actions_dispatched,
            completed=completed,
            stopped=stopped,
            hard_stopped=hard_stopped,
            final_phase=last_phase,
            verify_counts=verify_counts,
        )


def _resolve_owner_token(settings: LingPawSettings) -> str:
    if settings.lingpaw_owner_token is not None:
        raw = settings.lingpaw_owner_token.get_secret_value().strip()
        if raw:
            return raw
    return secrets.token_hex(32)


async def _run_live_cli(args: argparse.Namespace) -> int:
    settings = get_settings()
    configure_logging(settings)

    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    holder = LatestObservationHolder()

    driver = MuMuIpcDriver.from_settings(settings)
    driver.connect()

    owner_token = _resolve_owner_token(settings)
    six_clocks = SixClocksLogger(
        runs_dir=settings.resolved_runs_dir(),
        secrets=[*settings.secret_values(), owner_token],
    )

    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=holder.produce_snapshot,
    )

    live_observer = LiveObservationSource(
        driver=driver,
        observer=HybridGameObserver(settings=settings, rules=rules),
        change_gate=ChangeGate(),
    )
    planner = TurnDirectivePlanner(settings=settings)
    rule_engine = LocalRuleEngine(
        slot_map=slot_map,
        rules=rules,
        anchor_resolver=SafeAnchorResolver(slot_map),
    )

    ws_app: BrainApp | None = None
    ws_server: uvicorn.Server | None = None
    ws_task: asyncio.Task[None] | None = None

    orchestrator_box: list[MatchOrchestrator] = []

    def _on_resume(note: str) -> None:
        if orchestrator_box:
            orchestrator_box[0].resume_from_pause(note)

    if args.with_ws:
        if settings.brain_host not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError(f"Refusing non-loopback brain_host='{settings.brain_host}'")
        ws_app = create_brain_app(
            runtime,
            owner_token,
            six_clocks=six_clocks,
            on_resume=_on_resume,
            manage_runtime_lifecycle=False,
        )
        config = uvicorn.Config(
            ws_app,
            host=settings.brain_host,
            port=settings.brain_port,
            log_level=settings.lingpaw_log_level.lower(),
        )
        ws_server = uvicorn.Server(config)

    orchestrator = MatchOrchestrator(
        runtime=runtime,
        observer=live_observer,
        planner=planner,
        rule_engine=rule_engine,
        verifier=FourStateVerifier(),
        six_clocks=six_clocks,
        ws_app=ws_app,
        match_id=args.match_id,
        snapshot_holder=holder,
        uncertain_wait_s=0.2,
        post_action_settle_s=0.15,
    )
    orchestrator_box.append(orchestrator)

    try:
        await runtime.start()
        if ws_server is not None:
            ws_task = asyncio.create_task(ws_server.serve(), name="lingpaw-ws-server")
            await asyncio.sleep(0.1)

        if args.authorize_match:
            runtime.authorize_single_match("cli_single_match")
            if not args.with_ws:
                # Headless CLI mode without Electron Stage does not receive WS heartbeats.
                runtime.heartbeat_watchdog.disarm()

        summary = await orchestrator.run_match(
            max_minutes=args.max_minutes,
            loop_interval_s=args.loop_interval,
        )
        logger.info(
            "Match loop finished: match_id=%s completed=%s stopped=%s hard_stopped=%s "
            "final_phase=%s actions=%d verify=%s",
            summary.match_id,
            summary.completed,
            summary.stopped,
            summary.hard_stopped,
            summary.final_phase.value,
            summary.actions_dispatched,
            summary.verify_counts,
        )
        return 0 if summary.completed or not summary.hard_stopped else 2
    finally:
        if ws_server is not None:
            ws_server.should_exit = True
        if ws_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await ws_task
        await runtime.stop()
        driver.disconnect()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lingpaw.agent.match_loop",
        description="LingPaw M3/M4A single-match agent orchestrator.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Mount live MuMuIpcDriver, NativeInputGuard, BrainRuntime, and HybridGameObserver.",
    )
    parser.add_argument(
        "--with-ws",
        action="store_true",
        help="Start loopback FastAPI WebSocket server on 127.0.0.1:8765 for Electron Stage.",
    )
    parser.add_argument(
        "--authorize-match",
        action="store_true",
        help="Explicitly authorize a single match from CLI for headless run.",
    )
    parser.add_argument(
        "--max-minutes",
        type=float,
        default=45.0,
        help="Maximum single-match wall-clock duration in minutes (default: 45).",
    )
    parser.add_argument(
        "--loop-interval",
        type=float,
        default=0.25,
        help="Delay in seconds between orchestration ticks in live mode (default: 0.25).",
    )
    parser.add_argument(
        "--match-id",
        type=str,
        default=None,
        help="Optional explicit match_id for Six Clocks JSONL logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not args.live:
        parser.error("Refusing to run without --live (offline verification uses pytest).")
    return asyncio.run(_run_live_cli(args))


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(main())


__all__ = [
    "BoardTracker",
    "LatestObservationHolder",
    "LiveObservationSource",
    "MatchOrchestrator",
    "MatchRunSummary",
    "ObservationSource",
    "StepOutcome",
    "build_arg_parser",
    "main",
]
