"""M3 agent modules: TurnDirective planner, local rule engine, verifier, and match orchestrator."""

# Compatibility shim — remove after Wave 3 migration
from lingpaw.cartridges.jcc_s19.match_loop import (
    BoardTracker,
    LatestObservationHolder,
    LiveObservationSource,
    MatchOrchestrator,
    MatchRunSummary,
    ObservationSource,
    StepOutcome,
)
from lingpaw.cartridges.jcc_s19.planner import (
    DEFAULT_PLANNER_TIMEOUT_S,
    ChoiceDecision,
    TurnDirectivePlanner,
    fallback_turn_directive,
)
from lingpaw.cartridges.jcc_s19.rule_engine import (
    T_REM_FREEZE_S,
    T_REM_NO_REFRESH_S,
    AnchorResolver,
    LocalRuleEngine,
    PlannedStep,
    RuleDecision,
)
from lingpaw.cartridges.jcc_s19.verifier import (
    MIN_VERIFICATION_CONFIDENCE,
    RESOURCE_SPENDING_ACTIONS,
    FourStateVerifier,
    UncertainTracker,
)

__all__ = [
    "AnchorResolver",
    "BoardTracker",
    "ChoiceDecision",
    "DEFAULT_PLANNER_TIMEOUT_S",
    "FourStateVerifier",
    "LatestObservationHolder",
    "LiveObservationSource",
    "LocalRuleEngine",
    "MIN_VERIFICATION_CONFIDENCE",
    "MatchOrchestrator",
    "MatchRunSummary",
    "ObservationSource",
    "PlannedStep",
    "RESOURCE_SPENDING_ACTIONS",
    "RuleDecision",
    "StepOutcome",
    "T_REM_FREEZE_S",
    "T_REM_NO_REFRESH_S",
    "TurnDirectivePlanner",
    "UncertainTracker",
    "fallback_turn_directive",
]
