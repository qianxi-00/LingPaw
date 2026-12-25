"""Cartridge-agnostic v3 runtime composition root bridging safety, PTC, voice, and cartridges."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable
from uuid import uuid4

from lingpaw.cartridges.base import CartridgeRegistry, EnvironmentCartridge
from lingpaw.core.orchestrator.events import UnifiedEnvEvent, UnifiedEnvEventBus
from lingpaw.core.orchestrator.ledger import PrefixLockedLedger
from lingpaw.core.orchestrator.runtime import DualDecoupledOrchestrator, ThreeWayMixedRouter
from lingpaw.core.ptc.interpreter import RestrictedPTCRunner
from lingpaw.core.ptc.models import DEFAULT_QUOTA, PTCQuotaConfig, ToolDescriptor
from lingpaw.core.runtime.core_runtime import CoreSafetyRuntime
from lingpaw.core.safety import ConfirmRequest, TakeoverMode
from lingpaw.core.vision_cache.hot_frame_ring import HotFrameRing
from lingpaw.core.voice.base import VoiceFrontendAdapter
from lingpaw.core.voice.cancel_guard import VoiceCancelGuard
from lingpaw.logging_redaction import redact_text
from lingpaw.safety.native_input_guard import DEFAULT_ESCAPE_HOTKEY

_TERMINAL_PROGRESS_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "cancelled", "paused"}
)
_PRECHECK_SKIP_SETTLE_REASONS: frozenset[str] = frozenset(
    {"window_not_found", "missing_llm_config", "missing_grant"}
)

if TYPE_CHECKING:
    from lingpaw.runtime.five_unit_runtime import BrainRuntime
    from lingpaw.server.ws_server import BrainApp


TextCommandCallback = Callable[[str], Awaitable[None] | None]
RunnerState = Literal["idle", "running", "cancelling"]
ThoughtPillCallback = Callable[[str], Awaitable[None] | None]
TaskProgressCallback = Callable[[str, str, str], Awaitable[None] | None]
TerminalProgressCallback = Callable[[str, str, str, int | None], Awaitable[None] | None]
TerminalCleanupCallback = Callable[[int | None], None]
ActionEventCallback = Callable[[str, str, str, str, str | None], Awaitable[None] | None]


class AgentBusyError(RuntimeError):
    """Raised when a concurrent user_text_command arrives while an agent task is active."""


@runtime_checkable
class GeneralAgentRunner(Protocol):
    """Single-slot background command runner attached to ``V3RuntimeBundle``."""

    async def run_command(
        self,
        command_text: str,
        *,
        task_id: str,
        on_thought_pill: Callable[[str], Awaitable[None] | None] | None = None,
        on_task_progress: Callable[[str, str], Awaitable[None] | None] | None = None,
        on_action_event: Callable[[str, str, str, str | None], Awaitable[None] | None]
        | None = None,
    ) -> Mapping[str, Any]: ...


class AudioHubLike(Protocol):
    async def flush_playback(self, *, control_session_id: str | None = None) -> int: ...


class UplinkFrameLike(Protocol):
    @property
    def pcm_bytes(self) -> bytes: ...

    @property
    def sample_rate_hz(self) -> int: ...


async def _maybe_await(result: Awaitable[None] | None) -> None:
    if inspect.isawaitable(result):
        await result


def adapt_cartridge_toolbox(
    cartridge: EnvironmentCartridge,
    *,
    meta_resolver: Callable[[], Mapping[str, Any]] | None = None,
    on_hard_stop: Callable[[str], None] | None = None,
    before_match: Callable[[], None] | None = None,
) -> dict[str, ToolDescriptor]:
    """Adapt cartridge tool descriptors to RestrictedPTCRunner / HostToolProxy contracts.

    When `meta_resolver` is supplied, every tool's `high_risk_matcher` evaluates
    `cartridge.pre_dispatch_guard(..., latest_meta)` so metadata-sensitive actions
    (e.g. password fields or sensitive labels hit by `pointer_click` / `uia_invoke`)
    always pause at `ConfirmGate` before execution.
    """
    adapted: dict[str, ToolDescriptor] = {}
    for name, descriptor in cartridge.get_ptc_toolbox().items():
        matcher: Callable[..., str | None] | None = None
        raw_matcher = descriptor.high_risk_matcher
        if raw_matcher is not None or meta_resolver is not None:

            def _wrapped_matcher(
                *args: Any,
                _raw: Callable[[tuple[Any, ...], Mapping[str, Any]], bool] | None = raw_matcher,
                _tool_name: str = name,
                **kwargs: Any,
            ) -> str | None:
                if before_match is not None:
                    before_match()
                if meta_resolver is not None:
                    verdict = cartridge.pre_dispatch_guard(
                        _tool_name, args, kwargs, meta_resolver()
                    )
                    if verdict.hard_stop:
                        if on_hard_stop is not None:
                            on_hard_stop(
                                verdict.abort_reason
                                or f"{cartridge.manifest.cartridge_id}_hard_stop"
                            )
                        return None
                    if not verdict.allow:
                        return None
                    if verdict.requires_confirmation:
                        return verdict.confirm_prompt or f"high_risk:{_tool_name}"
                if _raw is not None and _raw(args, kwargs):
                    return f"high_risk:{_tool_name}"
                return None

            matcher = _wrapped_matcher

        requires_lease = (
            descriptor.effect_class != "read_only"
            and (
                name.startswith(("pointer_", "keyboard_"))
                or name in {"scroll", "send_keys", "synthetic_key", "uia_key"}
            )
        )
        adapted[name] = ToolDescriptor(
            name=descriptor.name,
            handler=descriptor.handler,
            effect_class=descriptor.effect_class,
            high_risk_matcher=matcher,
            requires_physical_lease=requires_lease,
        )
    return adapted


@dataclass(slots=True)
class V3RuntimeBundle:
    """Composable v3/v4 Brain runtime tying safety, registry, vision ring, ledger, voice & agent."""

    core_runtime: CoreSafetyRuntime
    registry: CartridgeRegistry
    hot_frame_ring: HotFrameRing
    event_bus: UnifiedEnvEventBus
    ledger: PrefixLockedLedger
    orchestrator: DualDecoupledOrchestrator | None = None
    voice_adapter: VoiceFrontendAdapter | None = None
    audio_hub: AudioHubLike | None = None
    voice_enabled: bool = False
    general_agent_runner: GeneralAgentRunner | None = None
    secrets: tuple[str, ...] = ()
    terminal_emit_timeout_s: float = 2.0
    _text_command_handler: TextCommandCallback | None = field(default=None, repr=False)
    _runner_state: RunnerState = field(default="idle", init=False)
    _active_runner_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _active_runner_task_id: str | None = field(default=None, init=False)
    _active_runner_session: int | None = field(default=None, init=False, repr=False)
    _runner_loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _runner_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _pending_emit_tasks: set[asyncio.Task[Any]] = field(
        default_factory=set, init=False, repr=False
    )
    _on_thought_pill: ThoughtPillCallback | None = field(default=None, init=False, repr=False)
    _on_task_progress: TaskProgressCallback | None = field(default=None, init=False, repr=False)
    _on_task_progress_terminal: TerminalProgressCallback | None = field(
        default=None, init=False, repr=False
    )
    _on_terminal_cleanup: TerminalCleanupCallback | None = field(
        default=None, init=False, repr=False
    )
    _on_action_event: ActionEventCallback | None = field(default=None, init=False, repr=False)
    _stop_cb_registered: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self.core_runtime.stop_signal.register_callback(self._on_stop_signal)
        self._stop_cb_registered = True

    @property
    def runner_state(self) -> RunnerState:
        with self._runner_lock:
            return self._runner_state

    @property
    def active_runner_task_id(self) -> str | None:
        with self._runner_lock:
            return self._active_runner_task_id

    @property
    def active_runner_task(self) -> asyncio.Task[None] | None:
        with self._runner_lock:
            return self._active_runner_task

    def _cancel_runner_task(self, *, session: int | None = None) -> None:
        with self._runner_lock:
            task = self._active_runner_task
            loop = self._runner_loop
            if task is None or task.done():
                return
            if self._runner_state == "cancelling":
                return
            if (
                session is not None
                and self._active_runner_session is not None
                and session < self._active_runner_session
            ):
                return
            self._runner_state = "cancelling"
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (loop is None or running is loop):
            task.cancel()
        elif loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    def _track_emit_task(self, emit_task: asyncio.Task[Any]) -> None:
        self._pending_emit_tasks.add(emit_task)

        def _on_emit_done(done_task: asyncio.Task[Any]) -> None:
            self._pending_emit_tasks.discard(done_task)
            if not done_task.cancelled():
                with contextlib.suppress(Exception):
                    done_task.exception()

        emit_task.add_done_callback(_on_emit_done)

    async def cancel_pending_emit_tasks(self) -> None:
        pending = [t for t in list(self._pending_emit_tasks) if not t.done()]
        for emit_task in pending:
            emit_task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _on_stop_signal(self, _reason: str, session: int) -> None:
        """Cancel any active GeneralAgentRunner task in <50ms on StopSignal from any thread."""
        # DualDecoupledOrchestrator handles its own thread-safe stop_signal callback.
        self._cancel_runner_task(session=session)

    def bind_audio_hub(self, audio_hub: AudioHubLike | None) -> None:
        self.audio_hub = audio_hub

    def bind_stage_callbacks(
        self,
        *,
        on_thought_pill: ThoughtPillCallback | None = None,
        on_task_progress: TaskProgressCallback | None = None,
        on_task_progress_terminal: TerminalProgressCallback | None = None,
        on_terminal_cleanup: TerminalCleanupCallback | None = None,
        on_action_event: ActionEventCallback | None = None,
    ) -> None:
        self._on_thought_pill = on_thought_pill
        self._on_task_progress = on_task_progress
        self._on_task_progress_terminal = on_task_progress_terminal
        self._on_terminal_cleanup = on_terminal_cleanup
        self._on_action_event = on_action_event

    def attach_general_agent_runner(self, runner: GeneralAgentRunner | None) -> None:
        self.general_agent_runner = runner

    def attach_orchestrator(self, orchestrator: DualDecoupledOrchestrator) -> None:
        self.orchestrator = orchestrator
        if self.voice_adapter is None:
            self.voice_adapter = orchestrator.voice

    def register_cartridge(self, cartridge: EnvironmentCartridge) -> None:
        self.registry.register(cartridge)

    def switch_cartridge(self, cartridge_id: str) -> EnvironmentCartridge:
        cartridge = self.registry.switch(cartridge_id)
        self.ledger.record_cartridge_switch(cartridge_id)
        return cartridge

    def stop_active_task(self, reason: str = "task_cancelled") -> None:
        with self._runner_lock:
            has_runner = (
                self._active_runner_task is not None and not self._active_runner_task.done()
            )
        has_orch = self.orchestrator is not None and self.orchestrator.has_active_tasks
        if (has_runner or has_orch) and not self.core_runtime.stop_signal.is_stopped:
            self.core_runtime.trigger_emergency_stop(reason)
        if self.orchestrator is not None:
            self.orchestrator.cancel_active_task()
        self._cancel_runner_task()

    async def _run_agent_slot(
        self,
        runner: GeneralAgentRunner,
        task_id: str,
        command_text: str,
        started: list[bool] | None = None,
        *,
        bound_grant_id: str | None = None,
        bound_session: int | None = None,
    ) -> None:
        if started is None:
            cur_grant = self.core_runtime.grant_manager.current_grant()
            bound_grant_id = cur_grant.grant_id if cur_grant is not None else None
            bound_session = self.core_runtime.stop_signal.session_counter
        else:
            started[0] = True
        cached_terminal: tuple[str, str] | None = None
        stop_reason = "failed"
        final_status = "failed"
        final_summary = "Task failed"

        async def _emit_pill(text: str) -> None:
            if self._on_thought_pill is not None:
                await _maybe_await(self._on_thought_pill(redact_text(text, self.secrets)[:80]))

        async def _emit_progress(status: str, summary: str) -> None:
            if self._on_task_progress is not None:
                await _maybe_await(
                    self._on_task_progress(
                        task_id, status, redact_text(summary, self.secrets)[:512]
                    )
                )

        async def _emit_terminal(status: str, summary: str, task_session: int | None) -> None:
            safe_summary = redact_text(summary, self.secrets)[:512]
            if self._on_task_progress_terminal is not None:
                await _maybe_await(
                    self._on_task_progress_terminal(task_id, status, safe_summary, task_session)
                )
            elif self._on_task_progress is not None:
                await _maybe_await(self._on_task_progress(task_id, status, safe_summary))

        async def _intercept_progress(status: str, summary: str) -> None:
            nonlocal cached_terminal
            if status in _TERMINAL_PROGRESS_STATUSES:
                cached_terminal = (status, summary)
                return
            await _emit_progress(status, summary)

        async def _emit_action(
            action_id: str,
            action_name: str,
            verify_status: str,
            cancel_reason: str | None = None,
        ) -> None:
            if self._on_action_event is not None:
                await _maybe_await(
                    self._on_action_event(
                        task_id, action_id, action_name, verify_status, cancel_reason
                    )
                )

        def _verify_bound_session_matches() -> None:
            if (
                bound_session is not None
                and self.core_runtime.stop_signal.session_counter != bound_session
            ):
                raise asyncio.CancelledError("Session changed before task started")
            cur = self.core_runtime.grant_manager.current_grant()
            cur_id = cur.grant_id if cur is not None else None
            if cur_id != bound_grant_id:
                raise asyncio.CancelledError("Bound grant changed before task started")

        try:
            _verify_bound_session_matches()
            await _emit_pill(command_text[:80])
            await _emit_progress("running", f"Running: {command_text}")
            _verify_bound_session_matches()
            result = await runner.run_command(
                command_text,
                task_id=task_id,
                on_thought_pill=_emit_pill,
                on_task_progress=_intercept_progress,
                on_action_event=_emit_action,
            )
            ok = bool(result.get("ok", True)) if isinstance(result, Mapping) else True
            raw_stop = (
                str(result.get("stop_reason") or "").strip()
                if isinstance(result, Mapping)
                else ""
            )
            stop_reason = raw_stop or ("completed" if ok else "failed")
            raw_summary = (
                str(result.get("summary") or raw_stop or ("completed" if ok else "failed"))
                if isinstance(result, Mapping)
                else "completed"
            )
            if self.core_runtime.stop_signal.is_stopped:
                final_status = "cancelled"
                final_summary = (
                    cached_terminal[1]
                    if (cached_terminal is not None and cached_terminal[0] == "cancelled")
                    else raw_summary
                )
            elif stop_reason in ("finish:paused", "target_window_occluded"):
                final_status = "paused"
                final_summary = raw_summary
            elif stop_reason == "goal_completed" or ok:
                final_status = "completed"
                final_summary = raw_summary
            elif cached_terminal is not None and cached_terminal[0] == "paused":
                final_status = "paused"
                final_summary = raw_summary
            else:
                final_status = "failed"
                final_summary = raw_summary
        except asyncio.CancelledError:
            stop_reason = "task_cancelled"
            final_status = "cancelled"
            final_summary = (
                cached_terminal[1]
                if (cached_terminal is not None and cached_terminal[0] == "cancelled")
                else "Task cancelled"
            )
            raise
        except Exception as exc:
            stop_reason = f"exception:{type(exc).__name__}"
            final_status = "cancelled" if self.core_runtime.stop_signal.is_stopped else "failed"
            final_summary = (
                "Task cancelled"
                if final_status == "cancelled"
                else f"Task failed: {type(exc).__name__}"
            )
        finally:
            # 1. ALL synchronous local terminal cleanup runs BEFORE the first network await.
            if bound_grant_id is not None and stop_reason not in _PRECHECK_SKIP_SETTLE_REASONS:
                with contextlib.suppress(Exception):
                    self.core_runtime.complete_grant_session(
                        bound_grant_id, f"task_terminal:{stop_reason}"
                    )
            if self._on_terminal_cleanup is not None:
                with contextlib.suppress(Exception):
                    self._on_terminal_cleanup(bound_session)
            # 2. Deliver the single terminal broadcast shielded against overlapping STOP cancels.
            #    Hold the runner slot until emit completes or times out, then ALWAYS release it.
            emit_task = asyncio.create_task(
                _emit_terminal(final_status, final_summary, bound_session),
                name=f"lingpaw-terminal-{task_id}",
            )
            self._track_emit_task(emit_task)
            try:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(emit_task),
                        timeout=self.terminal_emit_timeout_s,
                    )
                except asyncio.CancelledError:
                    raise
                except (TimeoutError, Exception):
                    pass
            finally:
                with self._runner_lock:
                    if self._active_runner_task_id == task_id:
                        self._active_runner_task = None
                        self._active_runner_task_id = None
                        self._active_runner_session = None
                        self._runner_loop = None
                        self._runner_state = "idle"

    async def user_text_command(self, text: str) -> str | None:
        cleaned = text.strip()
        if not cleaned:
            return None
        if self._text_command_handler is not None:
            await _maybe_await(self._text_command_handler(cleaned))
        if VoiceCancelGuard.should_cancel(cleaned, 1000.0):
            self.stop_active_task()
            await self.event_bus.publish(
                UnifiedEnvEvent(
                    source="stage_text",
                    kind="user_text_command",
                    payload={"text": cleaned},
                )
            )
            return None

        task_id: str | None = None
        runner = self.general_agent_runner
        if runner is not None:
            loop = asyncio.get_running_loop()
            with self._runner_lock:
                if self._runner_state != "idle" or (
                    self._active_runner_task is not None and not self._active_runner_task.done()
                ):
                    raise AgentBusyError(
                        "An agent task is already active; stop or wait for it to finish first"
                    )
                task_id = f"task-{uuid4().hex[:8]}"
                started = [False]
                cur_grant = self.core_runtime.grant_manager.current_grant()
                bound_grant_id: str | None = cur_grant.grant_id if cur_grant is not None else None
                bound_session = self.core_runtime.stop_signal.session_counter
                self._runner_state = "running"
                self._active_runner_task_id = task_id
                self._active_runner_session = bound_session
                self._runner_loop = loop
                # Schedule without awaiting so /v2/control heartbeat & STOP remain non-blocking.
                created_task = asyncio.create_task(
                    self._run_agent_slot(
                        runner,
                        task_id,
                        cleaned,
                        started,
                        bound_grant_id=bound_grant_id,
                        bound_session=bound_session,
                    ),
                    name=f"lingpaw-agent-{task_id}",
                )
                self._active_runner_task = created_task
                bound_task_id = task_id

                def _on_runner_done(finished: asyncio.Task[None]) -> None:
                    with self._runner_lock:
                        if self._active_runner_task is finished:
                            self._active_runner_task = None
                            self._active_runner_task_id = None
                            self._active_runner_session = None
                            self._runner_loop = None
                            self._runner_state = "idle"
                    if not finished.cancelled():
                        with contextlib.suppress(Exception):
                            finished.exception()
                    if finished.cancelled() and not started[0]:
                        if bound_grant_id is not None:
                            with contextlib.suppress(Exception):
                                self.core_runtime.complete_grant_session(
                                    bound_grant_id, "task_cancelled_before_start"
                                )
                        if self._on_terminal_cleanup is not None:
                            with contextlib.suppress(Exception):
                                self._on_terminal_cleanup(bound_session)
                        if (
                            (
                                self._on_task_progress_terminal is not None
                                or self._on_task_progress is not None
                            )
                            and not loop.is_closed()
                        ):
                            term_cb = self._on_task_progress_terminal
                            prog_cb = self._on_task_progress
                            safe_summary = redact_text("Task cancelled before start", self.secrets)[
                                :512
                            ]

                            async def _emit_prestart_cancel() -> None:
                                with contextlib.suppress(Exception):
                                    if term_cb is not None:
                                        await _maybe_await(
                                            term_cb(
                                                bound_task_id,
                                                "cancelled",
                                                safe_summary,
                                                bound_session,
                                            )
                                        )
                                    elif prog_cb is not None:
                                        await _maybe_await(
                                            prog_cb(bound_task_id, "cancelled", safe_summary)
                                        )

                            with contextlib.suppress(RuntimeError):
                                notify_task = loop.create_task(_emit_prestart_cancel())
                                self._track_emit_task(notify_task)

                created_task.add_done_callback(_on_runner_done)

        await self.event_bus.publish(
            UnifiedEnvEvent(
                source="stage_text",
                kind="user_text_command",
                payload={"text": cleaned},
            )
        )
        return task_id

    async def voice_control(self, enabled: bool, *, flush_audio: bool = True) -> None:
        self.voice_enabled = enabled
        if not enabled:
            if self.voice_adapter is not None:
                self.voice_adapter.interrupt_playback()
            if flush_audio and self.audio_hub is not None:
                await self.audio_hub.flush_playback()

    async def on_uplink_pcm(self, frame: UplinkFrameLike) -> None:
        if self.voice_adapter is None or self.core_runtime.stop_signal.is_stopped:
            return
        await self.voice_adapter.push_uplink_pcm(frame.pcm_bytes, frame.sample_rate_hz)

    async def emergency_stop(self, reason: str = "emergency_stop") -> int:
        session = self.core_runtime.trigger_emergency_stop(reason)
        self.stop_active_task(reason)
        if self.voice_adapter is not None:
            self.voice_adapter.interrupt_playback()
        if self.audio_hub is not None:
            await self.audio_hub.flush_playback()
        return session

    def acquire_physical_lease(
        self,
        *,
        cartridge: EnvironmentCartridge,
        latest_meta: Mapping[str, Any],
    ) -> AbstractContextManager[Any]:
        """Acquire a fail-closed physical input lease strictly validated against active grant."""
        grant = self.core_runtime.grant_manager.current_grant()
        if grant is None:
            raise PermissionError("active grant required for physical input")
        if (
            cartridge.manifest.grant_policy == "window_allowlist"
            or grant.policy == "window_allowlist"
        ):
            window_title = str(
                latest_meta.get("window_title") or latest_meta.get("title") or ""
            ).strip()
            raw_hwnd = latest_meta.get("hwnd")
            raw_pid = latest_meta.get("pid")
            hwnd = raw_hwnd if type(raw_hwnd) is int and raw_hwnd > 0 else None
            pid = raw_pid if type(raw_pid) is int and raw_pid > 0 else None
            if not window_title and not (hwnd is not None and pid is not None):
                raise PermissionError(
                    "window_title or auxiliary (hwnd, pid) required for "
                    "window_allowlist physical input"
                )
            return self.core_runtime.physical_input(
                grant.grant_id,
                window_title or None,
                hwnd=hwnd,
                pid=pid,
            )
        if not self.core_runtime.grant_manager.validate(grant.grant_id):
            raise PermissionError("grant is no longer active for physical input")
        return self.core_runtime.physical_leases.acquire()

    def build_ptc_runner(
        self,
        *,
        cartridge_id: str | None = None,
        latest_meta: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
        on_confirm_request: Callable[[ConfirmRequest], None] | None = None,
        confirm_timeout_s: float = 30.0,
        loop: asyncio.AbstractEventLoop | None = None,
        quota: PTCQuotaConfig = DEFAULT_QUOTA,
        shadow_mode: bool = False,
    ) -> RestrictedPTCRunner:
        """Build a RestrictedPTCRunner bound to a registered cartridge and CoreSafetyRuntime."""
        cartridge = (
            self.registry.get(cartridge_id) if cartridge_id is not None else self.registry.active
        )
        if cartridge is None:
            raise RuntimeError("No active cartridge selected for PTC execution")

        call_state = threading.local()

        def _reset_confirm_state() -> None:
            call_state.confirm_future = None

        def _resolve_meta() -> Mapping[str, Any]:
            if callable(latest_meta):
                return latest_meta()
            if latest_meta is not None:
                return latest_meta
            return {}

        def _on_hard_stop(reason: str) -> None:
            self.core_runtime.trigger_emergency_stop(reason)

        def _pre_dispatch_guard(
            tool: ToolDescriptor, args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> bool:
            confirm_future: Future[bool] | None = getattr(call_state, "confirm_future", None)
            call_state.confirm_future = None
            was_confirmed = bool(
                confirm_future is not None
                and confirm_future.done()
                and not confirm_future.cancelled()
                and confirm_future.exception() is None
                and confirm_future.result() is True
            )
            verdict = cartridge.pre_dispatch_guard(tool.name, args, kwargs, _resolve_meta())
            if verdict.hard_stop:
                _on_hard_stop(
                    verdict.abort_reason or f"{cartridge.manifest.cartridge_id}_hard_stop"
                )
                return False
            if not verdict.allow:
                return False
            return not verdict.requires_confirmation or was_confirmed

        confirm_callback: Callable[[str], bool | Future[bool]] | None = None
        if on_confirm_request is not None:
            target_loop = loop
            if target_loop is None:
                with contextlib.suppress(RuntimeError):
                    target_loop = asyncio.get_running_loop()

            def _confirm(reason: str) -> Future[bool]:
                if target_loop is None or not target_loop.is_running():
                    raise RuntimeError("Running asyncio loop required for ConfirmGate approval")

                async def _await_decision() -> bool:
                    status = await self.core_runtime.confirm_gate.request_and_wait(
                        cartridge_id=cartridge.manifest.cartridge_id,
                        action_summary=reason,
                        risk_reason=reason,
                        on_request=on_confirm_request,
                        timeout_s=confirm_timeout_s,
                    )
                    return status == "approved"

                fut = asyncio.run_coroutine_threadsafe(_await_decision(), target_loop)
                call_state.confirm_future = fut
                return fut

            confirm_callback = _confirm

        def _physical_lease_factory() -> AbstractContextManager[Any]:
            return self.acquire_physical_lease(
                cartridge=cartridge,
                latest_meta=_resolve_meta(),
            )

        return RestrictedPTCRunner(
            adapt_cartridge_toolbox(
                cartridge,
                meta_resolver=_resolve_meta,
                on_hard_stop=_on_hard_stop,
                before_match=_reset_confirm_state,
            ),
            stop_signal=self.core_runtime.stop_signal,
            quota=quota,
            pre_dispatch_guard=_pre_dispatch_guard,
            confirm_callback=confirm_callback,
            physical_lease_factory=_physical_lease_factory,
            shadow_mode=shadow_mode,
        )

    async def start(self) -> None:
        if not self._stop_cb_registered:
            self.core_runtime.stop_signal.register_callback(self._on_stop_signal)
            self._stop_cb_registered = True
        await self.core_runtime.start()

    async def stop(self) -> None:
        try:
            self.stop_active_task()
            task = self.active_runner_task
            if task is not None and not task.done():
                await asyncio.gather(task, return_exceptions=True)
            await self.cancel_pending_emit_tasks()
            if self.orchestrator is not None:
                await self.orchestrator.close()
            elif self.voice_adapter is not None:
                await self.voice_adapter.close()
        finally:
            if self._stop_cb_registered:
                self.core_runtime.stop_signal.unregister_callback(self._on_stop_signal)
                self._stop_cb_registered = False
            await self.core_runtime.stop()


def build_v3_runtime(
    *,
    core_runtime: CoreSafetyRuntime | None = None,
    cartridges: Sequence[EnvironmentCartridge] = (),
    initial_cartridge_id: str | None = None,
    takeover_mode: TakeoverMode = "manual",
    escalate_to_strict: bool = False,
    escape_hotkey: str = DEFAULT_ESCAPE_HOTKEY,
    allow_stop_button_only: bool = False,
    heartbeat_timeout_s: float = 2.5,
    hot_frame_ring: HotFrameRing | None = None,
    event_bus: UnifiedEnvEventBus | None = None,
    ledger: PrefixLockedLedger | None = None,
    voice_adapter: VoiceFrontendAdapter | None = None,
    orchestrator: DualDecoupledOrchestrator | None = None,
    router: ThreeWayMixedRouter | None = None,
    text_command_handler: TextCommandCallback | None = None,
    general_agent_runner: GeneralAgentRunner | None = None,
    secrets: Sequence[str] = (),
) -> V3RuntimeBundle:
    """Build a cartridge-agnostic v3/v4 runtime bundle ready for ws_server wiring."""
    effective_core = (
        core_runtime
        if core_runtime is not None
        else CoreSafetyRuntime(
            takeover_mode=takeover_mode,
            escalate_to_strict=escalate_to_strict,
            escape_hotkey=escape_hotkey,
            allow_stop_button_only=allow_stop_button_only,
            heartbeat_timeout_s=heartbeat_timeout_s,
        )
    )
    registry = CartridgeRegistry()
    for cartridge in cartridges:
        registry.register(cartridge)

    if ledger is not None:
        effective_ledger = ledger
    elif cartridges:
        signatures = tuple(
            f"{m.cartridge_id}: {m.compact_tool_signature}" for m in registry.list()
        )
        effective_ledger = PrefixLockedLedger(signatures)
    else:
        effective_ledger = PrefixLockedLedger()

    effective_orchestrator = orchestrator
    if effective_orchestrator is None and voice_adapter is not None and router is not None:
        effective_orchestrator = DualDecoupledOrchestrator(
            voice_adapter,
            router,
            effective_core.stop_signal,
        )

    bundle = V3RuntimeBundle(
        core_runtime=effective_core,
        registry=registry,
        hot_frame_ring=hot_frame_ring if hot_frame_ring is not None else HotFrameRing(),
        event_bus=event_bus if event_bus is not None else UnifiedEnvEventBus(),
        ledger=effective_ledger,
        orchestrator=effective_orchestrator,
        voice_adapter=(
            voice_adapter
            if voice_adapter is not None
            else (effective_orchestrator.voice if effective_orchestrator is not None else None)
        ),
        general_agent_runner=general_agent_runner,
        secrets=tuple(secrets),
        _text_command_handler=text_command_handler,
    )
    if initial_cartridge_id is not None:
        bundle.switch_cartridge(initial_cartridge_id)
    return bundle


def create_v3_app(
    owner_token: str,
    *,
    v3_bundle: V3RuntimeBundle | None = None,
    runtime: BrainRuntime | None = None,
    cartridges: Sequence[EnvironmentCartridge] = (),
    initial_cartridge_id: str | None = None,
    manage_runtime_lifecycle: bool = False,
    **kwargs: Any,
) -> BrainApp:
    """Create a FastAPI BrainApp wired to a V3RuntimeBundle for /v2/control and /v2/audio."""
    from lingpaw.server.ws_server import create_v3_app as _server_create_v3_app

    return _server_create_v3_app(
        owner_token,
        v3_bundle=v3_bundle,
        runtime=runtime,
        cartridges=cartridges,
        initial_cartridge_id=initial_cartridge_id,
        manage_runtime_lifecycle=manage_runtime_lifecycle,
        **kwargs,
    )


__all__ = [
    "ActionEventCallback",
    "AgentBusyError",
    "AudioHubLike",
    "GeneralAgentRunner",
    "RunnerState",
    "TaskProgressCallback",
    "TerminalCleanupCallback",
    "TerminalProgressCallback",
    "TextCommandCallback",
    "ThoughtPillCallback",
    "UplinkFrameLike",
    "V3RuntimeBundle",
    "adapt_cartridge_toolbox",
    "build_v3_runtime",
    "create_v3_app",
]
