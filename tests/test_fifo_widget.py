"""FIFO imaging widget with fake sessions and a stub viewer (no DLL, no napari)."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from pymmcore_bh_tcspc.widgets._fifo import BHFifoWidget
from test_fifo_imaging import FakeFifoSPC, FifoFakeGVD, make_stream
from test_preview_widget import _StubViewer


class _OpenableFakeFifoSPC(FakeFifoSPC):
    is_simulation = False

    def __init__(self, stream, n_modules=1):
        super().__init__(stream, n_modules)
        self.is_open = False

    def open(self):
        self.is_open = True
        return self.active_modules

    def close(self):
        self.is_open = False


def test_fifo_widget_acquire_and_save(qtbot, tmp_path: Path):
    sx = sy = 16
    stream = make_stream(sx, sy, n_frames=2, photons_per_pixel=lambda y, x: 1)
    spc = _OpenableFakeFifoSPC(stream, n_modules=2)
    gvd = FifoFakeGVD()
    gvd.set_frame_size(0, 16)
    viewer = _StubViewer()
    w = BHFifoWidget(napari_viewer=viewer, spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)

    # no connect button: Acquire is available at once and says what is missing
    assert w._acquire_btn.isEnabled() and not hasattr(w, "_connect_btn")
    w.acquire()
    assert not w.is_running and "Connect the scanner first" in w._status.text() and not spc.is_open
    assert w._frame_lbl.text().startswith("-")
    gvd.open()  # what Connect in the scanner panel does
    w.refresh_frame()
    assert w._frame_lbl.text().startswith("16 x 16")
    assert "MiB per module (" in w._size_note.text()  # module count is known once the SPC is connected

    w._dir_edit.setText(str(tmp_path))
    w._base_edit.setText("test")
    w._frames.setValue(2)
    w._bins.setCurrentIndex(w._bins.findData(16))
    w._save_npz.setChecked(True)
    w._save_spc.setChecked(True)
    assert w._bins.findData(2048) >= 0 and w._bins.findData(4096) >= 0
    assert w._format.currentData() == "fifo_image"
    assert w._exp_frames.isChecked() and w._trig_none.isChecked()
    spc.stale_words = 7
    seen = []
    from pymmcore_bh_tcspc.widgets._live import live_bus

    live_bus().update.connect(seen.append)
    w.acquire()
    assert w.is_running and w._abort_btn.isEnabled()
    qtbot.waitUntil(lambda: not w.is_running, timeout=15000)

    assert w.last_image is not None
    assert [ly.name for ly in viewer.layers] == ["BH M1", "BH M2"]  # same layers as the preview
    np.testing.assert_array_equal(viewer.layers[0].data, np.full((sy, sx), 2, dtype=np.uint32))
    names = sorted(p.name for p in w.last_saved)
    stamp = names[0][5:20]
    # one .sdt for both detectors (as SPCM saves it); .npz and raw .spc per detector
    assert names == [f"test_{stamp}.sdt", f"test_{stamp}_M1.npz", f"test_{stamp}_M1.spc",
                     f"test_{stamp}_M2.npz", f"test_{stamp}_M2.spc"]
    assert all(p.exists() for p in w.last_saved)
    assert "Saved 5 file(s)" in w._status.text()
    assert "Done: 2 frame(s), M1:" in w._status.text() and "WARNING" not in w._status.text()
    from pymmcore_bh_tcspc.sdt import read_image_block, read_sdt

    s = read_sdt(tmp_path / f"test_{stamp}.sdt")
    assert len(s.blocks) == 2 and len(s.meas_infos) == 2
    for i, block in enumerate(s.blocks):
        m = s.meas_infos[int(block.header["meas_desc_block_no"])]
        assert int(m["FCSInfo"]["mod"]) == i and int(m["HISTInfo"]["fida_points"]) == 2
        np.testing.assert_array_equal(read_image_block(s.path, block, m).sum(axis=2), np.full((sy, sx), 2))
    assert "Raw .spc" in w._status.text()
    assert "7 stale FIFO words discarded" in w._status.text()
    assert "2 frame(s) reached" in w._status.text()
    assert seen and seen[-1]["source"].startswith("TCSPC data collection") and 0 in seen[-1]["modules"]
    live_bus().update.disconnect(seen.append)


def test_exposure_and_trigger_controls(qtbot, tmp_path: Path):
    from pymmcore_bh_tcspc._dll import spcm
    from pymmcore_bh_tcspc.spc import SPCParam

    stream = make_stream(16, 16, n_frames=2, photons_per_pixel=lambda y, x: 1)
    spc = _OpenableFakeFifoSPC(stream, n_modules=2)
    gvd = FifoFakeGVD()
    gvd.set_frame_size(0, 16)
    # a scanner frame of 0.2 s: a 0.25 s exposure is 2 whole frames
    from pymmcore_bh_tcspc.gvd import ScanInfo

    gvd.scan_info = lambda mod: ScanInfo(True, 16, 16, 1e-6, 16e-6, 1e-4, 0.2, 0.0, 0, 0)
    w = BHFifoWidget(napari_viewer=_StubViewer(), spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    gvd.open()
    w._dir_edit.setText(str(tmp_path))
    w._save_sdt.setChecked(False)
    w._exp_time.setChecked(True)
    w._exposure_s.setValue(0.25)
    w._trig_rising.setChecked(True)
    assert not w._frames.isEnabled() and w._exposure_s.isEnabled()
    w.acquire()
    assert "waiting for external trigger" in w._status.text() and "whole frames" in w._status.text()
    qtbot.waitUntil(lambda: not w.is_running, timeout=15000)
    # FIFO image never uses the module's collection timer: off, and moved out of reach
    assert spc.params[(0, SPCParam.STOP_ON_TIME)] == 0 and spc.params[(0, SPCParam.COLLECT_TIME)] >= 100
    assert spc.params[(0, SPCParam.TRIGGER)] == 2 | 0x3000 and spc.params[(1, SPCParam.TRIGGER)] == 0x1000
    assert "0.25 s = 2 frame(s)" in w._status.text() and "frame completed" in w._status.text()
    st = w.settings_state()
    assert st["exposure_mode"] == "time" and st["trigger"] == 2
    assert "Done: 2 frame(s)" in w._status.text() and "WARNING" not in w._status.text()
    assert not gvd.scanning
    assert w._acquire_btn.isEnabled() and not w._abort_btn.isEnabled()


def test_fifo_widget_failure_reported(qtbot, tmp_path: Path):
    stream = make_stream(16, 16, n_frames=1, photons_per_pixel=lambda y, x: 1)
    spc = _OpenableFakeFifoSPC(stream, n_modules=1)
    gvd = FifoFakeGVD()
    gvd.set_frame_size(0, 16)

    def boom(mod):
        raise RuntimeError("SPC_start_measurement failed (-20): cannot arm")

    spc.start_measurement = boom
    w = BHFifoWidget(napari_viewer=_StubViewer(), spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    gvd.open()
    w._dir_edit.setText(str(tmp_path))
    w._save_sdt.setChecked(False)
    w.acquire()
    qtbot.waitUntil(lambda: not w.is_running, timeout=15000)
    assert "cannot arm" in w._status.text()
    assert w.last_image is None
