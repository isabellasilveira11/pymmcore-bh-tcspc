"""Scan Sync In acquisition: logic tests with a fake SPC, and the real DLL in simulation."""

from __future__ import annotations

import numpy as np
import pytest

from pymmcore_bh_tcspc._dll import find_dll, spcm
from pymmcore_bh_tcspc.scan_sync import (
    ScanSyncAcquisition,
    ScanSyncConfig,
    max_adc_resolution,
    memory_ok,
)
from pymmcore_bh_tcspc.spc import SPC, MemConfig, SIMULATION_INI, SPCModule, SPCParam


def test_memory_limits():
    # 2M words per bank (as reported by the DLL for an SPC-150)
    # SPC-150: 4M words with the sequencer off
    assert memory_ok(512, 512, 4)
    assert not memory_ok(512, 512, 6)
    assert memory_ok(2048, 2048, 0)
    assert not memory_ok(4096, 4096, 0)
    assert memory_ok(256, 256, 6) and not memory_ok(256, 256, 8)  # 256x256x256 needs FIFO imaging
    assert max_adc_resolution(256, 256) == 6
    assert max_adc_resolution(128, 128) == 8
    assert max_adc_resolution(64, 64) == 10
    with pytest.raises(ValueError):
        ScanSyncConfig(size_x=1024, size_y=1024, adc_resolution=4).validate()


class FakeScanSPC:
    """Minimal SPC stand-in: records parameters, simulates arm -> measure -> done."""

    def __init__(self, n_modules=2, size=8, bins=4, clocks=0x7):
        self.active_modules = [SPCModule(i, 150, 0, 1, 0, i) for i in range(n_modules)]
        self.params: dict[tuple[int, int], float] = {}
        self.seq: dict[int, int] = {}
        self.size, self.bins, self.clocks = size, bins, clocks
        self.polls = 0
        self.stopped: list[int] = []
        self.filled = 0

    def set_parameter(self, mod, par, value):
        self.params[(mod, int(par))] = float(value)
        return float(value)

    def enable_sequencer(self, mod, enable):
        self.seq[mod] = enable

    def configure_memory(self, mod, adc=-1, rout=0):
        return MemConfig(1 << 22, self.size * self.size, 1, 1, self.bins)

    def set_page(self, mod, page):
        pass

    def fill_memory(self, mod, page=-1, value=0, timeout_s=2.5):
        self.filled += 1

    def clear_rates(self, mod):
        pass

    def start_measurement(self, mod):
        self.polls = 0

    def stop_measurement(self, mod):
        self.stopped.append(mod)
        return 0

    def test_state(self, mod):
        self.polls += 1
        if self.clocks == 0:
            return spcm.SPC_ARMED  # armed forever, never measuring
        if self.polls < 3:
            return spcm.SPC_ARMED  # waiting for scan clocks
        if self.polls < 6:
            return spcm.SPC_ARMED | spcm.SPC_MEASURE
        return spcm.SPC_TIME_OVER | spcm.SPC_SCRDY  # finished; 0x400 = scan ready, NOT a FIFO overflow

    def scan_clock_state(self, mod):
        return self.clocks

    def read_data_page(self, mod, page, words):
        assert words == self.size * self.size * self.bins
        data = np.arange(words, dtype=np.uint16) % 7 + mod
        return data


def test_acquire_frame_with_fake():
    spc = FakeScanSPC(n_modules=2, size=8, bins=4)
    acq = ScanSyncAcquisition(spc)  # type: ignore[arg-type]
    cfg = ScanSyncConfig(size_x=8, size_y=8, adc_resolution=2, collect_time_s=0.05, arm_timeout_s=1.0)
    mem = acq.configure(cfg)
    assert mem.page_words == 8 * 8 * 4
    assert spc.params[(0, SPCParam.MODE)] == spcm.MODE_SCAN_IN
    assert spc.params[(1, SPCParam.SCAN_SIZE_X)] == 8
    assert spc.params[(0, SPCParam.PIXEL_CLOCK)] == 1
    assert spc.params[(0, SPCParam.DEAD_TIME_COMP)] == 0  # SPCM: not available in scan modes
    assert spc.seq == {0: 0, 1: 0}  # SPC-15x: sequencer off (vendor example), else paging per collect time

    frame = acq.acquire_frame()
    assert set(frame.cubes) == {0, 1}
    assert frame.cubes[0].shape == (8, 8, 4) and frame.cubes[0].dtype == np.uint16
    assert frame.intensity[1].shape == (8, 8) and frame.intensity[1].dtype == np.uint32
    np.testing.assert_array_equal(frame.intensity[0], frame.cubes[0].sum(axis=2))
    assert frame.scan_clocks == 0x7
    assert spc.filled == 1
    assert spc.stopped[-2:] == [0, 1]  # reset after the finished measurement


def test_frame_timing_breakdown():
    spc = FakeScanSPC(n_modules=1, size=8, bins=1)
    acq = ScanSyncAcquisition(spc)  # type: ignore[arg-type]
    acq.configure(ScanSyncConfig(size_x=8, size_y=8, adc_resolution=0, collect_time_s=0.05, arm_timeout_s=1.0))
    f = acq.acquire_frame()
    assert not f.continuous
    assert f.wait_s >= 0 and f.measure_s >= 0 and f.read_s >= 0
    assert abs((f.wait_s + f.measure_s + f.read_s) - f.elapsed_s) < 0.05


def test_continuous_mode_accumulates_cycles_without_clearing():
    spc = FakeScanSPC(n_modules=2, size=8, bins=1)
    acq = ScanSyncAcquisition(spc)  # type: ignore[arg-type]
    acq.configure(ScanSyncConfig(size_x=8, size_y=8, adc_resolution=0, collect_time_s=0.05, arm_timeout_s=1.0))
    acq.start_continuous()
    fills, stops = spc.filled, len(spc.stopped)
    f1 = acq.read_continuous()  # one full cycle: arm, finish, stop, read
    f2 = acq.read_continuous()
    assert f1.continuous and f2.continuous and (f1.cycles, f2.cycles) == (1, 2)
    assert spc.filled == fills  # memory not cleared between cycles: counts accumulate
    assert len(spc.stopped) == stops + 2 * 2  # each cycle stopped once per module, only after disarming
    assert f2.accumulated_s >= f1.accumulated_s
    assert set(f2.intensity) == {0, 1}
    assert spc.params[(0, SPCParam.STOP_ON_TIME)] == 1 and spc.params[(0, SPCParam.COLLECT_TIME)] == 0.05
    acq.set_collect_time(0.2)
    acq.read_continuous()
    assert spc.params[(0, SPCParam.COLLECT_TIME)] == 0.2  # next cycle picks the new time up
    acq.reset_continuous()
    assert spc.filled == fills + 1
    acq.stop()


def test_acquire_frame_times_out_without_scan_clocks():
    spc = FakeScanSPC(n_modules=1, clocks=0)
    acq = ScanSyncAcquisition(spc)  # type: ignore[arg-type]
    acq.configure(ScanSyncConfig(size_x=8, size_y=8, adc_resolution=2, collect_time_s=0.05, arm_timeout_s=0.1))
    with pytest.raises(TimeoutError, match="scan clocks present: none"):
        acq.acquire_frame()
    assert spc.stopped  # measurement was stopped


def test_layout_mismatch_is_detected():
    spc = FakeScanSPC(size=8, bins=4)
    acq = ScanSyncAcquisition(spc)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="cannot hold"):
        acq.configure(ScanSyncConfig(size_x=16, size_y=16, adc_resolution=2))


@pytest.mark.skipif(find_dll("spcm64") is None, reason="spcm64.dll not found")
def test_scan_in_on_simulated_dll():
    """The simulated SPC-150 accepts Scan In parameters, reports the layout and completes a frame."""
    spc = SPC(SIMULATION_INI)
    with spc:
        spc.select_modules([m.index for m in spc.active_modules[:2]])
        acq = ScanSyncAcquisition(spc)
        # 4M words with the sequencer off: 256x256x64, 512x512x16 and 128x128x256 fit
        for size, bits in ((64, 8), (256, 0), (512, 2), (256, 6), (512, 4), (128, 8)):
            mem = acq.configure(ScanSyncConfig(size_x=size, size_y=size, adc_resolution=bits, collect_time_s=0.2))
            assert mem.blocks_per_frame == size * size
            assert mem.block_length == 1 << bits
        # too big (16M): rejected by the pre-check (ValueError); the DLL layout check is the fallback
        with pytest.raises(ValueError, match="exceeds"):
            acq.configure(ScanSyncConfig(size_x=256, size_y=256, adc_resolution=8))

        acq.configure(ScanSyncConfig(size_x=32, size_y=32, adc_resolution=4, collect_time_s=0.2, arm_timeout_s=3.0))
        frame = acq.acquire_frame()
        assert set(frame.cubes) == set(acq.modules)
        for cube in frame.cubes.values():
            assert cube.shape == (32, 32, 16)
        assert frame.intensity[acq.modules[0]].shape == (32, 32)
        assert frame.elapsed_s < 3.0
        # accumulating preview: two cycles without clearing in between
        acq.start_continuous()
        f1 = acq.read_continuous()
        f2 = acq.read_continuous()
        assert f1.continuous and f2.cycles == 2 and f2.accumulated_s > f1.accumulated_s
        assert f2.intensity[acq.modules[0]].shape == (32, 32)
        acq.stop()


def test_continuous_refuses_sequencer():
    spc = FakeScanSPC(size=8, bins=1)
    acq = ScanSyncAcquisition(spc)  # type: ignore[arg-type]
    acq.configure(ScanSyncConfig(size_x=8, size_y=8, adc_resolution=0, use_sequencer=True))
    with pytest.raises(RuntimeError, match="sequencer"):
        acq.start_continuous()


@pytest.mark.skipif(find_dll("spcm64") is None, reason="spcm64.dll not found on this machine")
def test_scan_sync_refuses_the_qc104():
    from pymmcore_bh_tcspc.scan_sync import ScanSyncAcquisition, ScanSyncUnsupported
    from pymmcore_bh_tcspc.spc import SIMULATION_INI_QC104

    with SPC(SIMULATION_INI_QC104) as s:
        s.select_modules([0])
        with pytest.raises(ScanSyncUnsupported, match="no Scan Sync In"):
            ScanSyncAcquisition(s)
