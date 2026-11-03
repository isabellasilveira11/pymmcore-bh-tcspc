"""One window with every BH panel, laid out in columns.

::

    +-----------------------+-------------------------+------------------------+
    | BH Rates              | BH Scanner              | BH Live                |
    | (count rates, DCC)    |   scan settings         |   intensity trace      |
    +-----------------------+   start / stop / preview|                        |
    | [Image measurement |  |   preview settings      |   arrival-time         |
    |  Point measurement]   |   park beam             |   histogram            |
    | Output (shared box:   |                         |                        |
    |  folder, base, files) |                         |                        |
    +-----------------------+-------------------------+------------------------+

The panel is an **independent top-level window**, not a napari dock widget:
it has its own taskbar entry, appears in Alt+Tab next to the napari window,
can be minimized / maximized and may sit behind or in front of napari. (A
floating dock widget is a tool window owned by the napari main window:
Windows leaves those out of Alt+Tab and keeps them in front of their owner.)

napari can only create plugin widgets as docks, so the Plugins menu entry
points at :class:`BHControlPanelLauncher`, a placeholder that removes its
own dock again and shows the window through :func:`open_control_panel`
(one window per viewer; a second request shows the existing one).

When the PC has more than one monitor the window opens centered on the first
non-primary one (napari stays on the primary); the columns are splitters and
can be resized. Window position / size and the splitter sizes are saved with
the other panel settings, and a saved position takes precedence over the
monitor default. The window copies napari's stylesheet (theme) and follows
theme changes.

Closing: while napari is open the window's close button only *minimizes* it
(the hardware stays connected and a running acquisition continues); the
taskbar, Alt+Tab or the Plugins menu entry bring it back. Closing napari
closes it for real, which stops the workers and disconnects the hardware.

The five sub-panels are the same widgets that are also available
individually from the Plugins menu, so their settings are remembered in the
same way. The image and point measurement panels share the lower-left slot
as tabs: both use the SPC modules, and only one of them, the preview or a
scan may run at a time. Below the tabs sits one shared "Output" box (folder,
base name, which files to save) that both measurements use, so it reads the
same whichever tab is in front.
"""

from __future__ import annotations

from qtpy.QtCore import QEvent, QRect, Qt, QTimer
from qtpy.QtWidgets import (
    QApplication,
    QDockWidget,
    QHBoxLayout,
    QSizePolicy,
    QSplitter,
    QStyle,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import _settings
from ._fifo import BHFifoWidget
from ._live import BHLivePanel
from ._output import OutputSettings
from ._point import BHPointWidget
from ._rates import BHRatesWidget
from ._scanner import BHScannerWidget

__all__ = [
    "BHControlPanel",
    "BHControlPanelLauncher",
    "default_floating_geometry",
    "open_control_panel",
    "secondary_screen",
]

DEFAULT_SIZE = (1750, 1180)
COLUMN_WIDTHS = (560, 535, 645)
LEFT_ROWS = (420, 720)
WINDOW_TITLE = "Becker & Hickl TCSPC"

# one control panel per napari viewer, keyed by the id of the viewer's Qt main window (of the
# viewer object when it has no window). Holds the only strong reference to the parentless
# window, and lets a second "open" show the existing panel instead of creating a twin on the
# same hardware sessions.
_OPEN_PANELS: dict[int, "BHControlPanel"] = {}


def secondary_screen():
    """The first screen that is not the primary one, or ``None`` on a single-monitor PC."""
    app = QApplication.instance()
    if app is None:
        return None
    primary = app.primaryScreen()
    for screen in app.screens():
        if screen is not primary:
            return screen
    return None


def default_floating_geometry(size: tuple[int, int] = DEFAULT_SIZE) -> QRect | None:
    """Where the window goes when nothing was saved: centered on the second monitor.

    Returns ``None`` when there is no second monitor (Qt then places the
    window on the primary one).  The size is clamped to the monitor's
    available area.
    """
    screen = secondary_screen()
    if screen is None:
        return None
    avail = screen.availableGeometry()
    w = min(size[0], avail.width())
    h = min(size[1], avail.height())
    return QRect(avail.x() + (avail.width() - w) // 2, avail.y() + (avail.height() - h) // 2, w, h)


def _screen_area_for(rect: QRect) -> QRect | None:
    """Available area of the screen that shows most of ``rect``; ``None`` if no screen shows it."""
    app = QApplication.instance()
    if app is None:
        return None
    best, best_area = None, 0
    for screen in app.screens():
        avail = screen.availableGeometry()
        overlap = avail.intersected(rect)
        area = max(overlap.width(), 0) * max(overlap.height(), 0)
        if area > best_area:
            best, best_area = avail, area
    return best


def _keep_title_bar_on_screen(rect: QRect, avail: QRect) -> QRect:
    """``rect`` is the client area: lower its top edge so the native title bar stays visible."""
    title = QApplication.style().pixelMetric(QStyle.PixelMetric.PM_TitleBarHeight)
    out = QRect(rect)
    if out.top() < avail.top() + title:
        out.setTop(avail.top() + title)  # keeps the bottom edge: the window gets shorter
    return out


def _unwrap(obj):
    """napari hands plugins a PublicOnlyProxy; return the real object."""
    return getattr(obj, "__wrapped__", obj)


def _napari_main_window(viewer):
    """The viewer's Qt main window, or ``None`` (no viewer, or a stub in tests)."""
    try:
        main = _unwrap(_unwrap(viewer).window._qt_window)
    except Exception:
        return None
    return main if isinstance(main, QWidget) else None


def _panel_key(viewer) -> int:
    main = _napari_main_window(viewer)
    return id(main) if main is not None else id(_unwrap(viewer))


def _hand_over_to_qt(widget: QWidget) -> None:
    """Make Qt (C++), not the Python wrapper, the owner of a parentless ``widget``."""
    try:
        from qtpy import sip

        sip.transferto(widget, None)
    except Exception:  # a binding without sip: ownership stays as it is
        pass


def _alive(widget: QWidget | None) -> bool:
    if widget is None:
        return False
    try:
        widget.isVisible()  # raises RuntimeError once the C++ object is gone
    except RuntimeError:
        return False
    return True


def open_control_panel(napari_viewer=None, **kwargs) -> "BHControlPanel":
    """Show the BH control panel of ``napari_viewer`` as its own window (created once).

    ``kwargs`` (``spc``, ``dcc``, ``gvd``) go to :class:`BHControlPanel` when
    the panel is created. A later call shows and raises the existing window.
    """
    key = _panel_key(napari_viewer)
    panel = _OPEN_PANELS.get(key)
    if not _alive(panel):
        panel = BHControlPanel(napari_viewer, **kwargs)
        _OPEN_PANELS[key] = panel
        panel.place_window()
    panel.show_window()
    return panel


class BHControlPanel(QWidget):
    """All BH panels (rates, scanner + preview, data collection, live plots) in one window."""

    SETTINGS_KEY = "control_panel"

    def __init__(self, napari_viewer=None, parent: QWidget | None = None, spc=None, dcc=None, gvd=None):
        super().__init__(parent)
        self._viewer = napari_viewer
        self._saved_geometry: QRect | None = None
        self.rates = BHRatesWidget(napari_viewer, spc=spc, dcc=dcc)
        self.scanner = BHScannerWidget(napari_viewer, gvd=gvd, spc=spc, dock_far_right=False)
        self.data = BHFifoWidget(napari_viewer, spc=spc, gvd=gvd)
        self.point = BHPointWidget(napari_viewer, spc=spc, gvd=gvd)
        self.live = BHLivePanel(napari_viewer)
        # Acquire, Start (point) and Preview connect the SPC modules on demand, through the rates
        # panel, so the rate display and the DCC (detector power) are connected with them
        self.data.spc_connector = self.ensure_spc_connected
        self.point.spc_connector = self.ensure_spc_connected
        self.scanner.preview.spc_connector = self.ensure_spc_connected
        # the data-collection panel shows the scanner's frame, the point panel the park state:
        # follow the scanner panel
        self.scanner.scan_changed.connect(self._refresh_data_frame)
        self.scanner.scan_changed.connect(self._refresh_park)
        self.scanner.park_changed.connect(self._refresh_park)
        # Disconnect in the rates panel: stop the preview / acquisition before the SPC session
        # closes (closing it under a running measurement left M2 dead until a power cycle)
        self.rates.disconnecting.connect(self.stop_measurements)
        # preview, image acquisition and point measurement never run on top of each other
        # (instrument, 10-14: the preview switched the modules' mode under a running FIFO
        # readout, SPC_read_* -26 on both sides)
        self.data.running_changed.connect(self.scanner.set_acquisition_running)
        self.data.running_changed.connect(
            lambda running: self.point.set_blocked("A data collection is running (Abort or Stop scan ends it)" if running else None)
        )
        self.point.running_changed.connect(
            lambda running: self.scanner.set_acquisition_running(
                running, "Point measurement running (its Stop button or Stop scan ends it, data kept)."
            )
        )
        self.point.running_changed.connect(
            lambda running: self.data.set_blocked("A point measurement is running (its Stop button ends it)" if running else None)
        )
        self.scanner.preview.running_changed.connect(
            lambda running: self.data.set_blocked("A preview is running (Stop scan ends it)" if running else None)
        )
        self.scanner.preview.running_changed.connect(
            lambda running: self.point.set_blocked("A preview is running (Stop scan ends it)" if running else None)
        )
        # Stop scan during an acquisition: finish it gracefully (the one that runs reacts)
        self.scanner.acquisition_stop_requested.connect(self.data.finish_early)
        self.scanner.acquisition_stop_requested.connect(self.point.finish_early)

        # one Output box for both measurements: seeded from the image panel's (possibly restored)
        # private values, then from its own saved state ("output"), then handed to both panels
        self.output = OutputSettings()
        self.output.apply_settings_state(self.data.output.settings_state())
        _settings.init_panel(self.output, napari_viewer)
        self.data.set_output(self.output)
        self.point.set_output(self.output)
        self.data.running_changed.connect(self.output.set_running)
        self.point.running_changed.connect(self.output.set_running)

        self._tabs = QTabWidget()
        self._tabs.addTab(self.data, "Image measurement")
        self._tabs.addTab(self.point, "Point measurement")
        lower = QWidget()
        lower_layout = QVBoxLayout(lower)
        lower_layout.setContentsMargins(0, 0, 0, 0)
        lower_layout.addWidget(self._tabs, 1)
        lower_layout.addWidget(self.output)
        self._left = QSplitter(Qt.Orientation.Vertical)
        self._left.addWidget(self.rates)
        self._left.addWidget(lower)
        self._left.setSizes(list(LEFT_ROWS))

        self._columns = QSplitter(Qt.Orientation.Horizontal)
        self._columns.addWidget(self._left)
        self._columns.addWidget(self.scanner)
        self._columns.addWidget(self.live)
        self._columns.setSizes(list(COLUMN_WIDTHS))
        for i in range(3):
            self._columns.setCollapsible(i, False)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addWidget(self._columns)
        # napari appends a stretch to a plugin widget's layout unless the widget (or a child)
        # has an expanding vertical policy; in this horizontal layout that stretch would sit
        # at the right and swallow the extra width (only matters if someone docks the panel)
        self._columns.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setWindowTitle(WINDOW_TITLE)
        self.resize(*DEFAULT_SIZE)
        _settings.init_panel(self, napari_viewer)  # restores saved geometry / splitter sizes
        self._follow_napari_style()

    @property
    def panels(self) -> tuple[QWidget, ...]:
        return (self.rates, self.scanner, self.data, self.point, self.live)

    def ensure_spc_connected(self) -> None:
        """Press the rates panel's Connect if it is not connected yet (its status line reports problems)."""
        if not self.rates.is_connected:
            self.rates.connect_spc()

    def stop_measurements(self) -> None:
        """Stop a running preview / acquisition / point measurement and wait for their threads."""
        self.scanner.preview.shutdown()
        self.data.shutdown()
        self.point.shutdown()

    def _refresh_data_frame(self) -> None:
        try:
            self.data.refresh_frame()
        except Exception:  # a display refresh must never break the scanner panel
            pass

    def _refresh_park(self) -> None:
        try:
            self.point.refresh_park()
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # persisted dimensions
    # ------------------------------------------------------------------ #
    def settings_state(self) -> dict:
        state = {"columns": self._columns.sizes(), "left_rows": self._left.sizes(), "left_tab": self._tabs.currentIndex()}
        if self.isWindow():
            if self.isMaximized() or self.isMinimized():
                g = self.normalGeometry()  # the size to come back to, not the maximized one
            else:
                g = self.geometry()
            state["geometry"] = [g.x(), g.y(), g.width(), g.height()]
        elif self._saved_geometry is not None:  # embedded in something else: keep what was saved
            g = self._saved_geometry
            state["geometry"] = [g.x(), g.y(), g.width(), g.height()]
        return state

    def apply_settings_state(self, state: dict) -> None:
        geo = state.get("geometry")
        if isinstance(geo, (list, tuple)) and len(geo) == 4 and all(isinstance(v, (int, float)) for v in geo):
            self._saved_geometry = QRect(*(int(v) for v in geo))
            self.resize(self._saved_geometry.width(), self._saved_geometry.height())
        cols = state.get("columns")
        if isinstance(cols, (list, tuple)) and len(cols) == 3:
            self._columns.setSizes([int(v) for v in cols])
        rows = state.get("left_rows")
        if isinstance(rows, (list, tuple)) and len(rows) == 2:
            self._left.setSizes([int(v) for v in rows])
        tab = state.get("left_tab")
        if isinstance(tab, int) and 0 <= tab < self._tabs.count():
            self._tabs.setCurrentIndex(tab)

    # ------------------------------------------------------------------ #
    # independent window
    # ------------------------------------------------------------------ #
    def place_window(self) -> None:
        """Make this a top-level window and position it.

        Saved geometry if a screen still shows it (the second monitor may be
        gone), else centered on the second monitor, else the default size
        wherever Qt puts it.
        """
        self.setParent(None)
        self.setWindowFlags(Qt.WindowType.Window)  # taskbar entry, Alt+Tab, minimize / maximize
        self.setWindowTitle(WINDOW_TITLE)
        # Lifetime as for napari's own main window: Qt deletes the window once a close has been
        # accepted, and the Python wrapper does not own it. As a dock the panel died with the
        # napari window; as a parentless window owned by its wrapper it lived until the
        # interpreter shut down (its signal connections keep the wrapper alive), where PyQt
        # destroys what is left in no particular order: with curves in the live plots about one
        # exit in 15 crashed inside sip (access violation, no Python frame; 2026-10-02).
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        _hand_over_to_qt(self)
        geo = self._saved_geometry
        avail = _screen_area_for(geo) if geo is not None else None
        if avail is None:
            geo = default_floating_geometry()
            avail = _screen_area_for(geo) if geo is not None else None
        if geo is not None and avail is not None:
            self.setGeometry(_keep_title_bar_on_screen(geo, avail))
        else:
            self.resize(*DEFAULT_SIZE)

    def show_window(self) -> None:
        """Show, un-minimize and bring the window to the front."""
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    # ------------------------------------------------------------------ #
    # napari look (theme stylesheet, window icon)
    # ------------------------------------------------------------------ #
    def _follow_napari_style(self) -> None:
        main = _napari_main_window(self._viewer)
        if main is None:
            return
        self.setWindowIcon(main.windowIcon())
        self._copy_napari_stylesheet()
        # napari restyles its main window on every theme / font-size change; a top-level
        # window does not inherit that, so watch for the StyleChange and copy the sheet
        main.installEventFilter(self)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.StyleChange and obj is _napari_main_window(self._viewer):
            QTimer.singleShot(0, self._copy_napari_stylesheet)
        return False

    def _copy_napari_stylesheet(self) -> None:
        main = _napari_main_window(self._viewer)
        try:
            if main is not None and self.styleSheet() != main.styleSheet():
                self.setStyleSheet(main.styleSheet())
        except RuntimeError:  # this panel or the main window is already deleted
            pass

    # ------------------------------------------------------------------ #
    # closing
    # ------------------------------------------------------------------ #
    def _napari_is_open(self) -> bool:
        main = _napari_main_window(self._viewer)
        try:
            return main is not None and main.isVisible()
        except RuntimeError:
            return False

    def closeEvent(self, event) -> None:  # noqa: N802
        if self.isWindow() and self._napari_is_open() and not _settings.shutting_down():
            # the window's close button while napari runs: minimize only (owner's choice). The
            # hardware stays connected, an acquisition keeps running, and the window stays in the
            # taskbar / Alt+Tab so powered detectors are never out of sight.
            event.ignore()
            self.showMinimized()
            return
        # real close (napari is closing, or stand-alone use): the sub-panels stop their
        # workers / disconnect the hardware in their own closeEvent
        for w in self.panels:
            w.closeEvent(event)
        main = _napari_main_window(self._viewer)
        if main is not None:
            try:
                main.removeEventFilter(self)  # no calls into this panel while napari tears down
            except RuntimeError:
                pass
        for key, panel in list(_OPEN_PANELS.items()):
            if panel is self:
                del _OPEN_PANELS[key]
        super().closeEvent(event)


class BHControlPanelLauncher(QWidget):
    """What napari docks for "BH Control Panel": opens the independent window, removes the dock.

    napari wraps every plugin widget in a dock widget. This placeholder is
    what gets wrapped; it opens (or re-shows) the viewer's control panel
    window and takes its own dock out of the napari window again on the next
    event-loop pass. ``panel`` is the :class:`BHControlPanel`.
    """

    def __init__(self, napari_viewer=None, parent: QWidget | None = None):
        super().__init__(parent)
        self._viewer = napari_viewer
        self.panel = open_control_panel(napari_viewer)
        QTimer.singleShot(0, self._remove_own_dock)  # after napari has docked this placeholder

    def _find_dock(self) -> QDockWidget | None:
        p = self.parent()
        while p is not None and not isinstance(p, QDockWidget):
            p = p.parent()
        return p

    def _remove_own_dock(self) -> None:
        dock = self._find_dock()
        if dock is not None:
            try:
                # un-parents this placeholder, forgets the dock by name and deletes it
                _unwrap(self._viewer).window.remove_dock_widget(dock)
            except Exception:  # not napari's window object: plain Qt
                main = dock.parent()
                if main is not None and hasattr(main, "removeDockWidget"):
                    main.removeDockWidget(dock)
                self.setParent(None)
                dock.deleteLater()
        self.hide()
        self.deleteLater()
        if _alive(self.panel):
            self.panel.show_window()  # removing the dock gave the focus back to napari
