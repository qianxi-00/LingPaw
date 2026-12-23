# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import perception_models as _impl

if TYPE_CHECKING:
    BatchStepOp = _impl.BatchStepOp
    BatchStepSpec = _impl.BatchStepSpec
    BoardUnit = _impl.BoardUnit
    ButtonLayout = _impl.ButtonLayout
    ChoiceCard = _impl.ChoiceCard
    CompGuide = _impl.CompGuide
    CompactObservation = _impl.CompactObservation
    DEFAULT_PROFILES_DIR = _impl.DEFAULT_PROFILES_DIR
    DEFAULT_RULES_SNAPSHOT_PATH = _impl.DEFAULT_RULES_SNAPSHOT_PATH
    DEFAULT_SLOT_MAP_PATH = _impl.DEFAULT_SLOT_MAP_PATH
    ItemCategory = _impl.ItemCategory
    ItemSlot = _impl.ItemSlot
    NormalizedBox = _impl.NormalizedBox
    NormalizedPoint = _impl.NormalizedPoint
    ObservedGameState = _impl.ObservedGameState
    ProfileMeta = _impl.ProfileMeta
    RulesSnapshot = _impl.RulesSnapshot
    ShopCard = _impl.ShopCard
    SlotMap = _impl.SlotMap
    SlotUnit = _impl.SlotUnit
    bench_target_signature = _impl.bench_target_signature
    board_target_signature = _impl.board_target_signature
    build_state_snapshot = _impl.build_state_snapshot
    choice_target_signature = _impl.choice_target_signature
    item_target_signature = _impl.item_target_signature
    load_rules_snapshot = _impl.load_rules_snapshot
    load_slot_map = _impl.load_slot_map
    phase_target_signature = _impl.phase_target_signature
    shop_target_signature = _impl.shop_target_signature

sys.modules[__name__] = _impl
