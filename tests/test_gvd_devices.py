"""GVD scanner / park devices loaded into a UniMMCore, backed by the fake GVD."""

from __future__ import annotations

import pytest
from pymmcore_plus.experimental.unicore import UniMMCore

from pymmcore_bh_tcspc.devices.gvd_scanner import GVDParkStageDevice, GVDScannerDevice
from pymmcore_bh_tcspc.gvd import GVDParam

from test_scanner_widget import FakeGVD  # tests/ is on sys.path under pytest's default import mode


@pytest.fixture
def core_and_fake():
    fake = FakeGVD()
    core = UniMMCore()
    scanner = GVDScannerDevice(gvd=fake)
    core.loadPyDevice("Scanner", scanner)
    core.loadPyDevice("Park", GVDParkStageDevice(gvd=fake))
    core.initializeAllDevices()
    core._bh_scanner = scanner  # keep the python object reachable for tests
    yield core, fake
    core.unloadAllDevices()


def test_scanner_device_properties(core_and_fake):
    core, fake = core_and_fake
    assert fake.is_open
    props = set(core.getDevicePropertyNames("Scanner"))
    assert {"offset_x", "offset_y", "zoom", "frame_size", "scan_type", "limit_scan", "frame_count"} <= props

    core.setProperty("Scanner", "offset_x", 12.5)
    core.setProperty("Scanner", "offset_y", -30)
    core.setProperty("Scanner", "zoom", 4)
    core.setProperty("Scanner", "frame_size", 256)
    core.setProperty("Scanner", "limit_scan", "Frames")
    core.setProperty("Scanner", "frame_count", 3)
    core.setProperty("Scanner", "scan_type", "Line")
    assert fake.params[GVDParam.OFFSET_X] == pytest.approx(12.5)
    assert fake.params[GVDParam.OFFSET_Y] == pytest.approx(-30.0)
    assert fake.params[GVDParam.ZOOM_FACTOR] == pytest.approx(4.0)
    assert fake.get_frame_size(0) == (256, 256)
    assert fake.params[GVDParam.LIMIT_SCAN] == 1 and fake.params[GVDParam.FRAME_COUNTER] == 3
    assert int(fake.params[GVDParam.SCAN_TYPE]) & 1 == 1

    assert float(core.getProperty("Scanner", "offset_x")) == pytest.approx(12.5)
    assert int(core.getProperty("Scanner", "frame_size")) == 256
    assert core.getProperty("Scanner", "scan_curve_valid") == "No"
    assert core.isPropertyReadOnly("Scanner", "pixel_time_s")
    lo, hi = core.getPropertyLowerLimit("Scanner", "offset_x"), core.getPropertyUpperLimit("Scanner", "offset_x")
    assert (lo, hi) == (-100.0, 100.0)

    with pytest.raises(Exception):
        core.setProperty("Scanner", "frame_size", 500)  # not an allowed value


def test_scanner_device_scan_actions(core_and_fake):
    core, fake = core_and_fake
    scanner = core._bh_scanner
    scanner.start_scan()
    assert fake.scanning and fake.curve_valid
    assert scanner.scanning()
    scanner.stop_scan()
    assert not fake.scanning


def test_park_stage_device(core_and_fake):
    core, fake = core_and_fake
    core.setXYStageDevice("Park")
    core.setXYPosition(10.0, -5.0)
    core.waitForDevice("Park")
    assert fake.parked
    assert fake.params[GVDParam.PARK_OFFS_X] == pytest.approx(10.0)
    x, y = core.getXYPosition()
    assert (x, y) == pytest.approx((10.0, -5.0))
    assert core.getProperty("Park", "parked") == "Yes"
    core.setRelativeXYPosition(1.0, 1.0)
    core.waitForDevice("Park")
    assert core.getXYPosition() == pytest.approx((11.0, -4.0))
    core.home("Park")
    assert fake.calls[-1] == "park_center"
    core.stop("Park")
    assert not fake.parked
