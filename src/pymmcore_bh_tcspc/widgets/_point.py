"""Panel: point measurement with the parked beam.

Collects every photon from the parked spot with every SPC module for a set
time (plain FIFO mode, the module's collection timer), shows the live
intensity trace, arrival-time histogram and, with *FCS* checked, the
multi-tau correlation curves (per module and M1 x M2) in the BH Live panel,
and saves by default one ``.sdt`` (BH format: the decay histogram of every
module, as SPCM saves a FIFO measurement); a raw ``.spc`` (the photon
stream, BH format) and an ``.npz`` (histogram, trace, metadata, FCS curve)
per module are opt-in, and the FCS curves also go to a plain-text ``.csv``
next to them. The scanner is never started or stopped here: park the beam in
the BH Scanner panel first (Park beam / Park center / park at a pixel).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import numpy as np
from qtpy.QtCore import QObject, QThread, Signal
from qtpy.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ._common import StatusLabel, wrap_in_scroll_area
from ._live import live_bus
from ._output import OutputSettings
from ._settings import init_panel, panel_log
from ..gvd import GVD, GVDParam
from ..point_fifo import HIST_BIN_CHOICES, PointAcquisition, PointConfig, PointResult, save_point_fcs_csv, save_point_npz
from ..spc import SIMULATION_INI, SPC

__all__ = ["BHPointWidget"]

SOURCE = "Point measurement"


class _PointWorker(QObject):
    progress = Signal(str, object)
    done = Signal(object)  # PointResult
    failed = Signal(str)
    finished = Signal()

    def __init__(self, acq: PointAcquisition):
        super().__init__()
        self._acq = acq

    def stop(self) -> None:
        self._acq.abort()

    def run(self) -> None:
        try:
            self.done.emit(self._acq.acquire(progress=self.progress.emit))
        except InterruptedError:
            self.failed.emit("aborted")
        except Exception as e:
            self.failed.emit(f"{type(e).__name__}: {e}")
        finally:
            self.finished.emit()


class BHPointWidget(QWidget):
    """Point measurement: parked beam -> photon stream per module -> .spc / .npz, live trace."""

    running_changed = Signal(bool)  # a measurement started / ended (the other panels lock their buttons)

    def __init__(self, napari_viewer=None, parent: QWidget | None = None, spc: SPC | None = None, gvd: GVD | None = None):
        super().__init__(parent)
        self._viewer = napari_viewer
        self._spc = spc if spc is not None else SPC.instance()
        self._gvd = gvd if gvd is not None else GVD.instance()
        self._acq: PointAcquisition | None = None
        # how the SPC modules get connected when Start needs them (the rates panel's Connect in
        # the control panel). None: open the SPC session directly.
        self.spc_connector: Callable[[], None] | None = None
        self._thread: QThread | None = None
        self._worker: _PointWorker | None = None
        self.last_result: PointResult | None = None
        self.last_saved: list[Path] = []
        self._output_shared = False  # True once the control panel handed over its shared Output box
        self._build_ui()
        self._set_running(False)
        init_panel(self, napari_viewer)

    # ------------------------------------------------------------------ #
    # output box (private, or the control panel's shared one)
    # ------------------------------------------------------------------ #
    def set_output(self, shared: OutputSettings) -> None:
        """Use the control panel's shared Output box instead of the private one (which is hidden)."""
        self.output.hide()
        self.output = shared
        self._output_shared = True

    @property
    def _dir_edit(self):
        return self.output.dir_edit

    @property
    def _base_edit(self):
        return self.output.base_edit

    @property
    def _save_sdt(self):
        return self.output.save_sdt

    @property
    def _save_npz(self):
        return self.output.save_npz

    @property
    def _save_spc(self):
        return self.output.save_spc

    # ------------------------------------------------------------------ #
    # persisted settings
    # ------------------------------------------------------------------ #
    SETTINGS_KEY = "point"

    def settings_state(self) -> dict:
        state = {
            "exposure_s": self._exposure_s.value(),
            "hist_bins": int(self._bins.currentData()),
            "require_parked": self._require_parked.isChecked(),
            "fcs": self._fcs.isChecked(),
            "fcs_max_lag_s": self._fcs_max_lag.value(),
        }
        if not self._output_shared:  # the shared box saves its own values under "output"
            state.update(self.output.settings_state())
        return state

    def apply_settings_state(self, state: dict) -> None:
        if "exposure_s" in state:
            self._exposure_s.setValue(float(state["exposure_s"]))
        if "hist_bins" in state and self._bins.findData(int(state["hist_bins"])) >= 0:
            self._bins.setCurrentIndex(self._bins.findData(int(state["hist_bins"])))
        for key, chk in (("require_parked", self._require_parked), ("fcs", self._fcs)):
            if key in state:
                chk.setChecked(bool(state[key]))
        if "fcs_max_lag_s" in state:
            self._fcs_max_lag.setValue(float(state["fcs_max_lag_s"]))
        if not self._output_shared:
            self.output.apply_settings_state(state)

    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(6, 6, 6, 6)

        box = QGroupBox("Point measurement (parked beam)")
        form = QFormLayout(box)
        self._park_lbl = QLabel("-")
        self._park_lbl.setToolTip(
            "Whether the GVD reports the beam parked, and where (% of the full scan range from the center). "
            "Park it in the BH Scanner panel: Park beam, Park center, or park at a pixel."
        )
        form.addRow("Beam", self._park_lbl)
        self._exposure_s = QDoubleSpinBox()
        self._exposure_s.setRange(0.01, 36000.0)
        self._exposure_s.setDecimals(2)
        self._exposure_s.setValue(10.0)
        self._exposure_s.setSuffix(" s")
        self._exposure_s.setToolTip("Collection time: the module's COLLECT_TIME ends the measurement (STOP_ON_TIME)")
        form.addRow("Exposure", self._exposure_s)
        self._bins = QComboBox()
        for n in HIST_BIN_CHOICES:
            self._bins.addItem(f"{n} bins", n)
        self._bins.setCurrentIndex(HIST_BIN_CHOICES.index(256))
        self._bins.setToolTip(
            "Arrival-time histogram bins = the ADC resolution of the photon stream (micro time), as in "
            "the data-collection panel; also the resolution of the photons in the .spc file."
        )
        form.addRow("Histogram bins", self._bins)
        self._require_parked = QCheckBox("only with the beam parked")
        self._require_parked.setChecked(True)
        self._require_parked.setToolTip(
            "Start is refused unless the GVD reports the beam parked. Off: measure wherever the mirrors "
            "are (e.g. with the scanner disconnected)."
        )
        form.addRow("", self._require_parked)
        fcs_row = QHBoxLayout()
        self._fcs = QCheckBox("FCS")
        self._fcs.setChecked(True)
        self._fcs.setToolTip(
            "Correlate the photon stream while measuring: G(tau) - 1 per detector and the M1 x M2 "
            "cross-correlation (multi-tau, 16 channels per octave, from the 25 ns macro-time tick to the "
            "lag below), shown in the BH Live panel and saved as .csv / in the .npz."
        )
        fcs_row.addWidget(self._fcs)
        fcs_row.addWidget(QLabel("to lag"))
        self._fcs_max_lag = QDoubleSpinBox()
        self._fcs_max_lag.setRange(0.001, 3600.0)
        self._fcs_max_lag.setDecimals(3)
        self._fcs_max_lag.setValue(10.0)
        self._fcs_max_lag.setSuffix(" s")
        self._fcs_max_lag.setToolTip("Longest lag of the correlation curve (the grid ends at the octave reaching it)")
        fcs_row.addWidget(self._fcs_max_lag)
        fcs_row.addStretch(1)
        fcsw = QWidget()
        fcsw.setLayout(fcs_row)
        fcs_row.setContentsMargins(0, 0, 0, 0)
        form.addRow("Correlate", fcsw)
        layout.addWidget(box)

        # private Output box (folder, base name, files); the control panel replaces it with its shared one
        self.output = OutputSettings(folder=Path.home() / "Documents" / "bh_point", base_name="point")
        layout.addWidget(self.output)

        ctrl = QHBoxLayout()
        self._start_btn = QPushButton("Start")
        self._start_btn.clicked.connect(self.start)
        ctrl.addWidget(self._start_btn)
        self._stop_btn = QPushButton("Stop")
        self._stop_btn.setToolTip("End the measurement now; the data collected so far is kept and saved")
        self._stop_btn.clicked.connect(self.finish_early)
        ctrl.addWidget(self._stop_btn)
        self._abort_btn = QPushButton("Abort")
        self._abort_btn.setToolTip("Stop at once and drop the data")
        self._abort_btn.clicked.connect(self.abort)
        ctrl.addWidget(self._abort_btn)
        ctrl.addStretch(1)
        layout.addLayout(ctrl)

        self._status = StatusLabel("Park the beam in the BH Scanner panel, then Start. The scanner is not started here.")
        layout.addWidget(self._status)
        layout.addStretch(1)
        self._bins.setMinimumWidth(110)
        self._bins.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._bins.setMinimumContentsLength(8)
        self._exposure_s.setMinimumWidth(70)
        self._fcs_max_lag.setMinimumWidth(80)
        wrap_in_scroll_area(self, content)

    # ------------------------------------------------------------------ #
    def _gvd_mod(self) -> int:
        return self._gvd.active_modules[0].index

    def refresh_park(self) -> bool | None:
        """Show the scanner's park state and position; returns the parked flag (None: not connected)."""
        if not self._gvd.is_open:
            self._park_lbl.setText("- (scanner not connected)")
            return None
        try:
            gm = self._gvd_mod()
            parked = bool(self._gvd.state(gm).parked)
            x = float(self._gvd.get_parameter(gm, GVDParam.PARK_OFFS_X))
            y = float(self._gvd.get_parameter(gm, GVDParam.PARK_OFFS_Y))
        except Exception as e:
            self._park_lbl.setText(f"? ({e})")
            return None
        self._park_lbl.setText(
            f"parked at X = {x:.3f} %, Y = {y:.3f} %" if parked else f"NOT parked (park position X = {x:.3f} %, Y = {y:.3f} %)"
        )
        self._park_lbl.setStyleSheet("color: #5cb85c;" if parked else "color: #d9534f;")
        return parked

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        try:
            self.refresh_park()
        except Exception:
            pass

    def prepare(self) -> bool:
        """Open what a measurement needs (no connect button): the SPC through :attr:`spc_connector`."""
        require_parked = self._require_parked.isChecked()
        if require_parked and not self._gvd.is_open:
            self._set_status("Connect the scanner and park the beam first (BH Scanner panel).", error=True)
            return False
        try:
            if self.spc_connector is not None:
                self.spc_connector()
                if not self._spc.is_open:
                    self._set_status("SPC modules not connected: see the status line of the rates panel.", error=True)
                    return False
            elif not self._spc.is_open:
                if getattr(self._gvd, "is_simulation", False):
                    self._spc.ini_file = SIMULATION_INI
                mods = self._spc.open()
                if self._spc.is_simulation and len(mods) > 2:
                    self._spc.select_modules([m.index for m in mods[:2]])
        except Exception as e:
            self._set_status(f"SPC connect failed: {e}", error=True)
            return False
        self._acq = PointAcquisition(self._spc, self._gvd if self._gvd.is_open else None)
        return True

    # ------------------------------------------------------------------ #
    def start(self) -> None:
        if self._thread is not None:
            return
        if not self.prepare():
            return
        parked = self.refresh_park()
        if self._require_parked.isChecked() and not parked:
            self._set_status("The beam is not parked: Park beam / Park center in the BH Scanner panel first.", error=True)
            return
        try:
            out_dir = Path(self._dir_edit.text())
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            base = self._base_edit.text().strip() or "point"
            labels = {m.index: m.label for m in self._spc.active_modules}
            raw_paths = {}
            if self._save_spc.isChecked():
                raw_paths = {m: out_dir / f"{base}_{stamp}_{labels.get(m, f'M{m + 1}')}.spc" for m in self._acq.modules}
            self._stem = (out_dir, base, stamp)
            cfg = PointConfig(
                exposure_s=self._exposure_s.value(),
                hist_bins=int(self._bins.currentData()),
                trace_bin_s=live_bus().trace_bin_s,
                require_parked=self._require_parked.isChecked(),
                raw_spc_paths=raw_paths,
                fcs=self._fcs.isChecked(),
                fcs_max_lag_s=self._fcs_max_lag.value(),
            )
            self._acq.configure(cfg)
            if self._save_sdt.isChecked() or self._save_spc.isChecked() or self._save_npz.isChecked():
                out_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self._set_status(f"Start failed: {e}", error=True)
            return
        self._worker = _PointWorker(self._acq)
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(lambda m: self._set_status(m, error=True))
        self._worker.finished.connect(self._on_finished)
        self._t0 = time.monotonic()
        self._set_running(True)
        live_bus().cleared.emit()
        fcs_text = f", FCS to {cfg.fcs_max_lag_s:g} s" if cfg.fcs else ""
        self._set_status(f"Measuring {cfg.exposure_s:g} s at the parked beam, {cfg.hist_bins} histogram bins{fcs_text}...")
        self._thread.start()

    def abort(self) -> None:
        """Abort button: stop at once, the data is dropped."""
        if self._worker is not None:
            self._worker.stop()

    def finish_early(self) -> None:
        """Stop button: end the measurement now, keeping and saving the data."""
        if self._thread is not None and self._acq is not None:
            self._acq.finish_early()
            self._set_status("Stop: ending the measurement, then saving...")

    def set_blocked(self, reason: str | None) -> None:
        """Keep Start off while something else uses the SPC modules (preview, data collection)."""
        self._blocked = reason
        self._set_running(self.is_running)

    def _labels(self) -> dict[int, str]:
        return {m.index: m.label for m in self._spc.active_modules}

    def _on_progress(self, stage: str, d: dict) -> None:
        usage = d.get("fifo_usage", -1.0)
        u = f", FIFO {usage * 100:.0f}%" if usage >= 0 else ""
        note = d.get("fcs_note") or ""
        self._set_status(
            f"{stage}: {d.get('elapsed_s', 0.0):.1f} / {d.get('exposure_s', 0.0):g} s, "
            f"{d.get('photons', 0):.3E} photons{u}" + (f". {note}" if note else "")
        )
        if "live" in d:
            payload = {"source": SOURCE, "labels": self._labels(), "modules": d["live"]}
            if d.get("fcs_cross") is not None:
                payload["fcs_cross"] = d["fcs_cross"]
            live_bus().update.emit(payload)

    def _on_done(self, res: PointResult) -> None:
        self.last_result = res
        labels = self._labels()
        saved: list[Path] = list(res.raw_files.values())
        try:
            out_dir, base, stamp = self._stem
            if self._save_sdt.isChecked() and self._acq is not None:
                # one .sdt for all detectors (a decay block per module, M1 first), as SPCM saves it
                p = out_dir / f"{base}_{stamp}.sdt"
                self._acq.save_sdt_all(p, res)
                saved.append(p)
            if self._save_npz.isChecked():
                for m in res.hist:
                    p = out_dir / f"{base}_{stamp}_{labels.get(m, f'M{m + 1}')}.npz"
                    save_point_npz(p, res, m)
                    saved.append(p)
            if res.fcs and (self._save_sdt.isChecked() or self._save_spc.isChecked() or self._save_npz.isChecked()):
                # the correlation curves as plain text next to the other files (lag_s, G_M1, G_M2, G_M1xM2)
                saved.extend(save_point_fcs_csv(out_dir / f"{base}_{stamp}_fcs.csv", res, labels))
        except Exception as e:
            self._set_status(f"Measured, but saving failed: {e}", error=True)
            self.last_saved = saved
            return
        self.last_saved = saved
        text = "Done: " + ", ".join(
            f"{labels.get(m, m)}: {n:.3E} photons ({n / max(res.end_time_s.get(m, 0.0), 1e-9):.3E} /s)"
            for m, n in res.photons.items()
        )
        text += f", {res.elapsed_s:.1f} s."
        if res.park_offsets is not None:
            text += f" Beam at X = {res.park_offsets[0]:.3f} %, Y = {res.park_offsets[1]:.3f} %."
        if saved:
            text += f" Saved {len(saved)} file(s) to {saved[0].parent}."
        if res.raw_words:

            def _size(nbytes: int) -> str:
                return f"{nbytes / 2**20:.1f} MiB" if nbytes >= 2**20 else f"{nbytes / 2**10:.0f} KiB"

            text += " Raw .spc: " + ", ".join(f"{labels.get(m, m)} {_size(n * 2)}" for m, n in res.raw_words.items()) + "."
        stale = sum(res.stale_words.values())
        if stale:
            text += f" {stale} stale FIFO words discarded before start."
        markers = sum(res.markers.values())
        if markers:
            text += f" {markers} marker entries seen (was the scanner running?)."
        if res.stop_note:
            text += f" Stop: {res.stop_note}."
        if res.fcs:
            parts = []
            for m, cur in sorted(res.fcs.items()):
                n_ok = int(np.count_nonzero(cur.valid))
                parts.append(f"{labels.get(m, f'M{m + 1}')} {n_ok} lags over {cur.duration_s:.3g} s")
            if res.fcs_cross is not None:
                parts.append(f"{res.fcs_cross.label} too")
            text += " FCS: " + ", ".join(parts) + "."
            if res.fcs_note:
                text += f" {res.fcs_note}."
        if res.fifo_overflow:
            text += " FIFO OVERFLOW: data lost, reduce count rate."
        if res.timed_out:
            text = "WARNING, the module did not end the exposure by itself (data kept). " + text
        self._set_status(text, error=res.fifo_overflow or res.timed_out)
        if res.live:
            payload = {"source": f"{SOURCE} (done)", "labels": labels, "modules": res.live}
            if res.fcs_cross is not None:
                d = res.fcs_cross.as_dict()
                d["modules"] = res.fcs_cross_modules
                payload["fcs_cross"] = d
            live_bus().update.emit(payload)

    def _on_finished(self) -> None:
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(3000)
        self._thread = None
        self._worker = None
        self._set_running(False)

    # ------------------------------------------------------------------ #
    def _set_running(self, running: bool) -> None:
        blocked = getattr(self, "_blocked", None)
        self._start_btn.setEnabled(not running and not blocked)
        self._start_btn.setToolTip(blocked or "")
        self._stop_btn.setEnabled(running)
        self._abort_btn.setEnabled(running)
        if running != getattr(self, "_was_running", False):
            self._was_running = running
            self.running_changed.emit(running)
        for w in (self._exposure_s, self._bins, self._require_parked, self._fcs, self._fcs_max_lag):
            w.setEnabled(not running)
        if not self._output_shared:  # the shared box is locked by the control panel
            self.output.set_running(running)

    @property
    def is_running(self) -> bool:
        return self._thread is not None

    def _set_status(self, text: str, error: bool = False) -> None:
        self._status.setText(text)
        self._status.setStyleSheet("color: #d9534f;" if error else "")
        panel_log.log(logging.WARNING if error else logging.INFO, "point measurement: %s", text)

    def shutdown(self, wait_ms: int = 3000) -> None:
        """Abort a running measurement and wait for its thread (panel closing, SPC disconnecting)."""
        self.abort()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(wait_ms)
            self._on_finished()  # synchronous: do not wait for the queued 'finished' signal

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)
