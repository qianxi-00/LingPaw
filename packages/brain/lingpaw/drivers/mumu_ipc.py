# Compatibility shim — remove after Wave 3 migration
import sys
from typing import TYPE_CHECKING

from lingpaw.cartridges.jcc_s19 import mumu_ipc as _impl

if TYPE_CHECKING:
    IPC_BOUND_SYMBOLS = _impl.IPC_BOUND_SYMBOLS
    MuMuIpcDriver = _impl.MuMuIpcDriver

sys.modules[__name__] = _impl
