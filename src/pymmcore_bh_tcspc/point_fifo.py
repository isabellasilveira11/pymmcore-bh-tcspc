"""Point measurement: the parked beam, time-tagged photons, no image.

No Qt in here.

What it is: the scanner is *parked* beforehand (BH Scanner panel: Park beam /
Park center / park at a pixel, or ``GVD.park_beam``) and the SPC modules
collect every photon from that spot for a set time in plain FIFO mode
(``ROUT_OUT``). The result per module is the raw photon stream (optionally a
BH ``.spc`` file), its micro-time histogram and an intensity trace (photons
per macro-time bin), and, with ``PointConfig.fcs`` on, the multi-tau
correlation curve ``G(tau) - 1`` per module plus the M1 x M2
cross-correlation (``fcs.py``), computed live from the photon macro times and
published in the live snapshot. Nothing is binned by position.

What it is NOT: :class:`~pymmcore_bh_tcspc.fifo_imaging.FifoImagingAcquisition`.
That engine owns the scanner (it stops it, prepares the scan curve and starts
a free-running scan before the first photon is read, which releases a park),
needs frame markers to end an exposure and bins by markers. This engine
**never calls the GVD scan functions**: the only scanner access is reading
its state (is the beam parked?) and its park offsets for the record. Starting
with the beam not parked is refused unless ``PointConfig.require_parked`` is
off (a script may want to measure wherever the mirrors are).

Exposure and stopping (manual: in plain FIFO mode ``SPC_stop_measurement``
stops at once, unlike FIFO_32M): ``STOP_ON_TIME = 1`` and ``COLLECT_TIME`` =
the exposure; the module's own collection timer ends the measurement and
``SPC_ARMED`` clears, after which one stop call tidies up. The FIFO is drained
after the stop and read-and-discarded before the start. If the module does
not disarm by itself the measurement is stopped from software after the
exposure plus a grace period and the data is kept, with a warning in the stop
note (never discarded). Stop from the panel ends the exposure early with the
data kept; Abort drops it.

External start trigger (``PointConfig.trigger``): the modules arm and wait for
a TTL edge on their trigger input (``TRIGGER`` = 1 active low / 2 active
high); with several modules the first one is the trigger-bus master and the
others slaves, so all start on the same edge and their macro times agree (a
software start clears each module's macro time in turn, a few 100 us apart).
``master_clock`` additionally puts every module on the first one's macro-time
clock (``MASTER_CLOCK = 1``). While the modules report ``SPC_WAIT_TRG`` the
exposure has not begun and nothing times out until ``trigger_timeout_s``;
``PointResult.triggered`` / ``trigger_wait_s`` record the wait.

Photon readout and ``.spc`` saving are the verified route of the imaging
engine (vendor example part 5): ``SPC_read_fifo_to_stream`` +
``SPC_get_photons_from_stream`` for the live statistics, and, when an
``.spc`` is wanted, a stream without ``FREE_BUF_STREAM`` whose finished
buffers are copied out with ``SPC_get_buffer_from_stream`` (raw FIFO words)
and freed. ``SPC_read_fifo`` +
``SPC_add_data_to_stream`` + photon extraction crashes the DLL, so the
owner's old engine's ``SPC_read_fifo`` + fwrite is not combined with a stream
here; the file content is the same (header word + raw words).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Callable, Sequence

import numpy as np

from ._dll import spcm
from .fcs import FCSCurve, MultiTauCorrelator, save_fcs_csv
from .gvd import GVD, GVDParam
from .scope_meta import as_text, npz_fields, snapshot
from .spc import SPC, SPCParam

__all__ = [
    "PointAcquisition",
    "PointConfig",
    "PointCounter",
    "PointResult",
    "HIST_BIN_CHOICES",
    "TRIGGER_NONE",
    "TRIGGER_ACTIVE_LOW",
    "TRIGGER_ACTIVE_HIGH",
    "save_point_fcs_csv",
    "save_point_npz",
    "save_point_sdt",
]

MICRO_TIME_BITS = 12  # SPC-150 micro time 0..4095
MAX_HIST_BINS = 1 << MICRO_TIME_BITS
HIST_BIN_CHOICES = (16, 64, 256, 1024, 2048, 4096)
_READ_WORDS = 2_000_000  # 16-bit words per FIFO read call (4 MB)
_EXTRACT_PHOTONS = 500_000
_MARKER_FLAGS = spcm.MARK_0 | spcm.MARK_1 | spcm.MARK_2 | spcm.MARK_3

TRIGGER_NONE = 0
TRIGGER_ACTIVE_LOW = 1  # "EXT falling"
TRIGGER_ACTIVE_HIGH = 2  # "EXT rising"
_TRIGGER_BUS_MASTER = 0x3000  # the first module defines the edge and starts the others over the bus
_TRIGGER_BUS_SLAVE = 0x1000


def _trigger_word(trigger: int, modules: Sequence[int], mod: int) -> int:
    """TRIGGER parameter: the edge bits, plus the trigger-bus master / slave bits with several modules."""
    if trigger == TRIGGER_NONE or len(modules) == 1:
        return trigger
    if mod == modules[0]:
        return trigger | _TRIGGER_BUS_MASTER
    return _TRIGGER_BUS_SLAVE


@dataclass
class PointConfig:
    exposure_s: float = 10.0  # the module's COLLECT_TIME
    hist_bins: int = 256  # micro-time histogram bins = ADC resolution of the stream
    trace_bin_s: float = 0.01  # live intensity trace bin (0 disables the trace)
    macro_time_clk: int = 0  # 0 = internal (25/50 ns); >0 = SYNC-derived
    stop_on_overflow: bool = False
    # SPC_clear_rates before the start restarts the DLL's rate integration window; a script
    # running many short points back to back sets this False so the rates panel keeps updating
    clear_rates: bool = True
    require_parked: bool = True  # refuse to start unless the GVD reports the beam parked
    timeout_s: float = 0.0  # 0 = exposure + grace: when the module has not disarmed by then, stop anyway
    # external start trigger on the modules' trigger input: 0 none (start at once), 1 active low,
    # 2 active high. Several modules: the first is the trigger-bus master, the others slaves (one
    # edge starts all, so their macro times agree); see the module docstring
    trigger: int = TRIGGER_NONE
    trigger_timeout_s: float = 30.0  # no trigger within this: stopped from software, data kept, timed_out
    master_clock: bool = False  # MASTER_CLOCK = 1: every module runs on the first one's macro-time clock
    raw_spc_paths: dict[int, Path] = field(default_factory=dict)  # module -> .spc file to write
    # live FCS (fcs.py): autocorrelation per module and the cross-correlation of the first two
    fcs: bool = False
    fcs_max_lag_s: float = 10.0
    fcs_channels_per_octave: int = 16
    fcs_update_s: float = 1.0  # how often the pending photons are correlated (grows when it falls behind)
    fcs_cross: bool = True

    def validate(self) -> None:
        if self.exposure_s <= 0:
            raise ValueError("exposure_s must be > 0")
        if self.hist_bins < 1 or self.hist_bins > MAX_HIST_BINS or self.hist_bins & (self.hist_bins - 1):
            raise ValueError(f"hist_bins must be a power of two in 1..{MAX_HIST_BINS}")
        if self.trace_bin_s < 0:
            raise ValueError("trace_bin_s must be >= 0")
        if self.trigger not in (TRIGGER_NONE, TRIGGER_ACTIVE_LOW, TRIGGER_ACTIVE_HIGH):
            raise ValueError("trigger must be 0 (none), 1 (active low) or 2 (active high)")
        if self.trigger_timeout_s <= 0:
            raise ValueError("trigger_timeout_s must be > 0")
        if self.fcs:
            if self.fcs_max_lag_s <= 0:
                raise ValueError("fcs_max_lag_s must be > 0")
            if self.fcs_channels_per_octave < 1:
                raise ValueError("fcs_channels_per_octave must be >= 1")
            if self.fcs_update_s <= 0:
                raise ValueError("fcs_update_s must be > 0")

    @property
    def adc_resolution_bits(self) -> int:
        """ADC_RESOLUTION for ``hist_bins`` (0/2/4, 6..12; 11 is not accepted: 2048 bins use 12)."""
        bits = int(np.log2(self.hist_bins))
        if bits > 4 and bits % 2:
            bits += 1
        return min(bits, MICRO_TIME_BITS)


@dataclass
class PointResult:
    hist: dict[int, np.ndarray]  # module -> (hist_bins,) photons per micro-time bin
    trace: dict[int, np.ndarray]  # module -> photons per trace bin (uint32)
    trace_bin_s: dict[int, float]  # module -> trace bin width actually used (s)
    photons: dict[int, int]  # module -> valid photons seen
    overruns: dict[int, int]  # module -> entries flagged FI_OVR
    fifo_overflow: bool
    elapsed_s: float
    config: PointConfig
    end_time_s: dict[int, float] = field(default_factory=dict)  # module -> macro time of the last entry (s)
    mt_clock_0p1ns: dict[int, float] = field(default_factory=dict)  # macro-time tick, 0.1 ns units
    mt_resol: dict[int, int] = field(default_factory=dict)  # raw DLL mt_clock (fs on the SPC-QC-104), for .sdt
    tick_s: dict[int, float] = field(default_factory=dict)  # macro-time tick in seconds
    raw_files: dict[int, Path] = field(default_factory=dict)  # module -> .spc written
    raw_words: dict[int, int] = field(default_factory=dict)  # module -> 16-bit words written (incl. header)
    stale_words: dict[int, int] = field(default_factory=dict)  # module -> FIFO words discarded before start
    stop_note: str = ""  # how the measurement was ended
    timed_out: bool = False  # the module did not disarm by itself; stopped from software, data kept
    end_state: int = 0  # last SPC_test_state bits (OR of all modules)
    triggered: bool = False  # the modules waited for an external trigger
    trigger_wait_s: float = 0.0  # from the start call to the trigger edge (software-timed; 0 without a trigger)
    parked: bool | None = None  # GVD park flag at start (None: no scanner session)
    park_offsets: tuple[float, float] | None = None  # (x, y) % of the full scan range from center
    live: dict[int, dict] = field(default_factory=dict)  # module -> final live snapshot (histogram, trace, fcs)
    rates: dict[int, dict[str, tuple[float, float]]] = field(default_factory=dict)
    markers: dict[int, int] = field(default_factory=dict)  # marker entries seen (0 with a parked beam)
    timestamp: float = field(default_factory=time.time)
    # scope state when the result was made (HWP angle, est. power, ...): see scope_meta
    scope: dict[str, float | int | str | bool] = field(default_factory=snapshot)
    fcs: dict[int, FCSCurve] = field(default_factory=dict)  # module -> autocorrelation (when configured)
    fcs_cross: FCSCurve | None = None  # cross-correlation of the first two modules
    fcs_note: str = ""  # e.g. the live update interval had to grow

    @property
    def fcs_cross_modules(self) -> tuple[int, int] | None:
        if self.fcs_cross is None:
            return None
        return tuple(self.fcs_cross.extra.get("modules", ())) or None  # type: ignore[return-value]


class PointCounter:
    """Per-module micro-time histogram and intensity trace of a marker-free photon stream.

    The live views are produced in the same form as
    :meth:`PhotonBinner.live_snapshot` so the BH Live panel plots them.
    """

    def __init__(self, hist_bins: int):
        self.hist_bins = int(hist_bins)
        self._shift = MICRO_TIME_BITS - int(np.log2(self.hist_bins))
        self.hist_micro = np.zeros(MAX_HIST_BINS, dtype=np.uint64)
        self.trace_bin_ticks = 0  # 0 = trace disabled
        self.trace = np.zeros(0, dtype=np.uint32)
        self.trace_max_bins = 10_000_000
        self.photons_seen = 0
        self.markers_seen = 0
        self.overflow_entries = 0
        self.last_mt = 0
        # called with the macro times (int64 ticks) of the valid photons of every chunk (the
        # correlator feed); None = nobody listening
        self.photon_sink: Callable[[np.ndarray], None] | None = None

    def set_trace_bin(self, seconds: float, mt_clock_0p1ns: float) -> None:
        if seconds <= 0:
            self.trace_bin_ticks = 0
            return
        tick = max(mt_clock_0p1ns, 1) * 1e-10
        self.trace_bin_ticks = max(int(round(seconds / tick)), 1)

    def add(self, entries: np.ndarray) -> None:
        if entries.size == 0:
            return
        flags = entries["flags"].astype(np.uint32)
        mt = entries["mtime"].astype(np.int64)
        is_ph = (flags & (spcm.INV_PH | _MARKER_FLAGS)) == 0
        self.overflow_entries += int(np.count_nonzero(flags & spcm.FI_OVR))
        self.markers_seen += int(np.count_nonzero(flags & _MARKER_FLAGS))
        self.photons_seen += int(np.count_nonzero(is_ph))
        self.last_mt = int(mt[-1])
        if not np.any(is_ph):
            return
        if self.photon_sink is not None:
            self.photon_sink(mt[is_ph])
        micro = entries["micro_time"][is_ph].astype(np.int64)
        self.hist_micro += np.bincount(np.clip(micro, 0, MAX_HIST_BINS - 1), minlength=MAX_HIST_BINS).astype(np.uint64)
        if self.trace_bin_ticks:
            bins = mt[is_ph] // self.trace_bin_ticks
            hi = int(bins.max())
            if hi < self.trace_max_bins:
                if hi >= self.trace.size:
                    self.trace = np.concatenate([self.trace, np.zeros(hi + 1 - self.trace.size, dtype=np.uint32)])
                self.trace += np.bincount(bins, minlength=self.trace.size).astype(np.uint32)[: self.trace.size]

    @property
    def hist(self) -> np.ndarray:
        """The 12-bit histogram summed into ``hist_bins`` channels."""
        if self.hist_bins < self.hist_micro.size:
            return self.hist_micro.reshape(self.hist_bins, -1).sum(axis=1)
        return self.hist_micro.copy()

    def live_snapshot(self, mt_clock_0p1ns: float) -> dict:
        return {
            "hist_micro": self.hist,
            "trace": self.trace.copy(),
            "trace_bin_s": self.trace_bin_ticks * mt_clock_0p1ns * 1e-10,
            "end_time_s": self.last_mt * mt_clock_0p1ns * 1e-10,
            "photons": self.photons_seen,
        }


class _LiveFCS:
    """The correlators of a running point measurement and their pending photon buffers.

    Photons are not correlated on every FIFO read (chunks of a few ms would
    cost more in bookkeeping than in math) but every ``interval`` seconds;
    when one flush takes longer than the interval itself the interval
    doubles, so a count rate the correlator cannot keep up with slows the
    live curve down instead of the readout (the .spc keeps every photon for
    ``scripts/correlate_spc.py``). The final flush at the end of the
    measurement correlates everything that is still pending.
    """

    def __init__(self, cfg: PointConfig, mods: Sequence[int], mt_clocks: dict[int, float]):
        self.mods = list(mods)
        self.auto: dict[int, MultiTauCorrelator] = {}
        for m in self.mods:
            tick = max(mt_clocks[m], 1) * 1e-10
            self.auto[m] = MultiTauCorrelator(tick, cfg.fcs_channels_per_octave, cfg.fcs_max_lag_s, labels=(f"M{m + 1}",))
        self.cross: MultiTauCorrelator | None = None
        self.cross_mods: tuple[int, ...] = ()
        if cfg.fcs_cross and len(self.mods) >= 2 and mt_clocks[self.mods[0]] == mt_clocks[self.mods[1]]:
            m1, m2 = self.mods[0], self.mods[1]
            self.cross_mods = (m1, m2)
            self.cross = MultiTauCorrelator(
                max(mt_clocks[m1], 1) * 1e-10,
                cfg.fcs_channels_per_octave,
                cfg.fcs_max_lag_s,
                n_streams=2,
                labels=(f"M{m1 + 1}", f"M{m2 + 1}"),
            )
        self.pending: dict[int, list[np.ndarray]] = {m: [] for m in self.mods}
        self.interval = float(cfg.fcs_update_s)
        self.base_interval = float(cfg.fcs_update_s)
        self.last_flush = time.monotonic()
        self.flush_time = 0.0
        self.flushes = 0
        self.curves: dict[int, FCSCurve] = {}
        self.cross_curve: FCSCurve | None = None

    def sink(self, mod: int) -> Callable[[np.ndarray], None]:
        return self.pending[mod].append

    def due(self, now: float) -> bool:
        return now - self.last_flush >= self.interval

    def flush(self) -> None:
        """Correlate the pending photons and refresh the curves."""
        t0 = time.monotonic()
        for m in self.mods:
            lst = self.pending[m]
            if not lst:
                continue
            t = np.concatenate(lst) if len(lst) > 1 else lst[0]
            lst.clear()
            self.auto[m].add(t)
            if self.cross is not None and m in self.cross_mods:
                self.cross.add(t, stream=self.cross_mods.index(m))
        self.curves = {m: c.result(label=f"M{m + 1}") for m, c in self.auto.items()}
        if self.cross is not None:
            self.cross_curve = self.cross.result(label="x".join(f"M{m + 1}" for m in self.cross_mods))
            self.cross_curve.extra["modules"] = self.cross_mods
        self.flush_time = time.monotonic() - t0
        self.flushes += 1
        if self.flush_time > self.interval:  # the correlation cannot keep up with the data
            self.interval = min(2.0 * self.interval, 60.0)
        self.last_flush = time.monotonic()

    def snapshot_into(self, live: dict[int, dict]) -> None:
        for m, cur in self.curves.items():
            if m in live:
                live[m]["fcs"] = cur.as_dict()

    def cross_snapshot(self) -> dict | None:
        if self.cross_curve is None:
            return None
        d = self.cross_curve.as_dict()
        d["modules"] = tuple(self.cross_mods)
        return d

    @property
    def note(self) -> str:
        if self.interval > self.base_interval:
            return (
                f"live FCS update interval grew to {self.interval:g} s (one correlation took {self.flush_time:.2f} s; "
                "the .spc holds every photon for scripts/correlate_spc.py)"
            )
        return ""


class PointAcquisition:
    """Collect photons from the parked beam with every SPC module for ``exposure_s``."""

    def __init__(
        self,
        spc: SPC,
        gvd: GVD | None = None,
        modules: Sequence[int] | None = None,
        gvd_module: int | None = None,
    ):
        self._spc = spc
        self._gvd = gvd
        self._modules = list(modules) if modules is not None else [m.index for m in spc.active_modules]
        if not self._modules:
            raise RuntimeError("no active SPC modules")
        self._gm = -1
        if gvd is not None:
            self._gm = gvd_module if gvd_module is not None else gvd.active_modules[0].index
        self.config = PointConfig()
        self._configured = False
        self._abort = False
        self._finish_early = False

    @property
    def modules(self) -> list[int]:
        return list(self._modules)

    # ------------------------------------------------------------------ #
    def configure(self, cfg: PointConfig) -> None:
        cfg.validate()
        s = self._spc
        for m in self._modules:
            s.stop_measurement(m)
            s.stop_measurement(m)
            s.enable_sequencer(m, 0)
            s.set_parameter(m, SPCParam.MODE, spcm.MODE_ROUT_OUT)
            # plain FIFO without markers: bits 8-11 (record markers 0-3) and 12-15 (their edges)
            # cleared; the undocumented low bits are left as read from the module
            rout = int(s.get_parameter(m, SPCParam.ROUTING_MODE)) & 0x00FF
            s.set_parameter(m, SPCParam.ROUTING_MODE, rout)
            # ADC resolution = micro-time resolution of the photon stream
            s.set_parameter(m, SPCParam.ADC_RESOLUTION, cfg.adc_resolution_bits)
            s.set_parameter(m, SPCParam.MACRO_TIME_CLK, cfg.macro_time_clk)
            s.set_parameter(m, SPCParam.STOP_ON_OVFL, 1 if cfg.stop_on_overflow else 0)
            # the module's collection timer ends the exposure (plain FIFO stops at once on the
            # first stop call, so there is no mid-frame problem here, unlike FIFO imaging)
            s.set_parameter(m, SPCParam.STOP_ON_TIME, 1)
            s.set_parameter(m, SPCParam.COLLECT_TIME, cfg.exposure_s)
            s.set_parameter(m, SPCParam.TRIGGER, _trigger_word(cfg.trigger, self._modules, m))
            s.set_parameter(m, SPCParam.MASTER_CLOCK, 1 if cfg.master_clock else 0)
            if hasattr(s, "enable_tdc_inputs"):
                s.enable_tdc_inputs(m)  # SPC-QC-104: inputs are off unless switched on
        self.config = cfg
        self._configured = True
        # The abort / finish flags are cleared here, on the caller's thread, and NOT at the start
        # of acquire(): a panel that aborts right after starting its worker thread would otherwise
        # race the worker (abort set before acquire() ran -> cleared by acquire() -> the exposure
        # runs on, and destroying the widget's running QThread fail-fasts the process, 0xC0000409).
        self._abort = False
        self._finish_early = False

    def abort(self) -> None:
        """Stop at once and raise ``InterruptedError`` from :meth:`acquire` (the data is dropped)."""
        self._abort = True

    def finish_early(self) -> None:
        """End the exposure now; the data collected so far is kept and saved."""
        self._finish_early = True

    def stop(self) -> None:
        """Stop the modules (plain FIFO: one call). The scanner is not touched."""
        for m in self._modules:
            try:
                self._spc.stop_measurement(m)
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    def park_state(self) -> tuple[bool | None, tuple[float, float] | None]:
        """(parked flag, (x, y) park offsets in %) from the scanner; (None, None) without one."""
        g = self._gvd
        if g is None or self._gm < 0:
            return None, None
        parked = bool(g.state(self._gm).parked)
        try:
            offs = (float(g.get_parameter(self._gm, GVDParam.PARK_OFFS_X)), float(g.get_parameter(self._gm, GVDParam.PARK_OFFS_Y)))
        except Exception:
            offs = None
        return parked, offs

    def discard_fifo(self, mod: int, max_reads: int = 64) -> int:
        """Read and throw away whatever the FIFO still holds (words). Used before every start."""
        total = 0
        for _ in range(max_reads):
            words = self._spc.read_fifo(mod, _READ_WORDS)
            if words.size == 0:
                break
            total += int(words.size)
        return total

    def acquire(self, progress: Callable[[str, dict], None] | None = None) -> PointResult:
        """Collect for the configured exposure with the beam where it is. Blocking.

        Raises ``RuntimeError`` before touching the modules when the beam is
        not parked and ``require_parked`` is set.
        """
        if not self._configured:
            raise RuntimeError("configure() first")
        cfg, s = self.config, self._spc
        t0 = time.monotonic()
        if self._abort:
            raise InterruptedError("point measurement aborted before it started")

        parked, offsets = self.park_state()
        if cfg.require_parked and not parked:
            if parked is None:
                raise RuntimeError("no scanner session: cannot tell whether the beam is parked (set require_parked=False)")
            raise RuntimeError("the beam is not parked: park it in the BH Scanner panel first (Park beam / Park center)")

        streams: dict[int, int] = {}
        counters: dict[int, PointCounter] = {}
        mt_clocks: dict[int, float] = {}
        mt_raw: dict[int, int] = {}
        raw_files: dict[int, BinaryIO] = {}
        raw_words: dict[int, int] = {m: 0 for m in self._modules}
        raw_written_bufs: dict[int, int] = {m: 0 for m in self._modules}
        stale: dict[int, int] = {}
        rate_ranges: dict[int, dict[str, tuple[float, float]]] = {}
        what = 0x1 | 0x4 | 0x8 | 0x10 | 0x20  # photons + markers 0-3 (markers only ever come when not parked)
        timed_out = False
        end_state = 0
        overflow = False
        mods = self._modules
        how = {m: "" for m in mods}
        fcs: _LiveFCS | None = None
        try:
            for m in mods:
                fv = s.fifo_init_vars(m)
                mt_clocks[m] = fv.mt_clock_0p1ns
                mt_raw[m] = fv.mt_clock
            if cfg.fcs:
                fcs = _LiveFCS(cfg, mods, mt_clocks)
            for m in mods:
                fv = s.fifo_init_vars(m)
                want_raw = m in cfg.raw_spc_paths
                stream_type = fv.stream_type | spcm.MARK_STREAM
                if not want_raw:
                    stream_type |= spcm.FREE_BUF_STREAM  # buffers freed once extracted
                streams[m] = s.init_buf_stream(fv.fifo_type, stream_type, what, fv.mt_clock, m)
                counters[m] = PointCounter(cfg.hist_bins)
                counters[m].set_trace_bin(cfg.trace_bin_s, fv.mt_clock_0p1ns)
                if fcs is not None:
                    counters[m].photon_sink = fcs.sink(m)
                if want_raw:
                    p = Path(cfg.raw_spc_paths[m])
                    p.parent.mkdir(parents=True, exist_ok=True)
                    f = open(p, "wb")
                    f.write(np.array([fv.spc_header], dtype="<u4").tobytes())  # .spc header word
                    raw_files[m] = f
                    raw_words[m] = 2
                stale[m] = self.discard_fifo(m)  # nothing from a previous run may leak into this one

            for m in mods:
                if cfg.clear_rates:
                    s.clear_rates(m)
                s.start_measurement(m)
            t_call = t_start = time.monotonic()
            grace = max(0.5 * cfg.exposure_s, 5.0)
            run_timeout = cfg.timeout_s or (cfg.exposure_s + grace)
            deadline = t_start + run_timeout
            trigger_deadline = t_call + cfg.trigger_timeout_s
            waiting_trigger = triggered = False
            trigger_wait_s = 0.0
            done = {m: False for m in mods}
            drain_limit = 5.0
            drain_deadline = 0.0
            all_done = False
            last_report = 0.0
            last_rate_sample = 0.0
            c0 = counters[mods[0]]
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
                        if self._pump(m, streams[m], counters[m]):
                            any_data = True
                            if m in raw_files:
                                self._save_completed_buffers(m, streams[m], raw_files[m], raw_words, raw_written_bufs)
                now = time.monotonic()
                end_state = state_all
                if state_all & spcm.SPC_WAIT_TRG:
                    # armed, waiting for the external trigger: the exposure has not begun yet
                    waiting_trigger = triggered = True
                    t_start = now
                    deadline = now + run_timeout
                elif waiting_trigger:
                    waiting_trigger = False
                    trigger_wait_s = now - t_call
                elapsed = now - t_start

                for m in mods:
                    if done[m]:
                        continue
                    armed = bool(states[m] & spcm.SPC_ARMED)
                    if self._finish_early:
                        s.stop_measurement(m)  # plain FIFO: stops at once
                        how[m] = f"stopped by the user after {elapsed:.1f} s, data kept"
                        done[m] = True
                    elif waiting_trigger and now > trigger_deadline:
                        s.stop_measurement(m)
                        how[m] = f"no trigger within {cfg.trigger_timeout_s:g} s, stopped from software"
                        timed_out = True
                        done[m] = True
                    elif not armed and elapsed > 0.05:
                        # the collection timer disarmed the module; the stop call tidies up
                        s.stop_measurement(m)
                        how[m] = f"collection time {cfg.exposure_s:g} s expired"
                        done[m] = True
                    elif now > deadline:
                        # never throw the exposure away: stop, keep the data, say so
                        s.stop_measurement(m)
                        how[m] = (
                            f"module still armed {elapsed:.1f} s after start (collection time {cfg.exposure_s:g} s, "
                            f"state 0x{states[m]:04x}), stopped from software, data kept"
                        )
                        timed_out = True
                        done[m] = True

                if all(done.values()) and not all_done:
                    all_done = True
                    drain_deadline = now + drain_limit
                elif all_done and (not any_data or now > drain_deadline):
                    break  # FIFOs drained (or the bounded drain time is up)

                if self._abort:
                    raise InterruptedError("point measurement aborted")
                if now - last_rate_sample > 0.5:
                    last_rate_sample = now
                    for m in mods:
                        _track_rates(s, m, now, rate_ranges)
                if fcs is not None and fcs.due(now):
                    fcs.flush()  # correlates the photons read since the last flush (the costly part)
                if progress and now - last_report > 0.5:
                    last_report = now
                    live = {mm: cc.live_snapshot(mt_clocks[mm]) for mm, cc in counters.items()}
                    report = {
                        "elapsed_s": elapsed,
                        "exposure_s": cfg.exposure_s,
                        "photons": c0.photons_seen,
                        "fifo_usage": _safe_usage(s, mods[0]),
                        "live": live,
                    }
                    if fcs is not None:
                        fcs.snapshot_into(live)
                        report["fcs_cross"] = fcs.cross_snapshot()
                        report["fcs_note"] = fcs.note
                    progress("waiting for trigger" if waiting_trigger else ("acquiring" if not all_done else "draining"), report)
                if not any_data:
                    time.sleep(0.005)

            # final drain (modules already stopped), then the remaining raw buffers
            for m in mods:
                for _ in range(64):
                    if not self._pump(m, streams[m], counters[m]):
                        break
                if m in raw_files:
                    self._save_completed_buffers(m, streams[m], raw_files[m], raw_words, raw_written_bufs, all_=True)
            if fcs is not None:
                if progress:
                    progress("correlating", {"elapsed_s": time.monotonic() - t_start, "exposure_s": cfg.exposure_s, "photons": c0.photons_seen})
                fcs.flush()  # everything still pending: the final curves
        finally:
            for m in mods:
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
            # deliberately no GVD call here: the beam stays parked where it was

        _ensure_rates(s, mods, rate_ranges)
        notes = [how[m] for m in mods if how[m]]
        stop_note = notes[0] if len(set(notes)) <= 1 and notes else "; ".join(f"M{m + 1}: {how[m]}" for m in mods if how[m])
        live_final = {m: c.live_snapshot(mt_clocks[m]) for m, c in counters.items()}
        if fcs is not None:
            fcs.snapshot_into(live_final)
        return PointResult(
            hist={m: c.hist for m, c in counters.items()},
            trace={m: c.trace for m, c in counters.items()},
            trace_bin_s={m: c.trace_bin_ticks * mt_clocks[m] * 1e-10 for m, c in counters.items()},
            photons={m: c.photons_seen for m, c in counters.items()},
            overruns={m: c.overflow_entries for m, c in counters.items()},
            fifo_overflow=overflow or any(c.overflow_entries for c in counters.values()),
            elapsed_s=time.monotonic() - t0,
            config=cfg,
            end_time_s={m: c.last_mt * mt_clocks[m] * 1e-10 for m, c in counters.items()},
            mt_clock_0p1ns=mt_clocks,
            mt_resol=mt_raw,
            tick_s={m: v * 1e-10 for m, v in mt_clocks.items()},
            raw_files={m: Path(cfg.raw_spc_paths[m]) for m in raw_files},
            raw_words={m: n for m, n in raw_words.items() if m in raw_files},
            stale_words=stale,
            stop_note=stop_note,
            timed_out=timed_out,
            end_state=end_state,
            triggered=triggered,
            trigger_wait_s=trigger_wait_s,
            parked=parked,
            park_offsets=offsets,
            live=live_final,
            rates=rate_ranges,
            markers={m: c.markers_seen for m, c in counters.items()},
            fcs=dict(fcs.curves) if fcs is not None else {},
            fcs_cross=fcs.cross_curve if fcs is not None else None,
            fcs_note=fcs.note if fcs is not None else "",
        )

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
        return measure_info_from_parameters(module_type=module_type, serial_no=serial, fpga_version=fpga, params=params)

    def save_sdt_all(self, path: str | Path, result: PointResult) -> Path:
        """One FIFO-mode .sdt with the decay histogram of every module (M1 first), SPCM's layout.

        The description block carries the module's discriminator settings
        read from the module, the exposure, the macro time of the last photon,
        the photon count and the SYNC/CFD/TAC/ADC rate range seen while
        measuring (analysis code takes the laser period from the SYNC rate).
        """
        from .sdt import fifo_decay_part, write_fifo_decays_sdt

        parts = [
            fifo_decay_part(
                result.hist[m],
                self.measure_info(m),
                module_index=m,
                mt_clock_0p1ns=result.mt_clock_0p1ns.get(m, 0),
                mt_resol=result.mt_resol.get(m),
                photons=result.photons.get(m, 0),
                collect_time_s=self.config.exposure_s,
                end_time_s=result.end_time_s.get(m, 0.0),
                overruns=result.overruns.get(m, 0),
                rates=result.rates.get(m),
                stop_status=result.end_state & 0xFFFF,
            )
            for m in sorted(result.hist)
        ]
        bins = parts[0]["hist"].size if parts else 0
        return write_fifo_decays_sdt(
            path,
            parts,
            contents=f"Results from FIFO measurement at the parked beam ({self.config.exposure_s:g} s, {bins} points)"
            + (f"; scope: {as_text(result.scope)}" if result.scope else ""),
        )

    # ------------------------------------------------------------------ #
    def _pump(self, mod: int, hndl: int, counter: PointCounter) -> bool:
        """Move FIFO data into the stream, extract and count. True if any data arrived."""
        n_words, _ = self._spc.read_fifo_to_stream(hndl, mod, _READ_WORDS)
        if n_words:
            while True:
                entries, code = self._spc.photons_from_stream(hndl, _EXTRACT_PHOTONS)
                if entries.size:
                    counter.add(entries)
                if code != 0 or entries.size < _EXTRACT_PHOTONS:
                    break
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
        """Append finished stream buffers (raw FIFO words) to the .spc file and free them."""
        s = self._spc
        n_buf = int(s.stream_info(hndl).no_of_buf)
        last = n_buf if all_ else max(n_buf - 1, 0)
        for b in range(written[mod], last):
            words = s.buffer_from_stream(hndl, b, free=True)
            if words.size:
                raw.write(words.tobytes())
                raw_words[mod] += int(words.size)
            written[mod] = b + 1


def _track_rates(s: SPC, mod: int, now: float, ranges: dict[int, dict[str, tuple[float, float]]]) -> None:
    """Fold the module's current count rates into ``ranges`` (min, max per rate).

    ``SPC_read_rates`` restarts the DLL's rate integration, so the rates
    panel's cache is used when it is fresh (see ``FifoImagingAcquisition._track_rates``).
    """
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


def _ensure_rates(s: SPC, mods: Sequence[int], ranges: dict[int, dict[str, tuple[float, float]]]) -> None:
    """One reading after the measurement for modules that got none during it.

    A short exposure right after the SPC-QC-104's inputs were switched on ends
    before its rate counters settle (~2 s); the .sdt still needs the SYNC rate
    (analysis takes the laser period from it).
    """
    wait = getattr(s, "wait_rates_ready", None)
    for m in mods:
        if m in ranges or wait is None:
            continue
        try:
            if wait(m):
                _track_rates(s, m, float("inf"), ranges)  # inf: the panel cache always counts as stale
        except Exception:
            pass


def _safe_usage(s: SPC, mod: int) -> float:
    try:
        return s.fifo_usage(mod)
    except Exception:
        return -1.0


def save_point_sdt(path: str | Path, acq: PointAcquisition, result: PointResult) -> Path:
    """Module-level alias of :meth:`PointAcquisition.save_sdt_all` (all modules in one file)."""
    return acq.save_sdt_all(path, result)


def save_point_npz(path: str | Path, result: PointResult, mod: int) -> None:
    """Histogram, trace, metadata and (when computed) the FCS curves of one module as a numpy archive.

    FCS keys: ``fcs_lag_s``, ``fcs_G`` (G(tau) - 1), ``fcs_pairs``, ``fcs_photons``,
    ``fcs_duration_s``; the cross-correlation as ``fcs_cross_G``, ``fcs_cross_lag_s``,
    ``fcs_cross_modules`` (0-based module indices) in every module's file.
    """
    cfg = result.config
    offs = result.park_offsets or (np.nan, np.nan)
    extra: dict[str, object] = {}
    cur = result.fcs.get(mod)
    if cur is not None:
        extra.update(
            fcs_lag_s=cur.lag_s,
            fcs_G=cur.G,
            fcs_pairs=cur.pairs,
            fcs_photons=int(cur.photons[0]),
            fcs_duration_s=cur.duration_s,
            fcs_channels_per_octave=cur.channels_per_octave,
            fcs_max_lag_s=cfg.fcs_max_lag_s,
        )
    if result.fcs_cross is not None:
        extra.update(
            fcs_cross_lag_s=result.fcs_cross.lag_s,
            fcs_cross_G=result.fcs_cross.G,
            fcs_cross_pairs=result.fcs_cross.pairs,
            fcs_cross_modules=np.array(result.fcs_cross_modules or (), dtype=np.int64),
        )
    np.savez_compressed(
        path,
        **extra,
        hist=result.hist[mod],
        trace=result.trace[mod],
        trace_bin_s=result.trace_bin_s.get(mod, 0.0),
        module=mod,
        photons=result.photons[mod],
        hist_bins=cfg.hist_bins,
        exposure_s=cfg.exposure_s,
        end_time_s=result.end_time_s.get(mod, 0.0),
        mt_clock_0p1ns=result.mt_clock_0p1ns.get(mod, 0),
        tick_s=result.tick_s.get(mod, result.mt_clock_0p1ns.get(mod, 0) * 1e-10),
        park_x_percent=offs[0],
        park_y_percent=offs[1],
        overruns=result.overruns.get(mod, 0),
        timestamp=result.timestamp,
        **npz_fields(result.scope),
    )


def save_point_fcs_csv(path: str | Path, result: PointResult, labels: dict[int, str] | None = None) -> list[Path]:
    """``lag_s, G_M1, G_M2, G_M1xM2`` as plain text next to the .spc files.

    Curves on the same lag grid (same macro-time clock) share ``path``; a
    module with another clock gets ``<stem>_<label>.csv``. Returns the files
    written (none when no curve was computed).
    """
    if not result.fcs:
        return []
    labels = labels or {}
    path = Path(path)
    cfg = result.config
    curves: list[FCSCurve] = []
    for m, cur in sorted(result.fcs.items()):
        c = FCSCurve(**{**cur.__dict__, "label": labels.get(m, f"M{m + 1}")})
        curves.append(c)
    if result.fcs_cross is not None:
        mods = result.fcs_cross_modules or ()
        c = FCSCurve(**{**result.fcs_cross.__dict__, "label": "x".join(labels.get(m, f"M{m + 1}") for m in mods)})
        curves.append(c)
    comments = [
        f"point measurement {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(result.timestamp))}, exposure {cfg.exposure_s:g} s, "
        f"stop: {result.stop_note}",
    ]
    if result.park_offsets is not None:
        comments.append(f"beam parked at X = {result.park_offsets[0]:.3f} %, Y = {result.park_offsets[1]:.3f} % of the scan range")
    if result.fcs_note:
        comments.append(result.fcs_note)
    written: list[Path] = []
    groups: list[list[FCSCurve]] = []
    for c in curves:
        for g in groups:
            if g[0].lag_s.shape == c.lag_s.shape and np.allclose(g[0].lag_s, c.lag_s):
                g.append(c)
                break
        else:
            groups.append([c])
    for i, g in enumerate(groups):
        p = path if i == 0 else path.with_name(f"{path.stem}_{g[0].label}{path.suffix}")
        written.append(save_fcs_csv(p, g, comments))
    return written
