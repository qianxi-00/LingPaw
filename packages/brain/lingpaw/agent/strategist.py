# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import strategist as _impl

if TYPE_CHECKING:
    CombatContext = _impl.CombatContext
    DEFAULT_GUIDE_TIMEOUT_S = _impl.DEFAULT_GUIDE_TIMEOUT_S
    DEFAULT_STRATEGIST_TIMEOUT_S = _impl.DEFAULT_STRATEGIST_TIMEOUT_S
    DirectMagpieStrategist = _impl.DirectMagpieStrategist
    StrategistBackend = _impl.StrategistBackend
    StrategyBrief = _impl.StrategyBrief
    fallback_strategy_brief = _impl.fallback_strategy_brief

sys.modules[__name__] = _impl
