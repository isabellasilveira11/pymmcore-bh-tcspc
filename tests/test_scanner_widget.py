"""Scanner widget tests with a fake GVD session (no DLL required)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from pymmcore_bh_tcspc.gvd import GVDModule, GVDParam, ScanInfo, ScanState, decode_frame_size, encode_frame_size
from pymmcore_bh_tcspc.widgets._scanner import BHScannerWidget, _fmt_time


class FakeGVD:
    def __init__(self):
        self.ini_file = Path("fake_gvd.ini")
        self.is_open = False
        self.is_simulation = True
        self._mods = [GVDModule(index=0, module_type=120, init=0, in_use=1, bus_number=0, slot_number=5, serial_no="G1")]
        self.params: dict[int, float] = {
            GVDParam.OFFSET_X: 0.0,
            GVDParam.OFFSET_Y: 0.0,
            GVDParam.ZOOM_FACTOR: 1.0,
            GVDParam.FRAME_SIZE: encode_frame_size(512),
            GVDParam.SCAN_TYPE: 0,
            GVDParam.SCAN_RATE: 0,
            GVDParam.LINE_TIME: 0.001,
            GVDParam.LIMIT_SCAN: 0,
            GVDParam.FRAME_COUNTER: 1,
            GVDParam.PARK_OFFS_X: 0.0,
            GVDParam.PARK_OFFS_Y: 0.0,
        }
        self.curve_valid = False
        self.scanning = False
        self.parked = False
        self.calls: list[str] = []

    @property
    def active_modules(self):
        return self._mods if self.is_open else []

    def open(self):
        self.is_open = True
        return self._mods

    def close(self, release: bool = False):
        self.calls.append("release" if release else "close")
        self.scanning = False
        self.is_open = False

    def get_parameter(self, mod, par):
        return float(self.params[int(par)])

    def set_parameter(self, mod, par, value):
        self.calls.append(f"set {GVDParam(par).name}={value}")
        if int(par) == GVDParam.ZOOM_FACTOR:
            fx, _ = decode_frame_size(int(self.params[GVDParam.FRAME_SIZE]))
            value = min(value, 16.0 if fx == 512 else 1024.0)  # mimic DLL clamp
        self.params[int(par)] = value
        self.curve_valid = False
        return float(value)

    def get_frame_size(self, mod):
        return decode_frame_size(int(self.params[GVDParam.FRAME_SIZE]))

    def set_frame_size(self, mod, x, y=None):
        self.set_parameter(mod, GVDParam.FRAME_SIZE, encode_frame_size(x, y))
        return decode_frame_size(int(self.params[GVDParam.FRAME_SIZE]))

    def scan_info(self, mod):
        n, _ = self.get_frame_size(mod)
        return ScanInfo(self.curve_valid, n, n, 1e-6, n * 1e-6, 1e-4, n * n * 1e-6, 1e-3, 0, 0)

    def prepare_scan_curve(self, mod):
        self.calls.append("prepare")
        self.curve_valid = True
        return self.scan_info(mod)

    def start_scan(self, mod):
        self.calls.append("start")
        self.scanning = True

    def stop_scan(self, mod):
        self.calls.append("stop")
        self.scanning = False

    def state(self, mod, clear_flags=False):
        raw = (0x9 if self.scanning else 0) | (0x10 if self.parked else 0)
        return ScanState(raw)

    def park_beam(self, mod, x, y):
        self.calls.append(f"park {x} {y}")
        self.parked = True
        self.params[GVDParam.PARK_OFFS_X] = x
        self.params[GVDParam.PARK_OFFS_Y] = y
        return x, y

    def park_center(self, mod):
        self.calls.append("park_center")
        self.parked = True

    def unpark(self, mod):
        self.calls.append("unpark")
        self.parked = False


def test_fmt_time():
    assert _fmt_time(0) == "-"
    assert _fmt_time(2.5e-7) == "250.0 ns"
    assert _fmt_time(1.2e-5) == "12.00 us"
    assert _fmt_time(0.0032) == "3.200 ms"
    assert _fmt_time(1.5) == "1.500 s"


def test_zoom_change_during_preview_keeps_the_preview_frame_size(qtbot):
    """Instrument, 2026-10-13: preview started at zoom 4, zoom set to 1 in the scanner panel ->
    the image showed the top-left corner of the field. apply() had given the scanner the panel's
    512 frame while the SPC was binning the preview's 64: the scanner must keep the preview size,
    and the panel's size / new zoom are what gets restored when the preview stops."""
    from test_preview_widget import _OpenableFakeSPC, _StubViewer

    g = FakeGVD()
    spc = _OpenableFakeSPC(n_modules=1, size=16, bins=1)
    w = BHScannerWidget(napari_viewer=_StubViewer(), gvd=g, spc=spc, dock_far_right=False)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.connect_gvd()
    w._zoom.setValue(4.0)
    w._zoom.editingFinished.emit()
    assert g.get_frame_size(0) == (512, 512) and g.params[GVDParam.ZOOM_FACTOR] == pytest.approx(4.0)

    preview = w.preview
    preview._frame_size.setCurrentIndex(preview._frame_size.findData(16))
    preview._bins.setCurrentIndex(0)
    preview.start(n_frames=None)
    qtbot.waitUntil(lambda: preview._frames >= 1, timeout=5000)
    assert g.get_frame_size(0) == (16, 16)  # the preview's size on the scanner

    # zoom 4 -> 1 while previewing
    w._zoom.setValue(1.0)
    w._zoom.editingFinished.emit()
    assert g.get_frame_size(0) == (16, 16)  # still the preview's size, not the panel's 512
    assert g.params[GVDParam.ZOOM_FACTOR] == pytest.approx(1.0)
    assert g.calls[-1] == "start" and g.scanning  # scan restarted with the new zoom
    assert w._frame_size.currentData() == 512  # the panel keeps showing its own frame size
    assert "Preview keeps scanning 16 x 16" in w._status.text()
    assert preview.is_running

    # stopping the preview restores the panel's frame size with the NEW zoom
    preview.stop()
    qtbot.waitUntil(lambda: not preview.is_running, timeout=5000)
    assert g.get_frame_size(0) == (512, 512)
    assert g.params[GVDParam.ZOOM_FACTOR] == pytest.approx(1.0)
    assert w._zoom.value() == pytest.approx(1.0) and w._frame_size.currentData() == 512
    w.close()


def test_scanner_widget_apply_scan_park(qtbot):
    g = FakeGVD()
    w = BHScannerWidget(gvd=g)
    qtbot.addWidget(w)

    assert not w._read_btn.isEnabled()
    w.connect_gvd()
    assert g.is_open and w.module_index == 0
    assert w._read_btn.isEnabled()
    # controls were read back from the device without triggering an apply
    assert w._frame_size.currentData() == 512
    assert w._zoom.value() == pytest.approx(1.0)
    assert not w._pending
    n_calls = len(g.calls)

    # editing numeric fields sends nothing until the edit is confirmed
    w._offset_x.setValue(12.5)
    w._offset_y.setValue(-30.0)
    w._zoom.setValue(4.0)
    w._frame_counter.setValue(3)
    assert w._pending
    assert len(g.calls) == n_calls
    assert "pending" in w._apply_lbl.text()
    qtbot.wait(700)  # no timer-based apply
    assert len(g.calls) == n_calls and w._pending

    # dropdown changes apply on selection (and flush the pending numeric edits)
    w._frame_size.setCurrentIndex(w._frame_size.findData(256))
    assert not w._pending
    assert g.get_frame_size(0) == (256, 256)
    w._limit_scan.setCurrentIndex(1)
    assert w._apply_lbl.text() == ""
    assert g.params[GVDParam.OFFSET_X] == pytest.approx(12.5)
    assert g.params[GVDParam.OFFSET_Y] == pytest.approx(-30.0)
    assert g.params[GVDParam.ZOOM_FACTOR] == pytest.approx(4.0)
    assert g.get_frame_size(0) == (256, 256)
    assert g.params[GVDParam.LIMIT_SCAN] == 1 and g.params[GVDParam.FRAME_COUNTER] == 3
    assert g.calls[-1] == "prepare"
    assert w._info_labels["size"].text() == "256 x 256"
    assert w._info_labels["pixel_time"].text() == "1.00 us"
    assert "applied" in w._status.text()

    # Enter / focus loss applies immediately; zoom clamped by the "DLL" is reported and read back
    w._frame_size.setCurrentIndex(w._frame_size.findData(512))
    w._zoom.setValue(100.0)
    assert w._pending
    w._zoom.editingFinished.emit()
    assert not w._pending
    assert w._zoom.value() == pytest.approx(16.0)
    # editingFinished without a change sends nothing
    n_calls = len(g.calls)
    w._zoom.editingFinished.emit()
    assert len(g.calls) == n_calls
    assert "limited to 16" in w._status.text()

    # scan start/stop and state
    w.start_scan()
    assert g.scanning
    assert "scanning" in w._state_lbl.text()

    # editing during a scan: stop, apply, restart
    calls_before = len(g.calls)
    w._offset_x.setValue(-3.0)
    w._offset_x.editingFinished.emit()
    assert g.calls[calls_before:calls_before + 1] == ["stop"]
    assert g.calls[-1] == "start" and g.scanning
    assert g.params[GVDParam.OFFSET_X] == pytest.approx(-3.0)
    assert "restarted" in w._status.text()
    w.stop_scan()
    assert not g.scanning
    assert w._state_lbl.text() == "state: idle"

    # parking
    w._park_x.setValue(10.0)
    w._park_y.setValue(-5.0)
    w.park()
    assert g.parked and g.calls[-1] == "park 10.0 -5.0"
    assert "parked" in w._state_lbl.text()
    w.unpark()
    assert not g.parked

    # parking by image pixel (for scripts): uses the scanner's frame size, zoom and offsets,
    # and the panel shows where the beam went
    n, _ = g.get_frame_size(0)
    zoom, ox, oy = (g.params[p] for p in (GVDParam.ZOOM_FACTOR, GVDParam.OFFSET_X, GVDParam.OFFSET_Y))
    applied = w.park_at_pixel(n / 2 - 0.5, n / 2 - 0.5)  # the image center
    assert applied == pytest.approx((ox, oy)) and g.parked
    assert w._park_x.value() == pytest.approx(ox, abs=1e-3) and w._park_y.value() == pytest.approx(oy, abs=1e-3)
    assert "pixel" in w._status.text()
    applied = w.park_at_pixel(0, n - 1)  # left column, bottom row
    assert applied[0] == pytest.approx(ox - 100 / zoom + 100 / zoom / n)
    assert applied[1] == pytest.approx(oy + 100 / zoom - 100 / zoom / n)
    assert w.park_at_pixel(n, 0) is None and "outside" in w._status.text()  # not in the image
    w.unpark()

    # disconnect stops scan and disables the controls
    w.start_scan()
    w.disconnect_gvd()
    assert not g.is_open and not g.scanning
    assert not w._read_btn.isEnabled()


def test_zoom_control_slider_and_presets(qtbot):
    g = FakeGVD()
    w = BHScannerWidget(gvd=g)
    qtbot.addWidget(w)
    w.connect_gvd()
    z = w._zoom

    # slider is log2-spaced between the first and last preset
    assert z.slider.minimum() == 0 and z.slider.maximum() == 500
    z.setValue(8.0)
    assert z.slider.value() == 300
    z.setValue(2.0)
    assert z.slider.value() == 100

    # dragging: spin follows, nothing sent until release
    n_calls = len(g.calls)
    z.slider.setValue(400)  # log2 = 4 -> 16x
    assert z.value() == pytest.approx(16.0)
    assert w._pending and len(g.calls) == n_calls
    z.slider.sliderReleased.emit()
    assert not w._pending
    assert g.params[GVDParam.ZOOM_FACTOR] == pytest.approx(16.0)

    # arbitrary typed value still works
    z.spin.setValue(3.3)
    assert z.slider.value() == int(round(math.log2(3.3) * 100))
    z.spin.editingFinished.emit()
    assert g.params[GVDParam.ZOOM_FACTOR] == pytest.approx(3.3)

    # preset click applies immediately
    n_calls = len(g.calls)
    z._labels[3].clicked.emit(8.0)
    assert g.params[GVDParam.ZOOM_FACTOR] == pytest.approx(8.0)
    assert len(g.calls) > n_calls and not w._pending
    assert [lbl.text() for lbl in z._labels] == ["1x", "2x", "4x", "8x", "16x", "32x"]


def test_preview_button_in_scanner_panel(qtbot):
    from test_preview_widget import _OpenableFakeSPC, _StubViewer

    g = FakeGVD()
    spc = _OpenableFakeSPC(n_modules=1, size=16, bins=1)
    viewer = _StubViewer()
    w = BHScannerWidget(napari_viewer=None, gvd=g, spc=spc)
    w.preview._viewer = viewer
    qtbot.addWidget(w)
    assert not w._preview_btn.isEnabled()
    w.connect_gvd()
    assert w._preview_btn.isEnabled()
    w.preview._frame_size.setCurrentIndex(w.preview._frame_size.findData(16))
    w.preview._bins.setCurrentIndex(0)  # the fake delivers 1 bin

    w.start_preview()
    assert w.preview.is_running
    assert w._preview_btn.text() == "Previewing..." and not w._preview_btn.isEnabled()
    assert not w._start_btn.isEnabled()
    qtbot.waitUntil(lambda: w.preview._frames >= 2, timeout=5000)
    assert viewer.layers and viewer.layers[0].name == "BH M1"

    # Stop scan ends the preview and restores the scanner's frame size in the controls
    w.stop_scan()
    qtbot.waitUntil(lambda: not w.preview.is_running, timeout=5000)
    assert w._preview_btn.text() == "Preview" and w._preview_btn.isEnabled()
    assert w._frame_size.currentData() == 512
    assert "Preview stopped" in w._status.text()
    assert not g.scanning

    # disconnecting while previewing shuts the preview down
    w.start_preview()
    w.disconnect_gvd()
    assert not w.preview.is_running
    assert not w.preview._snap_btn.isEnabled()


def test_status_labels_have_fixed_height(qtbot):
    g = FakeGVD()
    w = BHScannerWidget(gvd=g)
    qtbot.addWidget(w)
    w.show()
    for lbl in (w._status, w.preview._status):
        h0 = lbl.height()
        lbl.setText("short")
        assert lbl.height() == h0
        lbl.setText("a much longer status message " * 12)
        assert lbl.height() == h0  # never grows
        assert lbl.toolTip().startswith("a much longer")
        assert h0 >= 3 * lbl.fontMetrics().lineSpacing()


def test_disconnect_button_asks_first(qtbot):
    g = FakeGVD()
    w = BHScannerWidget(gvd=g)
    qtbot.addWidget(w)
    w.connect_gvd()
    w.start_scan()
    w.ask_disconnect = lambda: False
    w._connect_btn.click()
    assert g.is_open and g.scanning and w._connect_btn.isChecked() and w._connect_btn.text() == "Disconnect"
    w.ask_disconnect = lambda: True
    w._connect_btn.click()
    assert not g.is_open and not g.scanning and g.calls[-1] == "release"
    assert not w._connect_btn.isChecked() and w._connect_btn.text() == "Connect"


def test_confirm_helper_is_silenced_for_scripts(monkeypatch):
    from pymmcore_bh_tcspc.widgets._common import confirm

    monkeypatch.setenv("PYMMCORE_BH_NO_SAVE_PROMPT", "1")
    assert confirm(None, "t", "q") is True  # no dialog in unattended runs


def test_scanner_widget_connect_failure(qtbot):
    g = FakeGVD()

    def fail():
        raise RuntimeError("GVD_init failed (-5): no active modules")

    g.open = fail
    w = BHScannerWidget(gvd=g)
    qtbot.addWidget(w)
    w.connect_gvd()
    assert not w._connect_btn.isChecked()
    assert "Connect failed" in w._status.text()
