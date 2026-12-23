"""Cartridge-agnostic v3 runtime composition root bridging safety, PTC, voice, and cartridges."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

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

if TYPE_CHECKING:
    from lingpaw.runtime.five_unit_runtime import BrainRuntime
    from lingpaw.server.ws_server import BrainApp


TextCommandCallback = Callable[[str], Awaitable[None] | None]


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


def adapt_cartridge_toolbox(cartridge: EnvironmentCartridge) -> dict[str, ToolDescriptor]:
    """Adapt cartridge tool descriptors to RestrictedPTCRunner / HostToolProxy contracts."""
    adapted: dict[str, ToolDescriptor] = {}
    for name, descriptor in cartridge.get_ptc_toolbox().items():
        matcher: Callable[..., str | None] | None = None
        if descriptor.high_risk_matcher is not None:
            raw_matcher = descriptor.high_risk_matcher

            def _wrapped_matcher(
                *args: Any,
                _raw: Callable[[tuple[Any, ...], Mapping[str, Any]], bool] = raw_matcher,
                _tool_name: str = name,
                **kwargs: Any,
            ) -> str | None:
                return f"high_risk:{_tool_name}" if _raw(args, kwargs) else None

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
    """Composable v3 Brain runtime tying safety, registry, vision ring, ledger, and voice."""

    core_runtime: CoreSafetyRuntime
    registry: CartridgeRegistry
    hot_frame_ring: HotFrameRing
    event_bus: UnifiedEnvEventBus
    ledger: PrefixLockedLedger
    orchestrator: DualDecoupledOrchestrator | None = None
    voice_adapter: VoiceFrontendAdapter | None = None
    audio_hub: AudioHubLike | None = None
    voice_enabled: bool = False
    _text_command_handler: TextCommandCallback | None = field(default=None, repr=False)

    def bind_audio_hub(self, audio_hub: AudioHubLike | None) -> None:
        self.audio_hub = audio_hub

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

    def stop_active_task(self) -> None:
        if self.orchestrator is not None:
            self.orchestrator.cancel_active_task()

    async def user_text_command(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        if self._text_command_handler is not None:
            await _maybe_await(self._text_command_handler(cleaned))
        if self.orchestrator is not None and VoiceCancelGuard.should_cancel(cleaned, 1000.0):
            self.stop_active_task()
        await self.event_bus.publish(
            UnifiedEnvEvent(
                source="stage_text",
                kind="user_text_command",
                payload={"text": cleaned},
            )
        )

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
        self.stop_active_task()
        if self.voice_adapter is not None:
            self.voice_adapter.interrupt_playback()
        if self.audio_hub is not None:
            await self.audio_hub.flush_playback()
        return session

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

        def _resolve_meta() -> Mapping[str, Any]:
            if callable(latest_meta):
                return latest_meta()
            if latest_meta is not None:
                return latest_meta
            return {}

        def _pre_dispatch_guard(
            tool: ToolDescriptor, args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> bool:
            verdict = cartridge.pre_dispatch_guard(tool.name, args, kwargs, _resolve_meta())
            if verdict.hard_stop:
                self.core_runtime.trigger_emergency_stop(
                    verdict.abort_reason or f"{cartridge.manifest.cartridge_id}_hard_stop"
                )
            return verdict.allow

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

                return asyncio.run_coroutine_threadsafe(_await_decision(), target_loop)

            confirm_callback = _confirm

        def _physical_lease_factory() -> AbstractContextManager[Any]:
            meta = _resolve_meta()
            grant = self.core_runtime.grant_manager.current_grant()
            window_title = str(meta.get("window_title") or meta.get("title") or "")
            if grant is not None and grant.policy == "window_allowlist" and window_title:
                return self.core_runtime.physical_input(grant.grant_id, window_title)
            return self.core_runtime.physical_leases.acquire()

        return RestrictedPTCRunner(
            adapt_cartridge_toolbox(cartridge),
            stop_signal=self.core_runtime.stop_signal,
            quota=quota,
            pre_dispatch_guard=_pre_dispatch_guard,
            confirm_callback=confirm_callback,
            physical_lease_factory=_physical_lease_factory,
            shadow_mode=shadow_mode,
        )

    async def start(self) -> None:
        await self.core_runtime.start()

    async def stop(self) -> None:
        if self.orchestrator is not None:
            await self.orchestrator.close()
        elif self.voice_adapter is not None:
            await self.voice_adapter.close()
        await self.core_runtime.stop()


def build_v3_runtime(
    *,
    core_runtime: CoreSafetyRuntime | None = None,
    cartridges: Sequence[EnvironmentCartridge] = (),
    initial_cartridge_id: str | None = None,
    takeover_mode: TakeoverMode = "manual",
    heartbeat_timeout_s: float = 2.5,
    hot_frame_ring: HotFrameRing | None = None,
    event_bus: UnifiedEnvEventBus | None = None,
    ledger: PrefixLockedLedger | None = None,
    voice_adapter: VoiceFrontendAdapter | None = None,
    orchestrator: DualDecoupledOrchestrator | None = None,
    router: ThreeWayMixedRouter | None = None,
    text_command_handler: TextCommandCallback | None = None,
) -> V3RuntimeBundle:
    """Build a cartridge-agnostic v3 runtime bundle ready for ws_server wiring."""
    effective_core = (
        core_runtime
        if core_runtime is not None
        else CoreSafetyRuntime(
            takeover_mode=takeover_mode,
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
    "AudioHubLike",
    "TextCommandCallback",
    "UplinkFrameLike",
    "V3RuntimeBundle",
    "adapt_cartridge_toolbox",
    "build_v3_runtime",
    "create_v3_app",
]
