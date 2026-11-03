"""Persisted panel settings: round trips, close prompt, restore-on-connect."""

from __future__ import annotations

import json

import pytest

from pymmcore_bh_tcspc.gvd import GVDParam
from pymmcore_bh_tcspc.widgets import _settings
from pymmcore_bh_tcspc.widgets._fifo import BHFifoWidget
from pymmcore_bh_tcspc.widgets._preview import PreviewPanel
from pymmcore_bh_tcspc.widgets._rates import BHRatesWidget
from pymmcore_bh_tcspc.widgets._scanner import BHScannerWidget
from test_fifo_imaging import FifoFakeGVD, make_stream
from test_fifo_widget import _OpenableFakeFifoSPC
from test_preview_widget import _OpenableFakeSPC, _StubViewer
from test_rates_widget import FakeDCC, FakeSPC
from test_scanner_widget import FakeGVD


@pytest.fixture(autouse=True)
def settings_path(tmp_path, monkeypatch):
    p = tmp_path / "panel_settings.json"
    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(p))
    _settings._REGISTRY.clear()
    return p


def test_scanner_state_roundtrip_and_restore_on_connect(qtbot, settings_path):
    g = FakeGVD()
    w = BHScannerWidget(gvd=g)
    qtbot.addWidget(w)
    w._zoom.setValue(6.5)
    w._offset_x.setValue(-12.0)
    w._frame_size.setCurrentIndex(w._frame_size.findData(1024))
    w._park_x.setValue(3.0)
    state = w.settings_state()
    assert state["zoom"] == pytest.approx(6.5) and state["frame_size"] == 1024 and state["park_x"] == 3.0

    # simulate "save on close" with a non-interactive answer (scanner + its preview section)
    w.preview._frame_size.setCurrentIndex(w.preview._frame_size.findData(64))
    assert _settings.prompt_and_save(None, ask=lambda parent, n: n == 2)
    saved = json.loads(settings_path.read_text())
    assert saved["scanner"]["zoom"] == pytest.approx(6.5)
    assert saved["preview"]["frame_size"] == 64

    # a new panel restores the controls at start-up, without touching hardware ...
    g2 = FakeGVD()
    w2 = BHScannerWidget(gvd=g2)
    qtbot.addWidget(w2)
    assert w2._zoom.value() == pytest.approx(6.5)
    assert w2._offset_x.value() == pytest.approx(-12.0)
    assert w2._frame_size.currentData() == 1024
    assert w2._park_x.value() == pytest.approx(3.0)
    assert w2.preview._frame_size.currentData() == 64
    assert not w2._pending and g2.calls == []

    # ... and sends them to the scanner when connected (overriding the hardware's values)
    g2.params[GVDParam.ZOOM_FACTOR] = 1.0
    w2.connect_gvd()
    assert g2.params[GVDParam.ZOOM_FACTOR] == pytest.approx(6.5)
    assert g2.params[GVDParam.OFFSET_X] == pytest.approx(-12.0)
    assert g2.get_frame_size(0) == (1024, 1024)
    assert "Restored saved scan settings" in w2._status.text()
    assert w2._zoom.value() == pytest.approx(6.5)


def test_window_close_shuts_panels_down(qtbot, settings_path, monkeypatch):
    """Closing the napari main window must stop worker threads and release the hardware
    (napari only hides docks; a QThread still running at teardown aborts the process)."""
    from qtpy.QtWidgets import QMainWindow

    monkeypatch.setenv("PYMMCORE_BH_NO_SAVE_PROMPT", "1")
    win = QMainWindow()
    qtbot.addWidget(win)
    viewer = type("Viewer", (), {})()
    viewer.window = type("Window", (), {})()
    viewer.window._qt_window = win
    assert _settings.install_close_hook(viewer)

    spc = _OpenableFakeSPC(n_modules=1, size=16, bins=1)
    g = FakeGVD()
    w = BHScannerWidget(napari_viewer=None, gvd=g, spc=spc)
    w.preview._viewer = _StubViewer()
    qtbot.addWidget(w)
    w.connect_gvd()
    w.preview._frame_size.setCurrentIndex(w.preview._frame_size.findData(16))
    w.preview._bins.setCurrentIndex(0)
    w.start_preview()
    qtbot.waitUntil(lambda: w.preview._frames >= 1, timeout=5000)
    assert w.preview.is_running and g.is_open

    win.close()  # the close filter runs shutdown_panels()
    assert not w.preview.is_running
    assert not g.is_open and not g.scanning


def test_prompt_declined_does_not_write(qtbot, settings_path):
    w = BHScannerWidget(gvd=FakeGVD())
    qtbot.addWidget(w)
    assert not _settings.prompt_and_save(None, ask=lambda parent, n: False)
    assert not settings_path.exists()


def test_prompt_without_panels_is_silent(settings_path):
    called = []
    assert not _settings.prompt_and_save(None, ask=lambda p, n: called.append(n) or True)
    assert called == []


def test_all_panels_roundtrip(qtbot, settings_path):
    rates = BHRatesWidget(spc=FakeSPC(), dcc=FakeDCC())
    preview = PreviewPanel(napari_viewer=_StubViewer(), spc=_OpenableFakeSPC(), gvd=FakeGVD())  # type: ignore[arg-type]
    stream = make_stream(16, 16, 1, photons_per_pixel=lambda y, x: 1)
    fifo = BHFifoWidget(napari_viewer=_StubViewer(), spc=_OpenableFakeFifoSPC(stream), gvd=FifoFakeGVD())  # type: ignore[arg-type]
    for w in (rates, preview, fifo):
        qtbot.addWidget(w)

    rates._interval.setCurrentIndex(rates._interval.findData(1000))
    rates._dcc_ini_edit.setText("C:/x/dcc.ini")
    preview._frame_size.setCurrentIndex(preview._frame_size.findData(128))
    preview._restart.setValue(12.0)
    preview._collect.setValue(0.25)
    preview._pol_line.setChecked(True)
    fifo._bins.setCurrentIndex(fifo._bins.findData(64))
    fifo._frames.setValue(5)
    fifo._base_edit.setText("cells")
    fifo._save_npz.setChecked(True)

    assert _settings.prompt_and_save(None, ask=lambda p, n: n == 3)
    data = json.loads(settings_path.read_text())
    assert set(data) == {"rates", "preview", "fifo"}

    _settings._REGISTRY.clear()
    rates2 = BHRatesWidget(spc=FakeSPC(), dcc=FakeDCC())
    preview2 = PreviewPanel(napari_viewer=_StubViewer(), spc=_OpenableFakeSPC(), gvd=FakeGVD())  # type: ignore[arg-type]
    fifo2 = BHFifoWidget(napari_viewer=_StubViewer(), spc=_OpenableFakeFifoSPC(stream), gvd=FifoFakeGVD())  # type: ignore[arg-type]
    for w in (rates2, preview2, fifo2):
        qtbot.addWidget(w)
    assert rates2._interval.currentData() == 1000 and rates2._dcc_ini_edit.text() == "C:/x/dcc.ini"
    assert preview2._frame_size.currentData() == 128 and preview2._restart.value() == pytest.approx(12.0)
    assert preview2._collect.value() == pytest.approx(0.25) and preview2._pol_line.isChecked()
    assert fifo2._bins.currentData() == 64 and fifo2._frames.value() == 5
    assert fifo2._base_edit.text() == "cells" and fifo2._save_npz.isChecked()


def test_corrupt_settings_file_is_ignored(qtbot, settings_path):
    settings_path.write_text("{not json")
    w = BHScannerWidget(gvd=FakeGVD())
    qtbot.addWidget(w)
    assert w._zoom.value() == pytest.approx(1.0)
