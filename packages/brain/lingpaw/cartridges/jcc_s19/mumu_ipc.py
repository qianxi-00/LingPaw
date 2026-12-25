# Compatibility shim — canonical implementation lives in lingpaw.drivers.mumu_ipc
import sys
from typing import TYPE_CHECKING

from lingpaw.drivers import mumu_ipc as _impl

if TYPE_CHECKING:
    IPC_BOUND_SYMBOLS = _impl.IPC_BOUND_SYMBOLS
    MuMuIpcDriver = _impl.MuMuIpcDriver
    __all__ = _impl.__all__

sys.modules[__name__] = _impl
