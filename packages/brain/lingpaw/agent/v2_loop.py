# Compatibility shim — remove after Wave 3 migration
import contextlib
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import v2_loop as _impl

if TYPE_CHECKING:
    DEFAULT_COMBAT_STRATEGIST_WINDOW_S = _impl.DEFAULT_COMBAT_STRATEGIST_WINDOW_S
    DEFAULT_LIVE_CHOICE_SETTLE_S = _impl.DEFAULT_LIVE_CHOICE_SETTLE_S
    DEFAULT_LIVE_POST_RELEASE_GAP_S = _impl.DEFAULT_LIVE_POST_RELEASE_GAP_S
    DEFAULT_LIVE_SHOP_POST_CAPTURE_DELAY_S = _impl.DEFAULT_LIVE_SHOP_POST_CAPTURE_DELAY_S
    LiveV2ObservationSource = _impl.LiveV2ObservationSource
    V2MatchOrchestrator = _impl.V2MatchOrchestrator
    V2MatchSummary = _impl.V2MatchSummary
    V2ObservationSource = _impl.V2ObservationSource
    V2StepOutcome = _impl.V2StepOutcome
    build_arg_parser = _impl.build_arg_parser
    format_v2_progress_line = _impl.format_v2_progress_line
    main = _impl.main
    v2_cli_heartbeat_loop = _impl.v2_cli_heartbeat_loop
    v2_poll_interval_for_phase = _impl.v2_poll_interval_for_phase

if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(_impl.main())

sys.modules[__name__] = _impl
