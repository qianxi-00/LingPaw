"""v2 dual-track async + 1..6-step batching match orchestrator & CLI (R-V2-07, R-V2-11)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import secrets
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

import httpx
import numpy as np
import uvicorn

from lingpaw.agent.batch_runner import BatchExecutionTrace, BatchRunner, BatchTranslator
from lingpaw.agent.match_loop import LatestObservationHolder
from lingpaw.agent.strategist import (
    CombatContext,
    DirectMagpieStrategist,
    StrategistBackend,
    StrategyBrief,
)
from lingpaw.agent.verifier import (
    BatchLedgerVerifier,
    SingleActionUncertainGuard,
)
from lingpaw.config import REPO_ROOT, LingPawSettings, get_settings
from lingpaw.drivers.mumu_ipc import MuMuIpcDriver
from lingpaw.logging_redaction import configure_logging, redact_text
from lingpaw.perception.change_gate import ChangeGate
from lingpaw.perception.models import (
    CompactObservation,
    RulesSnapshot,
    SlotMap,
    load_rules_snapshot,
    load_slot_map,
)
from lingpaw.perception.observer import MatchPlaybookMemory, V2FastObserver
from lingpaw.runtime.five_unit_runtime import BrainRuntime
from lingpaw.safety.models import MatchPhase, StateSnapshot, VerifyStatus
from lingpaw.safety.native_input_guard import TakeoverMode
from lingpaw.server.six_clocks import (
    SixClocksEntry,
    SixClocksLogger,
    monotonic_ms,
    sanitize_match_id_slug,
    utc_now_iso,
)
from lingpaw.server.ws_server import BrainApp, create_brain_app

logger = logging.getLogger(__name__)

DEFAULT_COMBAT_STRATEGIST_WINDOW_S: Final[float] = 5.0
DEFAULT_LIVE_POST_RELEASE_GAP_S: Final[float] = 0.13
DEFAULT_LIVE_SHOP_POST_CAPTURE_DELAY_S: Final[float] = 0.09
DEFAULT_LIVE_CHOICE_SETTLE_S: Final[float] = 0.75
_SHARED_HTTP_LIMITS: Final[httpx.Limits] = httpx.Limits(
    max_connections=8,
    max_keepalive_connections=4,
)

_V2_MAX_STALENESS_BY_PHASE: Final[dict[MatchPhase, float]] = {
    MatchPhase.QUEUE_SEARCHING: 1.2,
    MatchPhase.QUEUE_ACCEPT: 0.8,
    MatchPhase.LOBBY: 1.5,
    MatchPhase.AUTHORIZED: 1.5,
    MatchPhase.PVE_PREP: 1.5,
    MatchPhase.PVP_PREP: 1.5,
    MatchPhase.AUGMENT_OR_ANVIL: 1.2,
    MatchPhase.ENCOUNTER_OR_PORTAL: 1.2,
    MatchPhase.CAROUSEL: 1.0,
    MatchPhase.KNOWN_POPUP: 1.5,
    MatchPhase.DISCONNECTED: 1.5,
    MatchPhase.END_SCREEN: 1.5,
    MatchPhase.LOADING: 2.5,
    MatchPhase.COMBAT: 2.5,
}


def _default_match_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"v2match-{stamp}-{uuid.uuid4().hex[:6]}"


def v2_poll_interval_for_phase(phase: MatchPhase, base_interval_s: float) -> float:
    """Return phase-tuned polling delay (0.0 stays 0.0 for offline tests)."""
    if base_interval_s <= 0.0:
        return 0.0
    if phase is MatchPhase.QUEUE_ACCEPT:
        return min(base_interval_s, 0.25)
    if phase in (MatchPhase.QUEUE_SEARCHING, MatchPhase.LOBBY, MatchPhase.AUTHORIZED):
        return min(max(base_interval_s, 0.25), 0.5)
    if phase is MatchPhase.LOADING:
        return max(base_interval_s, 1.5)
    if phase is MatchPhase.COMBAT:
        return max(base_interval_s, 2.0)
    if phase is MatchPhase.PAUSED_UNKNOWN:
        return max(base_interval_s, 1.0)
    return base_interval_s


async def v2_cli_heartbeat_loop(runtime: BrainRuntime, *, interval_s: float = 0.5) -> None:
    """Feed BrainRuntime heartbeat every ``interval_s`` in explicit headless CLI mode only."""
    if interval_s <= 0.0:
        raise ValueError(f"interval_s must be > 0.0, got {interval_s}")
    while not runtime.stop_signal.is_stopped and runtime.heartbeat_watchdog.is_armed:
        runtime.record_heartbeat()
        await asyncio.sleep(interval_s)


def _resolve_owner_token(settings: LingPawSettings) -> str:
    if settings.lingpaw_owner_token is not None:
        raw = settings.lingpaw_owner_token.get_secret_value().strip()
        if raw:
            return raw
    return secrets.token_hex(32)


@runtime_checkable
class V2ObservationSource(Protocol):
    """Async observation source yielding `(CompactObservation, optional_bgr_frame)`."""

    async def observe(
        self,
        *,
        playbook: MatchPlaybookMemory,
        force: bool = False,
    ) -> tuple[CompactObservation, np.ndarray | None]: ...


class LiveV2ObservationSource:
    """Live MuMu 12 IPC frame capture + ChangeGate + V2FastObserver source."""

    def __init__(
        self,
        driver: MuMuIpcDriver,
        observer: V2FastObserver,
        *,
        change_gate: ChangeGate | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._driver = driver
        self._observer = observer
        self._gate = change_gate if change_gate is not None else ChangeGate()
        self._clock = clock
        self._cached_obs: CompactObservation | None = None
        self._cached_bgr: np.ndarray | None = None
        self._last_observed_at: float | None = None

    @property
    def token_usage(self) -> dict[str, int | float]:
        return self._observer.token_usage

    async def observe(
        self,
        *,
        playbook: MatchPlaybookMemory,
        force: bool = False,
    ) -> tuple[CompactObservation, np.ndarray | None]:
        bgr, _width, _height = await asyncio.to_thread(self._driver.capture_bgr)
        now = self._clock()
        stale = False
        if self._cached_obs is not None and self._last_observed_at is not None:
            max_stale = _V2_MAX_STALENESS_BY_PHASE.get(self._cached_obs.phase, 2.0)
            stale = (now - self._last_observed_at) >= max_stale
        should_obs, _mae = self._gate.should_observe(
            bgr,
            now_monotonic=now,
            force=force or self._cached_obs is None or stale,
        )
        if not should_obs and self._cached_obs is not None:
            return (self._cached_obs, bgr)
        obs = await self._observer.observe_frame(
            bgr,
            playbook=playbook,
            auto_record_playbook=False,
        )
        self._cached_obs = obs
        self._cached_bgr = bgr
        self._last_observed_at = self._clock()
        return (obs, bgr)


@dataclass(frozen=True)
class V2StepOutcome:
    """Result of one ``V2MatchOrchestrator.step_once()`` tick."""

    phase: MatchPhase
    batch_steps_executed: int = 0
    verify_statuses: tuple[VerifyStatus, ...] = ()
    paused: bool = False
    stopped: bool = False
    hard_stopped: bool = False
    match_completed: bool = False
    recalibrated: bool = False
    strategist_launched: bool = False
    strategist_cancelled: bool = False
    strategist_applied: bool = False


@dataclass(frozen=True)
class V2MatchSummary:
    """Summary returned by ``V2MatchOrchestrator.run_match()``."""

    match_id: str
    ticks_executed: int
    batches_executed: int
    actions_dispatched: int
    completed: bool
    stopped: bool
    hard_stopped: bool
    final_phase: MatchPhase
    verify_counts: dict[str, int] = field(default_factory=dict)


def format_v2_progress_line(
    *,
    elapsed_s: float,
    obs: CompactObservation | None,
    phase: MatchPhase,
    batch_label: str,
    verify_statuses: Sequence[VerifyStatus],
    session_counter: int,
    secrets: Sequence[str] = (),
) -> str:
    """Format one concise, redacted progress line for v2 live monitoring."""
    stage = obs.round if obs is not None and obs.round else "-"
    t_rem = f"{obs.t_rem:.1f}s" if obs is not None and obs.t_rem is not None else "-"
    gold = str(obs.gold) if obs is not None and obs.gold is not None else "-"
    hp = str(obs.hp) if obs is not None and obs.hp is not None else "-"
    lvl = str(obs.lvl) if obs is not None and obs.lvl is not None else "-"
    board = str(obs.board_cnt) if obs is not None and obs.board_cnt is not None else "-"
    satchel = "open" if (obs is not None and obs.satchel_open) else "shut"
    ver = ",".join(st.value for st in verify_statuses) if verify_statuses else "-"
    act = batch_label or "wait"
    pill = (obs.pill if obs is not None else "").replace("\n", " ").strip()[:40]
    line = (
        f"[{utc_now_iso()} +{elapsed_s:.1f}s] phase={phase.value} round={stage} "
        f"t_rem={t_rem} gold={gold} hp={hp} lvl={lvl} board={board} satchel={satchel} "
        f"batch={act} verify={ver} session={session_counter}"
    )
    if pill:
        line = f"{line} pill={pill}"
    return redact_text(line, secrets)


class V2MatchOrchestrator:
    """Dual-track async + 1..6-step batching orchestrator (R-V2-07, R-V2-11).

    - Fast Actor: ``V2FastObserver`` -> ``BatchTranslator`` -> ``BatchRunner`` ->
      ``BatchLedgerVerifier`` -> ``SingleActionUncertainGuard`` -> ``MatchPlaybookMemory``.
    - Slow Strategist: launches ONLY within the first ``5.0s`` of ``COMBAT``; the instant
      ``phase`` leaves ``COMBAT``, immediately ``task.cancel()``s any in-flight task!
    """

    def __init__(
        self,
        *,
        runtime: BrainRuntime,
        observer: V2ObservationSource,
        slot_map: SlotMap,
        rules: RulesSnapshot,
        playbook: MatchPlaybookMemory | None = None,
        translator: BatchTranslator | None = None,
        batch_runner: BatchRunner | None = None,
        ledger_verifier: BatchLedgerVerifier | None = None,
        uncertain_guard: SingleActionUncertainGuard | None = None,
        strategist: StrategistBackend | None = None,
        six_clocks: SixClocksLogger | None = None,
        ws_app: BrainApp | None = None,
        match_id: str | None = None,
        snapshot_holder: LatestObservationHolder | None = None,
        capture_bgr: Callable[[], np.ndarray] | None = None,
        clock: Callable[[], float] = time.monotonic,
        combat_strategist_window_s: float = DEFAULT_COMBAT_STRATEGIST_WINDOW_S,
        post_batch_settle_s: float = 0.0,
        shop_post_capture_delay_s: float = 0.0,
        pause_debounce_frames: int = 1,
        progress_callback: Callable[[str], None] | None = None,
        redact_secrets: Sequence[str] = (),
        summary_output_dir: Path | None = None,
    ) -> None:
        if combat_strategist_window_s <= 0.0:
            raise ValueError(
                f"combat_strategist_window_s must be > 0, got {combat_strategist_window_s}"
            )
        if post_batch_settle_s < 0.0:
            raise ValueError(f"post_batch_settle_s must be >= 0, got {post_batch_settle_s}")
        if shop_post_capture_delay_s < 0.0:
            raise ValueError(
                f"shop_post_capture_delay_s must be >= 0, got {shop_post_capture_delay_s}"
            )

        self._runtime = runtime
        self._observer = observer
        self._slot_map = slot_map
        self._rules = rules
        self._playbook = playbook if playbook is not None else MatchPlaybookMemory()
        self._translator = (
            translator if translator is not None else BatchTranslator(slot_map, rules)
        )
        self._batch_runner = (
            batch_runner
            if batch_runner is not None
            else BatchRunner(
                runtime,
                slot_map,
                capture_bgr=capture_bgr,
                shop_post_capture_delay_s=shop_post_capture_delay_s,
            )
        )
        self._ledger_verifier = (
            ledger_verifier if ledger_verifier is not None else BatchLedgerVerifier()
        )
        self._uncertain_guard = (
            uncertain_guard if uncertain_guard is not None else SingleActionUncertainGuard()
        )
        self._strategist = strategist
        self._six_clocks = six_clocks
        self._ws_app = ws_app
        self._match_id = match_id or _default_match_id()
        self._snapshot_holder = snapshot_holder
        self._clock = clock
        self._combat_strategist_window_s = combat_strategist_window_s
        self._post_batch_settle_s = post_batch_settle_s
        self._pause_debounce_frames = max(1, pause_debounce_frames)
        self._progress_callback = progress_callback
        self._secrets: tuple[str, ...] = tuple(
            sorted({s for s in redact_secrets if s and s.strip()}, key=len, reverse=True)
        )
        self._summary_output_dir = summary_output_dir

        self._round_id: str = "init"
        self._paused = False
        self._consecutive_unknown_frames = 0
        self._pending_recalibration = False
        self._recalibration_count = 0

        # Slow Strategist combat-window state (R-V2-07)
        self._combat_entered_at: float | None = None
        self._strategist_task: asyncio.Task[StrategyBrief] | None = None
        self._strategist_launched_round: str | None = None
        self._strategist_launches: int = 0
        self._strategist_cancellations: int = 0
        self._strategist_applied_count: int = 0

        # Telemetry
        self._started_at_utc: str = utc_now_iso()
        self._started_at_mono: float = self._clock()
        self._ended_at_utc: str | None = None
        self._ended_at_mono: float | None = None
        self._final_phase: MatchPhase = runtime.current_phase
        self._stop_reason: str | None = None
        self._rounds_seen: list[str] = []
        self._observer_calls: int = 0
        self._batches_executed: int = 0
        self._verify_counts: dict[str, int] = {
            VerifyStatus.VERIFIED.value: 0,
            VerifyStatus.REJECTED.value: 0,
            VerifyStatus.UNCERTAIN.value: 0,
            VerifyStatus.CANCELLED.value: 0,
        }
        self._last_obs: CompactObservation | None = None
        self._fresh_obs_revision: int = 0

    @property
    def match_id(self) -> str:
        return self._match_id

    @property
    def playbook(self) -> MatchPlaybookMemory:
        return self._playbook

    @property
    def uncertain_guard(self) -> SingleActionUncertainGuard:
        return self._uncertain_guard

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def strategist_task(self) -> asyncio.Task[StrategyBrief] | None:
        return self._strategist_task

    @property
    def strategist_launches(self) -> int:
        return self._strategist_launches

    @property
    def strategist_cancellations(self) -> int:
        return self._strategist_cancellations

    def resume_from_pause(self, note: str = "") -> None:
        """Resume orchestration after human confirms PAUSED_UNKNOWN."""
        logger.info("v2 resuming from PAUSED_UNKNOWN (note=%s)", note or "human_resume")
        self._paused = False
        self._consecutive_unknown_frames = 0
        self._uncertain_guard.reset()

    async def _observe_and_sync(
        self,
        *,
        force: bool = False,
    ) -> tuple[CompactObservation, np.ndarray | None, StateSnapshot]:
        self._observer_calls += 1
        obs, bgr = await self._observer.observe(playbook=self._playbook, force=force)
        if obs is not self._last_obs:
            self._fresh_obs_revision += 1
        self._last_obs = obs
        if obs.round and obs.round not in self._rounds_seen:
            self._rounds_seen.append(obs.round)
        if self._snapshot_holder is not None:
            self._snapshot_holder.update(obs.to_observed_game_state())
        snap = await self._runtime.visual_pool.capture_async()
        return (obs, bgr, snap)

    async def _broadcast_live_status(
        self,
        *,
        thought_pill: str | None,
        active_batch: str | None,
    ) -> None:
        self._runtime.set_live_status(
            thought_pill=thought_pill,
            active_batch=active_batch,
        )
        if self._ws_app is not None:
            await self._ws_app.broadcast_state(
                thought_pill=self._runtime.thought_pill,
                active_batch=self._runtime.active_batch,
                takeover_mode=self._runtime.takeover_mode,
            )

    def _harvest_strategist_if_done(self) -> bool:
        task = self._strategist_task
        if task is None or not task.done():
            return False
        self._strategist_task = None
        if task.cancelled():
            return False
        try:
            brief = task.result()
        except Exception as exc:
            logger.debug("SlowStrategist task failed (%s)", type(exc).__name__)
            return False
        self._playbook.update_strategy_brief(brief.to_brief_text())
        self._strategist_applied_count += 1
        return True

    async def _cancel_strategist_if_running(self) -> bool:
        task = self._strategist_task
        if task is None:
            return False
        if task.done():
            self._harvest_strategist_if_done()
            return False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        self._strategist_task = None
        self._strategist_cancellations += 1
        return True

    def _maybe_launch_strategist(self, obs: CompactObservation, round_id: str) -> bool:
        """Launch SlowStrategist ONLY within the first 5.0s of COMBAT (R-V2-07)."""
        if self._strategist is None or obs.phase is not MatchPhase.COMBAT:
            return False
        now = self._clock()
        if self._combat_entered_at is None:
            self._combat_entered_at = now
        elapsed = now - self._combat_entered_at
        if elapsed > self._combat_strategist_window_s:
            return False
        if self._strategist_task is not None and not self._strategist_task.done():
            return False
        if self._strategist_launched_round == round_id:
            return False

        ctx = CombatContext(
            obs=obs,
            playbook_entries=tuple(self._playbook.round_entries),
            current_brief=self._playbook.strategy_brief,
            rules=self._rules,
        )
        self._strategist_task = asyncio.create_task(
            self._strategist.analyze_combat(ctx),
            name=f"lingpaw-strategist-{round_id}",
        )
        self._strategist_launched_round = round_id
        self._strategist_launches += 1
        return True

    async def _log_batch_six_clocks(
        self,
        *,
        trace: BatchExecutionTrace,
        statuses: Sequence[VerifyStatus],
        round_id: str,
        snap: StateSnapshot,
        t_observed_ms: float,
        t_verified_ms: float,
        session_counter: int,
    ) -> None:
        decision_id = f"dec-{uuid.uuid4().hex[:12]}"
        for st, verify_status in zip(trace.step_traces, statuses, strict=True):
            entry = SixClocksEntry(
                match_id=self._match_id,
                round_id=round_id,
                frame_id=snap.frame_id,
                state_revision=snap.state_revision,
                decision_id=decision_id,
                action_id=st.action_id,
                action_name=st.planned.action.name,
                session_counter=session_counter,
                verify_status=verify_status,
                cancel_reason=st.record.cancel_reason,
                t_observed_ms=t_observed_ms,
                t_llm_first_token_ms=None,
                t_llm_done_ms=None,
                t_enqueued_ms=round(st.record.enqueued_at * 1000.0, 3),
                t_reverified_ms=(
                    round(st.record.dispatched_at * 1000.0, 3)
                    if st.record.dispatched_at is not None
                    else None
                ),
                t_dispatch_start_ms=(
                    round(st.record.dispatched_at * 1000.0, 3)
                    if st.record.dispatched_at is not None
                    else None
                ),
                t_dispatch_end_ms=round(st.record.finished_at * 1000.0, 3),
                t_verified_ms=t_verified_ms,
            )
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
                if (
                    self._six_clocks is not None
                    and self._ws_app.hub.six_clocks is not self._six_clocks
                ):
                    self._six_clocks.append(entry)
            elif self._six_clocks is not None:
                self._six_clocks.append(entry)

    def _finish_tick(
        self,
        outcome: V2StepOutcome,
        *,
        obs: CompactObservation | None = None,
        batch_label: str = "",
    ) -> V2StepOutcome:
        self._final_phase = outcome.phase
        for st in outcome.verify_statuses:
            self._verify_counts[st.value] = self._verify_counts.get(st.value, 0) + 1
        if outcome.match_completed and self._stop_reason is None:
            self._stop_reason = "match_completed"
        elif (outcome.stopped or outcome.hard_stopped) and self._stop_reason is None:
            self._stop_reason = self._runtime.stop_signal.last_reason or (
                "hard_stopped" if outcome.hard_stopped else "stopped"
            )
        if self._progress_callback is not None:
            line = format_v2_progress_line(
                elapsed_s=max(0.0, self._clock() - self._started_at_mono),
                obs=obs if obs is not None else self._last_obs,
                phase=outcome.phase,
                batch_label=batch_label,
                verify_statuses=outcome.verify_statuses,
                session_counter=self._runtime.stop_signal.session_counter,
                secrets=self._secrets,
            )
            self._progress_callback(line)
        return outcome

    async def step_once(self) -> V2StepOutcome:
        """Run one v2 Fast-Actor + Slow-Strategist orchestration tick."""
        strategist_applied = self._harvest_strategist_if_done()
        strategist_cancelled = False
        strategist_launched = False

        if self._runtime.stop_signal.is_stopped:
            strategist_cancelled = await self._cancel_strategist_if_running()
            return self._finish_tick(
                V2StepOutcome(
                    phase=self._runtime.current_phase,
                    stopped=True,
                    strategist_cancelled=strategist_cancelled,
                    strategist_applied=strategist_applied,
                )
            )

        t_observed_ms = monotonic_ms()
        before_obs, before_bgr, snap = await self._observe_and_sync(force=False)
        phase = before_obs.phase

        # Strict Combat Window Preemption (R-V2-07):
        # The instant phase leaves COMBAT, immediately cancel any in-flight SlowStrategist!
        if phase is not MatchPhase.COMBAT:
            self._combat_entered_at = None
            strategist_cancelled = await self._cancel_strategist_if_running()
            if not strategist_applied:
                strategist_applied = self._harvest_strategist_if_done()

        # 1. Hard-stop guard (sensitive UI)
        if phase is MatchPhase.HARD_STOPPED or before_obs.sensitive:
            strategist_cancelled = (
                await self._cancel_strategist_if_running() or strategist_cancelled
            )
            self._stop_reason = "hard_stopped_sensitive_ui"
            self._runtime.trigger_emergency_stop("hard_stopped_sensitive_ui")
            self._runtime.on_phase_observed(MatchPhase.HARD_STOPPED)
            if self._ws_app is not None:
                await self._ws_app.broadcast_safety_alert(
                    severity="hard_stopped",
                    reason="hard_stopped_sensitive_ui",
                    description=(
                        before_obs.popup_text or before_obs.pill or "Sensitive UI detected."
                    ),
                    requires_manual_reset=True,
                    phase=MatchPhase.HARD_STOPPED.value,
                )
            await self._broadcast_live_status(
                thought_pill=before_obs.pill or None,
                active_batch=None,
            )
            return self._finish_tick(
                V2StepOutcome(
                    phase=MatchPhase.HARD_STOPPED,
                    stopped=True,
                    hard_stopped=True,
                    strategist_cancelled=strategist_cancelled,
                    strategist_applied=strategist_applied,
                ),
                obs=before_obs,
            )

        # 2. Unknown / low-confidence pause (zero clicks!)
        if phase is MatchPhase.PAUSED_UNKNOWN:
            self._consecutive_unknown_frames += 1
            if self._consecutive_unknown_frames < self._pause_debounce_frames:
                return self._finish_tick(
                    V2StepOutcome(
                        phase=MatchPhase.PAUSED_UNKNOWN,
                        paused=False,
                        strategist_cancelled=strategist_cancelled,
                        strategist_applied=strategist_applied,
                    ),
                    obs=before_obs,
                )
            newly_paused = not self._paused
            self._paused = True
            self._runtime.on_phase_observed(MatchPhase.PAUSED_UNKNOWN)
            if newly_paused and self._ws_app is not None:
                await self._ws_app.broadcast_safety_alert(
                    severity="paused_unknown",
                    reason="unknown_or_low_confidence_screen",
                    description=before_obs.popup_text or before_obs.pill or "Unknown screen.",
                    requires_manual_reset=False,
                    phase=MatchPhase.PAUSED_UNKNOWN.value,
                )
            await self._broadcast_live_status(
                thought_pill=before_obs.pill or None,
                active_batch=None,
            )
            return self._finish_tick(
                V2StepOutcome(
                    phase=MatchPhase.PAUSED_UNKNOWN,
                    paused=True,
                    strategist_cancelled=strategist_cancelled,
                    strategist_applied=strategist_applied,
                ),
                obs=before_obs,
            )

        if self._paused:
            return self._finish_tick(
                V2StepOutcome(
                    phase=MatchPhase.PAUSED_UNKNOWN,
                    paused=True,
                    strategist_cancelled=strategist_cancelled,
                    strategist_applied=strategist_applied,
                ),
                obs=before_obs,
            )

        self._consecutive_unknown_frames = 0

        # 3. Full recalibration after DISCONNECTED reconnect
        recalibrated = False
        if self._pending_recalibration and phase is not MatchPhase.DISCONNECTED:
            self._uncertain_guard.reset()
            self._pending_recalibration = False
            self._recalibration_count += 1
            recalibrated = True

        # Track round change -> reset single-action uncertain guard cleanly
        round_id = before_obs.round or phase.value
        if round_id != self._round_id:
            self._round_id = round_id
            self._uncertain_guard.reset()

        # Sync non-terminal phases into runtime (defer END_SCREEN grant revocation until after tap)
        if phase not in (
            MatchPhase.END_SCREEN,
            MatchPhase.IDLE,
            MatchPhase.STOPPED,
            MatchPhase.HARD_STOPPED,
        ):
            self._runtime.on_phase_observed(phase)

        # Update append-only playbook summary on round/note_delta changes
        self._playbook.record_round_summary(before_obs)

        # Launch SlowStrategist ONLY within first 5.0s of COMBAT (R-V2-07)
        if phase is MatchPhase.COMBAT:
            strategist_launched = self._maybe_launch_strategist(before_obs, round_id)

        # Release temporary resource locks once a newer high-confidence prep observation arrives
        self._uncertain_guard.on_fresh_confident_observation(
            before_obs,
            state_revision=self._fresh_obs_revision,
        )

        # 4. Translate CompactObservation.steps -> safe ExecutableBatch
        grant = self._runtime.grant_manager.current_grant()
        batch = self._translator.translate(
            before_obs,
            grant_active=grant is not None,
            blocked_op_keys=self._uncertain_guard.blocked_op_keys(),
        )

        if batch.hard_stop:
            self._runtime.trigger_emergency_stop("hard_stopped_translator")
            self._runtime.on_phase_observed(MatchPhase.HARD_STOPPED)
            await self._broadcast_live_status(
                thought_pill=before_obs.pill or None,
                active_batch=None,
            )
            return self._finish_tick(
                V2StepOutcome(
                    phase=MatchPhase.HARD_STOPPED,
                    stopped=True,
                    hard_stopped=True,
                    recalibrated=recalibrated,
                    strategist_launched=strategist_launched,
                    strategist_cancelled=strategist_cancelled,
                    strategist_applied=strategist_applied,
                ),
                obs=before_obs,
            )

        if batch.pause_unknown:
            self._paused = True
            self._runtime.on_phase_observed(MatchPhase.PAUSED_UNKNOWN)
            await self._broadcast_live_status(
                thought_pill=before_obs.pill or None,
                active_batch=None,
            )
            return self._finish_tick(
                V2StepOutcome(
                    phase=MatchPhase.PAUSED_UNKNOWN,
                    paused=True,
                    recalibrated=recalibrated,
                    strategist_launched=strategist_launched,
                    strategist_cancelled=strategist_cancelled,
                    strategist_applied=strategist_applied,
                ),
                obs=before_obs,
            )

        if batch.needs_recalibration:
            self._pending_recalibration = True

        if not batch.steps:
            await self._broadcast_live_status(
                thought_pill=before_obs.pill or None,
                active_batch=None,
            )
            if phase is MatchPhase.END_SCREEN:
                self._runtime.on_phase_observed(MatchPhase.END_SCREEN)
                return self._finish_tick(
                    V2StepOutcome(
                        phase=MatchPhase.IDLE,
                        match_completed=True,
                        recalibrated=recalibrated,
                        strategist_launched=strategist_launched,
                        strategist_cancelled=strategist_cancelled,
                        strategist_applied=strategist_applied,
                    ),
                    obs=before_obs,
                )
            return self._finish_tick(
                V2StepOutcome(
                    phase=phase,
                    recalibrated=recalibrated,
                    strategist_launched=strategist_launched,
                    strategist_cancelled=strategist_cancelled,
                    strategist_applied=strategist_applied,
                ),
                obs=before_obs,
            )

        # 5. Execute 1..6 step batch strictly via BrainRuntime -> SingleConsumerActionExecutor
        pill_text = before_obs.pill or None
        session_counter = self._runtime.stop_signal.session_counter

        async def _on_progress(step_num: int, total: int, action_name: str) -> None:
            badge = f"{step_num}/{total} {action_name}"
            await self._broadcast_live_status(thought_pill=pill_text, active_batch=badge)

        trace = await self._batch_runner.execute_batch(
            batch,
            initial_snapshot=snap,
            reference_bgr=before_bgr,
            on_step_progress=_on_progress,
        )
        self._batches_executed += 1

        if self._post_batch_settle_s > 0.0 and not self._runtime.stop_signal.is_stopped:
            has_choice_step = any(
                st.planned.action.name == "pick_choice"
                and st.record.status is not VerifyStatus.CANCELLED
                for st in trace.step_traces
            )
            settle_wait_s = (
                max(self._post_batch_settle_s, DEFAULT_LIVE_CHOICE_SETTLE_S)
                if has_choice_step
                else self._post_batch_settle_s
            )
            await asyncio.to_thread(self._runtime.stop_signal.event.wait, settle_wait_s)

        # 6. Single post-batch observation + BatchLedgerVerifier (R-V2-04)
        all_cancelled = all(st.record.status is VerifyStatus.CANCELLED for st in trace.step_traces)
        if all_cancelled:
            after_obs = before_obs
        else:
            after_obs, _after_bgr, _after_snap = await self._observe_and_sync(force=True)

        ver = self._ledger_verifier.verify_batch(trace, before_obs, after_obs)
        step_statuses = tuple(sv.status for sv in ver.steps)
        self._playbook.set_batch_feedback(ver.feedback_line)

        needs_recal_pause = self._uncertain_guard.record_batch(
            ver,
            state_revision=self._fresh_obs_revision,
        )
        t_verified_ms = monotonic_ms()

        await self._log_batch_six_clocks(
            trace=trace,
            statuses=step_statuses,
            round_id=round_id,
            snap=snap,
            t_observed_ms=t_observed_ms,
            t_verified_ms=t_verified_ms,
            session_counter=session_counter,
        )

        # Clear active_batch pill once batch finishes
        await self._broadcast_live_status(
            thought_pill=after_obs.pill or pill_text,
            active_batch=None,
        )

        # 7. END_SCREEN -> return_lobby -> auto-revoke SingleMatchGrant -> IDLE
        if batch.revoke_grant_after_batch:
            strategist_cancelled = (
                await self._cancel_strategist_if_running() or strategist_cancelled
            )
            self._runtime.on_phase_observed(MatchPhase.END_SCREEN)
            await self._broadcast_live_status(
                thought_pill="对局结束，已归位待机",
                active_batch=None,
            )
            return self._finish_tick(
                V2StepOutcome(
                    phase=MatchPhase.IDLE,
                    batch_steps_executed=len(trace.step_traces),
                    verify_statuses=step_statuses,
                    match_completed=True,
                    recalibrated=recalibrated,
                    strategist_launched=strategist_launched,
                    strategist_cancelled=strategist_cancelled,
                    strategist_applied=strategist_applied,
                ),
                obs=after_obs,
                batch_label=batch.summary_label,
            )

        if needs_recal_pause:
            self._paused = True
            self._runtime.on_phase_observed(MatchPhase.PAUSED_UNKNOWN)
            if self._ws_app is not None:
                await self._ws_app.broadcast_safety_alert(
                    severity="paused_unknown",
                    reason="three_distinct_uncertain_batches",
                    description=(
                        "3 consecutive distinct uncertain batches; pausing for calibration."
                    ),
                    requires_manual_reset=False,
                    phase=MatchPhase.PAUSED_UNKNOWN.value,
                )
            return self._finish_tick(
                V2StepOutcome(
                    phase=MatchPhase.PAUSED_UNKNOWN,
                    batch_steps_executed=len(trace.step_traces),
                    verify_statuses=step_statuses,
                    paused=True,
                    recalibrated=recalibrated,
                    strategist_launched=strategist_launched,
                    strategist_cancelled=strategist_cancelled,
                    strategist_applied=strategist_applied,
                ),
                obs=after_obs,
                batch_label=batch.summary_label,
            )

        return self._finish_tick(
            V2StepOutcome(
                phase=after_obs.phase,
                batch_steps_executed=len(trace.step_traces),
                verify_statuses=step_statuses,
                recalibrated=recalibrated,
                strategist_launched=strategist_launched,
                strategist_cancelled=strategist_cancelled,
                strategist_applied=strategist_applied,
            ),
            obs=after_obs,
            batch_label=batch.summary_label,
        )

    def match_summary(self) -> dict[str, Any]:
        """Return structured v2 match telemetry for reporting and auditing."""
        ended_utc = self._ended_at_utc or utc_now_iso()
        ended_mono = self._ended_at_mono if self._ended_at_mono is not None else self._clock()
        obs_usage = getattr(self._observer, "token_usage", None)
        strat_usage = getattr(self._strategist, "token_usage", None)
        return {
            "match_id": self._match_id,
            "started_at": self._started_at_utc,
            "ended_at": ended_utc,
            "duration_s": round(max(0.0, ended_mono - self._started_at_mono), 3),
            "takeover_mode": self._runtime.takeover_mode,
            "final_phase": self._final_phase.value,
            "stop_reason": self._stop_reason or self._runtime.stop_signal.last_reason,
            "rounds_seen": list(self._rounds_seen),
            "observer_calls": self._observer_calls,
            "batches_executed": self._batches_executed,
            "verify_counts": dict(self._verify_counts),
            "strategist_launches": self._strategist_launches,
            "strategist_cancellations": self._strategist_cancellations,
            "strategist_applied": self._strategist_applied_count,
            "residual_active_contacts": len(self._runtime.touch_guard.active_contacts),
            "observer_token_usage": obs_usage if isinstance(obs_usage, dict) else {},
            "strategist_token_usage": strat_usage if isinstance(strat_usage, dict) else {},
            "six_clocks_path": (
                str(self._six_clocks.log_path(self._match_id))
                if self._six_clocks is not None
                else None
            ),
        }

    def save_match_summary(self, output_dir: Path | None = None) -> Path:
        """Persist redacted v2 match summary JSON."""
        target_dir = output_dir if output_dir is not None else (REPO_ROOT / "captures" / "m4a")
        target_dir.mkdir(parents=True, exist_ok=True)
        slug = sanitize_match_id_slug(self._match_id)
        target = target_dir / f"match_{slug}_v2_summary.json"
        raw = json.dumps(self.match_summary(), ensure_ascii=False, indent=2)
        target.write_text(redact_text(raw, self._secrets) + "\n", encoding="utf-8")
        return target

    async def run_match(
        self,
        *,
        max_ticks: int | None = None,
        max_minutes: float = 45.0,
        loop_interval_s: float = 0.0,
    ) -> V2MatchSummary:
        """Run dual-track ticks until match completes, stops, hits max_ticks, or times out."""
        self._started_at_utc = utc_now_iso()
        self._started_at_mono = self._clock()
        self._ended_at_utc = None
        self._ended_at_mono = None
        self._stop_reason = None

        deadline = self._started_at_mono + (max_minutes * 60.0)
        ticks_executed = 0
        actions_dispatched = 0
        completed = False
        stopped = False
        hard_stopped = False
        last_phase = self._runtime.current_phase
        hit_max_ticks = False

        try:
            while self._clock() < deadline:
                if max_ticks is not None and ticks_executed >= max_ticks:
                    hit_max_ticks = True
                    break
                outcome = await self.step_once()
                ticks_executed += 1
                last_phase = outcome.phase
                actions_dispatched += outcome.batch_steps_executed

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

                if outcome.batch_steps_executed > 0 and outcome.phase in (
                    MatchPhase.PVE_PREP,
                    MatchPhase.PVP_PREP,
                ):
                    continue

                sleep_s = v2_poll_interval_for_phase(outcome.phase, loop_interval_s)
                if sleep_s > 0.0:
                    await asyncio.sleep(sleep_s)
        finally:
            await self._cancel_strategist_if_running()
            self._ended_at_utc = utc_now_iso()
            self._ended_at_mono = self._clock()
            self._final_phase = last_phase
            if self._stop_reason is None:
                if completed:
                    self._stop_reason = "match_completed"
                elif stopped:
                    self._stop_reason = self._runtime.stop_signal.last_reason or "stopped"
                elif hit_max_ticks:
                    self._stop_reason = "max_ticks"
                elif self._clock() >= deadline:
                    self._stop_reason = "timeout"
            if self._summary_output_dir is not None:
                self.save_match_summary(self._summary_output_dir)

        return V2MatchSummary(
            match_id=self._match_id,
            ticks_executed=ticks_executed,
            batches_executed=self._batches_executed,
            actions_dispatched=actions_dispatched,
            completed=completed,
            stopped=stopped,
            hard_stopped=hard_stopped,
            final_phase=last_phase,
            verify_counts=dict(self._verify_counts),
        )


async def _run_live_v2_cli(args: argparse.Namespace) -> int:
    settings = get_settings()
    configure_logging(settings)

    slot_map = load_slot_map()
    rules = load_rules_snapshot()
    holder = LatestObservationHolder()

    driver = MuMuIpcDriver.from_settings(settings)
    driver.connect()

    owner_token = _resolve_owner_token(settings)
    all_secrets = [*settings.secret_values(), owner_token]
    six_clocks = SixClocksLogger(
        runs_dir=settings.resolved_runs_dir(),
        secrets=all_secrets,
    )

    takeover_mode: TakeoverMode = args.takeover_mode
    runtime = BrainRuntime(
        driver=driver,
        snapshot_producer=holder.produce_snapshot,
        takeover_mode=takeover_mode,
        min_post_release_gap_s=DEFAULT_LIVE_POST_RELEASE_GAP_S,
    )

    shared_http = httpx.AsyncClient(
        timeout=settings.llm_timeout_seconds,
        limits=_SHARED_HTTP_LIMITS,
    )
    fast_observer = V2FastObserver(
        settings=settings,
        rules=rules,
        slot_map=slot_map,
        model=args.fast_model,
        client=shared_http,
    )
    strategist = DirectMagpieStrategist(
        settings=settings,
        model=args.deep_model,
        client=shared_http,
    )
    live_source = LiveV2ObservationSource(
        driver=driver,
        observer=fast_observer,
        change_gate=ChangeGate(),
    )

    ws_app: BrainApp | None = None
    ws_server: uvicorn.Server | None = None
    ws_task: asyncio.Task[None] | None = None
    cli_heartbeat_task: asyncio.Task[None] | None = None
    orchestrator_box: list[V2MatchOrchestrator] = []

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

    summary_dir = REPO_ROOT / "captures" / "m4a"
    resolved_match_id = args.match_id or _default_match_id()
    runs_dir = settings.resolved_runs_dir()
    runs_dir.mkdir(parents=True, exist_ok=True)
    live_log_path = runs_dir / f"{sanitize_match_id_slug(resolved_match_id)}.log"
    live_log_fh = live_log_path.open("a", encoding="utf-8", newline="\n")

    def _emit_live_progress(line: str) -> None:
        print(line, flush=True)
        live_log_fh.write(line + "\n")
        live_log_fh.flush()

    def _capture_live_bgr() -> np.ndarray:
        bgr, _w, _h = driver.capture_bgr()
        return bgr

    orchestrator = V2MatchOrchestrator(
        runtime=runtime,
        observer=live_source,
        slot_map=slot_map,
        rules=rules,
        strategist=strategist,
        six_clocks=six_clocks,
        ws_app=ws_app,
        match_id=resolved_match_id,
        snapshot_holder=holder,
        capture_bgr=_capture_live_bgr,
        post_batch_settle_s=0.30,
        shop_post_capture_delay_s=DEFAULT_LIVE_SHOP_POST_CAPTURE_DELAY_S,
        pause_debounce_frames=3,
        progress_callback=_emit_live_progress,
        redact_secrets=all_secrets,
        summary_output_dir=summary_dir,
    )
    orchestrator_box.append(orchestrator)

    try:
        await runtime.start()
        if ws_server is not None:
            ws_task = asyncio.create_task(ws_server.serve(), name="lingpaw-v2-ws-server")
            await asyncio.sleep(0.1)

        if args.authorize_match:
            runtime.authorize_single_match("v2_cli_single_match")
            if not args.with_ws:
                cli_heartbeat_task = asyncio.create_task(
                    v2_cli_heartbeat_loop(runtime, interval_s=0.5),
                    name="lingpaw-v2-cli-heartbeat",
                )

        summary = await orchestrator.run_match(
            max_minutes=args.max_minutes,
            loop_interval_s=args.loop_interval,
        )
        telemetry = orchestrator.match_summary()
        logger.info(
            "v2 match finished: match_id=%s mode=%s completed=%s stopped=%s hard_stopped=%s "
            "final_phase=%s batches=%d actions=%d verify=%s",
            summary.match_id,
            telemetry["takeover_mode"],
            summary.completed,
            summary.stopped,
            summary.hard_stopped,
            summary.final_phase.value,
            summary.batches_executed,
            summary.actions_dispatched,
            summary.verify_counts,
        )
        return 0 if summary.completed or not summary.hard_stopped else 2
    finally:
        with contextlib.suppress(Exception):
            orchestrator.save_match_summary(summary_dir)
        with contextlib.suppress(Exception):
            live_log_fh.close()
        if cli_heartbeat_task is not None:
            cli_heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cli_heartbeat_task
        if ws_server is not None:
            ws_server.should_exit = True
        if ws_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await ws_task
        with contextlib.suppress(Exception):
            await strategist.close()
        with contextlib.suppress(Exception):
            await fast_observer.aclose()
        with contextlib.suppress(Exception):
            await shared_http.aclose()
        await runtime.stop()
        driver.disconnect()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lingpaw.agent.v2_loop",
        description="LingPaw v2 dual-track async + 1..6-step batching match orchestrator.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Mount live MuMuIpcDriver, BrainRuntime, V2FastObserver, and DirectMagpieStrategist.",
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
        "--takeover-mode",
        choices=("manual", "strict"),
        default="manual",
        help="Takeover mode: manual (Stop button + Ctrl+Shift+F12) or strict (WM_INPUT).",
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
        help="Optional explicit match_id for Six Clocks JSONL & live log tee.",
    )
    parser.add_argument(
        "--fast-model",
        type=str,
        default=None,
        help="Optional model override for V2FastObserver.",
    )
    parser.add_argument(
        "--deep-model",
        type=str,
        default=None,
        help="Optional model override for DirectMagpieStrategist.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not args.live:
        parser.error("Refusing to run without --live (offline verification uses pytest).")
    return asyncio.run(_run_live_v2_cli(args))


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(main())


__all__ = [
    "DEFAULT_COMBAT_STRATEGIST_WINDOW_S",
    "DEFAULT_LIVE_CHOICE_SETTLE_S",
    "DEFAULT_LIVE_POST_RELEASE_GAP_S",
    "DEFAULT_LIVE_SHOP_POST_CAPTURE_DELAY_S",
    "LiveV2ObservationSource",
    "V2MatchOrchestrator",
    "V2MatchSummary",
    "V2ObservationSource",
    "V2StepOutcome",
    "build_arg_parser",
    "format_v2_progress_line",
    "main",
    "v2_cli_heartbeat_loop",
    "v2_poll_interval_for_phase",
]
