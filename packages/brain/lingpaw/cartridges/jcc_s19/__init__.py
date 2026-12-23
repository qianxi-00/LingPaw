"""Golden Spatula S19. Keep standalone driver and model imports lightweight."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .cartridge import JccS19Cartridge

__all__ = ["JccS19Cartridge"]


def __getattr__(name: str) -> type[JccS19Cartridge]:
    if name == "JccS19Cartridge":
        from .cartridge import JccS19Cartridge

        return JccS19Cartridge
    raise AttributeError(name)
