"""Live trace / histogram panel fed through the live bus (no DLL)."""

from __future__ import annotations

import numpy as np

from pymmcore_bh_tcspc.widgets._live import BHLivePanel, live_bus


def test_live_panel_plots_bus_updates(qtbot):
    w = BHLivePanel()
    qtbot.addWidget(w)
    assert w.curves == (0, 0)
    payload = {
        "source": "test",
        "labels": {0: "M1", 1: "M2"},
        "modules": {
            0: {"hist_micro": np.arange(4096, dtype=np.uint64), "trace": np.ones(500, dtype=np.uint32),
                "trace_bin_s": 0.01, "end_time_s": 5.0, "photons": 500},
            1: {"hist_micro": np.zeros(4096, dtype=np.uint64), "trace": np.zeros(0, dtype=np.uint32),
                "trace_bin_s": 0.01, "end_time_s": 0.0, "photons": 0},
        },
    }
    live_bus().update.emit(payload)
    assert w.curves == (1, 2)  # M2 has no trace data yet, but a histogram curve
    assert "5.000E+02 photons" in w._status.text() and w.fcs_curves == 0
    x, y = w._curves_trace[0].getData()
    assert x.size == 500 and y[0] == 100.0  # counts / s with 10 ms bins
    w._rate_units.setChecked(False)
    x, y = w._curves_trace[0].getData()
    assert y[0] == 1.0
    w._window.setValue(1.0)
    w._window.editingFinished.emit()
    x, y = w._curves_trace[0].getData()
    assert x.size == 101
    # the trace bin the panel asks acquisitions to use
    w._bin.setValue(0.05)
    w._bin.editingFinished.emit()
    assert live_bus().trace_bin_s == 0.05
    live_bus().cleared.emit()
    x, y = w._curves_trace[0].getData()
    assert x is None or len(x) == 0


def test_live_panel_plots_fcs_curves(qtbot):
    w = BHLivePanel()
    qtbot.addWidget(w)
    lag = 25e-9 * np.concatenate([np.arange(1, 33), np.arange(17, 33) * 2, np.arange(17, 33) * 4])
    g = np.exp(-lag / 1e-6)
    g[-5:] = np.nan  # lags the data was too short for
    fcs = {"lag_s": lag, "G": g, "pairs": np.ones(lag.size), "photons": (10,), "duration_s": 0.5}
    payload = {
        "source": "Point measurement",
        "labels": {0: "M1", 1: "M2"},
        "modules": {
            0: {"hist_micro": np.ones(256), "trace": np.ones(10, dtype=np.uint32), "trace_bin_s": 0.01, "photons": 10, "fcs": fcs},
            1: {"hist_micro": np.ones(256), "trace": np.ones(10, dtype=np.uint32), "trace_bin_s": 0.01, "photons": 10, "fcs": fcs},
        },
        "fcs_cross": {**fcs, "modules": (0, 1), "label": "M1xM2"},
    }
    live_bus().update.emit(payload)
    assert w.fcs_curves == 3 and w.curves == (2, 2)
    assert "FCS over 0.5 s" in w._status.text()
    x, y = w._curves_fcs[0].getData()
    assert x.size == lag.size and np.isnan(y[-1])
    assert w._curves_fcs["cross"].name() == "M1xM2"
    assert w._fcs_plot.isVisibleTo(w)
    w._show_fcs.setChecked(False)
    assert not w._fcs_plot.isVisibleTo(w) and w.settings_state()["show_fcs"] is False
    w.apply_settings_state({"show_fcs": True})
    assert w._fcs_plot.isVisibleTo(w)
    live_bus().cleared.emit()
    x, y = w._curves_fcs[0].getData()
    assert x is None or len(x) == 0
