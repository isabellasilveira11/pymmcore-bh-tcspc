"""Open napari + napari-micromanager + BH Rates (simulation), poll for a moment,
save a screenshot and exit. Used as a smoke test for the control panel window.

    .venv\\Scripts\\python.exe scripts\\smoke_screenshot.py out.png
"""

from __future__ import annotations

import os
import sys
import tempfile
import time

# unattended: no "save panel settings?" dialog, and never touch the user's settings file
os.environ.setdefault("PYMMCORE_BH_NO_SAVE_PROMPT", "1")
os.environ.setdefault("PYMMCORE_BH_SETTINGS_FILE", os.path.join(tempfile.gettempdir(), "bh_smoke_settings.json"))

import napari
from qtpy.QtCore import QCoreApplication

from pymmcore_bh_tcspc.spc import SIMULATION_INI
from pymmcore_bh_tcspc.widgets import add_micromanager_dock, open_control_panel


def main(out: str) -> None:
    from pymmcore_bh_tcspc.gvd import SIMULATION_GVD_INI

    viewer = napari.Viewer(show=True)
    # at the top from the start (its own re-dock during the first show crashed with fresh settings)
    add_micromanager_dock(viewer)
    # the way the Plugins menu does it: napari docks the launcher, which opens the independent
    # control panel window and removes its own dock again
    _, launcher = viewer.window.add_plugin_dock_widget("pymmcore-bh-tcspc", "BH Control Panel")
    panel = launcher.panel
    for _ in range(20):
        QCoreApplication.processEvents()
        time.sleep(0.01)
    print("launcher dock removed:", not any("BH Control Panel" in name for name in viewer.window._wrapped_dock_widgets),
          "| same window on a second open:", open_control_panel(viewer) is panel)
    widget, scanner, fifo, live = panel.rates, panel.scanner, panel.data, panel.live

    widget._use_simulation_inis()
    widget.connect_spc()
    widget._outputs_btn.click()  # enable DCC outputs (simulated)

    scanner._ini_edit.setText(str(SIMULATION_GVD_INI))
    scanner.connect_gvd()
    scanner._offset_x.setValue(12.5)
    scanner._zoom.setValue(2.0)
    scanner._frame_size.setCurrentIndex(scanner._frame_size.findData(256))
    scanner.apply()  # (normally applied automatically after editing)

    # Preview (embedded in the scanner panel): one snap with 16 time bins, summed to intensity
    preview = scanner.preview
    preview._frame_size.setCurrentIndex(preview._frame_size.findData(128))  # preview-only size
    preview._bins.setCurrentIndex(2)
    preview._collect.setValue(0.3)
    preview.start(n_frames=1)

    t0 = time.monotonic()
    while time.monotonic() - t0 < 3.0 or preview.is_running:
        QCoreApplication.processEvents()
        time.sleep(0.02)
        if time.monotonic() - t0 > 15.0:
            break
    print("preview:", preview._status.text(), "| layers:", [ly.name for ly in viewer.layers],
          "| scanner frame after preview:", scanner._frame_size.currentData(), "->", scanner._gvd.get_frame_size(scanner.module_index))
    main = viewer.window._qt_window
    print("control panel: own window", panel.isWindow() and panel.parent() is None,
          "| window type", panel.windowType(), "| visible", panel.isVisible(),
          "| napari stylesheet", panel.styleSheet() == main.styleSheet() and len(panel.styleSheet()),
          "| geometry", panel.geometry().getRect(),
          "| napari window", main.geometry().getRect(), "| columns", panel._columns.sizes())

    if sys.platform == "win32":
        # what Windows itself uses to decide on Alt+Tab / taskbar: an unowned window that is
        # not a tool window (a floating dock has the napari window as owner and WS_EX_TOOLWINDOW)
        import ctypes

        user32 = ctypes.windll.user32
        user32.GetWindow.restype = ctypes.c_void_p
        user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        hwnd = int(panel.winId())
        print("win32: owner window", user32.GetWindow(hwnd, 4),  # GW_OWNER; None = unowned
              "| WS_EX_TOOLWINDOW", bool(user32.GetWindowLongW(hwnd, -20) & 0x80),  # GWL_EXSTYLE
              "| WS_EX_APPWINDOW", bool(user32.GetWindowLongW(hwnd, -20) & 0x40000))

    # TCSPC data collection: one frame at the scanner's frame size, saved to a temp folder
    # (no connect step: Acquire uses the connected scanner and the rates panel's SPC session)
    fifo._dir_edit.setText(tempfile.mkdtemp(prefix="bh_fifo_smoke_"))
    fifo._bins.setCurrentIndex(fifo._bins.findData(16))
    fifo._frames.setValue(1)
    fifo._save_npz.setChecked(True)
    fifo._save_spc.setChecked(True)  # raw events via SPC_read_fifo + SPC_add_data_to_stream
    fifo.acquire()
    t0 = time.monotonic()
    while fifo.is_running and time.monotonic() - t0 < 30.0:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    print("fifo:", fifo._status.text(), "| files:", [p.name for p in fifo.last_saved])
    print("live:", live._status.text(), "| curves:", live.curves)

    # Point measurement: park the beam (scanner panel), 5 s at the parked spot with live FCS,
    # .sdt (default) + .spc + .npz + the FCS .csv
    point = panel.point
    scanner.park_center()
    panel._tabs.setCurrentWidget(point)
    point._dir_edit.setText(tempfile.mkdtemp(prefix="bh_point_smoke_"))
    point._exposure_s.setValue(5.0)
    point._save_spc.setChecked(True)
    point._save_npz.setChecked(True)
    point._fcs.setChecked(True)
    point.start()
    t0 = time.monotonic()
    fcs_live_updates = 0
    while point.is_running and time.monotonic() - t0 < 40.0:
        QCoreApplication.processEvents()
        time.sleep(0.02)
        if live.fcs_curves and "FCS over" in live._status.text():
            fcs_live_updates += 1
    print("point:", point._status.text(), "| park:", point._park_lbl.text(), "| files:", [p.name for p in point.last_saved])
    print("live after point:", live._status.text(), "| curves:", live.curves, "| fcs curves:", live.fcs_curves,
          "| fcs seen live while measuring:", fcs_live_updates > 0)
    scanner.unpark()
    scanner.start_scan()
    t0 = time.monotonic()
    while time.monotonic() - t0 < 1.0:
        QCoreApplication.processEvents()
        time.sleep(0.02)

    print("status:", widget._status.text())
    for module_panel in widget.panels:
        print(module_panel.module.label, module_panel.value_texts())

    print("scanner:", scanner._status.text(), "|", scanner._state_lbl.text(), "|", scanner._info_labels["size"].text())
    QCoreApplication.processEvents()
    panel.grab().save(out)  # the control panel window (napari's own window is separate)
    # napari's window too: detector layers (colormaps, layer-controls histogram) live there
    print("layers:", [(ly.name, ly.colormap.name, ly.histogram.enabled) for ly in viewer.layers])
    main.grab().save(out[:-4] + "_napari" + out[-4:] if out.lower().endswith(".png") else out + "_napari.png")
    scanner.disconnect_gvd()
    widget.disconnect_spc()
    viewer.close()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "smoke.png")
