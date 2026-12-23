# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import observer as _impl

if TYPE_CHECKING:
    ALLOWLISTED_DYNAMIC_BUTTONS = _impl.ALLOWLISTED_DYNAMIC_BUTTONS
    LOW_CONFIDENCE_EXEMPT_PHASES = _impl.LOW_CONFIDENCE_EXEMPT_PHASES
    HybridGameObserver = _impl.HybridGameObserver
    MatchPlaybookMemory = _impl.MatchPlaybookMemory
    SafeAnchorResolver = _impl.SafeAnchorResolver
    V2FastObserver = _impl.V2FastObserver
    apply_compact_safety_overrides = _impl.apply_compact_safety_overrides
    apply_safety_overrides = _impl.apply_safety_overrides
    build_v2_system_prompt = _impl.build_v2_system_prompt
    classify_item_category = _impl.classify_item_category
    _normalize_compact_observation = _impl._normalize_compact_observation

sys.modules[__name__] = _impl
