# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import verifier as _impl

if TYPE_CHECKING:
    BatchLedgerVerifier = _impl.BatchLedgerVerifier
    BatchVerificationResult = _impl.BatchVerificationResult
    FourStateVerifier = _impl.FourStateVerifier
    MIN_VERIFICATION_CONFIDENCE = _impl.MIN_VERIFICATION_CONFIDENCE
    RESOURCE_SPENDING_ACTIONS = _impl.RESOURCE_SPENDING_ACTIONS
    SingleActionUncertainGuard = _impl.SingleActionUncertainGuard
    StepVerification = _impl.StepVerification
    UncertainTracker = _impl.UncertainTracker

sys.modules[__name__] = _impl
