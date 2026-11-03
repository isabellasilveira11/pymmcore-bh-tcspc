"""Live intensity trace, photon arrival-time histogram and FCS curve (all photons, any position).

Any acquisition that extracts photons (TCSPC data collection, the point
measurement) publishes snapshots on :func:`live_bus`; this panel plots the
latest ones, one curve per SPC module. Snapshots are small aggregated arrays
produced by :meth:`PhotonBinner.live_snapshot` /
:meth:`PointCounter.live_snapshot`, never raw photons. A point measurement
with FCS on adds ``snapshot["fcs"]`` (``lag_s``, ``G``) per module and
``payload["fcs_cross"]`` for M1 x M2; the third plot shows them on a log lag
axis.
"""

from __future__ import annotations

import numpy as np
from qtpy.QtCore import QObject, Qt, Signal
from qtpy.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from ._common import StatusLabel
from ._settings import init_panel

_COLORS = ("#4fc34f", "#5a86ff", "#e0574d", "#e6c229", "#c8c8c8", "#b06fd6")


class LiveBus(QObject):
    """Process-wide channel for live photon statistics.

    ``update`` payload: ``{"source": str, "labels": {mod: label}, "modules": {mod: snapshot}}``
    where snapshot is the dict from ``PhotonBinner.live_snapshot``, optionally
    with an ``"fcs"`` curve dict, plus an optional ``"fcs_cross"`` curve dict
    (``FCSCurve.as_dict`` with ``"modules"``).
    ``trace_bin_s`` is the trace bin acquisitions should use (set from the panel).
    """

    update = Signal(object)
    cleared = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.trace_bin_s = 0.01


_BUS: LiveBus | None = None


def live_bus() -> LiveBus:
    global _BUS
    if _BUS is None:
        _BUS = LiveBus()
    return _BUS


class BHLivePanel(QWidget):
    """Three plots: photons per time bin over the last N seconds, the micro-time histogram, and
    the FCS curve G(tau) - 1 (log lag axis) when the acquisition provides one."""

    SETTINGS_KEY = "live"

    def __init__(self, napari_viewer=None, parent: QWidget | None = None):
        super().__init__(parent)
        self._curves_trace: dict[int, object] = {}
        self._curves_hist: dict[int, object] = {}
        self._curves_fcs: dict[object, object] = {}  # module index, or "cross"
        self._last: dict | None = None
        self._build_ui()
        live_bus().update.connect(self.on_update)
        live_bus().cleared.connect(self.clear)
        init_panel(self, napari_viewer)
        self._push_bin()

    # ------------------------------------------------------------------ #
    def settings_state(self) -> dict:
        return {
            "window_s": self._window.value(),
            "trace_bin_s": self._bin.value(),
            "log_hist": self._log_hist.isChecked(),
            "rate_units": self._rate_units.isChecked(),
            "show_fcs": self._show_fcs.isChecked(),
        }

    def apply_settings_state(self, state: dict) -> None:
        if "window_s" in state:
            self._window.setValue(float(state["window_s"]))
        if "trace_bin_s" in state:
            self._bin.setValue(float(state["trace_bin_s"]))
        if "log_hist" in state:
            self._log_hist.setChecked(bool(state["log_hist"]))
        if "rate_units" in state:
            self._rate_units.setChecked(bool(state["rate_units"]))
        if "show_fcs" in state:
            self._show_fcs.setChecked(bool(state["show_fcs"]))
        self._push_bin()

    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        import pyqtgraph as pg

        pg.setConfigOptions(antialias=False, background=None, foreground="w")
        # no scroll area here: the plots scale with the panel, and a scroll area's content
        # widget was seen to keep a stale (narrower) width after the window was resized
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)

        ctrl = QFormLayout()
        row = QHBoxLayout()
        self._window = QDoubleSpinBox()
        self._window.setRange(0.5, 3600.0)
        self._window.setValue(30.0)
        self._window.setSuffix(" s")
        self._window.setToolTip("Length of the trace shown (most recent seconds)")
        self._window.editingFinished.connect(self._redraw)
        row.addWidget(QLabel("Window"))
        row.addWidget(self._window)
        self._bin = QDoubleSpinBox()
        self._bin.setRange(0.0001, 10.0)
        self._bin.setDecimals(4)
        self._bin.setValue(0.01)
        self._bin.setSuffix(" s")
        self._bin.setToolTip("Trace bin width. Applies to acquisitions started after the change.")
        self._bin.editingFinished.connect(self._push_bin)
        row.addWidget(QLabel("Bin"))
        row.addWidget(self._bin)
        self._rate_units = QCheckBox("counts / s")
        self._rate_units.setChecked(True)
        self._rate_units.toggled.connect(self._redraw)
        row.addWidget(self._rate_units)
        row.addStretch(1)
        ctrl.addRow("Trace", self._wrap(row))
        layout.addLayout(ctrl)

        self._trace_plot = pg.PlotWidget(title="Intensity trace")
        self._trace_plot.setLabel("bottom", "time", units="s")
        self._trace_plot.setLabel("left", "counts / s")
        self._trace_plot.showGrid(x=True, y=True, alpha=0.3)
        self._trace_plot.addLegend(offset=(10, 10))
        self._trace_plot.setMinimumHeight(180)
        layout.addWidget(self._trace_plot, 1)

        hrow = QHBoxLayout()
        self._log_hist = QCheckBox("log y")
        self._log_hist.setChecked(True)
        self._log_hist.toggled.connect(self._redraw)
        hrow.addWidget(self._log_hist)
        hrow.addStretch(1)
        layout.addLayout(hrow)
        self._hist_plot = pg.PlotWidget(title="Photon arrival time (all pixels)")
        self._hist_plot.setLabel("bottom", "micro time channel")
        self._hist_plot.setLabel("left", "photons")
        self._hist_plot.showGrid(x=True, y=True, alpha=0.3)
        self._hist_plot.addLegend(offset=(10, 10))
        self._hist_plot.setMinimumHeight(180)
        layout.addWidget(self._hist_plot, 1)

        frow = QHBoxLayout()
        self._show_fcs = QCheckBox("FCS plot")
        self._show_fcs.setChecked(True)
        self._show_fcs.setToolTip("Show the correlation curve G(tau) - 1 of a point measurement with FCS on")
        self._show_fcs.toggled.connect(self._toggle_fcs)
        frow.addWidget(self._show_fcs)
        frow.addStretch(1)
        layout.addLayout(frow)
        self._fcs_plot = pg.PlotWidget(title="FCS: G(tau) - 1")
        self._fcs_plot.setLabel("bottom", "lag", units="s")
        self._fcs_plot.setLabel("left", "G(tau) - 1")
        self._fcs_plot.setLogMode(x=True, y=False)
        self._fcs_plot.showGrid(x=True, y=True, alpha=0.3)
        self._fcs_plot.addLegend(offset=(10, 10))
        self._fcs_plot.setMinimumHeight(180)
        layout.addWidget(self._fcs_plot, 1)

        self._status = StatusLabel("Waiting for an acquisition.")
        layout.addWidget(self._status)
        self.setMinimumWidth(320)

    @staticmethod
    def _wrap(layout) -> QWidget:
        w = QWidget()
        layout.setContentsMargins(0, 0, 0, 0)
        w.setLayout(layout)
        return w

    def _push_bin(self) -> None:
        live_bus().trace_bin_s = float(self._bin.value())

    def _toggle_fcs(self, on: bool) -> None:
        self._fcs_plot.setVisible(bool(on))

    # ------------------------------------------------------------------ #
    def clear(self) -> None:
        for c in list(self._curves_trace.values()) + list(self._curves_hist.values()) + list(self._curves_fcs.values()):
            try:
                c.setData([], [])
            except Exception:
                pass
        self._last = None

    def on_update(self, payload: dict) -> None:
        self._last = payload
        self._redraw()

    def _redraw(self) -> None:
        import pyqtgraph as pg

        if not self._last:
            return
        labels = self._last.get("labels", {})
        mods = self._last.get("modules", {})
        window = float(self._window.value())
        per_s = self._rate_units.isChecked()
        self._trace_plot.setLabel("left", "counts / s" if per_s else "photons / bin")
        self._hist_plot.setLogMode(x=False, y=self._log_hist.isChecked())
        total = 0
        fcs_seen = False
        for i, (mod, snap) in enumerate(sorted(mods.items())):
            name = labels.get(mod, f"M{mod + 1}")
            pen = pg.mkPen(_COLORS[i % len(_COLORS)], width=1)
            fcs = snap.get("fcs")
            if fcs is not None and self._plot_fcs(mod, name, pen, fcs):
                fcs_seen = True
            trace = np.asarray(snap.get("trace", ()), dtype=np.float64)
            bin_s = float(snap.get("trace_bin_s", 0.0) or 0.0)
            if trace.size and bin_s > 0:
                n = min(trace.size, int(window / bin_s) + 1)
                y = trace[-n:]
                if per_s:
                    y = y / bin_s
                x = (np.arange(trace.size - n, trace.size) * bin_s)
                if mod not in self._curves_trace:
                    self._curves_trace[mod] = self._trace_plot.plot(name=name, pen=pen)
                self._curves_trace[mod].setData(x, y)
            hist = np.asarray(snap.get("hist_micro", ()), dtype=np.float64)
            if hist.size:
                if self._log_hist.isChecked():
                    hist = np.where(hist > 0, hist, np.nan)
                if mod not in self._curves_hist:
                    self._curves_hist[mod] = self._hist_plot.plot(name=name, pen=pen)
                self._curves_hist[mod].setData(np.arange(hist.size), hist, connect="finite")
            total += int(snap.get("photons", 0))
        cross = self._last.get("fcs_cross")
        if cross is not None:
            cmods = cross.get("modules") or ()
            cname = cross.get("label") or "x".join(labels.get(m, f"M{m + 1}") for m in cmods) or "cross"
            if self._plot_fcs("cross", cname, pg.mkPen("#c8c8c8", width=1, style=Qt.PenStyle.DashLine), cross):
                fcs_seen = True
        src = self._last.get("source", "")
        text = f"{src}: {total:.3E} photons so far"
        if fcs_seen:
            durs = [float(s["fcs"].get("duration_s", 0.0)) for s in mods.values() if s.get("fcs")]
            if durs:
                text += f"; FCS over {max(durs):.3g} s"
        self._status.setText(text)

    def _plot_fcs(self, key, name: str, pen, fcs: dict) -> bool:
        """Draw one G(tau) - 1 curve (NaN lags break the line); False when it is empty."""
        lag = np.asarray(fcs.get("lag_s", ()), dtype=np.float64)
        g = np.asarray(fcs.get("G", ()), dtype=np.float64)
        if lag.size == 0 or g.size != lag.size:
            return False
        if key not in self._curves_fcs:
            self._curves_fcs[key] = self._fcs_plot.plot(name=name, pen=pen)
        # log x: pyqtgraph takes log10 of the data itself; lags are > 0 by construction
        self._curves_fcs[key].setData(lag, g, connect="finite")
        return bool(np.any(np.isfinite(g)))

    @property
    def curves(self) -> tuple[int, int]:
        return len(self._curves_trace), len(self._curves_hist)

    @property
    def fcs_curves(self) -> int:
        return len(self._curves_fcs)
