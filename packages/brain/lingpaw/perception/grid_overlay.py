# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import grid_overlay as _impl

if TYPE_CHECKING:
    detect_shop_slot_emptied = _impl.detect_shop_slot_emptied
    detect_stage_or_modal_shift = _impl.detect_stage_or_modal_shift
    render_annotated_frame = _impl.render_annotated_frame
    shop_card_cost_features = _impl.shop_card_cost_features
    shop_slot_cost_bar_roi = _impl.shop_slot_cost_bar_roi

sys.modules[__name__] = _impl
