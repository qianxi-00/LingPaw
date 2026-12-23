"""Shared perception domain models, versioned profile loaders, and snapshot bridge."""

from __future__ import annotations

import json
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lingpaw.config import REPO_ROOT
from lingpaw.safety.models import MatchPhase, StateSnapshot, TargetSignature

DEFAULT_PROFILES_DIR: Path = REPO_ROOT / "profiles"
DEFAULT_SLOT_MAP_PATH: Path = DEFAULT_PROFILES_DIR / "jcc_16_9.json"
DEFAULT_RULES_SNAPSHOT_PATH: Path = (
    DEFAULT_PROFILES_DIR / "jcc_s19_prism_music_rules_snapshot.json"
)


class ProfileMeta(BaseModel):
    """Versioned provenance metadata required on every game profile (plan §4.5, R09)."""

    model_config = ConfigDict(extra="forbid")

    game: str = Field(..., min_length=1, max_length=32)
    region: str = Field(..., min_length=1, max_length=16)
    season: str = Field(..., min_length=1, max_length=64)
    patch: str = Field(..., min_length=1, max_length=32)
    mode: str = Field(..., min_length=1, max_length=64)
    source: str = Field(..., min_length=1, max_length=128)
    updated_at: str = Field(..., min_length=1, max_length=32)


class ItemCategory(StrEnum):
    """Deterministic left-bar item classification (plan §3.2 B, R11)."""

    COMPONENT = "component"
    COMPLETED = "completed"
    THIEF_GLOVES = "thief_gloves"
    CONSUMABLE = "consumable"
    UNKNOWN = "unknown"


class BatchStepOp(StrEnum):
    """Strict allowlist of v2 batch action primitives (R-V2-01, R-V2-12)."""

    SLOT_TAP = "slot_tap"
    TAP = "tap"
    DRAG = "drag"
    WAIT_MS = "wait_ms"


class BatchStepSpec(BaseModel):
    """Single LLM-proposed action step inside a 1..6-step v2 action batch."""

    model_config = ConfigDict(extra="forbid")

    op: BatchStepOp
    target: str | None = None
    repeat: int = Field(default=1, ge=1, le=6)
    item_slot: int | None = Field(default=None, ge=0, le=9)
    x: float | None = Field(default=None, ge=0.0, le=1000.0)
    y: float | None = Field(default=None, ge=0.0, le=1000.0)
    x1: float | None = Field(default=None, ge=0.0, le=1000.0)
    y1: float | None = Field(default=None, ge=0.0, le=1000.0)
    x2: float | None = Field(default=None, ge=0.0, le=1000.0)
    y2: float | None = Field(default=None, ge=0.0, le=1000.0)
    hold_ms: int = Field(default=70, ge=0, le=5000)
    pickup_hold_ms: int = Field(default=130, ge=0, le=5000)
    duration_ms: int = Field(default=380, ge=0, le=5000)
    drop_hover_ms: int = Field(default=100, ge=0, le=5000)
    ms: int = Field(default=350, ge=0, le=5000)
    purpose: str = ""


class NormalizedPoint(BaseModel):
    """Resolution-independent `[0.0, 1.0]` point."""

    model_config = ConfigDict(extra="forbid")

    nx: float = Field(..., ge=0.0, le=1.0)
    ny: float = Field(..., ge=0.0, le=1.0)

    @model_validator(mode="before")
    @classmethod
    def _accept_sequence(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return {"nx": value[0], "ny": value[1]}
        return value

    def to_pixels(self, width: int, height: int) -> tuple[int, int]:
        """Convert normalized coordinates into clamped integer pixels."""
        if width < 1 or height < 1:
            raise ValueError(f"Frame dimensions must be >= 1, got ({width}, {height})")
        x = min(width - 1, max(0, round(self.nx * width)))
        y = min(height - 1, max(0, round(self.ny * height)))
        return (x, y)


class NormalizedBox(BaseModel):
    """Resolution-independent `[x1, y1, x2, y2]` bounding box in `[0.0, 1.0]`."""

    model_config = ConfigDict(extra="forbid")

    x1: float = Field(..., ge=0.0, le=1.0)
    y1: float = Field(..., ge=0.0, le=1.0)
    x2: float = Field(..., ge=0.0, le=1.0)
    y2: float = Field(..., ge=0.0, le=1.0)

    @model_validator(mode="before")
    @classmethod
    def _accept_sequence(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)) and len(value) == 4:
            return {"x1": value[0], "y1": value[1], "x2": value[2], "y2": value[3]}
        return value

    @model_validator(mode="after")
    def _validate_order(self) -> NormalizedBox:
        if self.x1 >= self.x2 or self.y1 >= self.y2:
            raise ValueError(
                f"Invalid NormalizedBox ordering: ({self.x1}, {self.y1}, {self.x2}, {self.y2})"
            )
        return self

    def contains(self, pt: NormalizedPoint) -> bool:
        """Return True iff `pt` lies inside `[x1, x2] x [y1, y2]`."""
        return self.x1 <= pt.nx <= self.x2 and self.y1 <= pt.ny <= self.y2

    def clamp(self, pt: NormalizedPoint) -> NormalizedPoint:
        """Clamp `pt` strictly inside this box."""
        return NormalizedPoint(
            nx=min(self.x2, max(self.x1, pt.nx)),
            ny=min(self.y2, max(self.y1, pt.ny)),
        )

    def as_tuple(self) -> tuple[float, float, float, float]:
        """Return `(x1, y1, x2, y2)` tuple."""
        return (self.x1, self.y1, self.x2, self.y2)


class ButtonLayout(BaseModel):
    """Named allowlisted UI button point and optional dynamic-anchor clamp box."""

    model_config = ConfigDict(extra="forbid")

    point: NormalizedPoint
    clamp_box: NormalizedBox | None = None


class ShopCard(BaseModel):
    """Single card slot observed in the 5-card shop."""

    model_config = ConfigDict(extra="forbid")

    slot: int = Field(..., ge=0, le=4)
    name: str = ""
    cost: int = Field(default=0, ge=0)
    empty: bool = False


class SlotUnit(BaseModel):
    """Unit observed on the 9-slot bench."""

    model_config = ConfigDict(extra="forbid")

    slot: int = Field(..., ge=0, le=8)
    name: str = Field(..., min_length=1)
    star: int = Field(default=1, ge=1, le=4)
    item_count: int = Field(default=0, ge=0, le=3)
    has_thief_gloves: bool = False


class BoardUnit(BaseModel):
    """Unit observed on the 4x7 hex board."""

    model_config = ConfigDict(extra="forbid")

    row: int = Field(..., ge=0, le=3)
    col: int = Field(..., ge=0, le=6)
    name: str = Field(..., min_length=1)
    star: int = Field(default=1, ge=1, le=4)
    item_count: int = Field(default=0, ge=0, le=3)
    has_thief_gloves: bool = False


class ItemSlot(BaseModel):
    """Item observed on the 10-slot left item bench."""

    model_config = ConfigDict(extra="forbid")

    slot: int = Field(..., ge=0, le=9)
    name: str = Field(..., min_length=1)
    category: ItemCategory = ItemCategory.UNKNOWN


class ChoiceCard(BaseModel):
    """Augment, anvil, or encounter selection option."""

    model_config = ConfigDict(extra="forbid")

    index: int = Field(..., ge=0, le=5)
    title: str = Field(..., min_length=1)
    description: str = ""


class ObservedGameState(BaseModel):
    """Structured observation produced by the perception pipeline for one frame."""

    model_config = ConfigDict(extra="forbid")

    phase: MatchPhase
    confidence: float = Field(..., ge=0.0, le=1.0)
    frame_width: int = Field(..., ge=1)
    frame_height: int = Field(..., ge=1)
    stage_round: str | None = None
    t_rem_seconds: float | None = Field(default=None, ge=0.0)
    gold: int | None = Field(default=None, ge=0)
    hp: int | None = Field(default=None, ge=0)
    level: int | None = Field(default=None, ge=1, le=10)
    xp_progress: str | None = None
    board_count: int | None = Field(default=None, ge=0)
    shop_open: bool = True
    shop_locked: bool = False
    free_refresh_available: bool = False
    shop_cards: list[ShopCard] = Field(default_factory=list)
    bench_units: list[SlotUnit] = Field(default_factory=list)
    board_units: list[BoardUnit] = Field(default_factory=list)
    item_slots: list[ItemSlot] = Field(default_factory=list)
    choice_cards: list[ChoiceCard] = Field(default_factory=list)
    popup_text: str | None = None
    sensitive_detected: bool = False
    action_anchors: dict[str, NormalizedPoint] = Field(default_factory=dict)
    summary: str = ""


class CompactObservation(BaseModel):
    """Golden-subset compact v2 observation + 1..6-step batch plan (~180-230 tokens)."""

    model_config = ConfigDict(extra="forbid")

    phase: MatchPhase
    conf: float = Field(..., ge=0.0, le=1.0)
    round: str | None = None
    t_rem: float | None = Field(default=None, ge=0.0)
    gold: int | None = Field(default=None, ge=0)
    hp: int | None = Field(default=None, ge=0)
    lvl: int | None = Field(default=None, ge=1, le=10)
    board_cnt: int | None = Field(default=None, ge=0)
    bench_cnt: int | None = Field(default=None, ge=0, le=9)
    satchel_open: bool = False
    shop_open: bool = True
    sensitive: bool = False
    shop: list[str] = Field(default_factory=list)
    items: list[str] = Field(default_factory=list)
    choices: list[str] = Field(default_factory=list)
    pill: str = Field(default="", max_length=40)
    note_delta: str = Field(default="", max_length=80)
    steps: list[BatchStepSpec] = Field(default_factory=list, max_length=6)
    popup_text: str | None = None
    frame_width: int = Field(default=1920, ge=1)
    frame_height: int = Field(default=1092, ge=1)

    def parsed_shop_cards(self) -> list[ShopCard]:
        """Parse compact `["俄洛伊:1", "", ...]` strings into typed `ShopCard` entries."""
        cards: list[ShopCard] = []
        for slot_idx, raw in enumerate(self.shop[:5]):
            text = raw.strip()
            if not text:
                cards.append(ShopCard(slot=slot_idx, name="", cost=0, empty=True))
                continue
            normalized = text.replace("：", ":")
            name = normalized
            cost = 0
            if ":" in normalized:
                head, tail = normalized.rsplit(":", 1)
                head_clean = head.strip()
                tail_clean = tail.strip().rstrip("gG金")
                if tail_clean.isdigit():
                    name = head_clean
                    cost = int(tail_clean)
            if not name:
                cards.append(ShopCard(slot=slot_idx, name="", cost=0, empty=True))
            else:
                cards.append(ShopCard(slot=slot_idx, name=name, cost=cost, empty=False))
        return cards

    def to_observed_game_state(self) -> ObservedGameState:
        """Convert this compact observation to a full M2 `ObservedGameState`."""
        item_slots = [
            ItemSlot(slot=idx, name=raw.strip(), category=ItemCategory.UNKNOWN)
            for idx, raw in enumerate(self.items[:10])
            if raw.strip()
        ]
        choice_cards = [
            ChoiceCard(index=idx, title=raw.strip())
            for idx, raw in enumerate(self.choices[:6])
            if raw.strip()
        ]
        return ObservedGameState(
            phase=self.phase,
            confidence=self.conf,
            frame_width=self.frame_width,
            frame_height=self.frame_height,
            stage_round=self.round,
            t_rem_seconds=self.t_rem,
            gold=self.gold,
            hp=self.hp,
            level=self.lvl,
            board_count=self.board_cnt,
            shop_open=self.shop_open,
            shop_cards=self.parsed_shop_cards(),
            item_slots=item_slots,
            choice_cards=choice_cards,
            popup_text=self.popup_text,
            sensitive_detected=self.sensitive,
            summary=self.pill,
        )


class CompGuide(BaseModel):
    """Curated season team composition reference."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1)
    core_units: list[str] = Field(default_factory=list)
    flex_units: list[str] = Field(default_factory=list)
    preferred_items: list[str] = Field(default_factory=list)


class SlotMap(BaseModel):
    """Versioned 16:9 normalized slot & ROI layout profile."""

    model_config = ConfigDict(extra="forbid")

    meta: ProfileMeta
    buttons: dict[str, ButtonLayout]
    shop_slots: list[NormalizedPoint] = Field(..., min_length=5, max_length=5)
    bench_slots: list[NormalizedPoint] = Field(..., min_length=9, max_length=9)
    board_grid: list[list[NormalizedPoint]] = Field(..., min_length=4, max_length=4)
    item_slots: list[NormalizedPoint] = Field(..., min_length=10, max_length=10)
    choice_slots: list[NormalizedPoint] = Field(..., min_length=3, max_length=3)
    choice_clamp_boxes: list[NormalizedBox] = Field(..., min_length=3, max_length=3)
    carousel_ring: list[NormalizedPoint] = Field(..., min_length=1)
    rois: dict[str, NormalizedBox]

    @model_validator(mode="after")
    def _validate_board_cols(self) -> SlotMap:
        for row_idx, row in enumerate(self.board_grid):
            if len(row) != 7:
                raise ValueError(f"board_grid row {row_idx} must have 7 columns, got {len(row)}")
        return self


class RulesSnapshot(BaseModel):
    """Versioned minimal static season rules snapshot (plan §4.5, R09)."""

    model_config = ConfigDict(extra="forbid")

    meta: ProfileMeta
    star_up_copies: int = Field(default=3, ge=2, le=5)
    max_level: int = Field(default=10, ge=1, le=12)
    xp_cost: int = Field(default=4, ge=1)
    refresh_cost: int = Field(default=2, ge=1)
    max_bench_slots: int = Field(default=9, ge=1)
    max_items_per_unit: int = Field(default=3, ge=1)
    consumable_keywords: list[str] = Field(default_factory=list)
    thief_gloves_keywords: list[str] = Field(default_factory=list)
    sensitive_ui_keywords: list[str] = Field(default_factory=list)
    recommended_comps: list[CompGuide] = Field(default_factory=list)
    component_items: list[str] = Field(default_factory=list)
    basic_recipes: dict[str, list[str]] = Field(default_factory=dict)


def load_slot_map(path: Path | None = None) -> SlotMap:
    """Load and validate the 16:9 normalized slot map JSON."""
    target = path if path is not None else DEFAULT_SLOT_MAP_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    return SlotMap.model_validate(data)


def load_rules_snapshot(path: Path | None = None) -> RulesSnapshot:
    """Load and validate the locked-season minimal static rules snapshot JSON."""
    target = path if path is not None else DEFAULT_RULES_SNAPSHOT_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    return RulesSnapshot.model_validate(data)


def phase_target_signature(phase: MatchPhase) -> TargetSignature:
    """Build the canonical phase-level `TargetSignature`."""
    label = f"phase:{phase.value}"
    return TargetSignature(label=label, token=phase.value)


def shop_target_signature(card: ShopCard) -> TargetSignature:
    """Build the canonical shop-slot `TargetSignature`."""
    return TargetSignature(
        label=f"shop:{card.slot}",
        slot_index=card.slot,
        expected_text=card.name,
        expected_cost=card.cost,
        token="empty" if card.empty else "card",
    )


def choice_target_signature(choice: ChoiceCard) -> TargetSignature:
    """Build the canonical augment/anvil/encounter `TargetSignature`."""
    return TargetSignature(
        label=f"choice:{choice.index}",
        slot_index=choice.index,
        expected_text=choice.title,
    )


def bench_target_signature(unit: SlotUnit) -> TargetSignature:
    """Build the canonical bench-unit `TargetSignature`."""
    return TargetSignature(
        label=f"bench:{unit.slot}",
        slot_index=unit.slot,
        expected_text=unit.name,
        token=f"s{unit.star}:i{unit.item_count}",
    )


def board_target_signature(unit: BoardUnit) -> TargetSignature:
    """Build the canonical board-unit `TargetSignature`."""
    return TargetSignature(
        label=f"board:{unit.row}:{unit.col}",
        expected_text=unit.name,
        token=f"s{unit.star}:i{unit.item_count}",
    )


def item_target_signature(item: ItemSlot) -> TargetSignature:
    """Build the canonical left-bar item `TargetSignature`."""
    return TargetSignature(
        label=f"item:{item.slot}",
        slot_index=item.slot,
        expected_text=item.name,
        token=item.category.value,
    )


def build_state_snapshot(
    obs: ObservedGameState,
    frame_id: int,
    state_revision: int,
    captured_at_monotonic: float,
) -> StateSnapshot:
    """Convert an `ObservedGameState` into a `StateSnapshot` with deterministic targets."""
    signatures: dict[str, TargetSignature] = {}

    phase_sig = phase_target_signature(obs.phase)
    signatures[phase_sig.label] = phase_sig

    for card in obs.shop_cards:
        sig = shop_target_signature(card)
        signatures[sig.label] = sig

    for choice in obs.choice_cards:
        sig = choice_target_signature(choice)
        signatures[sig.label] = sig

    for bench_unit in obs.bench_units:
        sig = bench_target_signature(bench_unit)
        signatures[sig.label] = sig

    for board_unit in obs.board_units:
        sig = board_target_signature(board_unit)
        signatures[sig.label] = sig

    for item in obs.item_slots:
        sig = item_target_signature(item)
        signatures[sig.label] = sig

    return StateSnapshot(
        frame_id=frame_id,
        state_revision=state_revision,
        phase=obs.phase,
        captured_at_monotonic=captured_at_monotonic,
        target_signatures=signatures,
    )


__all__ = [
    "BatchStepOp",
    "BatchStepSpec",
    "BoardUnit",
    "ButtonLayout",
    "ChoiceCard",
    "CompGuide",
    "CompactObservation",
    "DEFAULT_PROFILES_DIR",
    "DEFAULT_RULES_SNAPSHOT_PATH",
    "DEFAULT_SLOT_MAP_PATH",
    "ItemCategory",
    "ItemSlot",
    "NormalizedBox",
    "NormalizedPoint",
    "ObservedGameState",
    "ProfileMeta",
    "RulesSnapshot",
    "ShopCard",
    "SlotMap",
    "SlotUnit",
    "bench_target_signature",
    "board_target_signature",
    "build_state_snapshot",
    "choice_target_signature",
    "item_target_signature",
    "load_rules_snapshot",
    "load_slot_map",
    "phase_target_signature",
    "shop_target_signature",
]
