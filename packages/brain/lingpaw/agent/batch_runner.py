# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import batch_runner as _impl

if TYPE_CHECKING:
    BARRIER_SLOT_TARGETS = _impl.BARRIER_SLOT_TARGETS
    BatchExecutionTrace = _impl.BatchExecutionTrace
    BatchRunner = _impl.BatchRunner
    BatchTranslator = _impl.BatchTranslator
    CAROUSEL_CLAMP_1000 = _impl.CAROUSEL_CLAMP_1000
    CHOICE_CLAMP_1000 = _impl.CHOICE_CLAMP_1000
    ExecutableBatch = _impl.ExecutableBatch
    INSPECT_CLAMP_1000 = _impl.INSPECT_CLAMP_1000
    MAX_BATCH_STEPS = _impl.MAX_BATCH_STEPS
    ORB_CLAMP_1000 = _impl.ORB_CLAMP_1000
    PlannedBatchStep = _impl.PlannedBatchStep
    StepExecutionTrace = _impl.StepExecutionTrace
    T_REM_FREEZE_S = _impl.T_REM_FREEZE_S
    T_REM_NO_REFRESH_S = _impl.T_REM_NO_REFRESH_S
    UNITY_DRAG_DROP_HOVER_MS = _impl.UNITY_DRAG_DROP_HOVER_MS
    UNITY_DRAG_DURATION_MS = _impl.UNITY_DRAG_DURATION_MS
    UNITY_DRAG_PICKUP_HOLD_MS = _impl.UNITY_DRAG_PICKUP_HOLD_MS
    UNITY_DRAG_STEPS = _impl.UNITY_DRAG_STEPS
    UNITY_DRAG_STEP_DELAY_S = _impl.UNITY_DRAG_STEP_DELAY_S
    UNITY_EQUIP_DROP_HOVER_MS = _impl.UNITY_EQUIP_DROP_HOVER_MS
    UNITY_TAP_HOLD_MS = _impl.UNITY_TAP_HOLD_MS
    apply_carousel_tangential_lead = _impl.apply_carousel_tangential_lead
    apply_orb_overshoot = _impl.apply_orb_overshoot
    compute_batch_ttl = _impl.compute_batch_ttl

sys.modules[__name__] = _impl
