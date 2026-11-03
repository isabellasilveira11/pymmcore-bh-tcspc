"""Pure-Python Micro-Manager devices (pymmcore-plus UniMMCore) for the BH hardware."""

from __future__ import annotations

from pymmcore_plus.experimental.unicore import UniMMCore

from .gvd_scanner import GVDParkStageDevice, GVDScannerDevice

__all__ = ["GVDParkStageDevice", "GVDScannerDevice", "load_bh_devices"]

SCANNER_LABEL = "BH-Scanner"
PARK_LABEL = "BH-Park"


def load_bh_devices(core: UniMMCore, *, set_xy_stage: bool = False) -> list[str]:
    """Load and initialize the BH python devices into ``core``.

    Returns the labels loaded. ``set_xy_stage`` makes the park position the
    core's default XY stage (useful for MDA position lists; leave off when a
    real XY stage is in the config).
    """
    labels = []
    if SCANNER_LABEL not in core.getLoadedDevices():
        core.loadPyDevice(SCANNER_LABEL, GVDScannerDevice())
        core.initializeDevice(SCANNER_LABEL)
        labels.append(SCANNER_LABEL)
    if PARK_LABEL not in core.getLoadedDevices():
        core.loadPyDevice(PARK_LABEL, GVDParkStageDevice())
        core.initializeDevice(PARK_LABEL)
        labels.append(PARK_LABEL)
    if set_xy_stage:
        core.setXYStageDevice(PARK_LABEL)
    return labels
