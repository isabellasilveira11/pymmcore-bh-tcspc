"""Dock widget showing live SYNC / CFD / TAC / ADC count rates of all SPC modules.

Each module gets a panel styled after the rate display in BH's SPCM software:
four vertical log-scale bars (10 .. 1e8 counts/s) with the numeric value in
scientific notation underneath. Panels sit side by side, one per module.

The widget polls :class:`~pymmcore_bh_tcspc.spc.SPC` with a ``QTimer`` on the
GUI thread. ``SPC_read_rates`` only copies values the DLL already integrated,
so the call is cheap and no worker thread is needed at this stage.
"""

from __future__ import annotations

import logging

import math
import time
from pathlib import Path
from typing import Protocol, Sequence

import threading

from qtpy.QtCore import QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from qtpy.QtGui import QColor, QFont, QPainter, QPen
from qtpy.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ._common import StatusLabel, confirm, wrap_in_scroll_area
from .._log import install_file_log
from ._settings import init_panel, panel_log
from ..dcc import DCC, DEFAULT_DCC_INI, SIMULATION_DCC_INI, DCCModule
from ..spc import DEFAULT_INI, SIMULATION_INI, SPC, Rates, SPCModule

_CHANNELS = ("SYNC", "CFD", "TAC", "ADC")
# SPC-QC-104: the four rate fields are the counts of its inputs CH4 (sync), CH1, CH2, CH3
_TDC_LABELS = ("SYNC4", "CH1", "CH2", "CH3")


def channel_labels(module: SPCModule) -> tuple[str, ...]:
    """Labels of the four rate bars for ``module`` (same order as sync / cfd / tac / adc)."""
    return _TDC_LABELS if getattr(module, "is_tdc", False) else _CHANNELS
_CHANNEL_COLORS = {
    "SYNC": QColor("#4fc34f"),
    "CFD": QColor("#c8c8c8"),
    "TAC": QColor("#5a86ff"),
    "ADC": QColor("#e0574d"),
}
_SYNC_TEXT = {0: "no SYNC", 1: "SYNC OK", 2: "SYNC overload", 3: "SYNC overload"}  # manual: 2, 3 = overload
_INTERVALS_MS = (1000, 500, 250, 100)
# The DLL simulates all 32 slots; restrict to this many so the panel looks like
# the real system (two SPC-150 cards).
SIM_MODULE_COUNT = 2

# log10 range of the bars, as in SPCM (10 .. 1e8 counts/s)
LOG_MIN = 1
LOG_MAX = 8


class RatesSource(Protocol):
    """What the widget needs from a rates backend (real SPC or a fake in tests)."""

    ini_file: Path
    is_open: bool
    active_modules: Sequence[SPCModule]
    is_simulation: bool

    def open(self) -> Sequence[SPCModule]: ...
    def close(self) -> None: ...
    def clear_rates(self, mod: int) -> None: ...
    def read_rates(self, mod: int) -> Rates | None: ...
    def sync_state(self, mod: int) -> int: ...
    def set_rate_count_time(self, seconds: float, mod: int = -1) -> float: ...


class DetectorSource(Protocol):
    """What the widget needs from a DCC backend (real DCC or a fake in tests)."""

    ini_file: Path
    is_open: bool
    active_modules: Sequence[DCCModule]
    is_simulation: bool

    def open(self) -> Sequence[DCCModule]: ...
    def close(self) -> None: ...
    def enable_outputs(self, mod: int, enable: bool) -> None: ...
    def outputs_enabled(self, mod: int) -> bool: ...
    def overload_state(self, mod: int) -> int: ...
    def current_limit_state(self, mod: int) -> int: ...
    def clear_overload(self, mod: int) -> None: ...
    def describe_outputs(self, mod: int) -> str: ...


def format_rate(value: float | None) -> str:
    """Counts/s in scientific notation with 2 decimals, e.g. ``6.54E7``."""
    if value is None or value < 0 or math.isnan(value):
        return "-"
    if value == 0:
        return "0.00E0"
    exp = int(math.floor(math.log10(value)))
    mant = value / 10**exp
    if round(mant, 2) >= 10.0:  # e.g. 9.999 -> 10.00 -> 1.00E(n+1)
        mant /= 10.0
        exp += 1
    return f"{mant:.2f}E{exp}"


def _log_fraction(value: float | None) -> float:
    """Bar fill fraction (0..1) of ``value`` on the LOG_MIN..LOG_MAX decade axis."""
    if value is None or value <= 0:
        return 0.0
    f = (math.log10(value) - LOG_MIN) / (LOG_MAX - LOG_MIN)
    return min(1.0, max(0.0, f))


class FlowLayout(QLayout):
    """Left-to-right layout that wraps items onto new rows (Qt's flow-layout example)."""

    def __init__(self, parent: QWidget | None = None, spacing: int = 8):
        super().__init__(parent)
        self._items: list = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        x, y = rect.x(), rect.y()
        row_h = 0
        for item in self._items:
            w, h = item.sizeHint().width(), item.sizeHint().height()
            if x + w > rect.right() + 1 and row_h > 0:
                x = rect.x()
                y += row_h + self._spacing
                row_h = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), item.sizeHint()))
            x += w + self._spacing
            row_h = max(row_h, h)
        return y + row_h - rect.y()


class ModuleRatesPanel(QWidget):
    """Bar-graph panel for one SPC module (painted with QPainter)."""

    _AXIS_W = 30
    _TITLE_H = 20
    _LABEL_H = 16
    _VALUE_H = 22
    _BAR_W = 14
    _COL_W = 54  # wide enough for "6.54E7" at the panel font size
    _MARGIN = 4

    def __init__(self, module: SPCModule, parent: QWidget | None = None):
        super().__init__(parent)
        self.module = module
        self.labels = channel_labels(module)
        self._rates: Rates | None = None
        self._sync_state: int | None = None
        self.setToolTip(
            f"{module.type_name}  S/N {module.serial_no}  bus {module.bus_number} slot {module.slot_number}"
        )
        self._mono = QFont("Consolas", 9)
        self._mono.setStyleHint(QFont.StyleHint.Monospace)
        self._value_font = QFont("Consolas", 10)
        self._value_font.setStyleHint(QFont.StyleHint.Monospace)
        self._value_font.setBold(True)
        self.setFixedSize(self.sizeHint())

    # ------------------------------------------------------------------ #
    def set_rates(self, rates: Rates | None, sync_state: int | None) -> None:
        self._rates = rates
        self._sync_state = sync_state
        self.update()

    def set_sync_state(self, sync_state: int | None) -> None:
        """Update only the sync indicator, keeping the displayed rates."""
        if sync_state != self._sync_state:
            self._sync_state = sync_state
            self.update()

    @property
    def rates(self) -> Rates | None:
        return self._rates

    def values(self) -> tuple[float | None, ...]:
        r = self._rates
        return (r.sync, r.cfd, r.tac, r.adc) if r else (None,) * 4

    def value_texts(self) -> list[str]:
        return [format_rate(v) for v in self.values()]

    # ------------------------------------------------------------------ #
    def sizeHint(self) -> QSize:  # noqa: N802
        w = self._MARGIN * 2 + self._AXIS_W + len(_CHANNELS) * self._COL_W
        h = self._MARGIN * 2 + self._TITLE_H + 150 + self._LABEL_H + self._VALUE_H
        return QSize(w, h)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setFont(self._mono)
        pal = self.palette()
        text_col = pal.windowText().color()
        track_col = QColor(90, 90, 90)
        box_col = QColor(28, 28, 28)

        m = self._MARGIN
        W, H = self.width(), self.height()

        # --- title: module label + sync state
        title = self.module.label
        p.setPen(text_col)
        bold = QFont(self._mono)
        bold.setBold(True)
        p.setFont(bold)
        p.drawText(QRectF(m, m, W - 2 * m, self._TITLE_H), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
        p.setFont(self._mono)
        if self._sync_state is not None:
            ok = self._sync_state == 1
            p.setPen(_CHANNEL_COLORS["SYNC"] if ok else _CHANNEL_COLORS["ADC"])
            p.drawText(
                QRectF(m, m, W - 2 * m, self._TITLE_H),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                _SYNC_TEXT.get(self._sync_state, str(self._sync_state)),
            )

        # --- geometry of the bar area
        top = m + self._TITLE_H
        bottom = H - m - self._VALUE_H - self._LABEL_H
        bar_h = bottom - top
        if bar_h < 20:
            return
        x0 = m + self._AXIS_W

        # --- log axis ticks (10 .. 1e8)
        p.setPen(QPen(text_col, 1))
        for d in range(LOG_MIN, LOG_MAX + 1):
            y = bottom - (d - LOG_MIN) / (LOG_MAX - LOG_MIN) * bar_h
            label = f"1e{d}" if d > 2 else ("100" if d == 2 else "10")
            p.drawText(QRectF(m, y - 7, self._AXIS_W - 6, 14), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, label)
            p.drawLine(int(x0 - 4), int(y), int(x0), int(y))

        # --- bars
        vals = self.values()
        for i, (name, label, v) in enumerate(zip(_CHANNELS, self.labels, vals)):
            cx = x0 + i * self._COL_W + self._COL_W / 2
            bx = cx - self._BAR_W / 2
            track = QRectF(bx, top, self._BAR_W, bar_h)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(track_col)
            p.drawRect(track)
            # minor ticks on the track edge for each decade
            p.setPen(QPen(box_col, 1))
            for d in range(LOG_MIN, LOG_MAX + 1):
                y = bottom - (d - LOG_MIN) / (LOG_MAX - LOG_MIN) * bar_h
                p.drawLine(int(bx), int(y), int(bx + self._BAR_W), int(y))
            frac = _log_fraction(v)
            if frac > 0:
                fill_h = frac * bar_h
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(_CHANNEL_COLORS[name])
                p.drawRect(QRectF(bx, bottom - fill_h, self._BAR_W, fill_h))

            # channel label
            p.setPen(_CHANNEL_COLORS[name])
            p.drawText(
                QRectF(cx - self._COL_W / 2, bottom + 1, self._COL_W, self._LABEL_H),
                Qt.AlignmentFlag.AlignCenter,
                label,
            )
            # value box
            vb = QRectF(cx - self._COL_W / 2 + 1, bottom + self._LABEL_H, self._COL_W - 2, self._VALUE_H - 2)
            p.setPen(QPen(track_col, 1))
            p.setBrush(box_col)
            p.drawRect(vb)
            p.setPen(_CHANNEL_COLORS[name])
            p.setFont(self._value_font)
            p.drawText(vb, Qt.AlignmentFlag.AlignCenter, format_rate(v))
            p.setFont(self._mono)
        p.end()


class BHRatesWidget(QWidget):
    """Live count-rate monitor for Becker & Hickl SPC modules."""

    # emitted (synchronously) at the start of Disconnect, before the DCC outputs go off and the
    # SPC session closes: panels that run a measurement on the SPC modules must stop it here
    disconnecting = Signal()

    def __init__(
        self,
        napari_viewer=None,  # injected by napari; unused for now
        parent: QWidget | None = None,
        spc: RatesSource | None = None,
        dcc: DetectorSource | None = None,
    ):
        super().__init__(parent)
        self._viewer = napari_viewer
        self._spc: RatesSource = spc if spc is not None else SPC.instance()
        self._dcc: DetectorSource = dcc if dcc is not None else DCC.instance()
        self._dcc_modules: list[DCCModule] = []
        self._modules: list[SPCModule] = []
        self._panels: list[ModuleRatesPanel] = []
        self._last: dict[int, Rates | None] = {}
        self._last_ok: dict[int, float] = {}  # monotonic time of last good read per module
        self._stale: set[int] = set()  # modules whose "no rate update" message is on the status line
        self._connected_status = ""  # the status text shown after Connect (restored once rates are back)

        self.ask_disconnect = None  # tests: callable returning the answer of the Disconnect question
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)

        self._build_ui()
        self._set_connected(False)
        init_panel(self, napari_viewer)

    # ------------------------------------------------------------------ #
    # persisted settings
    # ------------------------------------------------------------------ #
    SETTINGS_KEY = "rates"

    def settings_state(self) -> dict:
        return {
            "spcm_ini": self._ini_edit.text(),
            "dcc_ini": self._dcc_ini_edit.text(),
            "interval_ms": int(self._interval.currentData()),
        }

    def apply_settings_state(self, state: dict) -> None:
        if "spcm_ini" in state:
            self._ini_edit.setText(str(state["spcm_ini"]))
        if "dcc_ini" in state:
            self._dcc_ini_edit.setText(str(state["dcc_ini"]))
        if "interval_ms" in state and self._interval.findData(int(state["interval_ms"])) >= 0:
            self._interval.setCurrentIndex(self._interval.findData(int(state["interval_ms"])))

    # ------------------------------------------------------------------ #
    # UI
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(6, 6, 6, 6)

        # --- ini file row
        ini_row = QHBoxLayout()
        ini_row.addWidget(QLabel("spcm.ini:"))
        self._ini_edit = QLineEdit(str(self._spc.ini_file))
        self._ini_edit.setToolTip(
            "SPCM DLL initialization file. Use config/spcm_sim150.ini to run "
            "without hardware (simulation of SPC-150)."
        )
        ini_row.addWidget(self._ini_edit, 1)
        browse = QToolButton()
        browse.setText("...")
        browse.clicked.connect(self._browse_ini)
        ini_row.addWidget(browse)
        sim = QToolButton()
        sim.setText("sim")
        sim.setToolTip(f"Use simulation ini files:\n{SIMULATION_INI}\n{SIMULATION_DCC_INI}")
        sim.clicked.connect(self._use_simulation_inis)
        ini_row.addWidget(sim)
        hw = QToolButton()
        hw.setText("hw")
        hw.setToolTip(f"Use hardware ini files:\n{DEFAULT_INI}\n{DEFAULT_DCC_INI}")
        hw.clicked.connect(self._use_hardware_inis)
        ini_row.addWidget(hw)
        layout.addLayout(ini_row)

        dcc_ini_row = QHBoxLayout()
        dcc_ini_row.addWidget(QLabel("dcc100.ini:"))
        self._dcc_ini_edit = QLineEdit(str(self._dcc.ini_file))
        self._dcc_ini_edit.setToolTip(
            "DCC DLL initialization file for the DCC-100 detector controller. "
            "Leave empty to skip the DCC."
        )
        dcc_ini_row.addWidget(self._dcc_ini_edit, 1)
        dcc_browse = QToolButton()
        dcc_browse.setText("...")
        dcc_browse.clicked.connect(self._browse_dcc_ini)
        dcc_ini_row.addWidget(dcc_browse)
        layout.addLayout(dcc_ini_row)

        # --- control row
        ctrl = QHBoxLayout()
        self._connect_btn = QPushButton("Connect")
        self._connect_btn.setCheckable(True)
        self._connect_btn.toggled.connect(self._on_connect_toggled)
        ctrl.addWidget(self._connect_btn)

        ctrl.addWidget(QLabel("Update:"))
        self._interval = QComboBox()
        for ms in _INTERVALS_MS:
            self._interval.addItem(f"{ms} ms", ms)
        self._interval.setCurrentIndex(_INTERVALS_MS.index(250))
        self._interval.currentIndexChanged.connect(self._on_interval_changed)
        self._interval.setToolTip(
            "Polling interval. Also sets the DLL rate integration time "
            "(RATE_COUNT_TIME) to the closest supported value."
        )
        ctrl.addWidget(self._interval)
        ctrl.addStretch(1)
        layout.addLayout(ctrl)

        # --- DCC-100 detector controller row
        dcc_row = QHBoxLayout()
        dcc_row.addWidget(QLabel("DCC-100:"))
        self._outputs_btn = QPushButton("Enable outputs")
        self._outputs_btn.setCheckable(True)
        self._outputs_btn.setEnabled(False)
        self._outputs_btn.setToolTip(
            "DCC_enable_outputs: switch the detector supply voltages, HV/gain and "
            "cooler outputs of all DCC-100 modules on or off. Outputs are always off "
            "after connecting and are switched off on disconnect."
        )
        self._outputs_btn.toggled.connect(self._on_outputs_toggled)
        self._overload_reported = False
        dcc_row.addWidget(self._outputs_btn)
        self._clear_ovl_btn = QPushButton("Clear overload")
        self._clear_ovl_btn.setEnabled(False)
        self._clear_ovl_btn.setToolTip(
            "DCC_clear_overload: after an overload the DCC keeps the detector HV off until the latch is "
            "cleared (done automatically when enabling outputs; use this if counts stay at zero)"
        )
        self._clear_ovl_btn.clicked.connect(self.clear_overload)
        dcc_row.addWidget(self._clear_ovl_btn)
        # gain/HV: every session starts at 0 %; raised in small steps (DCC.ramp_gain), capped
        # at DCC.GAIN_LIMIT_PCT. The detector guard switches everything off on overload or
        # a detector rate above DCC.MAX_DETECTOR_RATE.
        self._gain_conn = QComboBox()
        self._gain_conn.addItems(["C1", "C3"])
        self._gain_conn.setToolTip("DCC connector whose gain/HV is set (HPM-100-40: C1)")
        dcc_row.addWidget(self._gain_conn)
        self._gain_spin = QDoubleSpinBox()
        self._gain_spin.setRange(0.0, DCC.GAIN_LIMIT_PCT)
        self._gain_spin.setDecimals(1)
        self._gain_spin.setSingleStep(1.0)
        self._gain_spin.setSuffix(" %")
        self._gain_spin.setToolTip(
            f"Detector gain/HV target. Raised {DCC.GAIN_RAMP_STEP_PCT:g} % every {DCC.GAIN_RAMP_DWELL_S:g} s "
            f"with an overload check after each step; capped at {DCC.GAIN_LIMIT_PCT:g} %. "
            "HPM-100-40 on this scope: onset 66 %, plateau 70-80 %, overload ~82 %."
        )
        dcc_row.addWidget(self._gain_spin)
        self._gain_btn = QPushButton("Set gain")
        self._gain_btn.setEnabled(False)
        self._gain_btn.clicked.connect(self._start_gain_ramp)
        dcc_row.addWidget(self._gain_btn)
        self._gain_lbl = QLabel("gain: -")
        dcc_row.addWidget(self._gain_lbl)
        self._gain_thread: threading.Thread | None = None
        self._gain_error: str | None = None
        self._trip_shown = None
        self._overload_lbl = QLabel("overload: -")
        self._overload_lbl.setToolTip("DCC_get_overload_state: bit 0 = connector 1, bit 1 = connector 3")
        dcc_row.addWidget(self._overload_lbl)
        self._curr_lmt_lbl = QLabel("cooler limit: -")
        self._curr_lmt_lbl.setToolTip("DCC_get_curr_lmt_state (cooler current limit reached)")
        dcc_row.addWidget(self._curr_lmt_lbl)
        dcc_row.addStretch(1)
        layout.addLayout(dcc_row)

        # --- module panels side by side, wrapping to new rows when narrow. No scroll area of
        # their own (a nested one showed spurious scrollbars): the panel's outer scroll area
        # takes over when the whole panel is too short.
        self._panel_host = QWidget()
        self._panel_host.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self._panel_layout = FlowLayout(self._panel_host)
        self._panel_host.setMinimumHeight(ModuleRatesPanel(SPCModule(0, 0, 0, 0, 0, 0)).sizeHint().height() + 8)
        layout.addWidget(self._panel_host, 1)

        # --- status line (fixed height so the layout never jumps)
        self._status = StatusLabel()
        layout.addWidget(self._status)
        wrap_in_scroll_area(self, content)

    # ------------------------------------------------------------------ #
    # slots
    # ------------------------------------------------------------------ #
    def _browse_ini(self) -> None:
        start = str(Path(self._ini_edit.text()).parent) if self._ini_edit.text() else ""
        path, _ = QFileDialog.getOpenFileName(self, "Select spcm.ini", start, "ini files (*.ini)")
        if path:
            self._ini_edit.setText(path)

    def _browse_dcc_ini(self) -> None:
        start = str(Path(self._dcc_ini_edit.text()).parent) if self._dcc_ini_edit.text() else ""
        path, _ = QFileDialog.getOpenFileName(self, "Select dcc100.ini", start, "ini files (*.ini)")
        if path:
            self._dcc_ini_edit.setText(path)

    def _use_simulation_inis(self) -> None:
        self._ini_edit.setText(str(SIMULATION_INI))
        self._dcc_ini_edit.setText(str(SIMULATION_DCC_INI))

    def _use_hardware_inis(self) -> None:
        self._ini_edit.setText(str(DEFAULT_INI))
        self._dcc_ini_edit.setText(str(DEFAULT_DCC_INI))

    def _on_connect_toggled(self, checked: bool) -> None:
        if checked:
            self.connect_spc()
        elif self.confirm_disconnect():
            self.disconnect_spc()
        else:
            self._set_connected(True)  # button back to "Disconnect", nothing touched

    def confirm_disconnect(self) -> bool:
        """Ask before the Disconnect button acts (owner's request, 2026-10-13).

        Disconnecting stops a running preview or acquisition, switches the
        detector outputs off and releases the SPC and DCC cards. Tests
        replace the dialog through :attr:`ask_disconnect`.
        """
        panel_log.info("rates: Disconnect pressed, asking")
        if self.ask_disconnect is not None:
            return bool(self.ask_disconnect())
        return confirm(
            self,
            "Disconnect SPC modules",
            "Disconnect the SPC modules?\n\n"
            "A running preview or acquisition is stopped first, the detector outputs are "
            "switched off and the SPC and DCC cards are released.",
        )

    def _on_outputs_toggled(self, checked: bool) -> None:
        self.set_outputs_enabled(checked)

    def _on_interval_changed(self, _index: int) -> None:
        ms = int(self._interval.currentData())
        self._timer.setInterval(ms)
        if self._spc.is_open:
            self._apply_rate_count_time(ms)

    # ------------------------------------------------------------------ #
    # connection handling
    # ------------------------------------------------------------------ #
    @property
    def is_connected(self) -> bool:
        """This panel has connected the SPC modules (and is polling their rates)."""
        return self._connect_btn.isChecked() and bool(self._spc.is_open)

    def connect_spc(self) -> None:
        self._spc.ini_file = Path(self._ini_edit.text())
        try:
            self._modules = list(self._spc.open())
        except Exception as e:  # DLL missing, bad ini, no modules, license...
            self._set_status(f"Connect failed: {e}", error=True)
            self._connect_btn.blockSignals(True)
            self._connect_btn.setChecked(False)
            self._connect_btn.blockSignals(False)
            return
        # SPC-QC-104: the ini leaves every input off (TDC_CONTROL 0), so the rates - and the detector
        # guard's rate check, which reads them - stay at 0 until an acquisition switches them on.
        # Switch them on here (no-op on other cards; the first ~2 s of readings are held back).
        enable = getattr(self._spc, "enable_tdc_inputs", None)
        if enable is not None:
            for m in self._modules:
                try:
                    enable(m.index)
                except Exception as e:
                    logging.getLogger(__name__).warning("could not switch on the inputs of module %s: %s", m.index, e)
        note = ""
        if self._spc.is_simulation and len(self._modules) > SIM_MODULE_COUNT:
            select = getattr(self._spc, "select_modules", None)
            if select is not None:
                n_sim = len(self._modules)
                self._modules = list(select([m.index for m in self._modules[:SIM_MODULE_COUNT]]))
                note = f" (showing {len(self._modules)} of {n_sim} simulated slots)"
        self._populate_panels()
        self._apply_rate_count_time(int(self._interval.currentData()))
        self._set_connected(True)
        self._last_ok = {m.index: time.monotonic() for m in self._modules}
        mode = "SIMULATION" if self._spc.is_simulation else "hardware"
        names = ", ".join(f"{m.label} ({m.type_name} {m.serial_no})".rstrip() for m in self._modules)
        if getattr(self._spc, "recovered", []):
            note += " (SPC modules re-claimed from a previous session that did not close them)"
        # start polling before anything that only builds text: a failure in the status line once
        # kept the timer from starting and the whole panel stayed blind (3a97dd7, and again
        # with a fake session on 2026-10-03)
        self._timer.start(int(self._interval.currentData()))
        dcc_note = self._connect_dcc()
        log_path = install_file_log()
        log_note = f" Log: {log_path}" if log_path else ""
        self._connected_status = f"{mode} mode{note}. Active modules: {names}.{dcc_note} {self._describe_spc_settings()}{log_note}"
        self._set_status(self._connected_status)

    def _describe_spc_settings(self) -> str:
        """The discriminator / TAC values the modules report (to compare with SPCM's panel).

        The first module in full, then for every other module the values
        that differ from it, read back from the DLL (SPCM keeps a parameter
        set per module; here the differences come from ``spcm_modules.ini``).
        Never raises: this is only text for the status line.
        """
        try:
            return self._spc_settings_text()
        except Exception as e:
            return f"(SPC settings not shown: {type(e).__name__}: {e})"

    def _spc_settings_text(self) -> str:
        get = getattr(self._spc, "get_parameters", None)
        if get is None or not self._modules:
            return ""
        try:
            d = get(self._modules[0].index)
        except Exception:
            return ""
        if getattr(self._modules[0], "is_tdc", False):
            return _tdc_settings_text(self._modules[0].label, d)
        text = (
            f"SPC settings ({self._modules[0].label}): CFD low {d.cfd_limit_low:.1f} mV, zc {d.cfd_zc_level:.1f} mV; "
            f"SYNC thr {d.sync_threshold:.1f} mV, zc {d.sync_zc_level:.1f} mV, div {d.sync_freq_div}; "
            f"TAC {d.tac_range:.1f} ns x{d.tac_gain}, offset {d.tac_offset:.2f}%, "
            f"limits {d.tac_limit_low:.1f}-{d.tac_limit_high:.1f}%; dither {d.dither_range}."
        )
        fields = (
            ("cfd_limit_low", "CFD low", "mV"), ("cfd_zc_level", "CFD zc", "mV"),
            ("sync_threshold", "SYNC thr", "mV"), ("sync_zc_level", "SYNC zc", "mV"), ("sync_freq_div", "SYNC div", ""),
            ("tac_range", "TAC range", "ns"), ("tac_gain", "TAC gain", ""), ("tac_offset", "TAC offset", "%"),
            ("tac_limit_low", "TAC limit low", "%"), ("tac_limit_high", "TAC limit high", "%"),
            ("dither_range", "dither", ""),
        )
        for mod in self._modules[1:]:
            try:
                o = get(mod.index)
            except Exception:
                continue
            diffs = [
                f"{label} {float(getattr(o, name)):.2f}{(' ' + unit) if unit and unit != '%' else unit}"
                for name, label, unit in fields
                if abs(float(getattr(o, name)) - float(getattr(d, name))) > 1e-3
            ]
            text += f" {mod.label}: " + (", ".join(diffs) if diffs else "same") + "."
        warnings = getattr(self._spc, "override_warnings", [])
        if warnings:
            text += " PER-MODULE SETTINGS NOT APPLIED: " + "; ".join(warnings) + "."
        return text

    def _connect_dcc(self) -> str:
        """Open the DCC session (non-fatal). Returns a status fragment."""
        self._dcc_modules = []
        self._set_outputs_ui(connected=False)
        ini = self._dcc_ini_edit.text().strip()
        if not ini:
            return " DCC skipped (no ini)."
        self._dcc.ini_file = Path(ini)
        try:
            self._dcc_modules = list(self._dcc.open())
        except Exception as e:
            return f" DCC not connected: {e}"
        self._set_outputs_ui(connected=True)
        names = ", ".join(f"{m.label} ({m.serial_no})".rstrip() for m in self._dcc_modules)
        recovered = getattr(self._dcc, "recovered", [])
        rec = " (re-claimed from a previous session)" if recovered else ""
        return f" DCC: {names}{rec}, outputs OFF."

    def disconnect_spc(self) -> None:
        self._timer.stop()
        # Whatever is measuring on the SPC modules must stop first (the control panel stops its
        # preview / acquisition on this signal): closing the DLL under a running measurement
        # left M2 dead until a power cycle (instrument, 2026-10-13).
        self.disconnecting.emit()
        # DCC next: closing it switches the detector outputs off. release=True also calls
        # DCC_close so BH's own software can use the card while napari stays open.
        try:
            self._dcc.close(release=True)
        except Exception as e:
            self._set_status(f"DCC close failed: {e}", error=True)
        self._dcc_modules = []
        self._set_outputs_ui(connected=False)
        try:
            self._spc.close()
        except Exception as e:
            self._set_status(f"Close failed: {e}", error=True)
        self._modules = []
        self._last = {}
        self._last_ok = {}
        self._clear_panels()
        self._set_connected(False)

    # ------------------------------------------------------------------ #
    # DCC outputs
    # ------------------------------------------------------------------ #
    def set_outputs_enabled(self, enable: bool) -> None:
        """Switch the outputs of every connected DCC module on or off."""
        if not self._dcc_modules:
            return
        failed = []
        for mod in self._dcc_modules:
            try:
                self._dcc.enable_outputs(mod.index, enable)
            except Exception as e:
                failed.append(f"{mod.label}: {e}")
        if failed:
            # leave the button reflecting what the hardware is (likely) doing
            self._set_status("DCC_enable_outputs failed: " + "; ".join(failed), error=True)
            enable = any(self._dcc.outputs_enabled(m.index) for m in self._dcc_modules)
        self._set_outputs_ui(connected=True, enabled=enable)
        if not failed:
            detail = ""
            if enable:
                # show what the module actually drives (supplies, gain/HV, cooler) so a
                # zero count rate can be told apart from a wrong DCC setting
                parts = []
                for mod in self._dcc_modules:
                    try:
                        parts.append(f"{mod.label}: {self._dcc.describe_outputs(mod.index)}")
                    except Exception:
                        pass
                detail = (" " + "; ".join(parts)) if parts else ""
            self._set_status(f"DCC outputs {'ENABLED (overload latch cleared)' if enable else 'disabled'}.{detail}")

    def _start_gain_ramp(self) -> None:
        if self._gain_thread is not None and self._gain_thread.is_alive():
            return
        if not self._dcc_modules:
            return
        connector = 1 if self._gain_conn.currentText() == "C1" else 3
        target = self._gain_spin.value()
        mods = [m.index for m in self._dcc_modules]
        self._gain_error = None

        def run() -> None:
            try:
                for mod in mods:
                    self._dcc.ramp_gain(mod, target, connector=connector)
            except Exception as e:
                self._gain_error = str(e)

        self._gain_btn.setEnabled(False)
        self._set_status(f"Ramping C{connector} gain to {target:.1f} %...")
        self._gain_thread = threading.Thread(target=run, name="DCC gain ramp", daemon=True)
        self._gain_thread.start()

    def _update_gain_ui(self) -> None:
        connected = bool(self._dcc_modules) and self._dcc.is_open
        ramping = self._gain_thread is not None and self._gain_thread.is_alive()
        self._gain_btn.setEnabled(connected and not ramping)
        if not connected:
            self._gain_lbl.setText("gain: -")
            return
        try:
            connector = 1 if self._gain_conn.currentText() == "C1" else 3
            g = self._dcc.gain(self._dcc_modules[0].index, connector)
            self._gain_lbl.setText(f"gain: {g:.1f} %" + (" (ramping)" if ramping else ""))
        except Exception:
            pass
        if not ramping and self._gain_thread is not None:
            self._gain_thread = None
            if self._gain_error:
                self._set_status(f"Gain not set: {self._gain_error}", error=True)
            elif self._dcc.last_trip is None or self._dcc.last_trip is self._trip_shown:
                self._set_status("Gain set.")

    def _check_trip(self) -> None:
        trip = getattr(self._dcc, "last_trip", None)
        if trip is not None and trip is not self._trip_shown:
            self._trip_shown = trip
            self._set_outputs_ui(connected=True, enabled=False)
            self._set_status(f"DETECTOR SWITCHED OFF (gain 0, outputs off): {trip[1]}", error=True)

    def clear_overload(self) -> None:
        """Clear the DCC overload latch (re-enables outputs the hardware switched off)."""
        failed = []
        for mod in self._dcc_modules:
            try:
                self._dcc.clear_overload(mod.index)
            except Exception as e:
                failed.append(f"{mod.label}: {e}")
        if failed:
            self._set_status("DCC_clear_overload failed: " + "; ".join(failed), error=True)
        else:
            self._set_status("DCC overload latch cleared.")

    def _set_outputs_ui(self, connected: bool, enabled: bool | None = None) -> None:
        if enabled is None:
            enabled = connected and any(self._dcc.outputs_enabled(m.index) for m in self._dcc_modules)
        self._outputs_btn.blockSignals(True)
        self._outputs_btn.setEnabled(connected)
        self._clear_ovl_btn.setEnabled(connected)
        self._outputs_btn.setChecked(enabled)
        self._outputs_btn.setText("Outputs ON" if enabled else "Enable outputs")
        self._outputs_btn.setStyleSheet("background-color: #2e7d32; color: white;" if enabled else "")
        self._outputs_btn.blockSignals(False)
        if not connected:
            self._overload_lbl.setText("overload: -")
            self._overload_lbl.setStyleSheet("")
            self._curr_lmt_lbl.setText("cooler limit: -")
            self._curr_lmt_lbl.setStyleSheet("")

    def _poll_dcc(self) -> None:
        self._update_gain_ui()
        if not self._dcc_modules or not self._dcc.is_open:
            return
        self._check_trip()
        overload = 0
        curr_lmt = 0
        for mod in self._dcc_modules:
            try:
                overload |= self._dcc.overload_state(mod.index)
                curr_lmt |= self._dcc.current_limit_state(mod.index)
            except Exception as e:
                self._set_status(f"{mod.label}: {e}", error=True)
                return
        red = "color: #d9534f; font-weight: bold;"
        green = "color: #5cb85c;"
        where = ", ".join(n for b, n in ((1, "connector 1"), (2, "connector 3")) if overload & b) or f"0x{overload:02x}"
        self._overload_lbl.setText("overload: NO" if overload == 0 else f"OVERLOAD ({where})")
        self._overload_lbl.setStyleSheet(green if overload == 0 else red)
        # Indicators only, as in SPCM's DCC panel: the cooler current limit is reached in normal
        # operation on this system (SPCM shows its "Curr lmt" LED lit while counting), and on an
        # overload the DCC hardware itself disables the affected HV. Switching every output off
        # here (the old policy) also killed the cooling and left the overload latch set.
        self._curr_lmt_lbl.setText("cooler limit: NO" if curr_lmt == 0 else "cooler at current limit")
        self._curr_lmt_lbl.setStyleSheet(green if curr_lmt == 0 else "color: #e6a817;")
        if overload and self._outputs_btn.isChecked() and not self._overload_reported:
            self._overload_reported = True
            self._set_status(
                f"Detector OVERLOAD on {where}: the DCC has switched that HV off. Reduce the light, "
                "then press Clear overload.",
                error=True,
            )
        elif not overload:
            self._overload_reported = False

    def _set_connected(self, connected: bool) -> None:
        self._connect_btn.blockSignals(True)
        self._connect_btn.setChecked(connected)
        self._connect_btn.setText("Disconnect" if connected else "Connect")
        self._connect_btn.blockSignals(False)
        self._ini_edit.setEnabled(not connected)
        self._dcc_ini_edit.setEnabled(not connected)
        if not connected:
            self._set_status("Not connected.")

    def _apply_rate_count_time(self, interval_ms: int) -> None:
        # Supported on SPC-15x: 1.0, 0.25, 0.1, 0.05 s. SPC_read_rates only
        # reports a value when a full integration window has completed since
        # the previous read, so the window must be strictly shorter than the
        # polling interval or reads alias and come back "not ready".
        wanted = interval_ms / 1000.0
        choice = max((t for t in (1.0, 0.25, 0.1, 0.05) if t < wanted), default=0.05)
        try:
            self._spc.set_rate_count_time(choice)
            # The manual requires SPC_clear_rates once before the first
            # SPC_read_rates; it also restarts the integration cycle, which we
            # want after changing the window length.
            for mod in self._modules:
                self._spc.clear_rates(mod.index)
        except Exception as e:
            self._set_status(f"Could not set RATE_COUNT_TIME: {e}", error=True)

    def _stale_after(self) -> float:
        """Seconds without a fresh value after which the display is blanked.

        Normally every poll (or at worst every second one) yields a value, so
        missing several in a row means something is wrong (module stopped
        responding, DLL error, ...) and the old numbers must not stay visible.
        """
        interval_s = int(self._interval.currentData()) / 1000.0
        return max(1.0, 3 * interval_s)

    # ------------------------------------------------------------------ #
    # panels / polling
    # ------------------------------------------------------------------ #
    def _clear_panels(self) -> None:
        for panel in self._panels:
            self._panel_layout.removeWidget(panel)
            panel.setParent(None)
            panel.deleteLater()
        self._panels = []
        self._panel_host.updateGeometry()

    def _populate_panels(self) -> None:
        self._clear_panels()
        for mod in self._modules:
            panel = ModuleRatesPanel(mod)
            self._panel_layout.addWidget(panel)
            self._panels.append(panel)
        self._panel_host.updateGeometry()

    def _poll(self) -> None:
        if not self._spc.is_open:
            return
        self._poll_dcc()
        now = time.monotonic()
        stale_after = self._stale_after()
        for mod, panel in zip(self._modules, self._panels):
            try:
                rates = self._spc.read_rates(mod.index)
                sync = self._spc.sync_state(mod.index)
            except Exception as e:
                # A real DLL error: never leave old numbers on screen.
                self._last[mod.index] = None
                panel.set_rates(None, None)
                self._set_status(f"{mod.label}: rate read failed: {e} (module locked by another program?)", error=True)
                continue
            if rates is None:
                # "Rates not ready" only means the integration window has not completed since
                # the last read. Another reader (an acquisition engine recording the rates for
                # its .sdt) may have taken that window: its values sit in the session cache.
                cached = getattr(self._spc, "last_rates", {}).get(mod.index)
                if cached is not None and cached[0] > self._last_ok.get(mod.index, 0.0):
                    rates = cached[1]
                    now = max(now, cached[0])
            if rates is None:
                # Keep the previous value for a short while; blank it if no fresh value arrives in time.
                if now - self._last_ok.get(mod.index, now) > stale_after:
                    self._last[mod.index] = None
                    panel.set_rates(None, sync)
                    self._stale.add(mod.index)
                    self._set_status(
                        f"{mod.label}: no rate update for {stale_after:.0f} s (DLL reports rates not ready)",
                        error=True,
                    )
                else:
                    panel.set_sync_state(sync)
                continue
            self._last[mod.index] = rates
            self._last_ok[mod.index] = now
            panel.set_rates(rates, sync)
            if mod.index in self._stale:
                # readings are back: the "no rate update" message must not stay on screen
                self._stale.discard(mod.index)
                if not self._stale:
                    self._set_status(self._connected_status or "Rates updating again.")

    # ------------------------------------------------------------------ #
    # public helpers (used by tests / other widgets)
    # ------------------------------------------------------------------ #
    @property
    def panels(self) -> list[ModuleRatesPanel]:
        return list(self._panels)

    @property
    def last_rates(self) -> dict[int, Rates | None]:
        """Most recent rates per module index."""
        return dict(self._last)

    def _set_status(self, text: str, error: bool = False) -> None:
        self._status.setText(text)
        self._status.setStyleSheet("color: #d9534f;" if error else "")
        panel_log.log(logging.WARNING if error else logging.INFO, "rates: %s", text)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        # Closing the panel = Disconnect: outputs off, SPC_close, DCC session ended.
        if self._spc.is_open or self._dcc_modules:
            try:
                self.disconnect_spc()
            except Exception:
                self._timer.stop()
        super().closeEvent(event)


def _tdc_settings_text(label: str, d) -> str:
    """SPC-QC-104 settings in its own terms (the SPCdata fields are reused, see the vendor spcm.ini)."""
    thr = (d.cfd_limit_low, d.cfd_limit_high, d.cfd_zc_level, d.sync_threshold)  # CFD1..4 thresholds
    zc = (d.tac_limit_high, d.sync_holdoff, d.cfd_holdoff, d.sync_zc_level)  # CFD1..4 zero-cross levels
    ctrl = int(getattr(d, "tdc_control", 0))
    on = [f"IN{i + 1}" for i in range(4) if ctrl & (1 << (4 + i))]
    chans = "; ".join(f"CH{i + 1} thr {thr[i]:.1f} mV zc {zc[i]:.1f} mV" for i in range(4))
    return (
        f"SPC settings ({label}, SPC-QC-104): {chans}; TDC range {d.tac_range:.3f} ns; "
        f"inputs on: {', '.join(on) if on else 'none (TDC_CONTROL 0)'}."
    )
