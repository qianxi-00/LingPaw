# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import rule_engine as _impl

if TYPE_CHECKING:
    AnchorResolver = _impl.AnchorResolver
    LocalRuleEngine = _impl.LocalRuleEngine
    PlannedStep = _impl.PlannedStep
    RuleDecision = _impl.RuleDecision
    T_REM_FREEZE_S = _impl.T_REM_FREEZE_S
    T_REM_NO_REFRESH_S = _impl.T_REM_NO_REFRESH_S

sys.modules[__name__] = _impl
