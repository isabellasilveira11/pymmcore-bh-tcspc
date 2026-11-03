"""Point-measurement widget with fake sessions (no DLL, no napari)."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from pymmcore_bh_tcspc.widgets._live import live_bus
from pymmcore_bh_tcspc.widgets._point import BHPointWidget
from test_point_fifo import FakePointSPC, make_point_stream
from test_preview_widget import _StubViewer
from test_scanner_widget import FakeGVD


class _OpenableFakePointSPC(FakePointSPC):
    is_simulation = False

    def __init__(self, stream, n_modules=1, **kw):
        super().__init__(stream, n_modules, **kw)
        self.is_open = False

    def open(self):
        self.is_open = True
        return self.active_modules

    def close(self):
        self.is_open = False


def test_point_widget_refuses_without_parked_beam_then_measures_and_saves(qtbot, tmp_path: Path):
    stream = make_point_stream(100, micro=lambda k: 200 + (k % 4))
    spc = _OpenableFakePointSPC(stream, n_modules=2)
    gvd = FakeGVD()
    w = BHPointWidget(napari_viewer=_StubViewer(), spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    assert w._start_btn.isEnabled() and not w._stop_btn.isEnabled() and not w._abort_btn.isEnabled()
    # .sdt is the default output; the raw stream and the .npz are opt-in
    assert w._require_parked.isChecked() and w._save_sdt.isChecked()
    assert not w._save_spc.isChecked() and not w._save_npz.isChecked()

    # scanner not connected: nothing is opened, the status says what to do
    w.start()
    assert not w.is_running and "Connect the scanner" in w._status.text() and not spc.is_open
    assert w._park_lbl.text().startswith("-")

    # connected but not parked: refused, nothing armed, and the park label says so
    gvd.open()
    w.start()
    assert not w.is_running and "not parked" in w._status.text() and spc.started == set()
    assert w._park_lbl.text().startswith("NOT parked")

    # parked: measure, live updates, files
    gvd.park_beam(0, 25.0, -10.0)
    gvd.calls.clear()
    assert w.refresh_park() is True and w._park_lbl.text().startswith("parked at X = 25.000 %")
    w._dir_edit.setText(str(tmp_path))
    w._base_edit.setText("spot")
    w._exposure_s.setValue(2.0)
    w._bins.setCurrentIndex(w._bins.findData(64))
    w._save_spc.setChecked(True)
    w._save_npz.setChecked(True)
    spc.stale_words = 3
    seen = []
    live_bus().update.connect(seen.append)
    w.start()
    assert w.is_running and w._stop_btn.isEnabled() and w._abort_btn.isEnabled() and not w._start_btn.isEnabled()
    assert "Measuring 2 s" in w._status.text()
    qtbot.waitUntil(lambda: not w.is_running, timeout=15000)
    live_bus().update.disconnect(seen.append)

    assert w.last_result is not None and w.last_result.photons == {0: 100, 1: 100}
    names = sorted(p.name for p in w.last_saved)
    stamp = names[0][5:20]
    # one .sdt for both detectors (as SPCM saves it); .npz and raw .spc per detector; FCS .csv (on by default)
    assert w._fcs.isChecked() and w._fcs_max_lag.value() == 10.0
    assert names == [f"spot_{stamp}.sdt", f"spot_{stamp}_M1.npz", f"spot_{stamp}_M1.spc",
                     f"spot_{stamp}_M2.npz", f"spot_{stamp}_M2.spc", f"spot_{stamp}_fcs.csv"]
    assert all(p.exists() for p in w.last_saved)
    with np.load(tmp_path / f"spot_{stamp}_M1.npz") as z:
        assert int(z["photons"]) == 100 and int(z["hist_bins"]) == 64 and float(z["park_x_percent"]) == 25.0
        assert z["fcs_G"].shape == z["fcs_lag_s"].shape and z["fcs_lag_s"][-1] >= 10.0 and list(z["fcs_cross_modules"]) == [0, 1]
    csv_lines = (tmp_path / f"spot_{stamp}_fcs.csv").read_text().splitlines()
    assert "lag_s,G_M1,G_M2,G_M1xM2" in csv_lines
    assert w.last_result.fcs_cross is not None and set(w.last_result.fcs) == {0, 1}
    from pymmcore_bh_tcspc.sdt import read_decay_block, read_sdt

    s = read_sdt(tmp_path / f"spot_{stamp}.sdt")
    assert len(s.blocks) == 2 and [int(b.header["meas_desc_block_no"]) for b in s.blocks] == [0, 1]
    for i, block in enumerate(s.blocks):
        curve = read_decay_block(s.path, block, s.meas_infos[i])
        assert curve.shape == (64,) and int(curve.sum()) == 100
    text = w._status.text()
    assert text.startswith("Done: M1: 1.000E+02 photons") and "Saved 6 file(s)" in text
    assert "Beam at X = 25.000 %, Y = -10.000 %" in text and "collection time 2 s expired" in text
    assert "3 stale FIFO words discarded" in text and "WARNING" not in text and "Raw .spc" in text
    assert "FCS: M1 " in text and "M1xM2 too" in text
    assert seen and seen[-1]["source"] == "Point measurement (done)" and set(seen[-1]["modules"]) == {0, 1}
    # the live payloads carry the curves: per module and the cross
    assert "fcs" in seen[-1]["modules"][0] and seen[-1]["fcs_cross"]["modules"] == (0, 1)
    assert seen[-1]["modules"][0]["fcs"]["G"].shape == seen[-1]["fcs_cross"]["G"].shape
    st = w.settings_state()
    assert st["fcs"] is True and st["fcs_max_lag_s"] == 10.0
    w.apply_settings_state({"fcs": False, "fcs_max_lag_s": 2.5})
    assert not w._fcs.isChecked() and w._fcs_max_lag.value() == 2.5
    # the scanner was never started, stopped or re-parked by the measurement
    assert gvd.calls == [] and gvd.parked
    assert w._start_btn.isEnabled() and not w._stop_btn.isEnabled()
    st = w.settings_state()
    assert st["hist_bins"] == 64 and st["exposure_s"] == 2.0 and st["save_npz"] and st["base_name"] == "spot"


def test_point_widget_stop_keeps_data_and_abort_drops_it(qtbot, tmp_path: Path):
    stream = make_point_stream(200)
    spc = _OpenableFakePointSPC(stream, n_modules=1, endless=True)
    spc.chunk = 2
    gvd = FakeGVD()
    gvd.open()
    gvd.park_center(0)
    w = BHPointWidget(napari_viewer=_StubViewer(), spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w._dir_edit.setText(str(tmp_path))
    w._exposure_s.setValue(100.0)
    w.start()
    assert w.is_running
    qtbot.waitUntil(lambda: spc.pos.get(0, 0) > 20, timeout=5000)
    w.finish_early()
    qtbot.waitUntil(lambda: not w.is_running, timeout=15000)
    assert w.last_result is not None and w.last_result.photons[0] > 0
    assert "stopped by the user" in w._status.text() and "Done:" in w._status.text()
    assert [p.suffix for p in w.last_saved] == [".sdt", ".csv"]  # the default: the .sdt and the FCS table
    w._save_sdt.setChecked(False)

    w.last_result = None
    w.start()
    qtbot.waitUntil(lambda: spc.pos.get(0, 0) > 20, timeout=5000)
    w.abort()
    qtbot.waitUntil(lambda: not w.is_running, timeout=15000)
    assert w.last_result is None and w._status.text() == "aborted"


def test_point_widget_allows_unparked_when_asked_and_blocks(qtbot, tmp_path: Path):
    spc = _OpenableFakePointSPC(make_point_stream(10))
    gvd = FakeGVD()
    gvd.open()
    w = BHPointWidget(napari_viewer=_StubViewer(), spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w._dir_edit.setText(str(tmp_path))
    w._save_spc.setChecked(False)
    w._require_parked.setChecked(False)
    w.start()
    assert w.is_running
    qtbot.waitUntil(lambda: not w.is_running, timeout=15000)
    assert "Done:" in w._status.text() and w.last_result.parked is False
    # blocked by another measurement: Start off with the reason as tooltip
    w.set_blocked("A preview is running")
    assert not w._start_btn.isEnabled() and w._start_btn.toolTip() == "A preview is running"
    w.set_blocked(None)
    assert w._start_btn.isEnabled()


def test_point_widget_failure_reported_and_close_stops_thread(qtbot, tmp_path: Path):
    spc = _OpenableFakePointSPC(make_point_stream(200), endless=True)
    spc.chunk = 2
    gvd = FakeGVD()
    gvd.open()
    gvd.park_center(0)

    def boom(mod):
        raise RuntimeError("SPC_start_measurement failed (-20): cannot arm")

    w = BHPointWidget(napari_viewer=_StubViewer(), spc=spc, gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w._dir_edit.setText(str(tmp_path))
    w._save_spc.setChecked(False)
    orig = spc.start_measurement
    spc.start_measurement = boom
    w.start()
    qtbot.waitUntil(lambda: not w.is_running, timeout=15000)
    assert "cannot arm" in w._status.text() and w.last_result is None

    spc.start_measurement = orig
    w._exposure_s.setValue(100.0)
    w.start()
    assert w.is_running
    w.close()  # closeEvent aborts and waits for the thread
    assert not w.is_running
