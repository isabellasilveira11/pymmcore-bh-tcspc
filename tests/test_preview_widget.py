"""Preview section with fake SPC / GVD sessions and a stub viewer (no DLL, no napari)."""

from __future__ import annotations

import numpy as np
import pytest

from pymmcore_bh_tcspc.gvd import GVDParam
from pymmcore_bh_tcspc.spc import SPCParam
from pymmcore_bh_tcspc.widgets._preview import PreviewPanel
from test_scan_sync import FakeScanSPC
from test_scanner_widget import FakeGVD


class _StubLayer:
    def __init__(self, data, name):
        self.data = data
        self.name = name
        self.contrast_limits = (0.0, 1.0)
        self.metadata: dict = {}  # napari layers have one; the auto-contrast bookkeeping lives there


class _StubViewer:
    def __init__(self):
        self.layers: list[_StubLayer] = []

    def add_image(self, data, name="", **kwargs):
        layer = _StubLayer(data, name)
        self.layers.append(layer)
        return layer


class _OpenableFakeSPC(FakeScanSPC):
    """FakeScanSPC plus the session bits the widget needs."""

    is_simulation = False

    def __init__(self, n_modules=2, size=16, bins=1):
        super().__init__(n_modules=n_modules, size=size, bins=bins)
        self.is_open = False

    def open(self):
        self.is_open = True
        return self.active_modules

    def close(self):
        self.is_open = False


def _make(qtbot, n_modules=2, size=16, scanner_size=512):
    spc = _OpenableFakeSPC(n_modules=n_modules, size=size, bins=1)
    gvd = FakeGVD()
    gvd.open()  # the scanner panel normally does this
    gvd.set_frame_size(0, scanner_size)  # what the scanner panel / FIFO imaging uses
    viewer = _StubViewer()
    w = PreviewPanel(napari_viewer=viewer, spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.set_available(True)
    w._frame_size.setCurrentIndex(w._frame_size.findData(size))  # preview-only frame size
    w._bins.setCurrentIndex(0)  # the fake delivers 1 bin
    return w, spc, gvd, viewer


def test_default_preview_size_is_256(qtbot):
    w = PreviewPanel(napari_viewer=_StubViewer(), spc=_OpenableFakeSPC(), gvd=FakeGVD())  # type: ignore[arg-type]
    qtbot.addWidget(w)
    assert w._frame_size.currentData() == 256
    assert not w._snap_btn.isEnabled()  # scanner not connected


def test_snap_creates_one_layer_per_module(qtbot):
    w, spc, gvd, viewer = _make(qtbot, n_modules=2, size=16, scanner_size=512)
    gvd.params[GVDParam.ZOOM_FACTOR] = 3.0
    assert w._snap_btn.isEnabled()
    assert gvd.get_frame_size(0) == (512, 512)  # untouched until a preview starts

    w.start(n_frames=1)
    assert w.is_running
    assert spc.is_open  # SPC opened on demand
    assert gvd.get_frame_size(0) == (16, 16)  # preview size pushed to the scanner
    qtbot.waitUntil(lambda: not w.is_running, timeout=5000)

    assert [layer.name for layer in viewer.layers] == ["BH M1", "BH M2"]
    assert viewer.layers[0].data.shape == (16, 16)
    assert viewer.layers[0].data.dtype == np.uint32
    assert w.last_frame is not None and w._frames == 1
    assert spc.params[(0, SPCParam.SCAN_SIZE_X)] == 16
    # scanner was set to continuous scan, started, then stopped after the snap,
    # and its own frame size / zoom restored for FIFO imaging (curve re-prepared)
    assert "start" in gvd.calls and "stop" in gvd.calls
    assert not gvd.scanning
    assert gvd.get_frame_size(0) == (512, 512)
    assert gvd.params[GVDParam.ZOOM_FACTOR] == pytest.approx(3.0)
    assert gvd.calls[-1] == "prepare"
    assert w._status.text().startswith("snap:")


def test_live_is_continuous_and_updates_in_place(qtbot):
    w, spc, gvd, viewer = _make(qtbot, n_modules=1, size=16)
    seen = []
    w.running_changed.connect(seen.append)
    w._collect.setValue(0.05)
    w.start(n_frames=None)
    assert w._reset_btn.isEnabled()
    qtbot.waitUntil(lambda: w._frames >= 3, timeout=5000)
    assert len(viewer.layers) == 1  # updated in place, not re-added
    assert w.last_frame is not None and w.last_frame.continuous
    assert "accumulated" in w._status.text() and "cycle" in w._status.text()
    assert spc.filled == 1  # memory cleared once; cycles accumulate on top of each other
    fills = spc.filled
    w.reset()
    qtbot.waitUntil(lambda: spc.filled > fills, timeout=5000)
    w.stop()
    qtbot.waitUntil(lambda: not w.is_running, timeout=5000)
    assert w._snap_btn.isEnabled()
    assert spc.stopped  # measurement stopped at the end
    assert not gvd.scanning
    assert seen == [True, False]


def test_hand_set_contrast_survives_live_updates(qtbot, caplog):
    """Moving the contrast slider during a live preview stops the auto rescale for that layer."""
    import logging

    caplog.set_level(logging.INFO, logger="pymmcore_bh_tcspc")
    w, spc, gvd, viewer = _make(qtbot, n_modules=1, size=16)
    w._collect.setValue(0.05)
    w.start(n_frames=None)
    qtbot.waitUntil(lambda: w._frames >= 2, timeout=5000)
    layer = viewer.layers[0]
    assert w._auto_contrast.isChecked()
    assert layer.contrast_limits == (0.0, float(layer.data.max()))  # auto: 0 .. max
    layer.contrast_limits = (3.0, 7.0)  # what the napari slider does
    frames = w._frames
    qtbot.waitUntil(lambda: w._frames >= frames + 2, timeout=5000)
    assert layer.contrast_limits == (3.0, 7.0)  # kept over the next frames
    assert not w._auto_contrast.isChecked()  # the box says so (the status line is overwritten by
    assert "set by hand" in caplog.text  # the next cycle report; the session log keeps the line)
    w._auto_contrast.setChecked(True)  # tick again: rescaled on the next frame
    frames = w._frames
    qtbot.waitUntil(lambda: w._frames >= frames + 2, timeout=5000)
    assert layer.contrast_limits == (0.0, float(layer.data.max()))
    assert w._auto_contrast.isChecked()
    w.stop()
    qtbot.waitUntil(lambda: not w.is_running, timeout=5000)


def test_settings_change_restarts_running_preview(qtbot):
    w, spc, gvd, viewer = _make(qtbot, n_modules=1, size=16)
    w._collect.setValue(0.05)
    w._restart.setValue(0.0)
    w.start(n_frames=None)
    qtbot.waitUntil(lambda: w._frames >= 2, timeout=5000)
    assert w._frame_size.isEnabled() and w._bins.isEnabled()  # editable while running
    fills = spc.filled
    assert spc.params[(0, SPCParam.PIXEL_CLOCK)] == 1
    w._pixclk.setCurrentIndex(1)  # dropdown: applied on selection -> preview restarted
    qtbot.waitUntil(lambda: spc.filled > fills, timeout=5000)  # restarted: memory cleared again
    qtbot.waitUntil(lambda: w.is_running and w._frames >= 1, timeout=5000)
    assert spc.params[(0, SPCParam.PIXEL_CLOCK)] == 0  # new setting sent to the modules
    w.stop()
    qtbot.waitUntil(lambda: not w.is_running, timeout=5000)


def test_default_preview_timing_matches_spcm(qtbot):
    w = PreviewPanel(napari_viewer=_StubViewer(), spc=_OpenableFakeSPC(), gvd=FakeGVD())  # type: ignore[arg-type]
    qtbot.addWidget(w)
    assert w._collect.value() == pytest.approx(0.27)  # one 256 x 256 frame (0.339 s) per cycle
    assert w._restart.value() == pytest.approx(0.27)  # fresh frame each cycle (SPCM Repeat)
    assert w._bins.currentData() == 4  # 16 bins: arrival-time histogram available in the preview


def test_preview_feeds_live_histogram_and_trace(qtbot):
    from pymmcore_bh_tcspc.widgets._live import live_bus

    spc = _OpenableFakeSPC(n_modules=2, size=16, bins=4)
    gvd = FakeGVD()
    gvd.open()
    w = PreviewPanel(napari_viewer=_StubViewer(), spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.set_available(True)
    w._frame_size.setCurrentIndex(w._frame_size.findData(16))
    w._bins.setCurrentIndex(w._bins.findData(2))  # 4 bins (what the fake delivers)
    w._collect.setValue(0.05)
    w._restart.setValue(0.0)
    seen = []
    live_bus().update.connect(seen.append)
    try:
        w.start(n_frames=None)
        qtbot.waitUntil(lambda: len(seen) >= 3, timeout=5000)
        w.stop()
        qtbot.waitUntil(lambda: not w.is_running, timeout=5000)
    finally:
        live_bus().update.disconnect(seen.append)
    last = seen[-1]
    assert last["source"] == "preview" and set(last["modules"]) == {0, 1}
    snap = last["modules"][0]
    cube = w.last_frame.cubes[0]
    np.testing.assert_array_equal(snap["hist_micro"], cube.sum(axis=(0, 1)))  # all pixels, per time bin
    assert snap["hist_micro"].shape == (4,)
    assert snap["trace"].size == len(seen) and snap["trace_bin_s"] == pytest.approx(0.05)
    # accumulating (restart 0): the trace holds the photons added per cycle, not the running total
    assert snap["trace"][-1] <= snap["photons"]


def test_automatic_restart(qtbot):
    w, spc, gvd, viewer = _make(qtbot, n_modules=1, size=16)
    w._collect.setValue(0.05)
    w._restart.setValue(0.3)
    w.start(n_frames=None)
    qtbot.waitUntil(lambda: spc.filled >= 3, timeout=5000)  # cleared again after every 0.3 s
    w.stop()
    qtbot.waitUntil(lambda: not w.is_running, timeout=5000)


def test_failure_is_reported(qtbot):
    w, spc, gvd, viewer = _make(qtbot, n_modules=1, size=16)
    spc.clocks = 0  # never any scan clocks -> arm timeout
    w.start(n_frames=1)
    qtbot.waitUntil(lambda: not w.is_running, timeout=15000)
    assert "TimeoutError" in w._status.text()
    assert viewer.layers == []


def test_memory_warning(qtbot):
    w, spc, gvd, viewer = _make(qtbot, n_modules=1, size=1024)
    w._bins.setCurrentIndex(2)  # 16 bins at 1024 x 1024 = 16M words -> too big (4M memory)
    assert "does not fit" in w._info_lbl.text()
    w._bins.setCurrentIndex(0)
    assert w._info_lbl.text() == ""
    w._frame_size.setCurrentIndex(w._frame_size.findData(2048))  # 4M: fits
    assert w._info_lbl.text() == ""
    w._frame_size.setCurrentIndex(w._frame_size.findData(4096))  # 16M
    assert "does not fit" in w._info_lbl.text()
    w._frame_size.setCurrentIndex(w._frame_size.findData(256))
    w._bins.setCurrentIndex(w._bins.findData(6))  # 256 x 256 x 64 = 4M: fits
    assert w._info_lbl.text() == ""
    w._bins.setCurrentIndex(w._bins.findData(8))  # 256 x 256 x 256 = 16M: FIFO imaging territory
    assert "does not fit" in w._info_lbl.text()


def test_requires_connected_scanner(qtbot):
    spc = _OpenableFakeSPC()
    gvd = FakeGVD()  # not opened
    w = PreviewPanel(napari_viewer=_StubViewer(), spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.start(n_frames=1)
    assert not w.is_running
    assert "Connect the scanner first" in w._status.text()
