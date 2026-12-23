# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import planner as _impl

if TYPE_CHECKING:
    ChoiceDecision = _impl.ChoiceDecision
    DEFAULT_PLANNER_TIMEOUT_S = _impl.DEFAULT_PLANNER_TIMEOUT_S
    TurnDirectivePlanner = _impl.TurnDirectivePlanner
    fallback_turn_directive = _impl.fallback_turn_directive

sys.modules[__name__] = _impl
