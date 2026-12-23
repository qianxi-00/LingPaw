# Compatibility shim — remove after Wave 3 migration
import contextlib
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import m4_mechanics_smoke as _impl

if TYPE_CHECKING:
    ALL_SMOKE_CASES = _impl.ALL_SMOKE_CASES
    SmokeCaseResult = _impl.SmokeCaseResult
    SmokeSuiteReport = _impl.SmokeSuiteReport
    SmokeTestName = _impl.SmokeTestName
    build_arg_parser = _impl.build_arg_parser
    main = _impl.main
    run_mechanics_smoke = _impl.run_mechanics_smoke
    run_smoke_case = _impl.run_smoke_case
    save_smoke_report = _impl.save_smoke_report

if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(_impl.main())

sys.modules[__name__] = _impl
