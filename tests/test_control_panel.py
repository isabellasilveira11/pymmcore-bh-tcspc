"""The combined BH control panel: five sub-panels in three columns plus a shared Output box, its own
window (fakes, no DLL)."""

from __future__ import annotations

from types import SimpleNamespace

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QDockWidget, QMainWindow, QWidget

from pymmcore_bh_tcspc.widgets._control import BHControlPanel
from test_fifo_imaging import FifoFakeGVD, make_stream
from test_fifo_widget import _OpenableFakeFifoSPC
from test_preview_widget import _StubViewer
from test_rates_widget import FakeDCC


def test_control_panel_holds_all_panels(qtbot):
    stream = make_stream(16, 16, n_frames=1, photons_per_pixel=lambda y, x: 1)
    spc = _OpenableFakeFifoSPC(stream, n_modules=2)
    spc.ini_file = "spcm_sim150.ini"  # the rates panel shows the session's ini path
    w = BHControlPanel(napari_viewer=_StubViewer(), spc=spc, dcc=FakeDCC(), gvd=FifoFakeGVD())  # type: ignore[arg-type]
    qtbot.addWidget(w)
    assert len(w.panels) == 5
    assert w._columns.count() == 3
    assert w.scanner.preview is not None and w.live.curves == (0, 0)
    # the same session objects are shared by the sub-panels
    assert w.data._spc is spc and w.scanner.preview._spc is spc and w.point._spc is spc
    # image and point acquisition share the lower-left slot as tabs
    assert w._tabs.count() == 2 and w._tabs.widget(0) is w.data and w._tabs.widget(1) is w.point
    assert [w._tabs.tabText(i) for i in range(2)] == ["Image measurement", "Point measurement"]
    assert w.point.spc_connector == w.ensure_spc_connected
    w.close()  # forwards closeEvent to the sub-panels without raising


def test_one_output_box_serves_both_tabs(qtbot, tmp_path, monkeypatch):
    """Owner, 10-14: the Output section (folder, base name, files) reads the same whichever tab is
    in front: one shared box below the tabs, used by the image and the point measurement."""
    import json

    from pymmcore_bh_tcspc.widgets import _settings

    p = tmp_path / "panel_settings.json"
    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(p))
    _settings._REGISTRY.clear()
    w = BHControlPanel(napari_viewer=_StubViewer(), **_fakes())  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.show()
    out = w.output
    assert w.data.output is out and w.point.output is out
    assert w.data._dir_edit is out.dir_edit and w.point._save_sdt is out.save_sdt
    assert out.isVisible() and out.parent() is not None
    # the panels' private boxes are gone from view, and their settings leave the output keys to "output"
    assert "folder" not in w.data.settings_state() and "save_sdt" not in w.point.settings_state()
    assert [c.text() for c in (out.save_sdt, out.save_npz, out.save_spc)] == [
        ".sdt (BH format)", ".npz (full cube)", ".spc (raw FIFO events)"]
    assert out.save_sdt.isChecked() and not out.save_npz.isChecked() and not out.save_spc.isChecked()
    out.dir_edit.setText(str(tmp_path))
    out.base_edit.setText("shared")
    out.save_spc.setChecked(True)
    # both measurements write there: the point one first (fake scanner parked), then the image one
    w.scanner.connect_gvd()
    w.scanner.park_center()
    w.point._exposure_s.setValue(1.0)
    w.point.start()
    assert not out.save_sdt.isEnabled()  # file choices locked while a measurement runs
    qtbot.waitUntil(lambda: not w.point.is_running, timeout=15000)
    assert out.save_sdt.isEnabled()
    assert sorted(q.suffix for q in w.point.last_saved) == [".csv", ".sdt", ".spc", ".spc"]
    assert all(q.parent == tmp_path and q.name.startswith("shared_") for q in w.point.last_saved)
    # the values persist under "output" and come back into a new panel's shared box
    assert _settings.prompt_and_save(None, ask=lambda parent, n: True)
    saved = json.loads(p.read_text())
    assert saved["output"]["base_name"] == "shared" and saved["output"]["save_spc"]
    assert "folder" not in saved["fifo"] and "folder" not in saved["point"]
    _settings._REGISTRY.clear()
    w2 = BHControlPanel(napari_viewer=_StubViewer(), **_fakes())  # type: ignore[arg-type]
    qtbot.addWidget(w2)
    assert w2.output.base_edit.text() == "shared" and w2.output.save_spc.isChecked()
    assert w2.data._dir_edit.text() == str(tmp_path)
    w.close()
    w2.close()


def test_point_measurement_locks_the_other_panels_and_follows_the_park_state(qtbot, tmp_path, monkeypatch):
    """A point measurement uses the SPC modules: no preview, scan or image acquisition meanwhile,
    and the other way round. The point panel shows the scanner panel's park state."""
    from test_point_fifo import make_point_stream
    from test_point_widget import _OpenableFakePointSPC

    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(tmp_path / "panel_settings.json"))
    spc = _OpenableFakePointSPC(make_point_stream(200), n_modules=2, endless=True)
    spc.chunk = 2
    spc.ini_file = "spcm_sim150.ini"
    gvd = FifoFakeGVD()
    w = BHControlPanel(napari_viewer=_StubViewer(), spc=spc, dcc=FakeDCC(), gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.scanner.connect_gvd()
    assert w.point._park_lbl.text().startswith("NOT parked")
    w.scanner._park_x.setValue(5.0)
    w.scanner._park_y.setValue(-5.0)
    w.scanner.park()  # the scanner panel's Park beam button
    assert w.point._park_lbl.text().startswith("parked at X = 5.000 %")

    w.point._dir_edit.setText(str(tmp_path))
    w.point._save_spc.setChecked(False)
    w.point._exposure_s.setValue(100.0)
    w.point.start()
    assert w.point.is_running and w.rates.is_connected and spc.is_open
    qtbot.waitUntil(lambda: len(spc.started) == 2, timeout=5000)
    assert not w.scanner._start_btn.isEnabled() and not w.scanner._preview_btn.isEnabled()
    assert not w.data._acquire_btn.isEnabled() and "point measurement" in w.data._acquire_btn.toolTip()
    assert "Point measurement running" in w.scanner._status.text()
    assert gvd.calls.count("start") == 0  # the measurement never started the scanner
    # Stop scan ends it with the data kept, and the scanner is left alone (still parked)
    w.scanner.stop_scan()
    qtbot.waitUntil(lambda: not w.point.is_running, timeout=15000)
    assert "stopped by the user" in w.point._status.text() and gvd.parked and "stop" not in gvd.calls
    assert w.scanner._start_btn.isEnabled() and w.data._acquire_btn.isEnabled()

    # the other way round: an image acquisition / a preview block Start
    w.data.running_changed.emit(True)
    assert not w.point._start_btn.isEnabled() and "data collection" in w.point._start_btn.toolTip()
    w.data.running_changed.emit(False)
    w.scanner.preview.running_changed.emit(True)
    assert not w.point._start_btn.isEnabled() and "preview" in w.point._start_btn.toolTip()
    w.scanner.preview.running_changed.emit(False)
    assert w.point._start_btn.isEnabled()

    # Disconnect in the rates panel stops a running point measurement before the session closes
    spc.started.clear()
    w.point.start()
    qtbot.waitUntil(lambda: len(spc.started) == 2, timeout=5000)
    w.rates.disconnect_spc()
    assert not w.point.is_running and not spc.is_open
    w.close()


def test_abort_right_after_start_does_not_leave_the_thread_running(qtbot, tmp_path, monkeypatch):
    """Abort (or Disconnect) issued before the worker thread had entered acquire(): the flag must
    survive, or the exposure runs on and Qt fail-fasts the process when the widget's running
    QThread is destroyed (seen as exit 0xC0000409 in the next test, 2026-10-14)."""
    from test_point_fifo import make_point_stream
    from test_point_widget import _OpenableFakePointSPC

    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(tmp_path / "panel_settings.json"))
    spc = _OpenableFakePointSPC(make_point_stream(200), n_modules=2, endless=True)
    spc.ini_file = "spcm_sim150.ini"
    gvd = FifoFakeGVD()
    w = BHControlPanel(napari_viewer=_StubViewer(), spc=spc, dcc=FakeDCC(), gvd=gvd)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.scanner.connect_gvd()
    w.scanner.park_center()
    for panel in (w.point, w.data):
        panel._dir_edit.setText(str(tmp_path))
    w.point._save_spc.setChecked(False)
    w.data._save_sdt.setChecked(False)
    w.point._exposure_s.setValue(100.0)
    w.data._exp_time.setChecked(True)
    w.data._exposure_s.setValue(100.0)
    for panel in (w.point, w.data):
        panel.start() if panel is w.point else panel.acquire()
        assert panel.is_running
        panel.shutdown(wait_ms=3000)  # at once: the worker may not have reached acquire() yet
        assert not panel.is_running
        assert panel._thread is None
    w.close()


def test_default_geometry_is_centered_on_the_second_monitor(qtbot, monkeypatch):
    from qtpy.QtCore import QRect
    from qtpy.QtWidgets import QApplication

    from pymmcore_bh_tcspc.widgets import _control

    class _Screen:
        def __init__(self, rect):
            self._rect = rect

        def availableGeometry(self):  # noqa: N802
            return self._rect

    primary = _Screen(QRect(0, 0, 1920, 1080))
    second = _Screen(QRect(1920, 0, 2560, 1440))
    app = QApplication.instance()
    monkeypatch.setattr(app, "primaryScreen", lambda: primary)

    monkeypatch.setattr(app, "screens", lambda: [primary])
    assert _control.secondary_screen() is None
    assert _control.default_floating_geometry() is None  # single monitor: Qt decides

    monkeypatch.setattr(app, "screens", lambda: [primary, second])
    assert _control.secondary_screen() is second
    geo = _control.default_floating_geometry((1750, 1180))
    assert (geo.width(), geo.height()) == (1750, 1180)
    assert geo.x() == 1920 + (2560 - 1750) // 2 and geo.y() == (1440 - 1180) // 2

    # larger than the monitor: clamped to its available area
    small = _Screen(QRect(1920, 0, 1280, 720))
    monkeypatch.setattr(app, "screens", lambda: [primary, small])
    geo = _control.default_floating_geometry((1750, 1180))
    assert (geo.x(), geo.y(), geo.width(), geo.height()) == (1920, 0, 1280, 720)


class _WindowViewer(_StubViewer):
    """A viewer stub that has a Qt main window, like napari's (``viewer.window._qt_window``)."""

    def __init__(self, main):
        super().__init__()
        self.window = SimpleNamespace(_qt_window=main)


def _fakes():
    stream = make_stream(16, 16, n_frames=1, photons_per_pixel=lambda y, x: 1)
    spc = _OpenableFakeFifoSPC(stream, n_modules=2)
    spc.ini_file = "spcm_sim150.ini"
    return {"spc": spc, "dcc": FakeDCC(), "gvd": FifoFakeGVD()}


def _main_window(qtbot, monkeypatch, tmp_path):
    from pymmcore_bh_tcspc.widgets import _control, _settings

    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(tmp_path / "panel_settings.json"))
    monkeypatch.setenv("PYMMCORE_BH_NO_SAVE_PROMPT", "1")
    monkeypatch.setattr(_control, "_OPEN_PANELS", {})
    _settings._REGISTRY.clear()
    main = QMainWindow()
    qtbot.addWidget(main)
    main.setStyleSheet("QWidget { background-color: #262930; color: #f0f1f2; }")
    main.show()
    return main


def test_control_panel_is_an_independent_window(qtbot, tmp_path, monkeypatch):
    """Own top-level window (Alt+Tab, taskbar): no parent, a plain Qt.Window, not a tool window."""
    from pymmcore_bh_tcspc.widgets import _control, _settings

    main = _main_window(qtbot, monkeypatch, tmp_path)
    viewer = _WindowViewer(main)
    panel = _control.open_control_panel(viewer, **_fakes())  # deleted by Qt when "napari" closes below
    assert panel.parent() is None and panel.isWindow() and panel.isVisible()
    assert panel.windowType() == Qt.WindowType.Window  # a Qt.Tool window is left out of Alt+Tab
    assert panel not in main.findChildren(QWidget)  # not owned by the napari window either
    assert panel.windowTitle() == _control.WINDOW_TITLE
    # one panel per viewer: asking again shows the same window
    assert _control.open_control_panel(viewer) is panel

    # napari's look: the main window's stylesheet is copied, and followed when the theme changes
    assert panel.styleSheet() == main.styleSheet() != ""
    main.setStyleSheet("QWidget { background-color: #ffffff; color: #000000; }")
    qtbot.waitUntil(lambda: panel.styleSheet() == main.styleSheet(), timeout=2000)

    # the close button while napari is open minimizes the window (it stays in the taskbar and
    # Alt+Tab) and leaves the hardware alone
    closed = []
    for sub in panel.panels:
        monkeypatch.setattr(sub, "closeEvent", lambda event, sub=sub: closed.append(sub))
    panel.close()
    assert panel.isMinimized() and panel.isVisible() and closed == []
    assert _control.open_control_panel(viewer) is panel and not panel.isMinimized()

    # napari closing (its close filter calls shutdown_panels) is the real close; Qt then deletes
    # the window instead of leaving it for the interpreter's shutdown
    main.close()
    assert set(closed) == set(panel.panels)
    qtbot.waitUntil(lambda: not _control._alive(panel), timeout=2000)
    assert panel not in _control._OPEN_PANELS.values()
    assert not _settings.shutting_down()


def test_launcher_opens_the_window_and_removes_its_dock(qtbot, tmp_path, monkeypatch):
    """napari docks the Plugins-menu widget; the launcher undoes that and shows the window."""
    from pymmcore_bh_tcspc.widgets import _control

    main = _main_window(qtbot, monkeypatch, tmp_path)
    viewer = _WindowViewer(main)
    panel = _control.open_control_panel(viewer, **_fakes())  # with fakes; the launcher reuses it
    panel.hide()

    launcher = _control.BHControlPanelLauncher(viewer)
    dock = QDockWidget("BH Control Panel (Becker & Hickl TCSPC)", main)
    dock.setWidget(launcher)  # what napari's add_dock_widget does
    main.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    assert launcher.panel is panel and panel.isVisible()

    qtbot.waitUntil(lambda: not main.findChildren(QDockWidget), timeout=2000)
    assert panel.parent() is None and panel.isVisible()
    main.close()


def test_acquire_and_preview_connect_the_spc_through_the_rates_panel(qtbot, tmp_path, monkeypatch):
    """No connect button in the data-collection panel: the scanner must be connected, and the SPC
    modules come up through the rates panel (rate display + DCC), never behind its back."""
    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(tmp_path / "panel_settings.json"))
    fakes = _fakes()
    spc, dcc = fakes["spc"], fakes["dcc"]
    w = BHControlPanel(napari_viewer=_StubViewer(), **fakes)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    assert w.data.spc_connector == w.ensure_spc_connected == w.scanner.preview.spc_connector
    assert w.data._acquire_btn.isEnabled() and not hasattr(w.data, "_connect_btn")

    # scanner not connected: nothing is opened, the status says what to do
    w.data.acquire()
    assert not w.data.is_running and "Connect the scanner first" in w.data._status.text()
    assert not spc.is_open and not w.rates.is_connected
    assert w.data._frame_lbl.text().startswith("-")

    # connecting the scanner updates the data-collection panel's frame display by itself
    w.scanner.connect_gvd()
    fx, _fy = fakes["gvd"].get_frame_size(0)
    assert w.data._frame_lbl.text().startswith(f"{fx} x {fx}")

    # Acquire connects the SPC modules the way the rates panel's Connect does
    w.data._dir_edit.setText(str(tmp_path))
    w.data._save_sdt.setChecked(False)
    w.data.acquire()
    assert w.rates.is_connected and spc.is_open and dcc.is_open
    assert w.rates._timer.isActive()  # the rate display keeps polling during the acquisition
    assert [p.module.label for p in w.rates.panels] == ["M1", "M2"]
    qtbot.waitUntil(lambda: not w.data.is_running, timeout=15000)
    assert "Done:" in w.data._status.text()
    w.close()


def test_disconnect_stops_the_running_measurement_first(qtbot, tmp_path, monkeypatch):
    """Instrument, 2026-10-13: Disconnect in the rates panel during a preview closed the SPC
    session under the running measurement; M2 stopped counting (SYNC too) until a power cycle.
    The session may only close after every measurement has been stopped."""
    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(tmp_path / "panel_settings.json"))
    fakes = _fakes()
    spc = fakes["spc"]
    events: list[str] = []
    orig_stop, orig_close = spc.stop_measurement, spc.close
    spc.stop_measurement = lambda mod: (events.append(f"stop {mod}"), orig_stop(mod))[1]
    spc.close = lambda: (events.append("close"), orig_close())[1]
    w = BHControlPanel(napari_viewer=_StubViewer(), **fakes)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.scanner.connect_gvd()
    w.data._dir_edit.setText(str(tmp_path))
    w.data._save_sdt.setChecked(False)
    w.data._exp_time.setChecked(True)
    w.data._exposure_s.setValue(100.0)  # long enough to still be running when we disconnect
    w.data.acquire()
    assert w.data.is_running and w.rates.is_connected
    qtbot.waitUntil(lambda: len(spc.started) == 2, timeout=5000)  # both modules measuring
    events.clear()

    w.rates.disconnect_spc()
    assert not w.data.is_running and not spc.is_open and not w.rates.is_connected
    # the acquisition was stopped (its stop calls come first), then the session closed
    assert events[-1] == "close" and any(e.startswith("stop") for e in events[:-1])
    w.close()


def test_preview_and_acquisition_exclude_each_other(qtbot, tmp_path, monkeypatch):
    """Instrument, 10-14: Preview started during an acquisition changed the modules' mode under
    the FIFO readout (-26 on both sides), and Stop scan during an acquisition left it waiting for
    frame markers until its timeout. Now the buttons lock each other out and Stop scan ends the
    acquisition after its current frame, data kept."""
    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(tmp_path / "panel_settings.json"))
    fakes = _fakes()
    spc = fakes["spc"]
    w = BHControlPanel(napari_viewer=_StubViewer(), **fakes)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.scanner.connect_gvd()
    assert w.scanner._start_btn.isEnabled() and w.scanner._preview_btn.isEnabled() and w.data._acquire_btn.isEnabled()

    w.data._dir_edit.setText(str(tmp_path))
    w.data._save_sdt.setChecked(False)
    w.data._exp_time.setChecked(True)
    w.data._exposure_s.setValue(100.0)
    w.data.acquire()
    qtbot.waitUntil(lambda: len(spc.started) == 2, timeout=5000)
    # while acquiring: no scan start, no preview, Snap refused with a message
    assert not w.scanner._start_btn.isEnabled() and not w.scanner._preview_btn.isEnabled()
    assert not w.scanner.preview._snap_btn.isEnabled()
    w.scanner.preview.start(n_frames=1)
    assert not w.scanner.preview.is_running and "acquisition is running" in w.scanner.preview._status.text()
    # Stop scan ends the acquisition gracefully: the data is kept and saved
    w.scanner.stop_scan()
    qtbot.waitUntil(lambda: not w.data.is_running, timeout=15000)
    assert "Done:" in w.data._status.text() and "stopped by the user" in w.data._status.text()
    assert w.data.last_image is not None and w.scanner._start_btn.isEnabled()

    # while previewing: Acquire is off (the FIFO fake cannot run a preview: drive the signal)
    w.scanner.preview.running_changed.emit(True)
    assert not w.data._acquire_btn.isEnabled() and "preview is running" in w.data._acquire_btn.toolTip()
    w.scanner.preview.running_changed.emit(False)
    assert w.data._acquire_btn.isEnabled()
    w.close()


def test_saved_position_on_a_missing_monitor_is_not_used(qtbot, tmp_path, monkeypatch):
    from qtpy.QtCore import QRect
    from qtpy.QtWidgets import QApplication

    from pymmcore_bh_tcspc.widgets import _control

    w = BHControlPanel(napari_viewer=_StubViewer(), **_fakes())  # type: ignore[arg-type]
    qtbot.addWidget(w)
    screen = QApplication.primaryScreen().availableGeometry()

    w._saved_geometry = QRect(screen.right() + 5000, screen.top() + 100, 800, 600)  # unplugged monitor
    w.place_window()
    assert _control._screen_area_for(w.geometry()) is not None

    # a position at the very top of a screen (saved from the old floating dock, which had no
    # native title bar) is lowered so the title bar can be reached
    w._saved_geometry = QRect(screen.left() + 40, screen.top(), 800, 600)
    w.place_window()
    assert w.geometry().top() > screen.top() and w.geometry().bottom() == screen.top() + 599


def test_control_panel_dimensions_roundtrip(qtbot, tmp_path, monkeypatch):
    import json

    from pymmcore_bh_tcspc.widgets import _settings

    p = tmp_path / "panel_settings.json"
    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(p))
    _settings._REGISTRY.clear()
    stream = make_stream(16, 16, n_frames=1, photons_per_pixel=lambda y, x: 1)

    def make():
        spc = _OpenableFakeFifoSPC(stream, n_modules=2)
        spc.ini_file = "spcm_sim150.ini"
        w = BHControlPanel(napari_viewer=_StubViewer(), spc=spc, dcc=FakeDCC(), gvd=FifoFakeGVD())  # type: ignore[arg-type]
        qtbot.addWidget(w)
        return w

    w = make()
    w.show()
    w.setGeometry(50, 60, 1500, 900)
    w._columns.setSizes([400, 500, 600])
    w._left.setSizes([300, 600])
    st = w.settings_state()
    assert st["geometry"] == [50, 60, 1500, 900]
    assert _settings.prompt_and_save(None, ask=lambda parent, n: True)
    assert json.loads(p.read_text())["control_panel"]["columns"] == w._columns.sizes()

    _settings._REGISTRY.clear()
    w2 = make()
    assert w2._saved_geometry is not None and w2._saved_geometry.width() == 1500
    assert w2.size().width() == 1500 and w2.size().height() == 900
    w2.show()  # splitter sizes are only realized once laid out
    qtbot.waitUntil(lambda: w2._columns.sizes() == w._columns.sizes(), timeout=2000)
    assert w2._left.sizes() == w._left.sizes()
