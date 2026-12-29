"""FIFO imaging: time-tagged photons with scan markers, binned into (Y, X, T).

No Qt in here.

Two acquisition formats:

* ``"fifo_image"`` - ``FIFO_32M`` ("FIFO imaging"): the scanner's pixel, line
  and frame clocks are recorded as marker entries; the module handles frames
  in hardware (marker 3 additionally enabled, as in the vendor example).
* ``"fifo"`` - ``ROUT_OUT`` (plain FIFO): same 32-bit event stream, markers
  0-3 enabled through ``ROUTING_MODE`` bits 8-11 (edges in bits 12-15); no
  frame handling in hardware. This is the mode the old FCS engine used.

Photons are read through the DLL's buffered photon stream
(``SPC_read_fifo_to_stream`` / ``SPC_get_photons_from_stream``, vendor
example part 5) and binned in numpy by :class:`PhotonBinner`:

* frame index  = number of frame markers seen so far,
* y            = line markers since the last frame marker, minus 1,
* x            = pixel markers since the last line marker, minus 1
                 (or, without pixel markers, macro time since the line marker
                 divided by the pixel time),
* t            = micro time (12 bit) scaled to the requested number of bins.

Exposure and stopping (manual, ``SPC_stop_measurement`` for FIFO_32M): the
scanner runs continuously; an exposure is always a whole number of frames,
the same for every module. A time exposure is converted to frames up front
(``ceil(exposure / frame time)``, which is also what SPCM ends up with); the
module's own collection timer is NOT used in FIFO imaging: on the instrument
it made one module stop in the middle of a frame while the other ran on. Each module is stopped on its own photon
stream: when its last wanted frame has begun ``SPC_stop_measurement`` is
called once, which only records the stop point; reading continues until the
next frame marker arrives in that module's stream, then it is called a
second time to stop collection. Photons after that marker are not binned.
In plain FIFO mode the first call stops immediately, so the stop is
requested after the frame marker that ends the last wanted frame (frames),
or the module's collection timer ends the measurement (time). Before every
start the FIFO is read and discarded so no words from a previous run can
leak into the new one.

External trigger: TRIGGER = 1 (active low) / 2 (active high) on every module,
with the trigger-bus master/slave bits when several modules are used; the
scanner's SCAN_TRIGGER can be set the same way. While the modules report
SPC_WAIT_TRG the acquisition waits without timing out.

Saving:

* ``.sdt``: written by :mod:`pymmcore_bh_tcspc.sdt` in the layout SPCM uses
  for its own FIFO-image files (mode 13, ``FIFO_DATA | IMG_BLOCK``, zipped
  16-bit data), all modules in one file with one data block each, as SPCM
  saves them. The DLL's ``SPC_save_data_to_sdtfile`` is NOT used: it
  refuses FIFO modes and is limited to data that fits the module memory
  (describing the cube as a Scan In measurement only worked for small cubes).
  Counts above 65535 are clipped in the file.
* ``.npz``: the full cube plus metadata.
* ``.spc`` (raw events): the BH .spc format is one 32-bit header word (from
  ``SPC_get_fifo_init_vars``: macro-time clock, routing bits, marker flag)
  followed by the raw 32-bit FIFO words as the hardware emits them (photons
  and markers). When enabled, the stream keeps its buffers (no
  ``FREE_BUF_STREAM``), photons are extracted as usual, and completed stream
  buffers are copied out with ``SPC_get_buffer_from_stream`` (raw words) and
  freed; the last buffer is copied after the measurement. This is the
  vendor example's way of writing .spc files from a buffered stream. (Mixing
  ``SPC_get_data_from_stream`` or ``SPC_add_data_to_stream`` with photon
  extraction on one stream does not work: they share the read position.)
  Such files load in SPCM ("Convert FIFO files") and in ``SPC_init_phot_stream``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Callable, Sequence

import numpy as np

from ._dll import spcm
from .gvd import GVD, GVDParam
from .scope_meta import as_text, npz_fields, snapshot
from .spc import PHOTON_DTYPE, SPC, SPCParam

__all__ = [
    "FifoImage",
    "FifoImagingAcquisition",
    "FifoImagingConfig",
    "PhotonBinner",
    "TIME_BIN_CHOICES",
    "cube_bytes",
    "cube_dtype_for",
    "save_cube_npz",
]

MICRO_TIME_BITS = 12  # SPC-150 micro time 0..4095
MAX_TIME_BINS = 4096  # = 2**MICRO_TIME_BITS, the finest histogram the ADC allows
TIME_BIN_CHOICES = (1, 4, 16, 64, 256, 1024, 2048, 4096)
FORMATS = ("fifo_image", "fifo")
_WORDS_PER_PHOTON = 2
_READ_WORDS = 2_000_000  # 16-bit words per FIFO read call (4 MB)
_EXTRACT_PHOTONS = 500_000
# cubes larger than this (as uint32) are stored as uint16 with saturation at 65535
_UINT16_ABOVE_BYTES = 1 << 30
MAX_CUBE_BYTES = 4 << 30


def cube_dtype_for(size_x: int, size_y: int, time_bins: int) -> np.dtype:
    return np.dtype(np.uint16) if size_x * size_y * time_bins * 4 > _UINT16_ABOVE_BYTES else np.dtype(np.uint32)


def cube_bytes(size_x: int, size_y: int, time_bins: int) -> int:
    return size_x * size_y * time_bins * cube_dtype_for(size_x, size_y, time_bins).itemsize


TRIGGER_NONE = 0
TRIGGER_ACTIVE_LOW = 1  # "EXT falling"
TRIGGER_ACTIVE_HIGH = 2  # "EXT rising"
_TRIGGER_BUS_MASTER = 0x3000
_TRIGGER_BUS_SLAVE = 0x1000


@dataclass
class FifoImagingConfig:
    size_x: int = 512
    size_y: int = 512
    time_bins: int = 256
    n_frames: int = 1
    exposure_mode: str = "frames"  # "frames": n_frames whole frames; "time": exposure_s (whole frames)
    exposure_s: float = 1.0
    format: str = "fifo_image"  # "fifo_image" (FIFO_32M) or "fifo" (ROUT_OUT + markers)
    trigger: int = TRIGGER_NONE  # 0 none, 1 external active low, 2 external active high
    trigger_scanner: bool = False  # also let the scanner wait for the trigger (SCAN_TRIGGER)
    trace_bin_s: float = 0.01  # live intensity trace bin (0 disables)
    use_pixel_markers: bool = True
    scan_polarity: int = 0  # bit0 line, bit1 frame, bit2 pixel active high; matches GVD default
    pixel_time_s: float | None = None  # needed when use_pixel_markers is False
    macro_time_clk: int = 0  # 0 = internal (25/50 ns); >0 = SYNC-derived
    stop_on_overflow: bool = False
    timeout_s: float = 0.0  # 0 = derived from the scanner frame time
    frame_time_s: float = 0.0  # informational / timeout
    # Finish after n_frames * frame time (+ margin) even if the scanner never
    # reports the end of its sequence. Needed with the simulated GVD, which
    # never sets GVD_EOF_SEQ; on hardware the sequence-done flag is used.
    finish_on_time: bool = False
    raw_spc_paths: dict[int, Path] = field(default_factory=dict)  # module -> .spc file to write

    def validate(self) -> None:
        if self.time_bins < 1 or self.time_bins > MAX_TIME_BINS or self.time_bins & (self.time_bins - 1):
            raise ValueError(f"time_bins must be a power of two in 1..{MAX_TIME_BINS}")
        if self.n_frames < 1:
            raise ValueError("n_frames must be >= 1")
        if self.format not in FORMATS:
            raise ValueError(f"format must be one of {FORMATS}")
        if self.exposure_mode not in ("frames", "time"):
            raise ValueError("exposure_mode must be 'frames' or 'time'")
        if self.exposure_mode == "time" and self.exposure_s <= 0:
            raise ValueError("exposure_s must be > 0")
        if self.trigger not in (TRIGGER_NONE, TRIGGER_ACTIVE_LOW, TRIGGER_ACTIVE_HIGH):
            raise ValueError("trigger must be 0 (none), 1 (active low) or 2 (active high)")
        if not self.use_pixel_markers and not self.pixel_time_s:
            raise ValueError("pixel_time_s is required when not using pixel markers")
        nbytes = cube_bytes(self.size_x, self.size_y, self.time_bins)
        if nbytes > MAX_CUBE_BYTES:
            raise ValueError(
                f"cube of {nbytes / 2**30:.1f} GiB per module is too large; reduce time bins or frame size"
            )

    @property
    def cube_dtype(self) -> np.dtype:
        return cube_dtype_for(self.size_x, self.size_y, self.time_bins)


@dataclass
class FifoImage:
    cubes: dict[int, np.ndarray]  # module -> (Y, X, T) uint32 (uint16 for very large cubes)
    intensity: dict[int, np.ndarray]  # module -> (Y, X) uint32
    frames: dict[int, int]  # frame markers seen per module
    photons: dict[int, int]  # photons binned per module
    photons_total: dict[int, int]  # all photon entries seen per module (incl. outside the image)
    fifo_overflow: bool
    elapsed_s: float
    config: FifoImagingConfig
    mt_clock_0p1ns: dict[int, float] = field(default_factory=dict)  # macro-time tick, 0.1 ns units
    mt_resol: dict[int, int] = field(default_factory=dict)  # raw DLL mt_clock (fs on the SPC-QC-104), for .sdt
    tick_s: dict[int, float] = field(default_factory=dict)  # macro-time tick in seconds
    raw_files: dict[int, Path] = field(default_factory=dict)  # module -> .spc written
    raw_words: dict[int, int] = field(default_factory=dict)  # module -> 16-bit words written
    saturated: dict[int, int] = field(default_factory=dict)  # module -> pixel-bins clipped (uint16 cubes)
    timing: dict[int, dict[str, float]] = field(default_factory=dict)  # module -> marker-derived times (s)
    lines: dict[int, int] = field(default_factory=dict)  # module -> line markers seen
    overruns: dict[int, int] = field(default_factory=dict)  # module -> FIFO overrun entries
    scan_clocks: int = 0
    stale_words: dict[int, int] = field(default_factory=dict)  # module -> FIFO words discarded before start
    stop_note: str = ""  # how the measurement was ended
    triggered: bool = False  # an external trigger was waited for
    live: dict[int, dict] = field(default_factory=dict)  # module -> final live snapshot (histogram, trace)
    timed_out: bool = False  # the exposure did not end the documented way; data kept, see stop_note
    end_state: int = 0  # last SPC_test_state bits (OR of all modules)
    frames_complete: dict[int, int] = field(default_factory=dict)  # module -> whole frames in the cube
    partial_lines: dict[int, int] = field(default_factory=dict)  # module -> lines of an unfinished last frame (0 = none)
    target_frames: int = 0  # whole frames wanted (0 = not frame-limited: plain FIFO by time)
    # module -> {"sync": (min, max), "cfd": ..., "tac": ..., "adc": ...} in counts/s, sampled while acquiring
    rates: dict[int, dict[str, tuple[float, float]]] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    # scope state when the result was made (HWP angle, est. power, ...): see scope_meta
    scope: dict[str, float | int | str | bool] = field(default_factory=snapshot)


class PhotonBinner:
    """Stateful marker tracking + binning of photon stream chunks into a cube."""

    def __init__(
        self,
        size_x: int,
        size_y: int,
        time_bins: int,
        use_pixel_markers: bool = True,
        pixel_mt: float = 0.0,
        dtype=np.uint32,
        max_frames: int | None = None,
        first_pix: int = 0,
        first_line: int = 0,
    ):
        self.size_x, self.size_y, self.time_bins = int(size_x), int(size_y), int(time_bins)
        # lead-in of every line / frame (GVD ScanInfo.first_pix / first_line), skipped when the
        # scanner reports one. The GVD-120 reports 0 at every size and zoom tried: it shifts the
        # line pulse to compensate galvo lag, so the image starts at the first pixel clock after
        # the line marker; its pixel clock then runs on through the x flyback (170 clocks per
        # 128-pixel line at zoom 8), and those trailing clocks fall outside size_x and are dropped
        self.first_pix = max(int(first_pix), 0)
        self.first_line = max(int(first_line), 0)
        self.use_pixel_markers = use_pixel_markers
        self.max_frames = max_frames  # photons of frames beyond this index are ignored
        self.pixel_mt = float(pixel_mt)  # pixel time in macro-time ticks (time-based mode)
        self.cube = np.zeros((self.size_y, self.size_x, self.time_bins), dtype=dtype)
        self._max = int(np.iinfo(self.cube.dtype).max)
        self.saturated = 0
        self.frames = 0  # frame markers seen
        self.lines_total = 0
        self.pixels_total = 0
        self._lines_at_frame = 0  # lines_total when the last frame marker arrived
        self._pixels_at_line = 0  # pixels_total when the last line marker arrived
        self._mt_at_line = 0  # macro time of the last line marker
        self.photons_binned = 0
        self.photons_seen = 0
        self.markers_seen = 0
        self.overflow_entries = 0
        self._shift = MICRO_TIME_BITS - int(np.log2(self.time_bins))
        # marker macro times (ticks) for the .sdt description: first two frame,
        # line and pixel markers, and the last entry seen
        self.frame_marks: list[int] = []
        self.line_marks: list[int] = []
        self.pixel_marks: list[int] = []
        self.last_mt = 0
        # live views (all photons regardless of position): micro-time histogram and
        # an intensity trace of photons per macro-time bin (bin set by set_trace_bin)
        self.hist_micro = np.zeros(1 << MICRO_TIME_BITS, dtype=np.uint64)
        self.trace_bin_ticks = 0  # 0 = trace disabled
        self.trace = np.zeros(0, dtype=np.uint32)
        self.trace_max_bins = 1_000_000

    def set_trace_bin(self, seconds: float, mt_clock_0p1ns: float) -> None:
        tick = max(mt_clock_0p1ns, 1) * 1e-10
        self.trace_bin_ticks = max(int(round(seconds / tick)), 1)

    def live_snapshot(self, mt_clock_0p1ns: float) -> dict:
        """Copies of the live histogram / trace for display (cheap: a few thousand values).

        The histogram is delivered with the acquisition's number of time bins
        (the 12-bit micro time summed into ``time_bins`` channels), so the live
        plot matches the cube being recorded.
        """
        hist = self.hist_micro
        if self.time_bins < hist.size:
            hist = hist.reshape(self.time_bins, -1).sum(axis=1)
        return {
            "hist_micro": hist.copy(),
            "trace": self.trace.copy(),
            "trace_bin_s": self.trace_bin_ticks * mt_clock_0p1ns * 1e-10,
            "end_time_s": self.last_mt * mt_clock_0p1ns * 1e-10,
            "photons": self.photons_seen,
        }

    def add(self, entries: np.ndarray) -> None:
        if entries.size == 0:
            return
        flags = entries["flags"].astype(np.uint32)
        mt = entries["mtime"].astype(np.int64)
        is_f = (flags & spcm.MARK_2) != 0
        is_l = (flags & spcm.MARK_1) != 0
        is_p = (flags & spcm.MARK_0) != 0
        is_ph = (flags & (spcm.INV_PH | spcm.MARK_0 | spcm.MARK_1 | spcm.MARK_2 | spcm.MARK_3)) == 0
        self.overflow_entries += int(np.count_nonzero(flags & spcm.FI_OVR))
        self.markers_seen += int(np.count_nonzero(is_f | is_l | is_p))
        self.photons_seen += int(np.count_nonzero(is_ph))
        self.last_mt = int(mt[-1])
        for marks, mask in ((self.frame_marks, is_f), (self.line_marks, is_l), (self.pixel_marks, is_p)):
            if len(marks) < 2:
                idx = np.flatnonzero(mask)[: 2 - len(marks)]
                marks.extend(int(v) for v in mt[idx])

        # live histogram / trace over every valid photon
        if np.any(is_ph):
            micro = entries["micro_time"][is_ph].astype(np.int64)
            self.hist_micro += np.bincount(np.clip(micro, 0, self.hist_micro.size - 1), minlength=self.hist_micro.size).astype(np.uint64)
            if self.trace_bin_ticks:
                bins = mt[is_ph] // self.trace_bin_ticks
                hi = int(bins.max())
                if hi < self.trace_max_bins:
                    if hi >= self.trace.size:
                        self.trace = np.concatenate([self.trace, np.zeros(hi + 1 - self.trace.size, dtype=np.uint32)])
                    self.trace += np.bincount(bins, minlength=self.trace.size).astype(np.uint32)[: self.trace.size]

        # frame index of every entry (frames counted from 1 at the first frame marker)
        frame_idx = self.frames + np.cumsum(is_f)
        lines_total = self.lines_total + np.cumsum(is_l)
        lines_at_frame = np.maximum.accumulate(np.where(is_f, lines_total, self._lines_at_frame))
        y = lines_total - lines_at_frame - 1 - self.first_line  # < 0 before the first image line

        if self.use_pixel_markers:
            pixels_total = self.pixels_total + np.cumsum(is_p)
            pixels_at_line = np.maximum.accumulate(np.where(is_l, pixels_total, self._pixels_at_line))
            x = pixels_total - pixels_at_line - 1 - self.first_pix
        else:
            mt_at_line = np.maximum.accumulate(np.where(is_l, mt, self._mt_at_line))
            x = np.floor((mt - mt_at_line) / max(self.pixel_mt, 1e-9)).astype(np.int64) - self.first_pix
            pixels_total = None

        valid = is_ph & (frame_idx >= 1) & (y >= 0) & (y < self.size_y) & (x >= 0) & (x < self.size_x)
        if self.max_frames is not None:
            valid &= frame_idx <= self.max_frames
        if np.any(valid):
            t = entries["micro_time"][valid].astype(np.int64) >> self._shift
            np.clip(t, 0, self.time_bins - 1, out=t)
            flat = (y[valid] * self.size_x + x[valid]) * self.time_bins + t
            idx, counts = np.unique(flat, return_counts=True)
            view = self.cube.reshape(-1)
            new = view[idx].astype(np.int64) + counts
            over = new > self._max
            if np.any(over):
                self.saturated += int(np.count_nonzero(over))
                new[over] = self._max
            view[idx] = new.astype(self.cube.dtype)
            self.photons_binned += int(valid.sum())

        # carry state
        self.frames = int(frame_idx[-1])
        self.lines_total = int(lines_total[-1])
        self._lines_at_frame = int(lines_at_frame[-1])
        if self.use_pixel_markers:
            self.pixels_total = int(pixels_total[-1])
            self._pixels_at_line = int(pixels_at_line[-1])
        else:
            self._mt_at_line = int(mt_at_line[-1])

    @property
    def intensity(self) -> np.ndarray:
        return self.cube.sum(axis=2, dtype=np.uint32) if self.time_bins > 1 else self.cube[:, :, 0].astype(np.uint32)

    @property
    def frames_complete(self) -> int:
        """Whole frames in the cube: frames closed by the next frame marker, at most ``max_frames``."""
        if self.max_frames is not None and self.frames > self.max_frames:
            return self.max_frames
        return max(self.frames - 1, 0)  # the last marker opened a frame that was never closed

    @property
    def partial_lines(self) -> int:
        """Lines binned from a last frame that was not finished (0 = the cube holds whole frames only).

        A partial frame gives the top of the image more exposure than the rest.
        """
        if self.frames < 1 or (self.max_frames is not None and self.frames > self.max_frames):
            return 0
        return min(self.lines_total - self._lines_at_frame, self.size_y)

    def timing(self, mt_clock_0p1ns: float) -> dict[str, float]:
        """Marker-derived times in seconds for the .sdt description block."""
        tick = mt_clock_0p1ns * 1e-10

        def delta(marks: list[int]) -> float:
            return (marks[1] - marks[0]) * tick if len(marks) >= 2 else 0.0

        return {
            "first_frame_time_s": self.frame_marks[0] * tick if self.frame_marks else 0.0,
            "frame_time_s": delta(self.frame_marks),
            "line_time_s": delta(self.line_marks),
            "pixel_time_s": delta(self.pixel_marks),
            "end_time_s": self.last_mt * tick,
        }


class FifoImagingAcquisition:
    """Drive SPC modules in FIFO (imaging) mode while the scanner runs N frames."""

    def __init__(self, spc: SPC, gvd: GVD, modules: Sequence[int] | None = None, gvd_module: int | None = None):
        self._spc = spc
        self._gvd = gvd
        self._modules = list(modules) if modules is not None else [m.index for m in spc.active_modules]
        if not self._modules:
            raise RuntimeError("no active SPC modules")
        self._gm = gvd_module if gvd_module is not None else gvd.active_modules[0].index
        self.config = FifoImagingConfig()
        self._configured = False
        self._abort = False
        self._finish_early = False

    @property
    def modules(self) -> list[int]:
        return list(self._modules)

    # ------------------------------------------------------------------ #
    def configure(self, cfg: FifoImagingConfig) -> None:
        cfg.validate()
        self._pending_trigger = cfg.trigger
        s = self._spc
        # ROUTING_MODE (SPCM DLL manual, SPC-150): bits 8-11 = record markers 0-3 in FIFO mode,
        # bits 12-15 = active edge (0 falling, 1 rising) of markers 0-3 in FIFO mode, bit 6/7 =
        # marker-3 options in FIFO_32M. Bits 0-5 are not documented and are left untouched.
        # Marker 0 = pixel, 1 = line, 2 = frame; SCAN_POLARITY has bit 0 line, bit 1 frame, bit 2 pixel.
        pol = cfg.scan_polarity
        edge_bits = ((pol >> 2) & 1) << 12 | (pol & 1) << 13 | ((pol >> 1) & 1) << 14
        for m in self._modules:
            s.stop_measurement(m)
            s.stop_measurement(m)
            s.enable_sequencer(m, 0)
            if cfg.format == "fifo_image":
                s.set_parameter(m, SPCParam.MODE, spcm.MODE_FIFO_32M)
                # FIFO_32M: markers 0-2 are the scan clocks with SCAN_POLARITY edges; marker 3
                # additionally recorded (vendor example)
                rout = int(s.get_parameter(m, SPCParam.ROUTING_MODE)) | 0x800
                s.set_parameter(m, SPCParam.ROUTING_MODE, rout)
                s.set_parameter(m, SPCParam.SCAN_POLARITY, pol & 0xFF)
                s.set_parameter(m, SPCParam.PIXEL_CLOCK, 1 if cfg.use_pixel_markers else 0)
            else:
                s.set_parameter(m, SPCParam.MODE, spcm.MODE_ROUT_OUT)
                # plain FIFO: record markers 0-3 (bits 8-11) with the chosen active edges (bits 12-15)
                rout = int(s.get_parameter(m, SPCParam.ROUTING_MODE)) & 0x00FF
                rout |= 0x0F00 | edge_bits
                s.set_parameter(m, SPCParam.ROUTING_MODE, rout)
                s.set_parameter(m, SPCParam.SCAN_POLARITY, pol & 0xFF)
            # ADC resolution = micro-time resolution of the photon stream. Match the requested
            # time bins (SPCM's FIFO-image sample: 256 channels = 8 bits); the ini default (8 bits)
            # would otherwise quantize a 4096-bin cube to every 16th channel. Valid: 0/2/4, 6..12.
            bits = int(np.log2(cfg.time_bins))
            if bits > 4 and bits % 2:
                bits += 1  # 11 bits (2048) is not accepted: use 12
            s.set_parameter(m, SPCParam.ADC_RESOLUTION, min(bits, MICRO_TIME_BITS))
            s.set_parameter(m, SPCParam.IMG_SIZE_X, cfg.size_x)
            s.set_parameter(m, SPCParam.IMG_SIZE_Y, cfg.size_y)
            s.set_parameter(m, SPCParam.IMG_ROUT_X, 1)
            s.set_parameter(m, SPCParam.IMG_ROUT_Y, 1)
            s.set_parameter(m, SPCParam.MACRO_TIME_CLK, cfg.macro_time_clk)
            s.set_parameter(m, SPCParam.STOP_ON_OVFL, 1 if cfg.stop_on_overflow else 0)
            if cfg.exposure_mode == "time" and cfg.format != "fifo_image":
                # plain FIFO: the module's collection timer ends the measurement
                s.set_parameter(m, SPCParam.STOP_ON_TIME, 1)
                s.set_parameter(m, SPCParam.COLLECT_TIME, cfg.exposure_s)
            else:
                # FIFO image: never the collection timer (it stopped a module mid-frame on the
                # instrument); a time exposure is counted in whole frames by acquire(), which also
                # moves COLLECT_TIME out of reach
                s.set_parameter(m, SPCParam.STOP_ON_TIME, 0)
            s.set_parameter(m, SPCParam.TRIGGER, self._trigger_word(m))
            if hasattr(s, "enable_tdc_inputs"):
                s.enable_tdc_inputs(m)  # SPC-QC-104: inputs are off unless switched on
        self.config = cfg
        self._configured = True
        # cleared here (caller's thread), not in acquire(): an abort issued right after the panel
        # started its worker thread must not be undone by the worker entering acquire() (the
        # exposure would run on and the widget's running QThread fail-fast the process on close)
        self._abort = False
        self._finish_early = False

    def _trigger_word(self, mod: int) -> int:
        """TRIGGER parameter: edge bits plus trigger-bus master/slave bits for multi-module use."""
        cfg = self.config if self._configured else None
        trig = cfg.trigger if cfg else TRIGGER_NONE
        # during configure() self.config is not yet replaced: read from the pending value
        trig = getattr(self, "_pending_trigger", trig)
        if trig == TRIGGER_NONE or len(self._modules) == 1:
            return trig
        if mod == self._modules[0]:
            return trig | _TRIGGER_BUS_MASTER  # master defines the edge
        return _TRIGGER_BUS_SLAVE  # slaves wait for the master

    def abort(self) -> None:
        """Stop at once and raise ``InterruptedError`` from :meth:`acquire` (the data is dropped)."""
        self._abort = True

    def finish_early(self) -> None:
        """End the exposure after the frame in progress; the data collected so far is kept.

        What "Stop scan" does during an acquisition: the frame being scanned
        is completed with the documented two-call stop, so the image holds
        whole frames, only fewer than asked for (reported in the status line).
        """
        self._finish_early = True

    def stop(self) -> None:
        for m in self._modules:
            try:
                self._spc.stop_measurement(m)
                self._spc.stop_measurement(m)
            except Exception:
                pass
        try:
            self._gvd.stop_scan(self._gm)
            self._gvd.state(self._gm, clear_flags=True)
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    def discard_fifo(self, mod: int, max_reads: int = 64) -> int:
        """Read and throw away whatever the FIFO still holds (words). Used before every start."""
        total = 0
        for _ in range(max_reads):
            words = self._spc.read_fifo(mod, _READ_WORDS)
            if words.size == 0:
                break
            total += int(words.size)
        return total

    def acquire(self, progress: Callable[[str, dict], None] | None = None) -> FifoImage:
        """Acquire the configured exposure while the scanner runs; bin every photon. Blocking."""
        if not self._configured:
            raise RuntimeError("configure() first")
        cfg, s, g, gm = self.config, self._spc, self._gvd, self._gm
        t0 = time.monotonic()
        if self._abort:
            raise InterruptedError("acquisition aborted before it started")
        frames_mode = cfg.exposure_mode == "frames"
        fifo_image = cfg.format == "fifo_image"

        # scanner: continuous frames (the frame marker ending the last frame must still arrive)
        g.stop_scan(gm)
        g.state(gm, clear_flags=True)
        g.set_parameter(gm, GVDParam.LIMIT_SCAN, 0)
        scan_trigger = 0
        if cfg.trigger != TRIGGER_NONE and cfg.trigger_scanner:
            try:
                fpga = g.version(gm)
            except Exception:
                fpga = 0
            if fpga > 0x200:  # scan trigger needs FPGA > B0 (vendor example)
                scan_trigger = cfg.trigger
        try:
            g.set_parameter(gm, GVDParam.SCAN_TRIGGER, scan_trigger)
        except Exception:
            pass
        info = g.prepare_scan_curve(gm)
        frame_time = (info.frame_time + info.y_flyback_time) or cfg.frame_time_s or 1.0
        pixel_mt = 0.0

        # Whole frames wanted, the same for every module. A time exposure in FIFO imaging is the
        # number of frames that covers it (15 s at 0.679 s per frame = 23 frames, as SPCM records).
        if frames_mode:
            target = cfg.n_frames
            reason = f"{target} frame(s) reached"
        elif fifo_image:
            target = max(int(np.ceil(cfg.exposure_s / frame_time - 1e-9)), 1)
            reason = f"{cfg.exposure_s:g} s = {target} frame(s) of {frame_time:.4g} s reached"
        else:
            target = 0  # plain FIFO by time: the collection timer stops the module, wherever the scan is
            reason = f"collection time {cfg.exposure_s:g} s expired"
        if fifo_image:
            # keep the collection timer far away: with it, one module left the measurement in the
            # middle of a frame while the other ran on (instrument, 2026-10-02)
            far = min(max(2.0 * target * frame_time + 60.0, 100.0), 100000.0)
            for m in self._modules:
                s.set_parameter(m, SPCParam.COLLECT_TIME, far)

        streams: dict[int, int] = {}
        binners: dict[int, PhotonBinner] = {}
        mt_clocks: dict[int, float] = {}
        mt_raw: dict[int, int] = {}
        raw_files: dict[int, BinaryIO] = {}
        raw_words: dict[int, int] = {m: 0 for m in self._modules}
        raw_written_bufs: dict[int, int] = {m: 0 for m in self._modules}  # stream buffers already saved
        stale: dict[int, int] = {}
        rate_ranges: dict[int, dict[str, tuple[float, float]]] = {}
        timed_out = False
        end_state = 0
        what = 0x1 | 0x4 | 0x8 | 0x10 | 0x20  # photons + markers 0-3
        stop_note = ""
        triggered = False
        try:
            for m in self._modules:
                fv = s.fifo_init_vars(m)
                mt_clocks[m] = fv.mt_clock_0p1ns
                mt_raw[m] = fv.mt_clock
                if not cfg.use_pixel_markers:
                    pt = cfg.pixel_time_s or info.pixel_time
                    pixel_mt = pt / fv.tick_s
                want_raw = m in cfg.raw_spc_paths
                stream_type = fv.stream_type | spcm.MARK_STREAM
                if not want_raw:
                    stream_type |= spcm.FREE_BUF_STREAM  # buffers freed once extracted
                streams[m] = s.init_buf_stream(fv.fifo_type, stream_type, what, fv.mt_clock, m)
                binners[m] = PhotonBinner(
                    cfg.size_x, cfg.size_y, cfg.time_bins, cfg.use_pixel_markers, pixel_mt,
                    dtype=cfg.cube_dtype, max_frames=target or None,
                    first_pix=getattr(info, "first_pix", 0), first_line=getattr(info, "first_line", 0),
                )
                binners[m].set_trace_bin(cfg.trace_bin_s, fv.mt_clock_0p1ns)
                if want_raw:
                    p = Path(cfg.raw_spc_paths[m])
                    p.parent.mkdir(parents=True, exist_ok=True)
                    f = open(p, "wb")
                    f.write(np.array([fv.spc_header], dtype="<u4").tobytes())  # .spc header word
                    raw_files[m] = f
                    raw_words[m] = 2
                # nothing from a previous run may leak into this one
                stale[m] = self.discard_fifo(m)

            for m in self._modules:
                s.clear_rates(m)
                s.start_measurement(m)
            g.start_scan(gm)

            n_frames_total = target or max(int(cfg.exposure_s / frame_time) + 1, 1)
            timeout = cfg.timeout_s or (frame_time * (n_frames_total + 2) + 10.0)
            t_scan = time.monotonic()
            deadline = t_scan + timeout
            finish_at = (t_scan + frame_time * n_frames_total * 1.2 + 0.5) if cfg.finish_on_time else None
            overflow = False
            mods = self._modules
            # Every module is stopped on its own stream: run -> stopping (stop point recorded, the
            # frame in progress is being finished) -> done (collection stopped). Watching one
            # module for all of them left the other one running (instrument, 2026-10-02).
            phase = {m: "run" for m in mods}
            how = {m: "" for m in mods}  # how each module's measurement ended (-> stop_note)
            t_stop = {m: 0.0 for m in mods}
            last_data = {m: t_scan for m in mods}
            scanner_stopped = False
            ended_on_sim_time = False
            finished_early = False
            last_report = 0.0
            last_rate_sample = 0.0
            idle_limit = max(2.0 * frame_time, 0.5)  # no data for this long after the stop request = finished
            stop_grace = max(3.0 * frame_time, 2.0)  # longest wait for the frame marker after the stop request
            drain_limit = 5.0  # after the last stop the FIFOs are drained until empty, at most this long
            drain_deadline = 0.0
            timed_out = False
            end_state = 0
            b0 = binners[mods[0]]
            while True:
                any_data = False
                state_all = 0
                states: dict[int, int] = {}
                for m in mods:
                    st = s.test_state(m)
                    states[m] = st
                    state_all |= st
                    if st & spcm.SPC_FOVFL:
                        overflow = True
                    if not (st & spcm.SPC_FEMPTY):
                        if self._pump(m, streams[m], binners[m]):
                            any_data = True
                            last_data[m] = time.monotonic()
                            if m in raw_files:
                                self._save_completed_buffers(m, streams[m], raw_files[m], raw_words, raw_written_bufs)
                now = time.monotonic()
                end_state = state_all
                waiting_trigger = bool(state_all & spcm.SPC_WAIT_TRG)
                if waiting_trigger:
                    triggered = True
                    deadline = now + timeout  # do not time out while the hardware waits for the trigger

                sim_end = finish_at is not None and now >= finish_at
                if self._finish_early and not finished_early:
                    # the user ends the exposure: the frame in progress becomes the last wanted one
                    finished_early = True
                    target = max(min(b.frames for b in binners.values()), 1)
                    for b in binners.values():
                        b.max_frames = target
                    reason = f"stopped by the user after frame {target}"
                for m in mods:
                    if phase[m] == "done":
                        continue
                    st, b = states[m], binners[m]
                    armed = bool(st & spcm.SPC_ARMED)
                    if phase[m] == "run" and fifo_image:
                        # FIFO image: request the stop once the last wanted frame has begun in this
                        # module's stream; collection goes on until the 2nd call.
                        want = b.frames >= target
                        # 0x2000 is SPC_WAIT_FR in FIFO_32M only: the collection timer expired and the
                        # module recorded its stop point by itself. A stop call in that state is the
                        # 2nd one and ends the measurement at once, in the middle of the frame.
                        timer = bool(st & spcm.SPC_WAIT_FR)
                        if want or sim_end:
                            if not timer:
                                s.stop_measurement(m)  # 1st call: stop point recorded
                            how[m] = (reason if want else "elapsed time (simulation)") + ", stop requested"
                            ended_on_sim_time = ended_on_sim_time or not want
                        elif timer:
                            # not expected (STOP_ON_TIME off, COLLECT_TIME out of reach): keep whole
                            # frames anyway by finishing the one in progress
                            b.max_frames = max(b.frames, 1)
                            how[m] = (
                                f"collection timer expired in frame {b.frames} of {target} "
                                f"(SPC_WAIT_FR, state 0x{st:04x}), finishing that frame"
                            )
                            timed_out = True
                        else:
                            continue
                        phase[m] = "stopping"
                        t_stop[m] = now
                    elif phase[m] == "run":
                        # plain FIFO: a stop call stops at once, so wait for the marker that ends the
                        # last wanted frame (frames), or for the collection timer to disarm the module
                        if finished_early:
                            want = True  # plain FIFO stops at once; the data so far is kept
                        elif frames_mode:
                            want = b.frames >= target + 1
                        else:
                            want = not armed and not waiting_trigger and now - t_scan > 0.05
                        if want or sim_end:
                            s.stop_measurement(m)
                            how[m] = (reason if want else "elapsed time (simulation)") + ", measurement stopped"
                            ended_on_sim_time = ended_on_sim_time or not want
                            phase[m] = "done"
                    else:
                        # stopping (FIFO image): 2nd call once the frame marker that closes the last
                        # wanted frame has been read from this module, or the module disarmed, or
                        # nothing arrives any more
                        closed = b.max_frames is not None and b.frames > b.max_frames
                        idle = now - last_data[m] > idle_limit
                        forced = not (closed or idle or not armed) and now - t_stop[m] > stop_grace
                        if closed or idle or forced or not armed:
                            s.stop_measurement(m)  # 2nd call: collection stopped
                            phase[m] = "done"
                            if closed:
                                how[m] += ", frame completed, measurement stopped"
                            elif forced:
                                # never lose the exposure over a missing marker: stop and keep the data
                                how[m] += (
                                    f"; no frame marker within {stop_grace:.1f} s of the stop request "
                                    f"(state 0x{st:04x}, frame markers read {b.frames}), stopped anyway"
                                )
                                timed_out = True
                            elif not armed:
                                how[m] += ", module disarmed, measurement stopped"
                            else:
                                how[m] += ", no more data, measurement stopped"

                all_done = all(p == "done" for p in phase.values())
                if all_done and not scanner_stopped:
                    g.stop_scan(gm)
                    g.state(gm, clear_flags=True)
                    scanner_stopped = True
                    drain_deadline = now + drain_limit
                elif scanner_stopped and (not any_data or now > drain_deadline):
                    break  # FIFOs drained (or the bounded drain time is up)

                if self._abort:
                    raise InterruptedError("acquisition aborted")
                if not all_done and now > deadline:
                    # never throw the exposure away: stop everything, drain, and return what was
                    # collected with a note (the panel still saves the files and shows the note)
                    timed_out = True
                    for m in mods:
                        s.stop_measurement(m)
                        s.stop_measurement(m)
                        if phase[m] != "done":
                            how[m] += (
                                f"; TIMEOUT after {timeout:.0f} s in phase {phase[m]} (frame markers read "
                                f"{binners[m].frames}, state 0x{states[m]:04x}), stopped and data kept"
                            )
                            phase[m] = "done"
                if now - last_rate_sample > 0.5:
                    last_rate_sample = now
                    for m in mods:
                        self._track_rates(m, now, rate_ranges)
                if progress and now - last_report > 0.5:
                    last_report = now
                    stopping = any(p == "stopping" for p in phase.values())
                    progress(
                        "waiting for trigger" if waiting_trigger else ("finishing frame" if stopping else "acquiring"),
                        {
                            "frames": b0.frames,
                            "photons": b0.photons_seen,
                            "fifo_usage": _safe_usage(s, mods[0]),
                            "intensity": {mm: bb.intensity for mm, bb in binners.items()},
                            "live": {mm: bb.live_snapshot(mt_clocks[mm]) for mm, bb in binners.items()},
                        },
                    )
                if not any_data:
                    time.sleep(0.005)

            notes = [how[m] for m in mods if how[m]]
            if len(set(notes)) <= 1:
                stop_note = notes[0] if notes else ""
            else:
                stop_note = "; ".join(f"M{m + 1}: {how[m]}" for m in mods if how[m])

            # final drain (FIFO already stopped), then the remaining raw buffers
            for m in self._modules:
                for _ in range(64):
                    if not self._pump(m, streams[m], binners[m]):
                        break
                if m in raw_files:
                    self._save_completed_buffers(m, streams[m], raw_files[m], raw_words, raw_written_bufs, all_=True)

            # the image must hold the same whole number of frames for every module; say so if not
            if target and not ended_on_sim_time:
                got = {m: (binners[m].frames_complete, binners[m].partial_lines) for m in mods}
                if any(c != target or p for c, p in got.values()):
                    timed_out = True
                    stop_note += "; frames in the image: " + ", ".join(
                        f"M{m + 1} {c}" + (f" + {p} lines" if p else "") for m, (c, p) in got.items()
                    ) + f" (wanted {target})"
        finally:
            for m in self._modules:
                try:
                    s.stop_measurement(m)
                except Exception:
                    pass
            for h in streams.values():
                try:
                    s.close_phot_stream(h)
                except Exception:
                    pass
            for f in raw_files.values():
                try:
                    f.close()
                except Exception:
                    pass
            try:
                g.stop_scan(gm)
                g.state(gm, clear_flags=True)
            except Exception:
                pass

        from .point_fifo import _ensure_rates

        _ensure_rates(s, self._modules, rate_ranges)
        return FifoImage(
            cubes={m: b.cube for m, b in binners.items()},
            intensity={m: b.intensity for m, b in binners.items()},
            frames={m: b.frames for m, b in binners.items()},
            photons={m: b.photons_binned for m, b in binners.items()},
            photons_total={m: b.photons_seen for m, b in binners.items()},
            fifo_overflow=overflow or any(b.overflow_entries for b in binners.values()),
            elapsed_s=time.monotonic() - t0,
            config=cfg,
            mt_clock_0p1ns=mt_clocks,
            mt_resol=mt_raw,
            tick_s={m: v * 1e-10 for m, v in mt_clocks.items()},
            raw_files={m: Path(cfg.raw_spc_paths[m]) for m in raw_files},
            raw_words={m: n for m, n in raw_words.items() if m in raw_files},
            saturated={m: b.saturated for m, b in binners.items()},
            timing={m: b.timing(mt_clocks[m]) for m, b in binners.items()},
            lines={m: b.lines_total for m, b in binners.items()},
            overruns={m: b.overflow_entries for m, b in binners.items()},
            scan_clocks=self._safe_scan_clocks(),
            stale_words=stale,
            stop_note=stop_note,
            triggered=triggered,
            live={m: b.live_snapshot(mt_clocks[m]) for m, b in binners.items()},
            timed_out=timed_out,
            end_state=end_state,
            frames_complete={m: b.frames_complete for m, b in binners.items()},
            partial_lines={m: b.partial_lines for m, b in binners.items()},
            target_frames=target,
            rates=rate_ranges,
        )

    def _track_rates(self, mod: int, now: float, ranges: dict[int, dict[str, tuple[float, float]]]) -> None:
        """Fold the module's current count rates into ``ranges`` (min, max per rate) for the .sdt.

        ``SPC_read_rates`` restarts the DLL's rate integration, so two pollers
        starve each other. When someone else is polling (the rates panel) its
        latest values are taken from the session's cache; the DLL is asked
        directly only when the cache is stale.
        """
        s = self._spc
        rates = None
        try:
            cached = getattr(s, "last_rates", {}).get(mod)
            if cached is not None and now - cached[0] < 2.0:
                rates = cached[1]
            else:
                rates = s.read_rates(mod)
        except Exception:
            return
        if rates is None:
            return
        cur = ranges.setdefault(mod, {})
        for key in ("sync", "cfd", "tac", "adc"):
            v = float(getattr(rates, key))
            lo, hi = cur.get(key, (v, v))
            cur[key] = (min(lo, v), max(hi, v))

    def _safe_scan_clocks(self) -> int:
        try:
            return self._spc.scan_clock_state(self._modules[0])
        except Exception:
            return 0

    def _pump(self, mod: int, hndl: int, binner: PhotonBinner) -> bool:
        """Move FIFO data into the stream, extract and bin. True if any data arrived."""
        n_words, _ = self._spc.read_fifo_to_stream(hndl, mod, _READ_WORDS)
        if n_words:
            self._drain_stream(hndl, binner)
        return bool(n_words)

    def _save_completed_buffers(
        self,
        mod: int,
        hndl: int,
        raw: BinaryIO,
        raw_words: dict[int, int],
        written: dict[int, int],
        all_: bool = False,
    ) -> None:
        """Append finished stream buffers (raw FIFO words) to the .spc file and free them.

        While acquiring only buffers before the current one are taken (the
        current one is still being appended to); at the end all of them.
        """
        s = self._spc
        n_buf = int(s.stream_info(hndl).no_of_buf)
        last = n_buf if all_ else max(n_buf - 1, 0)
        for b in range(written[mod], last):
            words = s.buffer_from_stream(hndl, b, free=True)
            if words.size:
                raw.write(words.tobytes())
                raw_words[mod] += int(words.size)
            written[mod] = b + 1

    def _drain_stream(self, hndl: int, binner: PhotonBinner) -> None:
        while True:
            entries, code = self._spc.photons_from_stream(hndl, _EXTRACT_PHOTONS)
            if entries.size:
                binner.add(entries)
            if code != 0 or entries.size < _EXTRACT_PHOTONS:
                break

    # ------------------------------------------------------------------ #
    # saving
    # ------------------------------------------------------------------ #
    def measure_info(self, mod: int) -> np.ndarray:
        """MEASURE_INFO record for module ``mod`` built from its current DLL parameters."""
        from .sdt import measure_info_from_parameters

        s = self._spc
        data = s.get_parameters(mod)
        params = {name: getattr(data, name) for name, _ in type(data)._fields_}
        info = next((m for m in s.active_modules if m.index == mod), None)
        module_type = info.module_type if info else spcm.M_SPC150
        serial = info.serial_no if info else ""
        try:
            fpga = s.version(mod)
        except Exception:
            fpga = 0
        return measure_info_from_parameters(
            module_type=module_type, serial_no=serial, fpga_version=fpga, params=params
        )

    def _sdt_part(self, mod: int, cube: np.ndarray, image: FifoImage | None) -> dict:
        """Module ``mod``'s cube and description for the .sdt writer."""
        from .sdt import fifo_image_part

        cfg = self.config
        pol = cfg.scan_polarity
        timing = (image.timing.get(mod, {}) if image else {}) or {}
        frame_time = timing.get("frame_time_s", 0.0)
        # SPCM's "current frame / line": frames accumulated and the line reached in the last one
        # (23 and 512 for 23 whole frames); a frame that was not finished counts with its lines
        whole = image.frames_complete.get(mod, 0) if image else 0
        partial = image.partial_lines.get(mod, 0) if image else 0
        if image is None:
            collect = 0.0
        elif cfg.exposure_mode == "time":
            collect = cfg.exposure_s
        else:
            collect = cfg.n_frames * (frame_time or cfg.frame_time_s)
        return fifo_image_part(
            cube,
            self.measure_info(mod),
            module_index=mod,
            mt_clock_0p1ns=(image.mt_clock_0p1ns.get(mod, 0) if image else 0),
            mt_resol=(image.mt_resol.get(mod) if image else None),
            photons=(image.photons.get(mod, 0) if image else int(cube.sum())),
            frames=whole + (1 if partial else 0),
            lines=(partial or cube.shape[0]) if image else 0,
            collect_time_s=collect,
            end_time_s=timing.get("end_time_s", 0.0),
            frame_time_s=frame_time,
            line_time_s=timing.get("line_time_s", 0.0),
            pixel_time_s=timing.get("pixel_time_s", 0.0) or (cfg.pixel_time_s or 0.0),
            first_frame_time_s=timing.get("first_frame_time_s", 0.0),
            polarity=(pol & 1, (pol >> 1) & 1, (pol >> 2) & 1),
            pixel_markers=cfg.use_pixel_markers,
            scan_clocks=(image.scan_clocks if image else 0),
            overruns=(image.overruns.get(mod, 0) if image else 0),
            rates=(image.rates.get(mod) if image else None),
        )

    def save_sdt(self, mod: int, cube: np.ndarray, path: str | Path, image: FifoImage | None = None) -> int:
        """Write ``cube`` (Y, X, T) as a FIFO-image .sdt for module ``mod`` alone (SPCM layout).

        Returns the number of pixel-bins clipped to 65535 (the .sdt stores 16-bit counts).
        """
        from .sdt import write_fifo_images_sdt

        write_fifo_images_sdt(
            path,
            [self._sdt_part(mod, cube, image)],
            contents=f"Results from FIFO_IMAGE measurement ({self.config.format}), {cube.shape[1]}x{cube.shape[0]}x{cube.shape[2]}",
        )
        return int(np.count_nonzero(cube > 65535))

    def save_sdt_all(self, path: str | Path, image: FifoImage) -> int:
        """Write every module's cube into ONE .sdt, one data block per module, as SPCM does.

        Readers (SPCM, ``sdtfile``) return the blocks in module order: M1, M2, ...
        Returns the number of pixel-bins clipped to 65535.
        """
        from .sdt import write_fifo_images_sdt

        mods = sorted(image.cubes)
        cube = image.cubes[mods[0]]
        write_fifo_images_sdt(
            path,
            [self._sdt_part(m, image.cubes[m], image) for m in mods],
            contents=(
                f"Results from FIFO_IMAGE measurement ({self.config.format}), {len(mods)} module(s), "
                f"{cube.shape[1]}x{cube.shape[0]}x{cube.shape[2]}"
                + (f"; scope: {as_text(image.scope)}" if image.scope else "")
            ),
        )
        return int(sum(np.count_nonzero(image.cubes[m] > 65535) for m in mods))


def save_cube_npz(path: str | Path, image: FifoImage, mod: int) -> None:
    """Lossless sidecar: the cube plus acquisition metadata."""
    cfg = image.config
    np.savez_compressed(
        path,
        cube=image.cubes[mod],
        intensity=image.intensity[mod],
        module=mod,
        frames=image.frames[mod],  # frame markers read
        frames_complete=image.frames_complete.get(mod, 0),  # whole frames in the cube
        partial_lines=image.partial_lines.get(mod, 0),  # lines of an unfinished last frame (0 = none)
        photons=image.photons[mod],
        size_x=cfg.size_x,
        size_y=cfg.size_y,
        time_bins=cfg.time_bins,
        n_frames=cfg.n_frames,
        format=cfg.format,
        mt_clock_0p1ns=image.mt_clock_0p1ns.get(mod, 0),
        tick_s=image.tick_s.get(mod, image.mt_clock_0p1ns.get(mod, 0) * 1e-10),
        timestamp=image.timestamp,
        **npz_fields(image.scope),
    )


def _safe_usage(s: SPC, mod: int) -> float:
    try:
        return s.fifo_usage(mod)
    except Exception:
        return -1.0
