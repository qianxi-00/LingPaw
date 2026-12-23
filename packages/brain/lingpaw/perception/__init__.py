"""Load the shared change gate without importing its cartridge consumers recursively."""

from __future__ import annotations

# Compatibility shim — remove after Wave 3 migration
from typing import TYPE_CHECKING, Any

from lingpaw.perception.change_gate import (
    ChangeGate,
    encode_frame_jpeg_b64,
    roi_mae_diff,
)
from lingpaw.perception.models import (
    DEFAULT_PROFILES_DIR,
    DEFAULT_RULES_SNAPSHOT_PATH,
    DEFAULT_SLOT_MAP_PATH,
    BatchStepOp,
    BatchStepSpec,
    BoardUnit,
    ButtonLayout,
    ChoiceCard,
    CompactObservation,
    CompGuide,
    ItemCategory,
    ItemSlot,
    NormalizedBox,
    NormalizedPoint,
    ObservedGameState,
    ProfileMeta,
    RulesSnapshot,
    ShopCard,
    SlotMap,
    SlotUnit,
    bench_target_signature,
    board_target_signature,
    build_state_snapshot,
    choice_target_signature,
    item_target_signature,
    load_rules_snapshot,
    load_slot_map,
    phase_target_signature,
    shop_target_signature,
)

if TYPE_CHECKING:
    from lingpaw.perception.grid_overlay import (
        detect_shop_slot_emptied,
        detect_stage_or_modal_shift,
        render_annotated_frame,
        shop_card_cost_features,
        shop_slot_cost_bar_roi,
    )
    from lingpaw.perception.observer import (
        ALLOWLISTED_DYNAMIC_BUTTONS,
        LOW_CONFIDENCE_EXEMPT_PHASES,
        HybridGameObserver,
        MatchPlaybookMemory,
        SafeAnchorResolver,
        V2FastObserver,
        apply_compact_safety_overrides,
        apply_safety_overrides,
        build_v2_system_prompt,
        classify_item_category,
    )

__all__ = [
    "ALLOWLISTED_DYNAMIC_BUTTONS",
    "DEFAULT_PROFILES_DIR",
    "DEFAULT_RULES_SNAPSHOT_PATH",
    "DEFAULT_SLOT_MAP_PATH",
    "LOW_CONFIDENCE_EXEMPT_PHASES",
    "BatchStepOp",
    "BatchStepSpec",
    "BoardUnit",
    "ButtonLayout",
    "ChangeGate",
    "ChoiceCard",
    "CompGuide",
    "CompactObservation",
    "HybridGameObserver",
    "ItemCategory",
    "ItemSlot",
    "MatchPlaybookMemory",
    "NormalizedBox",
    "NormalizedPoint",
    "ObservedGameState",
    "ProfileMeta",
    "RulesSnapshot",
    "SafeAnchorResolver",
    "ShopCard",
    "SlotMap",
    "SlotUnit",
    "V2FastObserver",
    "apply_compact_safety_overrides",
    "apply_safety_overrides",
    "bench_target_signature",
    "board_target_signature",
    "build_state_snapshot",
    "build_v2_system_prompt",
    "choice_target_signature",
    "classify_item_category",
    "detect_shop_slot_emptied",
    "detect_stage_or_modal_shift",
    "encode_frame_jpeg_b64",
    "item_target_signature",
    "load_rules_snapshot",
    "load_slot_map",
    "phase_target_signature",
    "render_annotated_frame",
    "roi_mae_diff",
    "shop_card_cost_features",
    "shop_slot_cost_bar_roi",
    "shop_target_signature",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(name)
    from lingpaw.cartridges.jcc_s19 import grid_overlay, observer

    return getattr(grid_overlay if name in grid_overlay.__all__ else observer, name)
