"""Becker & Hickl TCSPC control for napari-micromanager / pymmcore-plus."""

from .dcc import DCC, DCCDLLError, DCCModule, DCCParam
from .spc import SPC, Rates, SPCDLLError, SPCModule, SPCParam

__version__ = "0.0.1"

__all__ = [
    "DCC",
    "DCCDLLError",
    "DCCModule",
    "DCCParam",
    "SPC",
    "Rates",
    "SPCDLLError",
    "SPCModule",
    "SPCParam",
    "__version__",
]
