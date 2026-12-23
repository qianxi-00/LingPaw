"""Adapt the S19 observation, batch safety, and verification pipeline to the runtime."""

from __future__ import annotations

import time
import uuid
from base64 import b64decode
from collections.abc import Iterator, Mapping, Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter, ValidationError

from lingpaw.cartridges.base import (
    CartridgeEvent,
    CartridgeManifest,
    CartridgeToolDescriptor,
    EnvironmentCartridge,
    PreDispatchVerdict,
)
from lingpaw.perception.change_gate import encode_frame_jpeg_b64
from lingpaw.safety.models import MatchPhase, VerifyStatus

from .batch_runner import BatchExecutionTrace, BatchTranslator, ExecutableBatch, StepExecutionTrace
from .observer import (
    _AMBIGUOUS_IN_MATCH_SUMMARY_KEYWORDS,
    _IN_MATCH_GAMEPLAY_PHASES,
    MatchPlaybookMemory,
    apply_compact_safety_overrides,
)
from .perception_models import BatchStepSpec, CompactObservation, load_rules_snapshot, load_slot_map
from .verifier import BatchLedgerVerifier

if TYPE_CHECKING:
    from .v2_loop import V2ObservationSource

_MANIFEST = CartridgeManifest(
    cartridge_id="jcc_s19",
    display_name="金铲铲之战 S19",
    compact_tool_signature=(
        "buy_shop_slot(slot), buy_xp(), refresh_shop(), toggle_satchel(), "
        "equip_item(item_slot,x2,y2)"
    ),
    grant_policy="single_match",
)
_TRACE_LOG = TypeAdapter(tuple[StepExecutionTrace, ...])


def _field_texts(value: object) -> Iterator[str]:
    """Read unvalidated strings, choice lists and legacy card title/description fields."""
    entries = value if isinstance(value, (list, tuple)) else (value,)
    for entry in entries:
        if isinstance(entry, str):
            yield entry
        elif isinstance(entry, Mapping):
            yield from (text for text in entry.values() if isinstance(text, str))


def _raw_sensitive_ui(meta: Mapping[str, Any], keywords: Sequence[str]) -> bool:
    """Check explicit UI signals even when unrelated observation fields cannot validate."""
    phase = meta.get("phase")
    if meta.get("sensitive") or meta.get("sensitive_detected"):
        return True
    if isinstance(phase, str) and phase.strip().casefold() in (
        MatchPhase.HARD_STOPPED,
        "payment",
        "store",
        "disenchant",
    ):
        return True

    popup = meta.get("popup_text")
    in_match_no_popup = (
        isinstance(phase, str)
        and phase in _IN_MATCH_GAMEPLAY_PHASES
        and (popup is None or (isinstance(popup, str) and not popup.strip()))
    )
    for field, value in meta.items():
        summary = in_match_no_popup and field in ("pill", "note_delta")
        for text in _field_texts(value):
            for keyword in keywords:
                if summary and keyword in _AMBIGUOUS_IN_MATCH_SUMMARY_KEYWORDS:
                    continue
                if keyword and keyword in text:
                    return True
    return False


def _equip_item(item_slot: int, x2: float, y2: float) -> dict[str, Any]:
    return {
        "op": "drag",
        "purpose": "equip_item",
        "item_slot": item_slot,
        "x2": x2,
        "y2": y2,
    }


def _slot_tool(name: str, target: str) -> CartridgeToolDescriptor:
    return CartridgeToolDescriptor(
        name, lambda: {"op": "slot_tap", "target": target}, "side_effect_mutating"
    )


_TOOLS = MappingProxyType(
    {
        tool.name: tool
        for tool in (
            CartridgeToolDescriptor(
                "buy_shop_slot",
                lambda slot: {"op": "slot_tap", "target": f"shop_{slot}"},
                "side_effect_mutating",
            ),
            _slot_tool("buy_xp", "buy_xp"),
            _slot_tool("refresh_shop", "refresh_shop"),
            _slot_tool("toggle_satchel", "satchel"),
            CartridgeToolDescriptor("equip_item", _equip_item, "side_effect_mutating"),
        )
    }
)


class JccS19Cartridge(EnvironmentCartridge):
    """One match's playbook. Live capture requires an explicitly bound observation source."""

    def __init__(self, source: V2ObservationSource | None = None) -> None:
        self._source = source
        self._playbook = MatchPlaybookMemory()
        self._translator = BatchTranslator(load_slot_map(), load_rules_snapshot())
        self._verifier = BatchLedgerVerifier()

    @property
    def manifest(self) -> CartridgeManifest:
        return _MANIFEST

    async def capture_and_extract(self) -> tuple[bytes, dict[str, Any], list[CartridgeEvent]]:
        if self._source is None:
            raise RuntimeError("Capture requires a bound V2ObservationSource")
        observed, frame = await self._source.observe(playbook=self._playbook, force=True)
        obs = apply_compact_safety_overrides(observed, self._translator.rules)
        events: list[CartridgeEvent] = []
        if obs.phase in (MatchPhase.HARD_STOPPED, MatchPhase.PAUSED_UNKNOWN):
            events.append(
                CartridgeEvent(
                    event_id=uuid.uuid4().hex,
                    cartridge_id=self.manifest.cartridge_id,
                    timestamp_mono=time.monotonic(),
                    event_type=obs.phase.value,
                    summary_text=obs.phase.value,
                    policy="hard_pause",
                )
            )
        elif obs.phase in (MatchPhase.END_SCREEN, MatchPhase.IDLE):
            self._playbook.clear()
        else:
            self._playbook.record_round_summary(obs)
        jpeg = b64decode(encode_frame_jpeg_b64(frame)) if frame is not None else b""
        return jpeg, obs.model_dump(mode="json"), events

    def get_ptc_toolbox(self) -> Mapping[str, CartridgeToolDescriptor]:
        """Build primitive step intents only; grant checks and IO stay with the batch executor."""
        return _TOOLS

    def pre_dispatch_guard(
        self,
        tool_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        latest_meta: Mapping[str, Any],
    ) -> PreDispatchVerdict:
        if _raw_sensitive_ui(latest_meta, self._translator.rules.sensitive_ui_keywords):
            return PreDispatchVerdict(allow=False, abort_reason="sensitive_ui", hard_stop=True)
        try:
            obs = CompactObservation.model_validate(
                {"phase": MatchPhase.PAUSED_UNKNOWN, "conf": 0.0, **latest_meta}
            )
        except ValidationError:
            return PreDispatchVerdict(allow=False, abort_reason="invalid_observation")
        obs = apply_compact_safety_overrides(obs, self._translator.rules)
        if obs.phase is MatchPhase.HARD_STOPPED:
            return PreDispatchVerdict(allow=False, abort_reason="sensitive_ui", hard_stop=True)
        if (obs.popup_text or "").strip():
            return PreDispatchVerdict(allow=False, abort_reason="unexpected_popup")
        if tool_name == "equip_item" and latest_meta.get("satchel_open") is not True:
            return PreDispatchVerdict(allow=False, abort_reason="satchel_closed")
        if obs.phase not in (MatchPhase.PVE_PREP, MatchPhase.PVP_PREP):
            return PreDispatchVerdict(allow=False, abort_reason="not_in_preparation")
        tool = _TOOLS.get(tool_name)
        if tool is None:
            return PreDispatchVerdict(allow=False, abort_reason="unknown_tool")
        try:
            step = BatchStepSpec.model_validate(tool.handler(*args, **kwargs))
        except (TypeError, ValidationError):
            return PreDispatchVerdict(allow=False, abort_reason="invalid_arguments")
        batch = self._translator.translate(obs.model_copy(update={"steps": [step]}))
        if not batch.steps:
            return PreDispatchVerdict(allow=False, abort_reason=batch.reason or "step_rejected")
        return PreDispatchVerdict(allow=True)

    async def verify_and_summarize(
        self,
        before_meta: Mapping[str, Any],
        after_meta: Mapping[str, Any],
        raw_log: Sequence[Mapping[str, Any]],
    ) -> str:
        """Verify serialized StepExecutionTrace records, never a tool's self-reported success."""
        delta: int | None = None
        parts: list[str] = []
        try:
            before = CompactObservation.model_validate(dict(before_meta))
            after = CompactObservation.model_validate(dict(after_meta))
            steps = _TRACE_LOG.validate_python(raw_log)
        except ValidationError:
            status = VerifyStatus.UNCERTAIN
        else:
            batch = ExecutableBatch(steps=tuple(step.planned for step in steps))
            trace = BatchExecutionTrace(batch=batch, step_traces=steps)
            result = self._verifier.verify_batch(trace, before, after)
            status = result.overall_status
            for outcome, label in (
                (VerifyStatus.UNCERTAIN, "uncertain_write"),
                (VerifyStatus.CANCELLED, "cancelled"),
                (VerifyStatus.REJECTED, "rejected"),
            ):
                indices = [str(step.step_index) for step in result.steps if step.status is outcome]
                if indices:
                    parts.append(f"{label}[{','.join(indices)}]")
            if not result.cross_round_skipped:
                delta = result.actual_gold_delta
        parts.append(f"batch[{status.value}] n={len(raw_log)}")
        receipt = " ".join(parts)[:80]
        with_delta = f"{receipt} dG={delta}"
        if len(with_delta) <= 80:
            receipt = with_delta
        self._playbook.set_batch_feedback(receipt)
        return receipt
