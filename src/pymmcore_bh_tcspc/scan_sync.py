"""Scan Sync In acquisition: SPC modules histogramming while the GVD scans.

No Qt in here. One :class:`ScanSyncAcquisition` drives every active SPC module
(they all receive the same pixel / line / frame clocks from the scanner) and
returns, per frame, one ``(Y, X, T)`` uint16 cube per module plus the summed
intensity image.

Sequence per frame (vendor manual, "Scanning modes" and "Standard
Measurements"):

1. parameters: MODE = SCAN_IN, ADC_RESOLUTION, SCAN_SIZE_X/Y (= scanner frame
   size), SCAN_ROUT_X/Y = 1, SCAN_POLARITY, PIXEL_CLOCK, STOP_ON_TIME = 1,
   COLLECT_TIME, STOP_ON_OVFL = 0; sequencer DISABLED on SPC-15x (see below)
2. ``SPC_configure_memory(-1, -1)`` to read the resulting memory layout
3. ``SPC_set_page(0)``, ``SPC_fill_memory``, ``SPC_clear_rates`` once
4. ``SPC_start_measurement`` on every module; the module arms and waits for the
   scan clocks (SPC_ARMED without SPC_MEASURE), then collects for COLLECT_TIME
5. poll ``SPC_test_state`` until SPC_ARMED clears, ``SPC_stop_measurement``
   to reset, ``SPC_read_data_page`` per module

The SPC-150 has 4M 16-bit words of scan memory (both banks, sequencer off),
so ``X * Y * T <= 2**22`` (e.g. 512 x 512 with 16 bins, 256 x 256 with 64
bins, 128 x 128 with 256 bins, 2048 x 2048 intensity-only).

Sequencer: the vendor example (``use_spcm.c``, Scan Sync In section) enables
the sequencer before a scan measurement "but not for SPC-15x, SPC-16x, 18x".
On those modules the sequencer turns Scan In into *continuous flow*: whenever
the collection time expires the hardware continues in the next memory page.
That is harmless when STOP_ON_TIME = 1 (the measurement stops instead), but
with an open-ended measurement (:meth:`start_continuous`) page 0 receives
only the first fraction of a frame and every readout of page 0 shows that
same frozen band (observed on hardware 2026-09-22). So the sequencer is
disabled by default; ``use_sequencer=True`` is kept for the older module
types that need it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Sequence

import numpy as np

from ._dll import spcm
from .spc import SPC, MemConfig, SPCParam

__all__ = ["ScanSyncAcquisition", "ScanSyncConfig", "ScanFrame", "memory_ok", "time_bins_for"]

# Scan memory of an SPC-150: 4M 16-bit words (SPC_configure_memory reports
# max_block_no * block_length == 2**22 with the sequencer disabled; with the
# sequencer enabled the memory is split into two 2M banks, SPCM's "continuous
# flow"). 256x256 with 64 bins, 512x512 with 16, 128x128 with 256 fit; 256x256
# with 256 bins (16M) does not and needs FIFO imaging. The DLL remains the final
# arbiter in configure(); this constant only drives the UI.
SPC150_MEMORY_WORDS = 1 << 22
# ADC resolution in bits: the SPC-15x accepts 0, 2, 4 and 6..12; 5 bits (32 bins) etc. are refused
ADC_RESOLUTIONS = (0, 2, 4, 6, 8, 10, 12)  # bits -> 1, 4, 16, 64, 256, 1024, 4096 time bins


def time_bins_for(adc_resolution: int) -> int:
    return 1 << int(adc_resolution)


def memory_ok(size_x: int, size_y: int, adc_resolution: int) -> bool:
    return size_x * size_y * time_bins_for(adc_resolution) <= SPC150_MEMORY_WORDS


def max_adc_resolution(size_x: int, size_y: int) -> int:
    """Largest ADC resolution (bits) whose cube fits the module memory."""
    best = 0
    for bits in ADC_RESOLUTIONS:
        if memory_ok(size_x, size_y, bits):
            best = bits
    return best


@dataclass
class ScanSyncConfig:
    size_x: int = 256
    size_y: int = 256
    adc_resolution: int = 0  # bits; 0 = one bin per pixel = pure intensity, fastest readout
    # accumulation time per cycle, rounded UP to whole scanner frames by the hardware: keep it just
    # below the frame time for one frame per cycle (SPCM's preview: 0.271 s at a 0.339 s frame)
    collect_time_s: float = 1.0
    scan_polarity: int = 0  # bit0 line, bit1 frame, bit2 pixel; 0 = active low (falling edge)
    external_pixel_clock: bool = True  # pixel clock from the scanner (GVD) instead of internal
    pixel_time_s: float | None = None  # only used with the internal pixel clock
    line_compression: int = 1
    ext_pixclk_div: int = 1
    use_sequencer: bool = False  # SPC-15x: off (vendor example); on = continuous-flow paging, see module doc
    arm_timeout_s: float = 5.0  # how long to wait for scan clocks after arming
    page: int = 0

    @property
    def time_bins(self) -> int:
        return time_bins_for(self.adc_resolution)

    def validate(self) -> None:
        if self.adc_resolution not in ADC_RESOLUTIONS:
            raise ValueError(f"adc_resolution must be one of {ADC_RESOLUTIONS}")
        if not memory_ok(self.size_x, self.size_y, self.adc_resolution):
            raise ValueError(
                f"{self.size_x} x {self.size_y} x {self.time_bins} bins exceeds the SPC-150 memory "
                f"({SPC150_MEMORY_WORDS} words); reduce frame size or time bins"
            )
        if self.collect_time_s <= 0:
            raise ValueError("collect_time_s must be > 0")


@dataclass
class ScanFrame:
    """One readout: cubes per module index, plus intensity (sum over time)."""

    cubes: dict[int, np.ndarray]  # (Y, X, T) uint16
    intensity: dict[int, np.ndarray]  # (Y, X) uint32
    collect_time_s: float
    elapsed_s: float
    scan_clocks: int  # SPC_get_scan_clk_state bits of the first module
    timestamp: float = field(default_factory=time.time)
    wait_s: float = 0.0  # armed, waiting for the scanner's frame clock
    measure_s: float = 0.0  # collecting (frame-by-frame mode) / since last readout (continuous)
    read_s: float = 0.0  # memory readout + reshape
    continuous: bool = False  # True when read from a running measurement (accumulating)
    accumulated_s: float = 0.0  # continuous mode: total time since the memory was last cleared
    state: int = 0  # raw SPC_test_state bits (OR of all modules) at the end of the cycle
    cycles: int = 0  # continuous mode: accumulation cycles completed since the last clear


class ScanSyncUnsupported(RuntimeError):
    """The SPC modules cannot run Scan Sync In (SPC-QC-104)."""


class ScanSyncAcquisition:
    """Configure SPC modules for Scan Sync In and acquire frames."""

    def __init__(self, spc: SPC, modules: Sequence[int] | None = None):
        self._spc = spc
        self._modules = list(modules) if modules is not None else [m.index for m in spc.active_modules]
        if not self._modules:
            raise RuntimeError("no active SPC modules")
        tdc = [m for m in self._modules if getattr(spc, "is_tdc", lambda _m: False)(m)]
        if tdc:
            raise ScanSyncUnsupported(
                "the SPC-QC-104 has no Scan Sync In mode: no live preview with this card; "
                "use FIFO imaging (it builds the image from the scan clocks)"
            )
        self.config = ScanSyncConfig()
        self.mem: MemConfig | None = None
        self._configured = False
        self._rates_cleared = False
        self._abort = False
        self._cont_t0 = 0.0
        self._cont_cycles = 0

    @property
    def modules(self) -> list[int]:
        return list(self._modules)

    # ------------------------------------------------------------------ #
    def configure(self, cfg: ScanSyncConfig) -> MemConfig:
        """Send the scan parameters to every module and read the memory layout."""
        cfg.validate()
        s = self._spc
        for m in self._modules:
            s.stop_measurement(m)  # make sure nothing is running
            s.set_parameter(m, SPCParam.MODE, spcm.MODE_SCAN_IN)
            s.set_parameter(m, SPCParam.ADC_RESOLUTION, cfg.adc_resolution)
            s.set_parameter(m, SPCParam.SCAN_SIZE_X, cfg.size_x)
            s.set_parameter(m, SPCParam.SCAN_SIZE_Y, cfg.size_y)
            s.set_parameter(m, SPCParam.SCAN_ROUT_X, 1)
            s.set_parameter(m, SPCParam.SCAN_ROUT_Y, 1)
            s.set_parameter(m, SPCParam.SCAN_POLARITY, cfg.scan_polarity)
            s.set_parameter(m, SPCParam.PIXEL_CLOCK, 1 if cfg.external_pixel_clock else 0)
            if cfg.pixel_time_s is not None:
                s.set_parameter(m, SPCParam.PIXEL_TIME, cfg.pixel_time_s)
            s.set_parameter(m, SPCParam.LINE_COMPRESSION, cfg.line_compression)
            s.set_parameter(m, SPCParam.EXT_PIXCLK_DIV, cfg.ext_pixclk_div)
            s.set_parameter(m, SPCParam.SCAN_BORDERS, 0)
            s.set_parameter(m, SPCParam.STOP_ON_OVFL, 0)
            s.set_parameter(m, SPCParam.STOP_ON_TIME, 1)
            s.set_parameter(m, SPCParam.COLLECT_TIME, cfg.collect_time_s)
            # SPCM: dead-time compensation is not available in the scan modes. With it on the
            # collection timer stops while the TAC is busy, stretching every cycle at high rates.
            s.set_parameter(m, SPCParam.DEAD_TIME_COMP, 0)
            s.set_parameter(m, SPCParam.TRIGGER, 0)
            s.enable_sequencer(m, 1 if cfg.use_sequencer else 0)
        mem = s.configure_memory(self._modules[0], -1, 0)
        expected_blocks = cfg.size_x * cfg.size_y
        if mem.blocks_per_frame != expected_blocks or mem.block_length != cfg.time_bins:
            avail = mem.max_block_no * mem.block_length
            raise RuntimeError(
                "SPC memory cannot hold the requested scan: "
                f"{cfg.size_x} x {cfg.size_y} pixels x {cfg.time_bins} bins = "
                f"{expected_blocks * cfg.time_bins} words, module reports {avail} words "
                f"({mem.max_block_no} blocks x {mem.block_length}). Reduce frame size or time bins."
            )
        self.mem = mem
        self.config = cfg
        self._configured = True
        return mem

    def set_collect_time(self, seconds: float) -> None:
        """Change only the accumulation time; takes effect at the next cycle."""
        self.config.collect_time_s = float(seconds)

    # ------------------------------------------------------------------ #
    def abort(self) -> None:
        """Ask a running :meth:`acquire_frame` to stop as soon as possible."""
        self._abort = True

    def stop(self) -> None:
        """Stop any running measurement on all modules (safe to call anytime)."""
        for m in self._modules:
            try:
                self._spc.stop_measurement(m)
                self._spc.stop_measurement(m)  # 2nd call: do not wait for end of frame
            except Exception:
                pass

    def acquire_frame(self, progress: Callable[[str], None] | None = None) -> ScanFrame:
        """Run one accumulation of ``collect_time_s`` and read all modules.

        Note: a Scan In measurement starts at the next frame clock and ends at
        a frame boundary, so the effective time per frame is up to one scanner
        frame of waiting plus ``collect_time_s`` rounded up to whole frames.
        :meth:`start_continuous` / :meth:`read_continuous` do the same without
        clearing the memory between cycles (accumulating display).
        """
        if not self._configured or self.mem is None:
            raise RuntimeError("configure() first")
        cfg, s = self.config, self._spc
        self._abort = False
        t_start = time.monotonic()

        s.fill_memory(-1, cfg.page, 0)
        if not self._rates_cleared:
            for m in self._modules:
                s.clear_rates(m)
            self._rates_cleared = True
        return self._run_cycle(progress, t_start)

    def _run_cycle(self, progress: Callable[[str], None] | None, t_start: float) -> ScanFrame:
        """Arm all modules for COLLECT_TIME, wait until they finish, stop, read the page.

        The memory is NOT cleared here: calling it repeatedly accumulates
        (SPCM's "Accumulate" over "Cycles"). The SPC memory is only read after
        the module has disarmed; reading it while a measurement runs returns
        unusable data on the SPC-150 (observed on hardware).
        """
        cfg, s = self.config, self._spc
        for m in self._modules:
            s.set_parameter(m, SPCParam.STOP_ON_TIME, 1)
            s.set_parameter(m, SPCParam.COLLECT_TIME, cfg.collect_time_s)
            s.set_page(m, cfg.page)
        for m in self._modules:
            s.start_measurement(m)

        # --- wait: armed & waiting for scan clocks -> measuring -> finished
        measuring_seen = False
        t_armed = time.monotonic()
        t_measure = t_armed
        deadline = t_armed + cfg.arm_timeout_s + cfg.collect_time_s * 2.0 + 1.0
        while True:
            state = 0
            for m in self._modules:
                state |= s.test_state(m)
            # note: bit 0x400 is SPC_SCRDY ("scan ready") in the scan modes, not a FIFO overflow
            if not (state & spcm.SPC_ARMED):
                break  # collection time expired on every module (at a frame boundary)
            if state & spcm.SPC_MEASURE:
                if not measuring_seen:
                    t_measure = time.monotonic()
                    if progress:
                        progress("measuring")
                measuring_seen = True
            elif not measuring_seen and time.monotonic() - t_armed > cfg.arm_timeout_s:
                self.stop()
                clocks = self._safe_clocks()
                raise TimeoutError(
                    "SPC armed but no scan started within "
                    f"{cfg.arm_timeout_s:.1f} s (scan clocks present: {_clock_text(clocks)}). "
                    "Is the scanner running and cabled to the SPC?"
                )
            if self._abort:
                self.stop()
                raise InterruptedError("acquisition aborted")
            if time.monotonic() > deadline:
                self.stop()
                raise TimeoutError("measurement did not finish in time; stopped")
            time.sleep(0.005)

        t_done = time.monotonic()
        # reset after a finished scan measurement (clears scan flags)
        for m in self._modules:
            s.stop_measurement(m)

        clocks = self._safe_clocks()
        cubes, intensity = self._read_all()
        t_end = time.monotonic()
        return ScanFrame(
            cubes=cubes,
            intensity=intensity,
            collect_time_s=cfg.collect_time_s,
            elapsed_s=t_end - t_start,
            scan_clocks=clocks,
            wait_s=t_measure - t_armed,
            measure_s=t_done - t_measure,
            read_s=t_end - t_done,
            state=state,
        )

    def _read_all(self) -> tuple[dict[int, np.ndarray], dict[int, np.ndarray]]:
        assert self.mem is not None
        cfg, s = self.config, self._spc
        cubes: dict[int, np.ndarray] = {}
        intensity: dict[int, np.ndarray] = {}
        for m in self._modules:
            raw = s.read_data_page(m, cfg.page, self.mem.page_words)
            cube = raw.reshape(cfg.size_y, cfg.size_x, cfg.time_bins)
            cubes[m] = cube
            intensity[m] = cube.sum(axis=2, dtype=np.uint32) if cfg.time_bins > 1 else cube[:, :, 0].astype(np.uint32)
        return cubes, intensity

    # ------------------------------------------------------------------ #
    # continuous mode: arm once, keep accumulating, read while running
    # ------------------------------------------------------------------ #
    def start_continuous(self) -> None:
        """Clear the memory; :meth:`read_continuous` then accumulates cycle after cycle.

        This is SPCM's on-line display for Scan Sync In ("Collection Time,
        many Cycles, Accumulate, Display each Cycle"): a Scan Sync In
        measurement always runs for one collection time (from a frame clock to
        the first frame clock after the time expires), the memory can only be
        read once the module has disarmed, and the next cycle is started
        without clearing so the counts add up. Each cycle therefore costs the
        collection time rounded up to whole frames plus up to one frame of
        waiting for the next frame clock.
        """
        if not self._configured or self.mem is None:
            raise RuntimeError("configure() first")
        if self.config.use_sequencer:
            raise RuntimeError(
                "accumulating preview needs the sequencer disabled: with it enabled the module "
                "continues in the next memory page / bank when the collection time expires"
            )
        self._abort = False
        self._spc.fill_memory(-1, self.config.page, 0)
        if not self._rates_cleared:
            for m in self._modules:
                self._spc.clear_rates(m)
            self._rates_cleared = True
        self._cont_cycles = 0
        self._cont_t0 = time.monotonic()

    def read_continuous(self, progress: Callable[[str], None] | None = None) -> ScanFrame:
        """Run one accumulation cycle on top of the memory contents and read the result.

        Blocks for the cycle (see :meth:`start_continuous`); :meth:`abort`
        interrupts it.
        """
        if self.mem is None:
            raise RuntimeError("configure() first")
        t0 = time.monotonic()
        frame = self._run_cycle(progress, t0)
        self._cont_cycles += 1
        frame.continuous = True
        frame.cycles = self._cont_cycles
        frame.accumulated_s = time.monotonic() - self._cont_t0
        return frame

    def reset_continuous(self) -> None:
        """Clear the accumulated counts and start again."""
        self.stop()
        self.start_continuous()

    def _safe_clocks(self) -> int:
        try:
            return self._spc.scan_clock_state(self._modules[0])
        except Exception:
            return -1


def _clock_text(bits: int) -> str:
    if bits < 0:
        return "unknown"
    names = [n for b, n in ((1, "pixel"), (2, "line"), (4, "frame")) if bits & b]
    return ", ".join(names) if names else "none"
