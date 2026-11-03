"""Dock widget controlling the Becker & Hickl GVD-120 scanner.

Scan area (offset X/Y from center, zoom, frame size), scan timing, scan
start/stop with live state, and beam parking. Parameters are sent to the
hardware with **Apply**, which also loads the scan curve and shows the
resulting pixel / line / frame times computed by the DLL.
"""

from __future__ import annotations

import logging

from pathlib import Path
from typing import Protocol, Sequence

import math

from qtpy.QtCore import Qt, QTimer, Signal
from qtpy.QtWidgets import (
    QComboBox,
    QDockWidget,
    QMainWindow,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ._common import StatusLabel, confirm, wrap_in_scroll_area
from ._preview import PreviewPanel
from ._settings import init_panel, panel_log
from ..gvd import pixel_to_park_offset  # noqa: I001 (kept apart from the block below)
from ..gvd import (
    DEFAULT_GVD_INI,
    FRAME_SIZES,
    GVD,
    SIMULATION_GVD_INI,
    GVDModule,
    GVDParam,
    ScanInfo,
    ScanState,
)

_STATE_POLL_MS = 500


class ScannerSource(Protocol):
    """What the widget needs from a GVD backend (real GVD or a fake in tests)."""

    ini_file: Path
    is_open: bool
    active_modules: Sequence[GVDModule]
    is_simulation: bool

    def open(self) -> Sequence[GVDModule]: ...
    def close(self) -> None: ...
    def get_parameter(self, mod: int, par: GVDParam | int) -> float: ...
    def set_parameter(self, mod: int, par: GVDParam | int, value: float) -> float: ...
    def get_frame_size(self, mod: int) -> tuple[int, int]: ...
    def set_frame_size(self, mod: int, x: int, y: int | None = None) -> tuple[int, int]: ...
    def prepare_scan_curve(self, mod: int) -> ScanInfo: ...
    def scan_info(self, mod: int) -> ScanInfo: ...
    def start_scan(self, mod: int) -> None: ...
    def stop_scan(self, mod: int) -> None: ...
    def state(self, mod: int, clear_flags: bool = False) -> ScanState: ...
    def park_beam(self, mod: int, x: float, y: float) -> tuple[float, float]: ...
    def park_center(self, mod: int) -> None: ...
    def unpark(self, mod: int) -> None: ...


ZOOM_PRESETS = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0)
_ZOOM_SLIDER_STEPS_PER_OCTAVE = 100  # slider resolution: 0.01 in log2(zoom)


class _ClickLabel(QLabel):
    """A label that emits ``clicked`` with its preset value."""

    clicked = Signal(float)

    def __init__(self, value: float, parent: QWidget | None = None):
        super().__init__(f"{value:g}x", parent)
        self.value = value
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f"Set zoom to {value:g}x now")
        self.setStyleSheet("color: #8ab4f8;")

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.value)
        super().mousePressEvent(event)


class ZoomControl(QWidget):
    """Narrow spin box + log2-spaced slider with clickable presets.

    ``valueChanged(float)`` fires on every change (typing, arrows, dragging);
    ``editingFinished()`` fires when the spin box is confirmed or the slider
    released; ``presetClicked(float)`` when a preset label is clicked.
    """

    valueChanged = Signal(float)  # noqa: N815 (Qt naming)
    editingFinished = Signal()  # noqa: N815
    presetClicked = Signal(float)  # noqa: N815

    def __init__(self, parent: QWidget | None = None, presets=ZOOM_PRESETS, maximum: float = 1024.0):
        super().__init__(parent)
        self._presets = tuple(presets)
        self._syncing = False
        lo, hi = self._presets[0], self._presets[-1]
        self._slider_min_log2 = math.log2(lo)
        self._slider_max_log2 = math.log2(hi)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)

        self.spin = QDoubleSpinBox()
        self.spin.setRange(1.0, maximum)
        self.spin.setDecimals(2)
        self.spin.setSingleStep(0.5)
        self.spin.setSuffix("x")
        self.spin.setFixedWidth(70)
        self.spin.setToolTip("Zoom factor (type any value; Enter or Tab applies)")
        self.spin.valueChanged.connect(self._on_spin_changed)
        self.spin.editingFinished.connect(self.editingFinished)
        row.addWidget(self.spin, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        n = int(round((self._slider_max_log2 - self._slider_min_log2) * _ZOOM_SLIDER_STEPS_PER_OCTAVE))
        self.slider.setRange(0, n)
        self.slider.setToolTip(f"Zoom {lo:g}x .. {hi:g}x, log2 spacing (drag: any value, release applies)")
        self.slider.valueChanged.connect(self._on_slider_changed)
        self.slider.sliderReleased.connect(self.editingFinished)
        col.addWidget(self.slider)

        labels = QGridLayout()
        labels.setContentsMargins(0, 0, 0, 0)
        labels.setSpacing(0)
        self._labels: list[_ClickLabel] = []
        for i, v in enumerate(self._presets):
            lbl = _ClickLabel(v)
            lbl.clicked.connect(self._on_preset)
            if i == 0:
                lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            elif i == len(self._presets) - 1:
                lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
            labels.addWidget(lbl, 0, i)
            labels.setColumnStretch(i, 1)
            self._labels.append(lbl)
        col.addLayout(labels)
        row.addLayout(col, 1)

    # ------------------------------------------------------------------ #
    def value(self) -> float:
        return self.spin.value()

    def setValue(self, value: float) -> None:  # noqa: N802
        self.spin.setValue(float(value))

    def _slider_pos(self, zoom: float) -> int:
        z = min(max(zoom, 2**self._slider_min_log2), 2**self._slider_max_log2)
        return int(round((math.log2(z) - self._slider_min_log2) * _ZOOM_SLIDER_STEPS_PER_OCTAVE))

    def _on_spin_changed(self, v: float) -> None:
        if not self._syncing:
            self._syncing = True
            try:
                self.slider.setValue(self._slider_pos(v))
            finally:
                self._syncing = False
        self.valueChanged.emit(v)

    def _on_slider_changed(self, pos: int) -> None:
        if self._syncing:
            return
        z = 2 ** (self._slider_min_log2 + pos / _ZOOM_SLIDER_STEPS_PER_OCTAVE)
        self._syncing = True
        try:
            self.spin.setValue(round(z, 2))
        finally:
            self._syncing = False
        self.valueChanged.emit(self.spin.value())

    def _on_preset(self, v: float) -> None:
        self.spin.setValue(v)
        self.presetClicked.emit(v)

    def setEnabled(self, enabled: bool) -> None:  # noqa: N802
        super().setEnabled(enabled)
        for lbl in self._labels:
            lbl.setStyleSheet("color: #8ab4f8;" if enabled else "color: gray;")


def _fmt_time(seconds: float) -> str:
    if seconds <= 0:
        return "-"
    if seconds < 1e-6:
        return f"{seconds * 1e9:.1f} ns"
    if seconds < 1e-3:
        return f"{seconds * 1e6:.2f} us"
    if seconds < 1.0:
        return f"{seconds * 1e3:.3f} ms"
    return f"{seconds:.3f} s"


class BHScannerWidget(QWidget):
    """Scanner (GVD-120) control panel."""

    # the scanner was connected / disconnected or its frame geometry or timing changed; panels
    # that display the scanner frame (TCSPC data collection) refresh on it
    scan_changed = Signal()
    # the beam was parked / unparked from this panel (the point-measurement panel shows the state)
    park_changed = Signal()
    # Stop scan pressed while a FIFO acquisition owns the scanner: the control panel asks the
    # acquisition to finish its current frame (data kept) instead of pulling the scanner away
    acquisition_stop_requested = Signal()

    def __init__(
        self,
        napari_viewer=None,  # injected by napari; used by the preview section for layers
        parent: QWidget | None = None,
        gvd: ScannerSource | None = None,
        spc=None,  # SPC session for the preview section (default: shared instance)
        dock_far_right: bool = True,  # full-height column at the far right of the napari window
    ):
        super().__init__(parent)
        self._viewer = napari_viewer
        self._spc = spc
        self._dock_far_right = dock_far_right
        self._gvd: ScannerSource = gvd if gvd is not None else GVD.instance()
        self._modules: list[GVDModule] = []
        self._mod: int = -1  # active module index
        self._reading_back = False  # suppress auto-apply while controls are being filled
        self.ask_disconnect = None  # tests: callable returning the answer of the Disconnect question
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll_state)
        self._pending = False  # a numeric field was edited but not yet confirmed
        self._restore_hw: dict | None = None  # saved scan settings to send on first connect
        self._build_ui()
        self._wire_auto_apply()
        self._set_connected(False)
        init_panel(self, napari_viewer)
        if napari_viewer is not None and dock_far_right:
            QTimer.singleShot(0, self._dock_far_right_column)  # after napari has docked the panel

    def _dock_far_right_column(self) -> None:
        """Re-dock the hosting QDockWidget as its own full-height column at the far right.

        napari stacks plugin docks vertically in the right dock area. Qt can
        hold several columns in one area once dock nesting is enabled; adding
        the dock again with a horizontal orientation puts it beside the
        existing column, spanning the whole height of the area.
        """
        dock = self.parent()
        while dock is not None and not isinstance(dock, QDockWidget):
            dock = dock.parent()
        main = dock.parent() if dock is not None else None
        while main is not None and not isinstance(main, QMainWindow):
            main = main.parent()
        if dock is None or main is None:
            return
        main.setDockNestingEnabled(True)
        main.removeDockWidget(dock)
        main.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock, Qt.Orientation.Horizontal)
        dock.setFloating(False)
        dock.show()
        main.resizeDocks([dock], [max(dock.sizeHint().width(), 460)], Qt.Orientation.Horizontal)

    # ------------------------------------------------------------------ #
    # persisted settings
    # ------------------------------------------------------------------ #
    SETTINGS_KEY = "scanner"
    _HW_KEYS = ("offset_x", "offset_y", "zoom", "frame_size", "scan_type", "scan_rate", "line_time",
                "limit_scan", "frame_count")

    def settings_state(self) -> dict:
        return {
            "ini_file": self._ini_edit.text(),
            "offset_x": self._offset_x.value(),
            "offset_y": self._offset_y.value(),
            "zoom": self._zoom.value(),
            "frame_size": int(self._frame_size.currentData()),
            "scan_type": int(self._scan_type.currentData()),
            "scan_rate": int(self._scan_rate.currentData()),
            "line_time": self._line_time.value(),
            "limit_scan": int(self._limit_scan.currentData()),
            "frame_count": self._frame_counter.value(),
            "park_x": self._park_x.value(),
            "park_y": self._park_y.value(),
        }

    def apply_settings_state(self, state: dict) -> None:
        """Restore the controls; the scan settings are sent to the scanner on the next connect."""
        self._reading_back = True
        try:
            if "ini_file" in state:
                self._ini_edit.setText(str(state["ini_file"]))
            self._set_controls(state)
            if "park_x" in state:
                self._park_x.setValue(float(state["park_x"]))
            if "park_y" in state:
                self._park_y.setValue(float(state["park_y"]))
        finally:
            self._reading_back = False
        self._restore_hw = {k: state[k] for k in self._HW_KEYS if k in state} or None

    def _set_controls(self, state: dict) -> None:
        if "offset_x" in state:
            self._offset_x.setValue(float(state["offset_x"]))
        if "offset_y" in state:
            self._offset_y.setValue(float(state["offset_y"]))
        if "zoom" in state:
            self._zoom.setValue(float(state["zoom"]))
        if "frame_size" in state and self._frame_size.findData(int(state["frame_size"])) >= 0:
            self._frame_size.setCurrentIndex(self._frame_size.findData(int(state["frame_size"])))
        if "scan_type" in state:
            self._scan_type.setCurrentIndex(max(0, self._scan_type.findData(int(state["scan_type"]))))
        if "scan_rate" in state:
            self._scan_rate.setCurrentIndex(max(0, self._scan_rate.findData(int(state["scan_rate"]))))
        if "line_time" in state:
            self._line_time.setValue(float(state["line_time"]))
        if "limit_scan" in state:
            self._limit_scan.setCurrentIndex(max(0, self._limit_scan.findData(int(state["limit_scan"]))))
        if "frame_count" in state:
            self._frame_counter.setValue(int(state["frame_count"]))

    # ------------------------------------------------------------------ #
    # UI
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(6, 6, 6, 6)

        # --- ini + connect
        ini_row = QHBoxLayout()
        ini_row.addWidget(QLabel("gvd120.ini:"))
        self._ini_edit = QLineEdit(str(self._gvd.ini_file))
        ini_row.addWidget(self._ini_edit, 1)
        browse = QToolButton()
        browse.setText("...")
        browse.clicked.connect(self._browse_ini)
        ini_row.addWidget(browse)
        sim = QToolButton()
        sim.setText("sim")
        sim.setToolTip(f"Use simulation ini: {SIMULATION_GVD_INI}")
        sim.clicked.connect(lambda: self._ini_edit.setText(str(SIMULATION_GVD_INI)))
        ini_row.addWidget(sim)
        hw = QToolButton()
        hw.setText("hw")
        hw.setToolTip(f"Use hardware ini: {DEFAULT_GVD_INI}")
        hw.clicked.connect(lambda: self._ini_edit.setText(str(DEFAULT_GVD_INI)))
        ini_row.addWidget(hw)
        layout.addLayout(ini_row)

        ctrl = QHBoxLayout()
        self._connect_btn = QPushButton("Connect")
        self._connect_btn.setCheckable(True)
        self._connect_btn.toggled.connect(self._on_connect_toggled)
        ctrl.addWidget(self._connect_btn)
        ctrl.addWidget(QLabel("Module:"))
        self._module_combo = QComboBox()
        self._module_combo.currentIndexChanged.connect(self._on_module_changed)
        ctrl.addWidget(self._module_combo, 1)
        layout.addLayout(ctrl)

        # --- scan settings: two label/field pairs per row (compact: no scrolling needed)
        area = QGroupBox("Scan settings")
        sgrid = QGridLayout(area)
        sgrid.setColumnStretch(1, 1)
        sgrid.setColumnStretch(3, 1)
        self._offset_x = QDoubleSpinBox()
        self._offset_x.setRange(-100.0, 100.0)
        self._offset_x.setDecimals(2)
        self._offset_x.setSingleStep(1.0)
        self._offset_x.setSuffix(" %")
        self._offset_x.setToolTip("Offset of the center of the scanned area from the center of the full scan range (X)")
        self._offset_y = QDoubleSpinBox()
        self._offset_y.setRange(-100.0, 100.0)
        self._offset_y.setDecimals(2)
        self._offset_y.setSingleStep(1.0)
        self._offset_y.setSuffix(" %")
        self._offset_y.setToolTip("Offset of the center of the scanned area from the center of the full scan range (Y)")
        sgrid.addWidget(QLabel("Offset X"), 0, 0)
        sgrid.addWidget(self._offset_x, 0, 1)
        sgrid.addWidget(QLabel("Offset Y"), 0, 2)
        sgrid.addWidget(self._offset_y, 0, 3)
        self._zoom = ZoomControl()
        self._zoom.setToolTip(
            "Zoom factor: the full scan amplitude divided by this value. The DLL limits it "
            "by frame size (4 for 2048, 8 for 1024, 16 for 512, 32 below)."
        )
        self._zoom.presetClicked.connect(lambda _v: self.apply())
        sgrid.addWidget(QLabel("Zoom"), 1, 0)
        sgrid.addWidget(self._zoom, 1, 1, 1, 3)
        self._frame_size = QComboBox()
        for n in FRAME_SIZES:
            self._frame_size.addItem(f"{n} x {n}", n)
        self._frame_size.setCurrentIndex(FRAME_SIZES.index(512))
        self._frame_size.setToolTip("Resolution of the scanned frame (pixels per line = lines per frame)")
        self._scan_type = QComboBox()
        self._scan_type.addItem("Frame", 0)
        self._scan_type.addItem("Single line", 1)
        sgrid.addWidget(QLabel("Frame size"), 2, 0)
        sgrid.addWidget(self._frame_size, 2, 1)
        sgrid.addWidget(QLabel("Scan type"), 2, 2)
        sgrid.addWidget(self._scan_type, 2, 3)
        self._scan_rate = QComboBox()
        self._scan_rate.addItem("Auto (fastest)", 0)
        self._scan_rate.addItem("Set line time", 1)
        self._scan_rate.currentIndexChanged.connect(lambda i: self._line_time.setEnabled(i == 1))
        self._line_time = QDoubleSpinBox()
        self._line_time.setRange(1e-5, 10.0)
        self._line_time.setDecimals(5)
        self._line_time.setSingleStep(0.001)
        self._line_time.setSuffix(" s")
        self._line_time.setEnabled(False)
        sgrid.addWidget(QLabel("Scan rate"), 3, 0)
        sgrid.addWidget(self._scan_rate, 3, 1)
        sgrid.addWidget(QLabel("Line time"), 3, 2)
        sgrid.addWidget(self._line_time, 3, 3)
        self._limit_scan = QComboBox()
        self._limit_scan.addItem("Continuous", 0)
        self._limit_scan.addItem("N frames", 1)
        self._limit_scan.addItem("N frames, retrigger", 2)
        self._limit_scan.setToolTip("Continuous scanning, a fixed number of frames, or N frames repeated on each trigger")
        self._limit_scan.currentIndexChanged.connect(lambda i: self._frame_counter.setEnabled(i > 0))
        self._frame_counter = QSpinBox()
        self._frame_counter.setRange(1, 65535)
        self._frame_counter.setEnabled(False)
        sgrid.addWidget(QLabel("Limit scan"), 4, 0)
        sgrid.addWidget(self._limit_scan, 4, 1)
        sgrid.addWidget(QLabel("Frame count"), 4, 2)
        sgrid.addWidget(self._frame_counter, 4, 3)
        # let the fields shrink with the column: an explicit minimum width overrides the size
        # hint Qt derives from the longest possible text, so a narrow column no longer pushes
        # the rows (and the zoom presets) past the visible edge
        for spin in (self._offset_x, self._offset_y, self._line_time, self._frame_counter):
            spin.setMinimumWidth(70)
        for combo in (self._frame_size, self._scan_type, self._scan_rate, self._limit_scan):
            combo.setMinimumWidth(80)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(6)
        layout.addWidget(area)
        timing = area  # kept for the enable/disable list

        # --- computed timing + read back (changes are applied automatically)
        info = QGroupBox("Resulting timing")
        grid = QGridLayout(info)
        self._info_labels: dict[str, QLabel] = {}
        for i, (key, title) in enumerate(
            (
                ("pixel_time", "Pixel time"),
                ("line_time", "Line time"),
                ("frame_time", "Frame time"),
                ("x_flyback_time", "Line flyback"),
                ("y_flyback_time", "Frame flyback"),
                ("size", "Pixels"),
            )
        ):
            grid.addWidget(QLabel(title + ":"), i // 2, (i % 2) * 2)
            lbl = QLabel("-")
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(lbl, i // 2, (i % 2) * 2 + 1)
            self._info_labels[key] = lbl
        self._read_btn = QPushButton("Read back")
        self._read_btn.setToolTip("Refresh the controls from the scanner's current parameters")
        self._read_btn.clicked.connect(self.read_back)
        grid.addWidget(self._read_btn, 0, 4)
        self._apply_lbl = QLabel("")
        grid.addWidget(self._apply_lbl, 1, 4, 2, 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.addWidget(info)

        # --- scan control
        scan = QGroupBox("Scan")
        srow = QHBoxLayout(scan)
        self._start_btn = QPushButton("Start scan")
        self._start_btn.setToolTip("Run the scanner with the settings above (no SPC acquisition)")
        self._start_btn.clicked.connect(self.start_scan)
        srow.addWidget(self._start_btn)
        self._stop_btn = QPushButton("Stop scan")
        self._stop_btn.setToolTip("Stop the scanner (and a running preview)")
        self._stop_btn.clicked.connect(self.stop_scan)
        srow.addWidget(self._stop_btn)
        self._preview_btn = QPushButton("Preview")
        self._preview_btn.setToolTip(
            "Live preview: scan continuously with the preview frame size and show the intensity of "
            "every SPC module (Scan Sync In mode) as napari layers. Stop scan ends it."
        )
        self._preview_btn.clicked.connect(self.start_preview)
        srow.addWidget(self._preview_btn)
        self._state_lbl = QLabel("state: -")
        srow.addWidget(self._state_lbl, 1)
        layout.addWidget(scan)

        # --- preview settings (embedded section)
        self.preview = PreviewPanel(self._viewer, spc=self._spc, gvd=self._gvd)
        self.preview.running_changed.connect(self._on_preview_running)
        layout.addWidget(self.preview)

        # --- park
        park = QGroupBox("Park beam")
        pgrid = QGridLayout(park)
        pgrid.addWidget(QLabel("X"), 0, 0)
        self._park_x = QDoubleSpinBox()
        self._park_x.setRange(-100.0, 100.0)
        self._park_x.setDecimals(3)
        self._park_x.setSuffix(" %")
        pgrid.addWidget(self._park_x, 0, 1)
        pgrid.addWidget(QLabel("Y"), 0, 2)
        self._park_y = QDoubleSpinBox()
        self._park_y.setRange(-100.0, 100.0)
        self._park_y.setDecimals(3)
        self._park_y.setSuffix(" %")
        pgrid.addWidget(self._park_y, 0, 3)
        self._park_x.setMinimumWidth(70)
        self._park_y.setMinimumWidth(70)
        self._park_btn = QPushButton("Park at X/Y")
        self._park_btn.setToolTip("GVD_park_beam: hold the beam at this position (% of full scan range from center)")
        self._park_btn.clicked.connect(self.park)
        pgrid.addWidget(self._park_btn, 1, 0, 1, 2)
        self._park_center_btn = QPushButton("Park at center")
        self._park_center_btn.setToolTip("Park in the center of the current (zoomed, offset) scan area")
        self._park_center_btn.clicked.connect(self.park_center)
        pgrid.addWidget(self._park_center_btn, 1, 2)
        self._unpark_btn = QPushButton("Unpark")
        self._unpark_btn.clicked.connect(self.unpark)
        pgrid.addWidget(self._unpark_btn, 1, 3)
        layout.addWidget(park)

        # --- status (fixed height so the layout never jumps)
        self._status = StatusLabel()
        layout.addWidget(self._status)
        layout.addStretch(1)

        wrap_in_scroll_area(self, content)
        self._controls = [area, self._read_btn, self._start_btn, self._stop_btn, self._preview_btn, park]
        self._param_spins = (self._offset_x, self._offset_y, self._zoom, self._line_time, self._frame_counter)
        self._param_combos = (self._frame_size, self._scan_type, self._scan_rate, self._limit_scan)

    def _wire_auto_apply(self) -> None:
        # Numeric fields are sent only when the edit is confirmed (Enter or
        # focus leaving the field), never on a timer. Dropdowns are a single
        # deliberate choice and are sent on selection.
        for spin in self._param_spins:
            spin.valueChanged.connect(self._mark_pending)
            spin.editingFinished.connect(self._apply_if_pending)
        for combo in self._param_combos:
            combo.currentIndexChanged.connect(self._apply_if_connected)

    def _mark_pending(self, *_args) -> None:
        if self._mod < 0 or self._reading_back:
            return
        self._pending = True
        self._apply_lbl.setText("pending (Enter or Tab to apply)")

    def _apply_if_pending(self) -> None:
        if self._mod < 0 or self._reading_back or not self._pending:
            return
        self.apply()

    def _apply_if_connected(self, *_args) -> None:
        if self._mod < 0 or self._reading_back:
            return
        self.apply()

    # ------------------------------------------------------------------ #
    # connection
    # ------------------------------------------------------------------ #
    def _browse_ini(self) -> None:
        start = str(Path(self._ini_edit.text()).parent) if self._ini_edit.text() else ""
        path, _ = QFileDialog.getOpenFileName(self, "Select gvd120.ini", start, "ini files (*.ini)")
        if path:
            self._ini_edit.setText(path)

    def _on_connect_toggled(self, checked: bool) -> None:
        if checked:
            self.connect_gvd()
        elif self.confirm_disconnect():
            self.disconnect_gvd()
        else:
            self._set_connected(True)  # button back to "Disconnect", nothing touched

    def confirm_disconnect(self) -> bool:
        """Ask before the Disconnect button acts (owner's request, 2026-10-13).

        Disconnecting stops a running scan or preview and releases the
        scanner card. Tests replace the dialog through :attr:`ask_disconnect`.
        """
        panel_log.info("scanner: Disconnect pressed, asking")
        if self.ask_disconnect is not None:
            return bool(self.ask_disconnect())
        return confirm(
            self,
            "Disconnect scanner",
            "Disconnect the scanner?\n\nA running scan or preview is stopped and the GVD card is released.",
        )

    def connect_gvd(self) -> None:
        self._gvd.ini_file = Path(self._ini_edit.text())
        try:
            self._modules = list(self._gvd.open())
        except Exception as e:
            self._set_connected(False)
            self._set_status(f"Connect failed: {e}", error=True)
            return
        self._module_combo.blockSignals(True)
        self._module_combo.clear()
        for m in self._modules:
            self._module_combo.addItem(f"{m.label} ({m.type_name} {m.serial_no})".replace(" )", ")"), m.index)
        self._module_combo.blockSignals(False)
        self._mod = self._modules[0].index
        self._set_connected(True)
        mode = "SIMULATION" if self._gvd.is_simulation else "hardware"
        rec = " (re-claimed from a previous session)" if getattr(self._gvd, "recovered", []) else ""
        self._set_status(f"{mode} mode{rec}. {len(self._modules)} scanner module(s).")
        self.read_back()
        if self._restore_hw:
            # send the settings saved last session to the scanner
            self._reading_back = True
            try:
                self._set_controls(self._restore_hw)
            finally:
                self._reading_back = False
            self._restore_hw = None
            self.apply()
            self._set_status(self._status.text() + " Restored saved scan settings.")
        self._timer.start(_STATE_POLL_MS)

    def disconnect_gvd(self) -> None:
        self._timer.stop()
        self._pending = False
        self._apply_lbl.setText("")
        self.preview.shutdown()
        try:
            self._gvd.close(release=True)  # stops any running scan and frees the card (GVD_close)
        except Exception as e:
            self._set_status(f"Close failed: {e}", error=True)
        self._modules = []
        self._mod = -1
        self._module_combo.clear()
        self._set_connected(False)

    def _set_connected(self, connected: bool) -> None:
        self._connect_btn.blockSignals(True)
        self._connect_btn.setChecked(connected)
        self._connect_btn.setText("Disconnect" if connected else "Connect")
        self._connect_btn.blockSignals(False)
        self._ini_edit.setEnabled(not connected)
        self._module_combo.setEnabled(connected)
        for w in self._controls:
            w.setEnabled(connected)
        self.preview.set_available(connected)
        if not connected:
            self._state_lbl.setText("state: -")
            for lbl in self._info_labels.values():
                lbl.setText("-")
            self._set_status("Not connected.")
        self._refresh_scan_buttons()
        self.scan_changed.emit()

    def _on_module_changed(self, index: int) -> None:
        if index >= 0 and self._modules:
            self._mod = int(self._module_combo.itemData(index))
            self.read_back()

    # ------------------------------------------------------------------ #
    # parameters
    # ------------------------------------------------------------------ #
    def read_back(self) -> None:
        """Fill the controls from the scanner's current parameters."""
        if self._mod < 0:
            return
        self._reading_back = True
        try:
            self._read_back()
        finally:
            self._reading_back = False

    def _read_back(self) -> None:
        g, m = self._gvd, self._mod
        try:
            self._offset_x.setValue(g.get_parameter(m, GVDParam.OFFSET_X))
            self._offset_y.setValue(g.get_parameter(m, GVDParam.OFFSET_Y))
            self._zoom.setValue(g.get_parameter(m, GVDParam.ZOOM_FACTOR))
            fx, _fy = g.get_frame_size(m)
            if fx in FRAME_SIZES:
                self._frame_size.setCurrentIndex(FRAME_SIZES.index(fx))
            self._scan_type.setCurrentIndex(1 if int(g.get_parameter(m, GVDParam.SCAN_TYPE)) & 0x1 else 0)
            self._scan_rate.setCurrentIndex(int(g.get_parameter(m, GVDParam.SCAN_RATE)))
            self._line_time.setValue(g.get_parameter(m, GVDParam.LINE_TIME))
            self._limit_scan.setCurrentIndex(int(g.get_parameter(m, GVDParam.LIMIT_SCAN)))
            self._frame_counter.setValue(int(g.get_parameter(m, GVDParam.FRAME_COUNTER)))
            self._park_x.setValue(g.get_parameter(m, GVDParam.PARK_OFFS_X))
            self._park_y.setValue(g.get_parameter(m, GVDParam.PARK_OFFS_Y))
            self._show_scan_info(g.scan_info(m))
        except Exception as e:
            self._set_status(f"Read back failed: {e}", error=True)

    def apply(self) -> None:
        """Send the controls to the scanner, load the scan curve, show the timing.

        Called when a numeric field is confirmed (Enter / focus change) or a
        dropdown is changed. A running scan is stopped, updated and restarted
        so the new settings take effect immediately.
        """
        if self._mod < 0:
            return
        self._pending = False
        self._apply_lbl.setText("")
        g, m = self._gvd, self._mod
        try:
            was_scanning = False
            try:
                st = g.state(m)
                was_scanning = st.running or st.scanning
            except Exception:
                pass
            if was_scanning:
                g.stop_scan(m)
                g.state(m, clear_flags=True)
            panel_frame = int(self._frame_size.currentData())
            previewing = self.preview.is_running
            if previewing:
                # the preview scans its own frame size and restores the panel's afterwards; the
                # SPC is binning the preview size, so that is what the scanner must keep
                frame = self.preview.scanner_settings_applied(panel_frame, self._zoom.value())
            else:
                frame = panel_frame
            # frame size first: the DLL clamps zoom depending on it
            g.set_frame_size(m, frame)
            applied_zoom = g.set_parameter(m, GVDParam.ZOOM_FACTOR, self._zoom.value())
            g.set_parameter(m, GVDParam.OFFSET_X, self._offset_x.value())
            g.set_parameter(m, GVDParam.OFFSET_Y, self._offset_y.value())
            scan_type = int(g.get_parameter(m, GVDParam.SCAN_TYPE)) & ~0x1
            scan_type |= int(self._scan_type.currentData())
            g.set_parameter(m, GVDParam.SCAN_TYPE, scan_type)
            g.set_parameter(m, GVDParam.SCAN_RATE, int(self._scan_rate.currentData()))
            if int(self._scan_rate.currentData()) == 1:
                g.set_parameter(m, GVDParam.LINE_TIME, self._line_time.value())
            g.set_parameter(m, GVDParam.LIMIT_SCAN, int(self._limit_scan.currentData()))
            g.set_parameter(m, GVDParam.FRAME_COUNTER, self._frame_counter.value())
            info = g.prepare_scan_curve(m)
            if was_scanning:
                g.start_scan(m)
        except Exception as e:
            self._set_status(f"Apply failed: {e}", error=True)
            return
        note = ""
        if abs(applied_zoom - self._zoom.value()) > 1e-6:
            note = f" Zoom limited to {applied_zoom:g} by the DLL."
        self.read_back()
        if previewing:
            # the scanner reports the preview's frame size; the panel keeps showing its own
            self._reading_back = True
            try:
                self._frame_size.setCurrentIndex(self._frame_size.findData(panel_frame))
            finally:
                self._reading_back = False
            self.preview.scanner_reconfigured()
            note += f" Preview keeps scanning {frame} x {frame}."
        self._show_scan_info(info)
        self._set_status("Parameters applied, scan curve loaded." + (" Scan restarted." if was_scanning else "") + note)
        self._poll_state()

    def _show_scan_info(self, info: ScanInfo) -> None:
        self._info_labels["pixel_time"].setText(_fmt_time(info.pixel_time))
        self._info_labels["line_time"].setText(_fmt_time(info.line_time))
        self._info_labels["frame_time"].setText(_fmt_time(info.frame_time))
        self._info_labels["x_flyback_time"].setText(_fmt_time(info.x_flyback_time))
        self._info_labels["y_flyback_time"].setText(_fmt_time(info.y_flyback_time))
        self._info_labels["size"].setText(
            f"{info.pix_per_line} x {info.line_per_frame}" + ("" if info.scan_valid else "  (curve not loaded)")
        )
        self.scan_changed.emit()

    # ------------------------------------------------------------------ #
    # scan / park
    # ------------------------------------------------------------------ #
    def start_scan(self) -> None:
        if self._mod < 0:
            return
        try:
            info = self._gvd.scan_info(self._mod)
            if not info.scan_valid:
                info = self._gvd.prepare_scan_curve(self._mod)
                self._show_scan_info(info)
            self._gvd.start_scan(self._mod)
        except Exception as e:
            self._set_status(f"Start scan failed: {e}", error=True)
            return
        self._set_status("Scan started.")
        self._poll_state()

    def set_acquisition_running(self, running: bool, note: str | None = None) -> None:
        """An acquisition is using the scanner and / or the SPC modules: no scan start / preview meanwhile.

        Instrument, 10-14: Stop scan during an acquisition left it waiting
        for frame markers until its timeout, and a Preview started on top of
        it changed the modules' mode under the running readout. ``note`` is
        the status line to show (default: the FIFO imaging one).
        """
        self._acquiring = running
        self.preview.set_blocked(running)
        self._refresh_scan_buttons()
        if running:
            self._set_status(note or "Acquisition running (Stop scan ends it after the current frame).")

    def _refresh_scan_buttons(self) -> None:
        free = self._mod >= 0 and not self.preview.is_running and not getattr(self, "_acquiring", False)
        self._start_btn.setEnabled(free)
        self._preview_btn.setEnabled(free)
        self._start_btn.setToolTip("Run the scanner with the settings above (no SPC acquisition)" if free else "Busy")

    def stop_scan(self) -> None:
        if self._mod < 0:
            return
        if getattr(self, "_acquiring", False):
            # the acquisition owns the scanner: let it finish the frame in progress and stop it
            self.acquisition_stop_requested.emit()
            self._set_status("Stop scan: the acquisition finishes its current frame, then stops the scanner.")
            return
        if self.preview.is_running:
            self.preview.stop()  # its worker stops the scanner and restores the frame size
            self._set_status("Stopping preview...")
            return
        try:
            self._gvd.stop_scan(self._mod)
            self._gvd.state(self._mod, clear_flags=True)
        except Exception as e:
            self._set_status(f"Stop scan failed: {e}", error=True)
            return
        self._set_status("Scan stopped.")
        self._poll_state()

    def start_preview(self) -> None:
        """Live preview (Scan Sync In) until Stop scan."""
        if self._mod < 0:
            return
        self.preview.start(n_frames=None)

    def _on_preview_running(self, running: bool) -> None:
        self._refresh_scan_buttons()
        self._preview_btn.setText("Previewing..." if running else "Preview")
        if running:
            self._set_status("Preview running (Stop scan ends it).")
            self.scan_changed.emit()  # the preview scans with its own frame size
        else:
            # the preview restored the scanner's frame size / zoom: sync the controls
            self.read_back()
            self._set_status("Preview stopped.")
        self._poll_state()

    def park(self) -> None:
        if self._mod < 0:
            return
        try:
            x, y = self._gvd.park_beam(self._mod, self._park_x.value(), self._park_y.value())
        except Exception as e:
            self._set_status(f"Park failed: {e}", error=True)
            return
        self._park_x.setValue(x)
        self._park_y.setValue(y)
        self._set_status(f"Beam parked at X = {x:.3f} %, Y = {y:.3f} %.")
        self._poll_state()
        self.park_changed.emit()

    def park_at_pixel(
        self, x: float, y: float, frame_size: int | tuple[int, int] | None = None
    ) -> tuple[float, float] | None:
        """Park the beam on image pixel ``(x, y)`` = (column, row); for scripts and the napari console.

        Same as :meth:`pymmcore_bh_tcspc.gvd.GVD.park_at_pixel`, but through
        the panel, so its park fields and status line show where the beam is.
        Returns the park offsets (%) applied, or ``None`` if it failed (the
        status line says why).
        """
        if self._mod < 0:
            self._set_status("Park failed: scanner not connected.", error=True)
            return None
        g, m = self._gvd, self._mod
        try:
            px, py = pixel_to_park_offset(
                x,
                y,
                frame_size if frame_size is not None else g.get_frame_size(m),
                g.get_parameter(m, GVDParam.ZOOM_FACTOR),
                g.get_parameter(m, GVDParam.OFFSET_X),
                g.get_parameter(m, GVDParam.OFFSET_Y),
            )
            px, py = g.park_beam(m, px, py)
        except Exception as e:
            self._set_status(f"Park failed: {e}", error=True)
            return None
        self._park_x.setValue(px)
        self._park_y.setValue(py)
        self._set_status(f"Beam parked on pixel ({x:g}, {y:g}): X = {px:.3f} %, Y = {py:.3f} %.")
        self._poll_state()
        self.park_changed.emit()
        return px, py

    def park_center(self) -> None:
        if self._mod < 0:
            return
        try:
            self._gvd.park_center(self._mod)
        except Exception as e:
            self._set_status(f"Park failed: {e}", error=True)
            return
        self._set_status("Beam parked at the center of the scan area.")
        self._poll_state()
        self.park_changed.emit()

    def unpark(self) -> None:
        if self._mod < 0:
            return
        try:
            self._gvd.unpark(self._mod)
        except Exception as e:
            self._set_status(f"Unpark failed: {e}", error=True)
            return
        self._set_status("Beam unparked.")
        self._poll_state()
        self.park_changed.emit()

    def _poll_state(self) -> None:
        if self._mod < 0 or not self._gvd.is_open:
            return
        try:
            st = self._gvd.state(self._mod)
        except Exception as e:
            self._state_lbl.setText("state: ?")
            self._set_status(f"State read failed: {e}", error=True)
            return
        self._state_lbl.setText(f"state: {st}")
        self._state_lbl.setStyleSheet("color: #5cb85c;" if st.scanning or st.running else "")

    # ------------------------------------------------------------------ #
    @property
    def module_index(self) -> int:
        return self._mod

    def _set_status(self, text: str, error: bool = False) -> None:
        self._status.setText(text)
        self._status.setStyleSheet("color: #d9534f;" if error else "")
        panel_log.log(logging.WARNING if error else logging.INFO, "scanner: %s", text)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.preview.shutdown()
        if self._gvd.is_open:
            try:
                self.disconnect_gvd()
            except Exception:
                self._timer.stop()
        super().closeEvent(event)
