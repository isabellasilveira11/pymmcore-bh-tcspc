"""Exercise gvd64.dll in GVD-120 simulation mode (no hardware needed)."""

from __future__ import annotations

import ctypes

import pytest

from pymmcore_bh_tcspc._dll import find_dll
from pymmcore_bh_tcspc._dll import gvd as gvddll
from pymmcore_bh_tcspc.gvd import (
    GVD,
    SIMULATION_GVD_INI,
    GVDParam,
    decode_frame_size,
    encode_frame_size,
)

requires_gvd_dll = pytest.mark.skipif(find_dll("gvd64") is None, reason="gvd64.dll not found on this machine")


def test_struct_sizes_match_header():
    assert ctypes.sizeof(gvddll.GVDdata) == 80
    assert ctypes.sizeof(gvddll.GVDScanInfo) == 64
    assert ctypes.sizeof(gvddll.GVDModInfo) == 28
    assert ctypes.sizeof(gvddll.GVD_EEP_Data) == 48


def test_frame_size_encoding():
    assert encode_frame_size(512) == 9
    assert decode_frame_size(9) == (512, 512)
    assert decode_frame_size(encode_frame_size(256, 64)) == (256, 64)
    with pytest.raises(ValueError):
        encode_frame_size(500)
    with pytest.raises(ValueError):
        encode_frame_size(8)


@requires_gvd_dll
def test_open_simulation_parameters_and_scan():
    gvd = GVD(SIMULATION_GVD_INI)
    gvd.release()
    with gvd:
        assert gvd.is_simulation
        mods = gvd.active_modules
        assert mods and mods[0].module_type == gvddll.M_GVD120
        m = mods[0].index

        assert gvd.set_frame_size(m, 256) == (256, 256)
        assert gvd.set_parameter(m, GVDParam.ZOOM_FACTOR, 2.0) == pytest.approx(2.0)
        assert gvd.set_parameter(m, GVDParam.OFFSET_X, 12.5) == pytest.approx(12.5)
        assert gvd.set_parameter(m, GVDParam.OFFSET_Y, -30.0) == pytest.approx(-30.0)
        assert gvd.set_parameter(m, GVDParam.LIMIT_SCAN, 1) == 1
        assert gvd.set_parameter(m, GVDParam.FRAME_COUNTER, 2) == 2

        info = gvd.prepare_scan_curve(m)
        assert info.pix_per_line == 256
        assert info.line_per_frame == 256
        assert info.pixel_time > 0 and info.line_time > 0 and info.frame_time > 0

        gvd.start_scan(m)
        st = gvd.state(m)
        assert st.raw >= 0
        gvd.stop_scan(m)
        gvd.state(m, clear_flags=True)

        px, py = gvd.park_beam(m, 10.0, -5.0)
        assert px == pytest.approx(10.0) and py == pytest.approx(-5.0)
        gvd.unpark(m)

        # by image pixel: 256 x 256 at zoom 2 around (12.5, -30) spans +-50 % of the full range
        px, py = gvd.park_at_pixel(m, 0, 255)  # left column, bottom row (pixel centers)
        assert px == pytest.approx(12.5 - 50.0 + 50.0 / 256, abs=0.01)
        assert py == pytest.approx(-30.0 + 50.0 - 50.0 / 256, abs=0.01)
        assert gvd.state(m).parked
        # the same spot given in the coordinates of a 128 x 128 preview image of that area
        qx, qy = gvd.park_at_pixel(m, 63.5, 63.5, frame_size=128)  # the image center
        assert qx == pytest.approx(12.5, abs=0.01) and qy == pytest.approx(-30.0, abs=0.01)
        with pytest.raises(ValueError, match="outside"):
            gvd.park_at_pixel(m, 256, 10)
        gvd.unpark(m)
    assert not gvd.is_open
    assert GVD._dll_initialized
    # reopen works without re-init
    assert gvd.open()
    gvd.release()
    assert not GVD._dll_initialized


def test_pixel_to_park_offset_geometry():
    from pymmcore_bh_tcspc.gvd import pixel_to_park_offset

    # zoom 1, no offset: the image spans the full range, -100 .. +100 %
    assert pixel_to_park_offset(-0.5, -0.5, 512, 1.0) == pytest.approx((-100.0, -100.0))  # top-left corner
    assert pixel_to_park_offset(511.5, 511.5, 512, 1.0) == pytest.approx((100.0, 100.0))  # bottom-right corner
    assert pixel_to_park_offset(255.5, 255.5, 512, 1.0) == pytest.approx((0.0, 0.0))  # center
    # integer coordinates are pixel centers: neighbors are one pixel pitch apart
    x0, _ = pixel_to_park_offset(0, 0, 512, 1.0)
    x1, _ = pixel_to_park_offset(1, 0, 512, 1.0)
    assert x1 - x0 == pytest.approx(200.0 / 512)
    # zoom shrinks the area around the offset; x is the column, y the row
    assert pixel_to_park_offset(255.5, 0, 512, 4.0, 10.0, -20.0) == pytest.approx((10.0, -20.0 - 25.0 + 25.0 / 512))
    # rectangular images take (x, y) sizes
    assert pixel_to_park_offset(127.5, 31.5, (256, 64), 2.0) == pytest.approx((0.0, 0.0))
    for bad in ((512, 0), (0, -1), (-0.6, 0)):
        with pytest.raises(ValueError):
            pixel_to_park_offset(*bad, 512, 1.0)
