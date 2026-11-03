"""Dock widget: TCSPC data collection.

Acquires an exposure (N scanner frames, or a collection time rounded up to
whole frames) with every SPC module in FIFO / FIFO-image mode, optionally
started by an external trigger, bins the photons into a (Y, X, T) cube per
module, shows the intensity in the per-detector napari layers (``BH M1`` ...,
shared with the preview) with live
updates, publishes live photon statistics for the BH Live panel, and saves
one ``.sdt`` per module (plus optional ``.npz`` cube and raw ``.spc`` events).

Frame size, zoom and offset are those of the BH Scanner panel.
"""

from __future__ import annotations

import logging

import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import numpy as np
from qtpy.QtCore import QObject, Qt, QThread, Signal
from qtpy.QtWidgets import (
    QButtonGroup,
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
    QRadioButton,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ._common import StatusLabel, update_image_layer, wrap_in_scroll_area
from ._live import live_bus
from ._output import OutputSettings
from ._settings import init_panel, panel_log
from ..fifo_imaging import (
    TIME_BIN_CHOICES,
    TRIGGER_ACTIVE_HIGH,
    TRIGGER_ACTIVE_LOW,
    TRIGGER_NONE,
    FifoImage,
    FifoImagingAcquisition,
    FifoImagingConfig,
    cube_bytes,
    cube_dtype_for,
    save_cube_npz,
)
from ..gvd import GVD
from ..spc import SIMULATION_INI, SPC

_TIME_BIN_CHOICES = TIME_BIN_CHOICES


class _AcqWorker(QObject):
    progress = Signal(str, object)
    done = Signal(object)  # FifoImage
    failed = Signal(str)
    finished = Signal()

    def __init__(self, acq: FifoImagingAcquisition):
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


class BHFifoWidget(QWidget):
    """TCSPC data collection: exposure -> (Y, X, T) per module -> .sdt / .npz / .spc."""

    running_changed = Signal(bool)  # an acquisition started / ended (the scanner panel locks its buttons)

    def __init__(self, napari_viewer=None, parent: QWidget | None = None, spc: SPC | None = None, gvd: GVD | None = None):
        super().__init__(parent)
        self._viewer = napari_viewer
        self._spc = spc if spc is not None else SPC.instance()
        self._gvd = gvd if gvd is not None else GVD.instance()
        self._acq: FifoImagingAcquisition | None = None
        # how the SPC modules get connected when Acquire needs them; the control panel sets this
        # to the rates panel's connect (rates display + DCC). None: open the SPC session directly.
        self.spc_connector: Callable[[], None] | None = None
        self._thread: QThread | None = None
        self._worker: _AcqWorker | None = None
        self._layers: dict[int, object] = {}
        self.last_image: FifoImage | None = None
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
    SETTINGS_KEY = "fifo"

    def settings_state(self) -> dict:
        state = {
            "format": str(self._format.currentData()),
            "time_bins": int(self._bins.currentData()),
            "frames": self._frames.value(),
            "exposure_mode": "time" if self._exp_time.isChecked() else "frames",
            "exposure_s": self._exposure_s.value(),
            "trigger": (2 if self._trig_rising.isChecked() else 1 if self._trig_falling.isChecked() else 0),
            "trigger_scanner": self._trig_scanner.isChecked(),
            "pixel_markers": bool(self._pixmode.currentData()),
            "pol_pixel": self._pol_pixel.isChecked(),
            "pol_line": self._pol_line.isChecked(),
            "pol_frame": self._pol_frame.isChecked(),
        }
        if not self._output_shared:  # the shared box saves its own values under "output"
            state.update(self.output.settings_state())
        return state

    def apply_settings_state(self, state: dict) -> None:
        if "format" in state and self._format.findData(str(state["format"])) >= 0:
            self._format.setCurrentIndex(self._format.findData(str(state["format"])))
        if not self._output_shared:
            self.output.apply_settings_state(state)
        if state.get("exposure_mode") == "time":
            self._exp_time.setChecked(True)
        elif "exposure_mode" in state:
            self._exp_frames.setChecked(True)
        if "exposure_s" in state:
            self._exposure_s.setValue(float(state["exposure_s"]))
        trig = int(state.get("trigger", 0)) if "trigger" in state else None
        if trig == 2:
            self._trig_rising.setChecked(True)
        elif trig == 1:
            self._trig_falling.setChecked(True)
        elif trig == 0:
            self._trig_none.setChecked(True)
        if "trigger_scanner" in state:
            self._trig_scanner.setChecked(bool(state["trigger_scanner"]))
        if "time_bins" in state and self._bins.findData(int(state["time_bins"])) >= 0:
            self._bins.setCurrentIndex(self._bins.findData(int(state["time_bins"])))
        if "frames" in state:
            self._frames.setValue(int(state["frames"]))
        if "pixel_markers" in state:
            self._pixmode.setCurrentIndex(0 if state["pixel_markers"] else 1)
        for key, chk in (("pol_pixel", self._pol_pixel), ("pol_line", self._pol_line), ("pol_frame", self._pol_frame)):
            if key in state:
                chk.setChecked(bool(state[key]))

    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(6, 6, 6, 6)

        box = QGroupBox("TCSPC data collection")
        form = QFormLayout(box)
        self._frame_lbl = QLabel("-")
        self._frame_lbl.setToolTip("Frame size and frame time from the BH Scanner panel (zoom / offset apply too)")
        form.addRow("Scanner frame", self._frame_lbl)
        self._format = QComboBox()
        self._format.addItem("FIFO image (FIFO_32M)", "fifo_image")
        self._format.addItem("FIFO (plain, markers via routing)", "fifo")
        self._format.setToolTip(
            "FIFO image: the module's FIFO imaging mode; pixel/line/frame clocks become markers and the "
            "hardware handles frames.\nFIFO: plain FIFO mode with markers 0-3 recorded through ROUTING_MODE "
            "(the mode the old FCS engine used). Same event stream and same binning either way."
        )
        form.addRow("Format", self._format)
        self._bins = QComboBox()
        for n in _TIME_BIN_CHOICES:
            self._bins.addItem(f"{n} bins" if n > 1 else "1 bin (intensity only)", n)
        self._bins.setCurrentIndex(_TIME_BIN_CHOICES.index(256))
        self._bins.setToolTip(
            "Time bins per pixel: the 12-bit micro time (4096 channels) scaled down. Binned in software; "
            "large cubes are kept as uint16 (saturating at 65535) to save RAM."
        )
        self._bins.currentIndexChanged.connect(self._update_size_note)
        form.addRow("Time bins", self._bins)
        # --- exposure: whole frames, or a collection time (rounded up to whole frames)
        exp = QHBoxLayout()
        self._exp_frames = QRadioButton("Frames")
        self._exp_frames.setChecked(True)
        self._exp_time = QRadioButton("Time")
        self._exp_group = QButtonGroup(self)
        self._exp_group.addButton(self._exp_frames)
        self._exp_group.addButton(self._exp_time)
        self._frames = QSpinBox()
        self._frames.setRange(1, 100000)
        self._frames.setValue(1)
        self._frames.setToolTip("Number of whole scanner frames to accumulate into the image")
        self._exposure_s = QDoubleSpinBox()
        self._exposure_s.setRange(0.01, 36000.0)
        self._exposure_s.setDecimals(2)
        self._exposure_s.setValue(10.0)
        self._exposure_s.setSuffix(" s")
        self._exposure_s.setToolTip(
            "FIFO image: rounded up to whole scanner frames (15 s at 0.679 s per frame = 23 frames, "
            "as in SPCM), the same for every detector. Plain FIFO: the module's COLLECT_TIME."
        )
        self._exposure_s.setEnabled(False)
        self._exp_frames.toggled.connect(lambda on: (self._frames.setEnabled(on), self._exposure_s.setEnabled(not on)))
        exp.addWidget(self._exp_frames)
        exp.addWidget(self._frames)
        exp.addWidget(self._exp_time)
        exp.addWidget(self._exposure_s)
        exp.addStretch(1)
        expw = QWidget()
        expw.setLayout(exp)
        form.addRow("Exposure", expw)

        # --- start trigger
        trg = QHBoxLayout()
        self._trig_none = QRadioButton("none")
        self._trig_none.setChecked(True)
        self._trig_rising = QRadioButton("EXT - rising")
        self._trig_falling = QRadioButton("EXT - falling")
        self._trig_group = QButtonGroup(self)
        for b in (self._trig_none, self._trig_rising, self._trig_falling):
            self._trig_group.addButton(b)
            trg.addWidget(b)
        self._trig_none.setToolTip("Collection starts when Acquire is pressed")
        self._trig_rising.setToolTip("Modules arm on Acquire and start collecting on a rising edge at the trigger input (TRIGGER = 2)")
        self._trig_falling.setToolTip("Modules arm on Acquire and start collecting on a falling edge at the trigger input (TRIGGER = 1)")
        self._trig_scanner = QCheckBox("scanner waits too")
        self._trig_scanner.setToolTip(
            "Also make the scanner wait for the same pulse (GVD SCAN_TRIGGER; needs FPGA > B0 and the "
            "pulse wired to the scanner's trigger input). Off: the scanner runs freely and the modules "
            "start at the first frame after the trigger."
        )
        trg.addStretch(1)
        trgw = QWidget()
        trgw.setLayout(trg)
        form.addRow("Start trigger", trgw)
        form.addRow("", self._trig_scanner)  # own row: keeps the panel narrow
        self._pixmode = QComboBox()
        self._pixmode.addItem("Pixel markers", True)
        self._pixmode.addItem("Macro time in line", False)
        self._pixmode.setToolTip(
            "How photons are assigned to pixels: count pixel-clock markers since the line marker, "
            "or divide the macro time since the line marker by the pixel time."
        )
        form.addRow("Pixel assignment", self._pixmode)
        pol = QHBoxLayout()
        self._pol_pixel = QCheckBox("pixel")
        self._pol_line = QCheckBox("line")
        self._pol_frame = QCheckBox("frame")
        for c in (self._pol_pixel, self._pol_line, self._pol_frame):
            c.setToolTip("Checked = active high. Default: all active low, matching the GVD default.")
            pol.addWidget(c)
        pol.addStretch(1)
        polw = QWidget()
        polw.setLayout(pol)
        form.addRow("Clock active high", polw)
        self._size_note = QLabel("")
        form.addRow("", self._size_note)
        layout.addWidget(box)

        # private Output box (folder, base name, files); the control panel replaces it with its shared one
        self.output = OutputSettings(folder=Path.home() / "Documents" / "bh_fifo", base_name="fifo")
        layout.addWidget(self.output)

        ctrl = QHBoxLayout()
        self._acquire_btn = QPushButton("Acquire")
        self._acquire_btn.clicked.connect(self.acquire)
        ctrl.addWidget(self._acquire_btn)
        self._abort_btn = QPushButton("Abort")
        self._abort_btn.clicked.connect(self.abort)
        ctrl.addWidget(self._abort_btn)
        ctrl.addStretch(1)
        layout.addLayout(ctrl)

        # fixed height: no layout jumps
        self._status = StatusLabel("Acquire uses the connected scanner and connects the SPC modules if needed.")
        layout.addWidget(self._status)
        layout.addStretch(1)
        # fields shrink with the column instead of forcing a horizontal scrollbar
        for combo in (self._format, self._bins, self._pixmode):
            combo.setMinimumWidth(110)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(8)
        for spin in (self._frames, self._exposure_s):
            spin.setMinimumWidth(70)
        wrap_in_scroll_area(self, content)

    # ------------------------------------------------------------------ #
    def prepare(self) -> bool:
        """Make sure the sessions an acquisition needs are open (there is no connect button).

        The scanner must have been connected in the BH Scanner panel: its
        frame size, zoom and offset are what gets recorded. The SPC modules
        are connected on demand: through :attr:`spc_connector` when the panel
        lives in the control panel (the rates panel's Connect, so the rate
        display and the DCC come up too and the detectors can be powered),
        otherwise directly.
        """
        if not self._gvd.is_open:
            self._set_status("Connect the scanner first (Connect in the BH Scanner panel).", error=True)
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
        self._acq = FifoImagingAcquisition(self._spc, self._gvd)  # for the modules active right now
        return True

    def _gvd_mod(self) -> int:
        return self._gvd.active_modules[0].index

    def refresh_frame(self) -> tuple[int, int, float]:
        """Show the scanner's current frame size / frame time and the cube size ("-" if not connected)."""
        if not self._gvd.is_open:
            self._frame_lbl.setText("- (scanner not connected)")
            self._size_note.setText("")
            return 0, 0, 0.0
        fx, fy = self._gvd.get_frame_size(self._gvd_mod())
        ft = 0.0
        try:
            info = self._gvd.scan_info(self._gvd_mod())
            ft = info.frame_time + info.y_flyback_time
        except Exception:
            pass
        self._frame_lbl.setText(f"{fx} x {fy}" + (f", {ft:.3f} s / frame" if ft > 0 else ""))
        self._update_size_note()
        return fx, fy, ft

    def _update_size_note(self, *_a) -> None:
        try:
            if not hasattr(self, "_size_note") or not self._gvd.is_open:  # also called while the UI is built
                return
            fx, fy = self._gvd.get_frame_size(self._gvd_mod())
        except Exception:
            return
        bins = int(self._bins.currentData())
        mb = cube_bytes(fx, fy, bins) / 2**20
        dt = cube_dtype_for(fx, fy, bins).name
        n = len(self._spc.active_modules) if self._spc.is_open else 0
        self._size_note.setText(f"cube: {mb:.0f} MiB per module" + (f" x {n}" if n else "") + f" ({dt})")
        self._size_note.setStyleSheet("color: #d9534f;" if mb > 1024 else "")

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        try:
            self.refresh_frame()
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    def acquire(self) -> None:
        if self._thread is not None:
            return
        if not self.prepare():
            return
        try:
            fx, fy, ft = self.refresh_frame()
            pol = (0x1 if self._pol_line.isChecked() else 0) | (0x2 if self._pol_frame.isChecked() else 0)
            pol |= 0x4 if self._pol_pixel.isChecked() else 0
            out_dir = Path(self._dir_edit.text())
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            base = self._base_edit.text().strip() or "fifo"
            labels = {m.index: m.label for m in self._spc.active_modules}
            raw_paths = {}
            if self._save_spc.isChecked():
                raw_paths = {m: out_dir / f"{base}_{stamp}_{labels.get(m, f'M{m + 1}')}.spc" for m in self._acq.modules}
            self._stem = (out_dir, base, stamp)
            trigger = TRIGGER_ACTIVE_HIGH if self._trig_rising.isChecked() else (
                TRIGGER_ACTIVE_LOW if self._trig_falling.isChecked() else TRIGGER_NONE
            )
            cfg = FifoImagingConfig(
                size_x=fx,
                size_y=fy,
                time_bins=int(self._bins.currentData()),
                n_frames=self._frames.value(),
                exposure_mode="time" if self._exp_time.isChecked() else "frames",
                exposure_s=self._exposure_s.value(),
                format=str(self._format.currentData()),
                trigger=trigger,
                trigger_scanner=self._trig_scanner.isChecked(),
                trace_bin_s=live_bus().trace_bin_s,
                use_pixel_markers=bool(self._pixmode.currentData()),
                raw_spc_paths=raw_paths,
                scan_polarity=pol,
                pixel_time_s=None if bool(self._pixmode.currentData()) else self._gvd.scan_info(self._gvd_mod()).pixel_time,
                frame_time_s=ft,
                # the simulated scanner never reports the end of its frame sequence
                finish_on_time=bool(getattr(self._gvd, "is_simulation", False)),
            )
            self._acq.configure(cfg)
            if self._save_sdt.isChecked() or self._save_npz.isChecked() or self._save_spc.isChecked():
                out_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self._set_status(f"Start failed: {e}", error=True)
            return
        self._worker = _AcqWorker(self._acq)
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
        exposure = f"{cfg.n_frames} frame(s)" if cfg.exposure_mode == "frames" else f"{cfg.exposure_s:g} s"
        if cfg.exposure_mode == "time" and cfg.format == "fifo_image" and ft > 0:
            exposure += f" (whole frames of {ft:.3f} s)"
        trig = "" if cfg.trigger == TRIGGER_NONE else " (waiting for external trigger)"
        self._set_status(f"Acquiring {exposure} at {fx} x {fy} x {cfg.time_bins} bins{trig}...")
        self._thread.start()

    def abort(self) -> None:
        """Abort button: stop at once, the data is dropped."""
        if self._worker is not None:
            self._worker.stop()

    def finish_early(self) -> None:
        """End a running acquisition after the frame in progress, keeping the data (Stop scan)."""
        if self._thread is not None and self._acq is not None:
            self._acq.finish_early()
            self._set_status("Stop scan: finishing the frame in progress, then saving...")

    def set_blocked(self, reason: str | None) -> None:
        """Keep Acquire off while something else uses the SPC modules (a running preview)."""
        self._blocked = reason
        self._set_running(self.is_running)

    def _on_progress(self, stage: str, d: dict) -> None:
        usage = d.get("fifo_usage", -1.0)
        u = f", FIFO {usage * 100:.0f}%" if usage >= 0 else ""
        self._set_status(f"{stage}: frame {d.get('frames', 0)}, {d.get('photons', 0):,} photons{u}")
        if "intensity" in d:
            self._show(d["intensity"])
        if "live" in d:
            labels = {m.index: m.label for m in self._spc.active_modules}
            live_bus().update.emit({"source": "TCSPC data collection", "labels": labels, "modules": d["live"]})

    def _on_done(self, image: FifoImage) -> None:
        self.last_image = image
        self._show(image.intensity)
        labels = {m.index: m.label for m in self._spc.active_modules}
        saved: list[Path] = list(image.raw_files.values())
        clipped_total = 0
        try:
            if self._save_sdt.isChecked() or self._save_npz.isChecked():
                out_dir, base, stamp = self._stem
                if self._save_sdt.isChecked() and self._acq is not None:
                    # one .sdt for all detectors (a data block per module, M1 first), as SPCM saves it
                    p = out_dir / f"{base}_{stamp}.sdt"
                    clipped_total += self._acq.save_sdt_all(p, image)
                    saved.append(p)
                if self._save_npz.isChecked():
                    for m in image.cubes:
                        p = out_dir / f"{base}_{stamp}_{labels.get(m, f'M{m + 1}')}.npz"
                        save_cube_npz(p, image, m)
                        saved.append(p)
        except Exception as e:
            self._set_status(f"Acquired, but saving failed: {e}", error=True)
            self.last_saved = saved
            return
        self.last_saved = saved
        def _frames(m: int) -> str:
            whole, part = image.frames_complete.get(m, 0), image.partial_lines.get(m, 0)
            return f"{whole} frame(s)" + (f" + {part} lines" if part else "")

        per_module = {m: _frames(m) for m in image.photons}
        if len(set(per_module.values())) == 1:  # the normal case: the same whole frames everywhere
            text = f"Done: {next(iter(per_module.values()))}, " + ", ".join(
                f"{labels.get(m, m)}: {n:,} photons" for m, n in image.photons.items()
            )
        else:
            text = "Done: " + ", ".join(
                f"{labels.get(m, m)}: {per_module[m]}, {n:,} photons" for m, n in image.photons.items()
            )
        text += f", {image.elapsed_s:.1f} s."
        if saved:
            text += f" Saved {len(saved)} file(s) to {saved[0].parent}."
        if image.raw_words:

            def _size(nbytes: int) -> str:
                return f"{nbytes / 2**20:.1f} MiB" if nbytes >= 2**20 else f"{nbytes / 2**10:.0f} KiB"

            text += " Raw .spc: " + ", ".join(
                f"{labels.get(m, m)} {_size(n * 2)}" for m, n in image.raw_words.items()
            ) + "."
        if clipped_total:
            text += f" {clipped_total} pixel-bins clipped to 65535 in .sdt."
        sat = sum(image.saturated.values())
        if sat:
            text += f" {sat} pixel-bins saturated in the uint16 cube."
        stale = sum(image.stale_words.values())
        if stale:
            text += f" {stale} stale FIFO words discarded before start."
        if image.stop_note:
            text += f" Stop: {image.stop_note}."
        if image.fifo_overflow:
            text += " FIFO OVERFLOW: data lost, reduce count rate."
        if image.timed_out:
            text = "WARNING, exposure did not end the documented way (data kept). " + text
        self._set_status(text, error=image.fifo_overflow or image.timed_out)
        if image.live:
            live_bus().update.emit({"source": "TCSPC data collection (done)", "labels": labels, "modules": image.live})

    def _on_finished(self) -> None:
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(3000)
        self._thread = None
        self._worker = None
        self._set_running(False)

    # ------------------------------------------------------------------ #
    def _show(self, intensity: dict[int, np.ndarray]) -> None:
        # one layer per detector, shared with the preview ("BH M1", "BH M2", ...)
        labels = {m.index: m.label for m in self._spc.active_modules}
        for mod, img in intensity.items():
            update_image_layer(self._viewer, f"BH {labels.get(mod, f'M{mod + 1}')}", img)

    def _set_running(self, running: bool) -> None:
        # settings can be prepared at any time; Acquire connects what is missing
        blocked = getattr(self, "_blocked", None)
        self._acquire_btn.setEnabled(not running and not blocked)
        self._acquire_btn.setToolTip(blocked or "")
        self._abort_btn.setEnabled(running)
        if running != getattr(self, "_was_running", False):
            self._was_running = running
            self.running_changed.emit(running)
        for w in (self._bins, self._pixmode, self._pol_pixel, self._pol_line, self._pol_frame, self._format,
                  self._exp_frames, self._exp_time, self._trig_none, self._trig_rising,
                  self._trig_falling, self._trig_scanner):
            w.setEnabled(not running)
        if not self._output_shared:  # the shared box is locked by the control panel
            self.output.set_running(running)
        self._frames.setEnabled(not running and self._exp_frames.isChecked())
        self._exposure_s.setEnabled(not running and self._exp_time.isChecked())

    @property
    def is_running(self) -> bool:
        return self._thread is not None

    def _set_status(self, text: str, error: bool = False) -> None:
        self._status.setText(text)
        self._status.setStyleSheet("color: #d9534f;" if error else "")
        panel_log.log(logging.WARNING if error else logging.INFO, "data collection: %s", text)

    def shutdown(self, wait_ms: int = 3000) -> None:
        """Abort a running acquisition and wait for its thread (panel closing, SPC disconnecting)."""
        self.abort()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(wait_ms)
            self._on_finished()  # synchronous: do not wait for the queued 'finished' signal

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)
