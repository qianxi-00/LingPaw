# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import guide_search as _impl

if TYPE_CHECKING:
    CompGuideSanitizer = _impl.CompGuideSanitizer
    DEFAULT_DDG_LITE_URL = _impl.DEFAULT_DDG_LITE_URL
    MAX_SANITIZED_GUIDE_CHARS = _impl.MAX_SANITIZED_GUIDE_CHARS
    offline_rules_guide_summary = _impl.offline_rules_guide_summary
    search_s19_guide = _impl.search_s19_guide

sys.modules[__name__] = _impl
