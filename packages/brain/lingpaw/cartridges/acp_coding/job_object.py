"""Compatibility re-export shim for :mod:`lingpaw.core.runtime.win32_job`."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from lingpaw.core.runtime import win32_job as _impl

if TYPE_CHECKING:
    Win32JobObject = _impl.Win32JobObject
    if sys.platform == "win32":
        _api = _impl._api

__all__ = ["Win32JobObject"]

sys.modules[__name__] = _impl
