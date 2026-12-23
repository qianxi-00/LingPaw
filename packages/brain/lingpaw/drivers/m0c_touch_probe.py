# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import m0c_touch_probe as _impl

if TYPE_CHECKING:
    FORBIDDEN_FOREGROUND_PACKAGES = _impl.FORBIDDEN_FOREGROUND_PACKAGES
    FORBIDDEN_PACKAGE_KEYWORDS = _impl.FORBIDDEN_PACKAGE_KEYWORDS
    SAFE_FOREGROUND_PREFIXES = _impl.SAFE_FOREGROUND_PREFIXES
    UnsafeForegroundError = _impl.UnsafeForegroundError
    parse_foreground_package = _impl.parse_foreground_package
    is_safe_foreground_package = _impl.is_safe_foreground_package
    assert_safe_foreground = _impl.assert_safe_foreground
    query_foreground_package = _impl.query_foreground_package
    prepare_safe_surface = _impl.prepare_safe_surface
    set_pointer_location = _impl.set_pointer_location
    get_pointer_location = _impl.get_pointer_location
    RecordedTouchCall = _impl.RecordedTouchCall
    InstrumentedDriver = _impl.InstrumentedDriver
    SafeSurfaceGeometry = _impl.SafeSurfaceGeometry
    select_safe_surface_geometry = _impl.select_safe_surface_geometry
    CrosshairDetection = _impl.CrosshairDetection
    detect_pointer_crosshair = _impl.detect_pointer_crosshair
    check_crosshair_cleared = _impl.check_crosshair_cleared
    run_m0c_probe = _impl.run_m0c_probe
    main = _impl.main

if __name__ == "__main__":
    sys.exit(_impl.main())

sys.modules[__name__] = _impl
