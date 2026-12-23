"""Environment contracts shared by the runtime and its cartridges."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

GrantPolicy = Literal["single_match", "window_allowlist", "workspace_scoped"]
EffectClass = Literal["read_only", "idempotent_nav", "side_effect_mutating"]


class CartridgeManifest(BaseModel):
    model_config = ConfigDict(frozen=True)

    cartridge_id: str
    display_name: str
    compact_tool_signature: str
    grant_policy: GrantPolicy


class PreDispatchVerdict(BaseModel):
    allow: bool
    abort_reason: str = ""
    hard_stop: bool = False
    requires_confirmation: bool = False
    confirm_prompt: str = ""


@dataclass(frozen=True, slots=True)
class CartridgeToolDescriptor:
    name: str
    handler: Callable[..., Any]
    effect_class: EffectClass
    high_risk_matcher: Callable[[tuple[Any, ...], Mapping[str, Any]], bool] | None = None


class CartridgeEvent(BaseModel):
    event_id: str
    cartridge_id: str
    timestamp_mono: float
    event_type: str
    summary_text: str
    roi_norm_box: tuple[int, int, int, int] | None = None
    policy: Literal["silent_context", "queued_bubble", "urgent_overlay", "hard_pause"] = (
        "silent_context"
    )


@runtime_checkable
class EnvironmentCartridge(Protocol):
    @property
    def manifest(self) -> CartridgeManifest: ...

    async def capture_and_extract(self) -> tuple[bytes, dict[str, Any], list[CartridgeEvent]]: ...

    def get_ptc_toolbox(self) -> Mapping[str, CartridgeToolDescriptor]: ...

    def pre_dispatch_guard(
        self,
        tool_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        latest_meta: Mapping[str, Any],
    ) -> PreDispatchVerdict: ...

    async def verify_and_summarize(
        self,
        before_meta: Mapping[str, Any],
        after_meta: Mapping[str, Any],
        raw_log: Sequence[Mapping[str, Any]],
    ) -> str: ...


class CartridgeRegistry:
    """Explicit selection only. The runtime, not this registry, owns grants."""

    def __init__(self) -> None:
        self._cartridges: dict[str, EnvironmentCartridge] = {}
        self._active: EnvironmentCartridge | None = None

    @property
    def active(self) -> EnvironmentCartridge | None:
        return self._active

    def register(self, cartridge: EnvironmentCartridge) -> None:
        cartridge_id = cartridge.manifest.cartridge_id
        if not cartridge_id.strip() or cartridge_id in self._cartridges:
            raise ValueError(f"Invalid or duplicate cartridge ID: {cartridge_id!r}")
        self._cartridges[cartridge_id] = cartridge

    def get(self, cartridge_id: str) -> EnvironmentCartridge:
        return self._cartridges[cartridge_id]

    def list(self) -> tuple[CartridgeManifest, ...]:
        return tuple(cartridge.manifest for cartridge in self._cartridges.values())

    def switch(self, cartridge_id: str) -> EnvironmentCartridge:
        self._active = self.get(cartridge_id)
        return self._active
