"""Preview section of the scanner panel.

Runs the scanner continuously and lets the SPC modules histogram in Scan Sync
In mode; the summed intensity of each module is shown as its own napari image
layer ("BH M1", "BH M2", ...), updated in place. Like SPCM's display the
preview is continuous: the modules are armed once and keep accumulating, the
memory is read at the display interval without re-arming, and the counts can
be cleared with Reset or automatically every N seconds.

The section has its own frame size (default 256 x 256): it is pushed to the
scanner while the preview runs and the scanner's own frame size / zoom (used
for data collection) are restored afterwards.

Acquisition runs in a worker thread (:class:`_LiveWorker`); the DLL locks in
the SPC / GVD sessions serialize it against the other panels.
"""

from __future__ import annotations

import logging

import time
from typing import Protocol

import numpy as np
from qtpy.QtCore import QObject, Qt, QThread, Signal
from qtpy.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ._common import StatusLabel, contrast_set_by_user, resume_auto_contrast, update_image_layer
from ._live import live_bus
from ._settings import init_panel, panel_log
from ..gvd import FRAME_SIZES, GVD, GVDParam
from ..scan_sync import ADC_RESOLUTIONS, ScanFrame, ScanSyncAcquisition, ScanSyncConfig, memory_ok
from ..spc import SIMULATION_INI, SPC

_BIN_LABELS = {bits: f"{1 << bits} bins" if bits else "1 (intensity)" for bits in ADC_RESOLUTIONS}
DEFAULT_PREVIEW_SIZE = 256
# SPCM's preview settings for a 256 x 256 frame of 0.339 s: collection time 0.271 s (one frame per
# cycle) with Repeat (every displayed frame fresh, no accumulation)
DEFAULT_COLLECT_S = 0.27
DEFAULT_RESTART_S = 0.27
# 16 time bins by default so the live arrival-time histogram is available during the preview
# (256 x 256 x 16 = 1M words; the SPC-150 scan memory holds 4M, i.e. up to 64 bins at 256 x 256);
# 1 bin = intensity only. 32 bins is not an ADC resolution the module accepts.
DEFAULT_ADC_RESOLUTION = 4
LIVE_TRACE_POINTS = 600


class _LiveWorker(QObject):
    """Acquires frames in a loop on a QThread.

    ``continuous=False``: each frame is a full clear / arm / accumulate / read cycle (Snap).
    ``continuous=True``: clear once, then run accumulation cycles of ``interval_s``
    back to back without clearing (SPCM's Accumulate over Cycles) until stopped;
    :meth:`reset` clears the counts, and ``restart_s > 0`` clears them
    automatically at that period.
    """

    frame_ready = Signal(object)  # ScanFrame
    failed = Signal(str)
    finished = Signal()
    progress = Signal(str)

    def __init__(
        self,
        acq: ScanSyncAcquisition,
        n_frames: int | None,
        continuous: bool = False,
        interval_s: float = 0.5,
        restart_s: float = 0.0,
    ):
        super().__init__()
        self._acq = acq
        self._n = n_frames
        self._continuous = continuous
        self._interval = interval_s
        self._restart = restart_s
        self._stop = False
        self._reset = False

    def stop(self) -> None:
        self._stop = True
        self._acq.abort()

    def reset(self) -> None:
        self._reset = True

    def set_interval(self, seconds: float) -> None:
        self._interval = max(0.02, float(seconds))
        self._acq.set_collect_time(self._interval)  # next cycle

    def set_restart(self, seconds: float) -> None:
        self._restart = max(0.0, float(seconds))

    def run(self) -> None:
        count = 0
        try:
            if self._continuous:
                self._acq.set_collect_time(self._interval)
                self._acq.start_continuous()
                t_acc = time.monotonic()
                while not self._stop:
                    if self._reset or (self._restart > 0 and time.monotonic() - t_acc >= self._restart):
                        self._reset = False
                        self._acq.reset_continuous()
                        t_acc = time.monotonic()
                    self.frame_ready.emit(self._acq.read_continuous(progress=self.progress.emit))
            else:
                while not self._stop and (self._n is None or count < self._n):
                    frame = self._acq.acquire_frame(progress=self.progress.emit)
                    count += 1
                    self.frame_ready.emit(frame)
        except InterruptedError:
            pass
        except Exception as e:  # report and end the loop
            self.failed.emit(f"{type(e).__name__}: {e}")
        finally:
            self.finished.emit()


class PreviewViewer(Protocol):
    """The bit of napari.Viewer the preview needs (so tests can pass a stub)."""

    layers: object

    def add_image(self, data, **kwargs): ...


class PreviewPanel(QWidget):
    """Preview settings + Snap / Reset, embedded in the scanner panel.

    Requires an open GVD session (the scanner panel's). The SPC session is
    opened on demand (simulation ini when the scanner runs in simulation).
    """

    running_changed = Signal(bool)

    def __init__(
        self,
        napari_viewer=None,
        parent: QWidget | None = None,
        spc: SPC | None = None,
        gvd: GVD | None = None,
    ):
        super().__init__(parent)
        self._viewer = napari_viewer
        self._spc = spc if spc is not None else SPC.instance()
        self._gvd = gvd if gvd is not None else GVD.instance()
        self._acq: ScanSyncAcquisition | None = None
        # how the SPC modules get connected when a preview needs them (set by the control panel
        # to the rates panel's connect). None: open the SPC session directly.
        self.spc_connector = None
        self._thread: QThread | None = None
        self._worker: _LiveWorker | None = None
        self._layers: dict[int, object] = {}
        self._frames = 0
        self._t0 = 0.0
        self._frame_time_s = 0.0
        self._saved_scanner: tuple[tuple[int, int], float] | None = None  # (frame size, zoom) to restore
        self._restart_pending = False  # settings changed while running: start again after the stop
        self._continuous = False
        self._trace_hist: dict[int, list[int]] = {}  # module -> photons per cycle (live trace)
        self._prev_total: dict[int, int] = {}
        self.last_frame: ScanFrame | None = None
        self._build_ui()
        self.set_available(False)
        init_panel(self, napari_viewer)

    # ------------------------------------------------------------------ #
    # persisted settings
    # ------------------------------------------------------------------ #
    SETTINGS_KEY = "preview"

    def settings_state(self) -> dict:
        return {
            "frame_size": int(self._frame_size.currentData()),
            "time_bins_bits": int(self._bins.currentData()),
            "collect_s": self._collect.value(),
            "restart_s": self._restart.value(),
            "external_pixel_clock": bool(self._pixclk.currentData()),
            "pol_pixel": self._pol_pixel.isChecked(),
            "pol_line": self._pol_line.isChecked(),
            "pol_frame": self._pol_frame.isChecked(),
            "auto_contrast": self._auto_contrast.isChecked(),
        }

    def apply_settings_state(self, state: dict) -> None:
        if "frame_size" in state and self._frame_size.findData(int(state["frame_size"])) >= 0:
            self._frame_size.setCurrentIndex(self._frame_size.findData(int(state["frame_size"])))
        if "time_bins_bits" in state and self._bins.findData(int(state["time_bins_bits"])) >= 0:
            self._bins.setCurrentIndex(self._bins.findData(int(state["time_bins_bits"])))
        if "collect_s" in state:
            self._collect.setValue(float(state["collect_s"]))
        if "restart_s" in state:
            self._restart.setValue(float(state["restart_s"]))
        if "external_pixel_clock" in state:
            self._pixclk.setCurrentIndex(0 if state["external_pixel_clock"] else 1)
        for key, chk in (("pol_pixel", self._pol_pixel), ("pol_line", self._pol_line),
                         ("pol_frame", self._pol_frame), ("auto_contrast", self._auto_contrast)):
            if key in state:
                chk.setChecked(bool(state[key]))

    # ------------------------------------------------------------------ #
    # UI
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        box = QGroupBox("Preview settings")
        box.setToolTip(
            "Preview = SPC modules in Scan Sync In mode while the scanner runs continuously; the "
            "modules run accumulation cycles of 'Update every' seconds back to back without clearing "
            "the memory (SPCM's Accumulate over Cycles) and the summed intensity is shown after each."
        )
        grid = QGridLayout(box)  # two label/field pairs per row: compact enough to avoid scrolling
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self._frame_size = QComboBox()
        for n in FRAME_SIZES:
            self._frame_size.addItem(f"{n} x {n}", n)
        self._frame_size.setCurrentIndex(FRAME_SIZES.index(DEFAULT_PREVIEW_SIZE))
        self._frame_size.setToolTip(
            "Frame size used for the preview only. It is sent to the scanner while the preview runs "
            "and the scanner's own frame size (above, used for data collection) is restored afterwards."
        )
        self._frame_size.currentIndexChanged.connect(self._check_memory)
        self._bins = QComboBox()
        for bits in ADC_RESOLUTIONS:
            self._bins.addItem(_BIN_LABELS[bits], bits)
        self._bins.setCurrentIndex(ADC_RESOLUTIONS.index(DEFAULT_ADC_RESOLUTION))
        self._bins.setToolTip(
            "ADC resolution = time bins per pixel (the SPC-150 accepts 1, 4, 16, 64, 256, 1024, 4096). "
            "More bins give a finer arrival-time histogram in the BH Live panel (summed over all "
            "pixels); 1 bin is intensity only. X x Y x bins must fit the 4M-word scan memory: "
            "256 x 256 with up to 64 bins, 512 x 512 with 16, 128 x 128 with 256."
        )
        self._bins.currentIndexChanged.connect(self._check_memory)
        grid.addWidget(QLabel("Frame size"), 0, 0)
        grid.addWidget(self._frame_size, 0, 1)
        grid.addWidget(QLabel("Time bins"), 0, 2)
        grid.addWidget(self._bins, 0, 3)

        self._collect = QDoubleSpinBox()
        self._collect.setRange(0.05, 600.0)
        self._collect.setDecimals(2)
        self._collect.setSingleStep(0.1)
        self._collect.setValue(DEFAULT_COLLECT_S)
        self._collect.setSuffix(" s")
        self._collect.setToolTip(
            "Collection time of one cycle (COLLECT_TIME). The hardware rounds it up to whole scanner "
            "frames: keep it just below the frame time for one frame per update (SPCM's preview "
            "uses 0.271 s at a 0.339 s frame)."
        )
        self._collect.editingFinished.connect(self._on_collect_changed)
        self._restart = QDoubleSpinBox()
        self._restart.setRange(0.0, 3600.0)
        self._restart.setDecimals(2)
        self._restart.setSingleStep(0.1)
        self._restart.setValue(DEFAULT_RESTART_S)
        self._restart.setSpecialValueText("never")
        self._restart.setSuffix(" s")
        self._restart.setToolTip(
            "Clear the counts automatically at this period. At or below 'Update every' each displayed "
            "frame is fresh (SPCM's Repeat); 0 keeps accumulating (SPCM's Accumulate)."
        )
        self._restart.editingFinished.connect(self._on_restart_changed)
        grid.addWidget(QLabel("Update every"), 1, 0)
        grid.addWidget(self._collect, 1, 1)
        grid.addWidget(QLabel("Restart every"), 1, 2)
        grid.addWidget(self._restart, 1, 3)

        self._pixclk = QComboBox()
        self._pixclk.addItem("External", True)
        self._pixclk.addItem("Internal", False)
        self._pixclk.setToolTip("Pixel clock source: external = from the scanner (GVD), internal = SPC pixel timer")
        self._frame_lbl = QLabel("-")
        self._frame_lbl.setToolTip("Scanner frame time for the preview frame size (known once a preview has started)")
        grid.addWidget(QLabel("Pixel clock"), 2, 0)
        grid.addWidget(self._pixclk, 2, 1)
        grid.addWidget(QLabel("Frame time"), 2, 2)
        grid.addWidget(self._frame_lbl, 2, 3)

        pol = QHBoxLayout()
        self._pol_pixel = QCheckBox("pixel")
        self._pol_line = QCheckBox("line")
        self._pol_frame = QCheckBox("frame")
        for c in (self._pol_pixel, self._pol_line, self._pol_frame):
            c.setToolTip("Checked = active high (rising edge). Unchecked = active low.")
            pol.addWidget(c)
        self._auto_contrast = QCheckBox("auto contrast")
        self._auto_contrast.setChecked(True)
        self._auto_contrast.setToolTip(
            "Rescale the napari layer contrast to 0 .. image maximum after every update.\n"
            "Changing the contrast limits by hand (slider, histogram) switches this off for that\n"
            "layer and unticks the box; tick it again to rescale again."
        )
        self._auto_contrast.toggled.connect(self._on_auto_contrast_toggled)
        pol.addStretch(1)
        pol.addWidget(self._auto_contrast)
        active_lbl = QLabel("Active high")
        active_lbl.setToolTip("Polarity of the scan clocks: checked = active high (rising edge)")
        grid.addWidget(active_lbl, 3, 0)
        grid.addWidget(self._wrap(pol), 3, 1, 1, 3)

        ctrl = QHBoxLayout()
        self._snap_btn = QPushButton("Snap")
        self._snap_btn.setToolTip("One frame: arm, accumulate for 'Update every' seconds, read")
        self._snap_btn.clicked.connect(lambda: self.start(n_frames=1))
        ctrl.addWidget(self._snap_btn)
        self._reset_btn = QPushButton("Reset")
        self._reset_btn.setToolTip("Clear the accumulated counts and start over")
        self._reset_btn.clicked.connect(self.reset)
        ctrl.addWidget(self._reset_btn)
        self._info_lbl = QLabel("")
        ctrl.addWidget(self._info_lbl, 1)
        grid.addLayout(ctrl, 4, 0, 1, 4)
        for spin in (self._collect, self._restart):
            spin.setMinimumWidth(70)  # shrink with the column instead of overflowing it
        for combo in (self._frame_size, self._bins, self._pixclk):
            combo.setMinimumWidth(80)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(6)
        layout.addWidget(box)

        # settings changed while a preview runs take effect at once (restart with the new values),
        # like the scanner settings; numeric fields on Enter / focus change, dropdowns on selection
        for combo in (self._frame_size, self._bins, self._pixclk):
            combo.currentIndexChanged.connect(self._on_setting_changed)
        for chk in (self._pol_pixel, self._pol_line, self._pol_frame):
            chk.toggled.connect(self._on_setting_changed)

        self._status = StatusLabel()  # fixed height: no layout jumps as messages change
        layout.addWidget(self._status)

    @staticmethod
    def _wrap(layout) -> QWidget:
        w = QWidget()
        layout.setContentsMargins(0, 0, 0, 0)
        w.setLayout(layout)
        return w

    # ------------------------------------------------------------------ #
    # sessions
    # ------------------------------------------------------------------ #
    def prepare(self) -> bool:
        """Make sure the SPC session is open and an acquisition object exists."""
        if not self._gvd.is_open:
            self._set_status("Connect the scanner first.", error=True)
            return False
        try:
            if self.spc_connector is not None:
                # in the control panel: through the rates panel's Connect, so the rate display and
                # the DCC (detector power) come up with the SPC modules
                self.spc_connector()
                if not self._spc.is_open:
                    self._set_status("SPC modules not connected: see the status line of the rates panel.", error=True)
                    return False
            elif not self._spc.is_open:
                if self._gvd.is_simulation:
                    self._spc.ini_file = SIMULATION_INI
                mods = self._spc.open()
                if self._spc.is_simulation and len(mods) > 2:
                    self._spc.select_modules([m.index for m in mods[:2]])
        except Exception as e:
            self._set_status(f"SPC connect failed: {e}", error=True)
            return False
        if self._acq is None:
            try:
                self._acq = ScanSyncAcquisition(self._spc)
            except RuntimeError as e:  # ScanSyncUnsupported: SPC-QC-104
                self._set_status(f"Preview unavailable: {e}.", error=True)
                return False
        self._check_memory()
        return True

    def set_available(self, available: bool) -> None:
        """Enable the controls (scanner connected) or disable them."""
        self._available = available
        if not available:
            self._acq = None
            self._frame_lbl.setText("-")
        self._set_running(self.is_running)

    def _gvd_mod(self) -> int:
        return self._gvd.active_modules[0].index

    def _preview_size(self) -> int:
        return int(self._frame_size.currentData())

    def _show_frame_time(self) -> None:
        try:
            info = self._gvd.scan_info(self._gvd_mod())
            ft = info.frame_time + info.y_flyback_time
        except Exception:
            ft = 0.0
        self._frame_time_s = ft
        self._frame_lbl.setText(f"{ft:.3f} s / scanner frame" if ft > 0 else "-")

    def _apply_preview_frame_size(self) -> tuple[int, int]:
        """Push the preview frame size to the scanner, remembering what it had."""
        g, gm = self._gvd, self._gvd_mod()
        if self._saved_scanner is None:
            self._saved_scanner = (g.get_frame_size(gm), g.get_parameter(gm, GVDParam.ZOOM_FACTOR))
        fx, fy = g.set_frame_size(gm, self._preview_size())
        # frame size changes can clamp the zoom; keep the scanner panel's zoom if possible
        g.set_parameter(gm, GVDParam.ZOOM_FACTOR, self._saved_scanner[1])
        return fx, fy

    def scanner_settings_applied(self, frame_size: int, zoom: float) -> int:
        """The scanner panel is applying new settings while this preview runs.

        The scanner must keep scanning the *preview's* frame size (the SPC is
        binning that size; the panel's size would leave the SPC with the
        top-left corner of a bigger frame, seen on the instrument 2026-10-13
        when the zoom was changed during a preview), so the panel's frame
        size and zoom are stored for the restore after the preview instead.
        Returns the frame size the scanner must be given now.
        """
        if self._saved_scanner is not None:
            self._saved_scanner = ((int(frame_size), int(frame_size)), float(zoom))
        return self._preview_size()

    def scanner_reconfigured(self) -> None:
        """The scanner panel loaded a new scan curve during this preview: refresh the frame time."""
        self._show_frame_time()

    def _restore_scanner_frame_size(self) -> None:
        if self._saved_scanner is None or not self._gvd.is_open:
            self._saved_scanner = None
            return
        (fx, fy), zoom = self._saved_scanner
        self._saved_scanner = None
        g, gm = self._gvd, self._gvd_mod()
        g.set_frame_size(gm, fx, fy if fy != fx else None)
        g.set_parameter(gm, GVDParam.ZOOM_FACTOR, zoom)
        g.prepare_scan_curve(gm)

    def _check_memory(self, *_a) -> None:
        n = self._preview_size()
        bits = int(self._bins.currentData())
        ok = memory_ok(n, n, bits)
        self._info_lbl.setText("" if ok else f"{n} x {n} x {1 << bits} bins does not fit the SPC memory")
        self._info_lbl.setStyleSheet("color: #d9534f;" if not ok else "")

    def _on_collect_changed(self) -> None:
        if self._worker is not None:
            self._worker.set_interval(self._collect.value())
            return
        if self._acq and self._acq.mem is not None:
            try:
                self._acq.set_collect_time(self._collect.value())
            except Exception as e:
                self._set_status(f"COLLECT_TIME: {e}", error=True)

    def _on_restart_changed(self) -> None:
        if self._worker is not None:
            self._worker.set_restart(self._restart.value())

    def _on_setting_changed(self, *_a) -> None:
        """Frame size / bins / pixel clock / polarity changed: restart a running preview with them."""
        if self.is_running and self._worker is not None and self._continuous:
            self.restart()

    def restart(self) -> None:
        """Stop the running preview and start it again with the current settings."""
        if not self.is_running:
            return
        self._restart_pending = True
        self.stop()

    # ------------------------------------------------------------------ #
    # acquisition
    # ------------------------------------------------------------------ #
    def _config(self, fx: int, fy: int) -> ScanSyncConfig:
        pol = (0x1 if self._pol_line.isChecked() else 0) | (0x2 if self._pol_frame.isChecked() else 0)
        pol |= 0x4 if self._pol_pixel.isChecked() else 0
        return ScanSyncConfig(
            size_x=fx,
            size_y=fy,
            adc_resolution=int(self._bins.currentData()),
            collect_time_s=self._collect.value(),
            scan_polarity=pol,
            external_pixel_clock=bool(self._pixclk.currentData()),
        )

    def start(self, n_frames: int | None) -> None:
        """Start a preview: ``n_frames=None`` = continuous until :meth:`stop`, 1 = snap."""
        if self._thread is not None:
            return
        if getattr(self, "_blocked", False):
            # instrument, 10-14: a preview started during an acquisition switched the modules to
            # Scan Sync In under the running FIFO readout (SPC_read_fifo_to_stream -26)
            self._set_status("An acquisition is running: wait for it, or Stop scan to end it.", error=True)
            return
        if not self.prepare() or self._acq is None:
            return
        try:
            g, gm = self._gvd, self._gvd_mod()
            g.stop_scan(gm)
            g.state(gm, clear_flags=True)
            fx, fy = self._apply_preview_frame_size()
            cfg = self._config(fx, fy)
            self._acq.configure(cfg)
            # scanner: continuous frames with the scan curve loaded
            g.set_parameter(gm, GVDParam.LIMIT_SCAN, 0)
            g.prepare_scan_curve(gm)
            self._show_frame_time()
            g.start_scan(gm)
        except Exception as e:
            self._set_status(f"Preview start failed: {e}", error=True)
            try:
                self._restore_scanner_frame_size()
            except Exception:
                pass
            return
        self._frames = 0
        self._t0 = time.monotonic()
        continuous = n_frames is None
        self._continuous = continuous
        self._trace_hist.clear()
        self._prev_total.clear()
        live_bus().cleared.emit()
        self._worker = _LiveWorker(
            self._acq, n_frames, continuous=continuous, interval_s=self._collect.value(), restart_s=self._restart.value()
        )
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.frame_ready.connect(self._on_frame)
        self._worker.failed.connect(self._on_failed)
        self._worker.progress.connect(lambda s: self._set_status(f"{s}..."))
        self._worker.finished.connect(self._on_finished)
        self._set_running(True)
        self._set_status("Armed, waiting for the first frame clock...")
        self._thread.start()
        self.running_changed.emit(True)

    def stop(self) -> None:
        if self._worker is not None:
            self._worker.stop()

    def reset(self) -> None:
        if self._worker is not None:
            self._worker.reset()
            self._frames = 0
            self._t0 = time.monotonic()

    def _on_frame(self, frame: ScanFrame) -> None:
        self.last_frame = frame
        self._frames += 1
        self._show(frame)
        self._publish_live(frame)
        clocks = frame.scan_clocks
        clk = "clocks: " + (
            "unknown"
            if clocks < 0
            else ", ".join(n for b, n in ((1, "pixel"), (2, "line"), (4, "frame")) if clocks & b) or "none"
        )
        if frame.continuous:
            text = (
                f"cycle {frame.cycles}: accumulated {frame.accumulated_s:.1f} s; last cycle "
                f"wait {frame.wait_s:.2f} + measure {frame.measure_s:.2f} + read {frame.read_s:.2f} s, {clk}"
            )
        else:
            text = (
                f"snap: {frame.elapsed_s:.2f} s = wait {frame.wait_s:.2f} + "
                f"measure {frame.measure_s:.2f} + read {frame.read_s:.2f} s, {clk}"
            )
        ft = self._frame_time_s
        if ft and frame.collect_time_s > ft:
            n = int(np.ceil(frame.collect_time_s / ft))
            text += f" [{frame.collect_time_s:g} s = {n} frames of {ft:.3f} s; set below {ft:.3f} s for one frame per update]"
        self._set_status(text)

    def _publish_live(self, frame: ScanFrame) -> None:
        """Feed the BH Live panel: arrival-time histogram (cube summed over all pixels, only
        meaningful with more than one time bin) and photons per cycle as the intensity trace."""
        labels = {m.index: m.label for m in self._spc.active_modules}
        fresh = frame.cycles <= 1  # memory was cleared before this readout (snap, start or restart)
        modules: dict[int, dict] = {}
        for mod, cube in frame.cubes.items():
            hist = cube.sum(axis=(0, 1), dtype=np.uint64)
            total = int(hist.sum())
            per_cycle = total if fresh else total - self._prev_total.get(mod, 0)
            self._prev_total[mod] = total
            trace = self._trace_hist.setdefault(mod, [])
            trace.append(max(per_cycle, 0))
            del trace[:-LIVE_TRACE_POINTS]
            modules[mod] = {
                "hist_micro": hist,
                "trace": np.asarray(trace, dtype=np.float64),  # photon sums can exceed 32 bits
                "trace_bin_s": frame.collect_time_s,
                "end_time_s": frame.accumulated_s,
                "photons": total,
            }
        note = "" if frame.cubes and next(iter(frame.cubes.values())).shape[2] > 1 else " (1 time bin: no arrival times)"
        live_bus().update.emit({"source": f"preview{note}", "labels": labels, "modules": modules})

    def _on_failed(self, msg: str) -> None:
        self._set_status(msg, error=True)

    def _on_finished(self) -> None:
        self._finish()
        if self._restart_pending:
            self._restart_pending = False
            self.start(n_frames=None)

    def _finish(self) -> None:
        """Tear down the worker thread, stop hardware, restore the scanner. Idempotent."""
        if self._thread is None:
            return
        self._thread.quit()
        self._thread.wait(2000)
        self._thread = None
        self._worker = None
        try:
            if self._acq:
                self._acq.stop()
            if self._gvd.is_open:
                gm = self._gvd_mod()
                self._gvd.stop_scan(gm)
                self._gvd.state(gm, clear_flags=True)
            self._restore_scanner_frame_size()
        except Exception as e:
            self._set_status(f"Stop: {e}", error=True)
        self._set_running(False)
        self.running_changed.emit(False)

    # ------------------------------------------------------------------ #
    # display
    # ------------------------------------------------------------------ #
    def _show(self, frame: ScanFrame) -> None:
        if self._viewer is None:
            return
        # one layer per detector, shared with the data collection ("BH M1", "BH M2", ...)
        labels = {m.index: m.label for m in self._spc.active_modules}
        auto = self._auto_contrast.isChecked()
        hand_set = []
        for mod, img in frame.intensity.items():
            layer = update_image_layer(self._viewer, f"BH {labels.get(mod, f'M{mod + 1}')}", img, auto_contrast=auto)
            if auto and contrast_set_by_user(layer):
                hand_set.append(layer.name)
        if hand_set:
            # the user moved the contrast slider: the helper already left that layer alone; make
            # the box say so instead of looking ticked while nothing is rescaled any more
            self._auto_contrast.blockSignals(True)
            self._auto_contrast.setChecked(False)
            self._auto_contrast.blockSignals(False)
            self._set_status(
                f"Auto contrast off: contrast limits of {', '.join(hand_set)} were set by hand "
                "(tick 'auto contrast' to rescale again)."
            )

    def _on_auto_contrast_toggled(self, checked: bool) -> None:
        if checked:
            resumed = resume_auto_contrast(self._viewer)
            if resumed:
                self._set_status(f"Auto contrast on again for {', '.join(resumed)}.")

    def set_blocked(self, blocked: bool) -> None:
        """No preview while an acquisition uses the SPC modules (their mode would be changed under it)."""
        self._blocked = blocked
        self._set_running(self.is_running)

    def _set_running(self, running: bool) -> None:
        available = getattr(self, "_available", False)
        blocked = getattr(self, "_blocked", False)
        self._snap_btn.setEnabled(available and not running and not blocked)
        self._snap_btn.setToolTip("An acquisition is running" if blocked else "One frame: arm, accumulate for 'Update every' seconds, read")
        self._reset_btn.setEnabled(running)
        # every setting stays editable while a preview runs: a change restarts the preview
        for w in (self._bins, self._pixclk, self._pol_pixel, self._pol_line, self._pol_frame, self._frame_size,
                  self._collect, self._restart):
            w.setEnabled(available)

    @property
    def is_running(self) -> bool:
        return self._thread is not None

    def _set_status(self, text: str, error: bool = False) -> None:
        self._status.setText(text)
        self._status.setStyleSheet("color: #d9534f;" if error else "")
        panel_log.log(logging.WARNING if error else logging.INFO, "preview: %s", text)

    def shutdown(self, wait_ms: int = 3000) -> None:
        """Stop a running preview and wait for the worker (used when the panel closes)."""
        self._restart_pending = False
        self.stop()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(wait_ms)
            self._finish()  # synchronous: do not wait for the queued 'finished' signal

    def closeEvent(self, event) -> None:  # noqa: N802
        # a QThread still running when the widget is destroyed is fatal for Qt
        self.shutdown()
        super().closeEvent(event)


def intensity_to_uint16(img: np.ndarray) -> np.ndarray:
    """Clip a uint32 intensity image to uint16 (for viewers that need it)."""
    return np.clip(img, 0, np.iinfo(np.uint16).max).astype(np.uint16)
