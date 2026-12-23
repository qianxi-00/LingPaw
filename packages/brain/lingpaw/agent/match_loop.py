# Compatibility shim — remove after Wave 3 migration
import contextlib
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import match_loop as _impl

if TYPE_CHECKING:
    BoardTracker = _impl.BoardTracker
    LatestObservationHolder = _impl.LatestObservationHolder
    LiveObservationSource = _impl.LiveObservationSource
    MatchOrchestrator = _impl.MatchOrchestrator
    MatchRunSummary = _impl.MatchRunSummary
    ObservationSource = _impl.ObservationSource
    StepOutcome = _impl.StepOutcome
    build_arg_parser = _impl.build_arg_parser
    main = _impl.main

if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(_impl.main())

sys.modules[__name__] = _impl
