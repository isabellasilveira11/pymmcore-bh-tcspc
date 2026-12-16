"""FIFO imaging: binner logic on synthetic streams, acquisition with fakes, .sdt via simulated DLL."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from pymmcore_bh_tcspc._dll import find_dll, spcm
from pymmcore_bh_tcspc.fifo_imaging import (
    FifoImagingAcquisition,
    FifoImagingConfig,
    PhotonBinner,
    save_cube_npz,
)
from pymmcore_bh_tcspc.gvd import GVDParam, ScanState
from pymmcore_bh_tcspc.spc import PHOTON_DTYPE, SPC, SIMULATION_INI, FifoInitVars, SPCModule, SPCParam
from test_scanner_widget import FakeGVD

P, L, F = spcm.MARK_0, spcm.MARK_1, spcm.MARK_2


def make_stream(size_x, size_y, n_frames, photons_per_pixel, pixel_mt=10, micro=lambda y, x, k: (y * 7 + x * 3 + k) % 4096):
    """Synthetic entry stream: frame marker, then per line: line marker, per pixel: pixel marker + photons."""
    rows = []
    mt = 100
    for f in range(n_frames):
        rows.append((mt, 0, 0, F))
        mt += 5
        for y in range(size_y):
            rows.append((mt, 0, 0, L))
            mt += 1
            for x in range(size_x):
                rows.append((mt, 0, 0, P))
                for k in range(photons_per_pixel(y, x)):
                    rows.append((mt + 1 + k, micro(y, x, k), 0, 0))
                mt += pixel_mt
            mt += 3  # line flyback
        mt += 50  # frame flyback
    rows.append((mt, 0, 0, F))  # start of the next (not scanned) frame
    arr = np.array(rows, dtype=PHOTON_DTYPE)
    return arr


def test_binner_pixel_markers_two_frames():
    sx, sy, T = 4, 3, 16
    ppp = lambda y, x: 1 + y + 2 * x  # noqa: E731
    stream = make_stream(sx, sy, n_frames=2, photons_per_pixel=ppp)
    b = PhotonBinner(sx, sy, T, use_pixel_markers=True)
    # feed in awkward chunks to exercise state carry
    for chunk in np.array_split(stream, [5, 17, 40, 41, 90]):
        b.add(chunk)
    expected = np.array([[ppp(y, x) for x in range(sx)] for y in range(sy)], dtype=np.uint32) * 2
    np.testing.assert_array_equal(b.intensity, expected)
    assert b.frames == 3  # 2 scanned frames + the trailing start-of-frame marker
    assert b.photons_binned == int(expected.sum())
    assert b.photons_seen == b.photons_binned
    # time axis: micro_time 12 bit -> 16 bins => shift by 8
    y, x = 1, 2
    k = 0
    t_expected = ((y * 7 + x * 3 + k) % 4096) >> 8
    assert b.cube[y, x, t_expected] >= 1


def test_binner_time_based_pixels():
    sx, sy, T = 4, 2, 1
    stream = make_stream(sx, sy, n_frames=1, photons_per_pixel=lambda y, x: 2, pixel_mt=10)
    b = PhotonBinner(sx, sy, T, use_pixel_markers=False, pixel_mt=10.0)
    b.add(stream)
    np.testing.assert_array_equal(b.intensity, np.full((sy, sx), 2, dtype=np.uint32))


def test_binner_ignores_photons_outside_frames_and_invalid():
    stream = make_stream(2, 2, 1, photons_per_pixel=lambda y, x: 1)
    pre = np.array([(1, 5, 0, 0), (2, 5, 0, spcm.INV_PH)], dtype=PHOTON_DTYPE)  # before any frame / invalid
    b = PhotonBinner(2, 2, 4)
    b.add(np.concatenate([pre, stream]))
    assert b.intensity.sum() == 4
    assert b.photons_seen == 5  # the pre-frame photon is counted as seen but not binned


class FakeFifoSPC:
    """SPC stand-in for FIFO mode: hands out a synthetic stream in chunks."""

    def __init__(self, stream: np.ndarray, n_modules=1):
        self.active_modules = [SPCModule(i, 150, 0, 1, 0, i) for i in range(n_modules)]
        self.params: dict[tuple[int, int], float] = {(i, int(SPCParam.ROUTING_MODE)): 0 for i in range(n_modules)}
        self.stream = stream
        self.pos: dict[int, int] = {}
        self.pending: dict[int, int] = {}
        self.started: set[int] = set()
        self.stopped: list[int] = []
        self.streams: list[int] = []
        self.closed: list[int] = []
        self.saved: list[tuple[int, tuple[int, ...], str]] = []
        self.chunk = 50
        self.stream_types: list[int] = []
        self.freed_upto: dict[int, int] = {}
        self.stale_words = 0  # words the FIFO "still holds" before the first start
        self.wait_fr_after: int | None = None  # entry index after which SPC_WAIT_FR is reported

    def read_fifo(self, mod, max_words):
        n = min(self.stale_words, max_words)
        self.stale_words -= n
        return np.zeros(n, dtype=np.uint16)

    def get_parameter(self, mod, par):
        return float(self.params.get((mod, int(par)), 0.0))

    def set_parameter(self, mod, par, value):
        self.params[(mod, int(par))] = float(value)
        return float(value)

    def enable_sequencer(self, mod, enable):
        pass

    def stop_measurement(self, mod):
        self.stopped.append(mod)
        return 0

    def clear_rates(self, mod):
        pass

    def start_measurement(self, mod):
        self.started.add(mod)
        self.pos[mod] = 0
        self.pending[mod] = 0

    def test_state(self, mod):
        st = spcm.SPC_ARMED if mod in self.started else 0
        if self.pos.get(mod, 0) >= len(self.stream) and self.pending.get(mod, 0) == 0:
            st |= spcm.SPC_FEMPTY
        if self.wait_fr_after is not None and self.pos.get(mod, 0) >= self.wait_fr_after:
            st |= spcm.SPC_WAIT_FR
        return st

    def fifo_init_vars(self, mod):
        return FifoInitVars(fifo_type=spcm.FIFO_IMG, stream_type=spcm.BH_STREAM, mt_clock=250, spc_header=0)

    def init_buf_stream(self, fifo_type, stream_type, what, mt_clock, mod=0):
        h = len(self.streams)
        self.streams.append(h)
        self.stream_types.append(int(stream_type))
        return h

    def close_phot_stream(self, h):
        self.closed.append(h)

    def read_fifo_to_stream(self, h, mod, max_words):
        n = min(self.chunk, len(self.stream) - self.pos.get(mod, 0))
        self.pending[mod] = self.pending.get(mod, 0) + n
        return n * 2, 0

    def photons_from_stream(self, h, max_photons):
        mod = h  # one stream per module, same index
        n = min(self.pending.get(mod, 0), max_photons)
        start = self.pos.get(mod, 0)
        out = self.stream[start : start + n]
        self.pos[mod] = start + n
        self.pending[mod] -= n
        return out, 0 if self.pending[mod] else 2

    # raw path (used when an .spc file is requested): the stream keeps one buffer
    # holding two "raw words" per entry added so far, until it is copied out
    def init_buf_stream_types(self):
        return self.stream_types

    def stream_info(self, h):
        class _Info:
            pass

        info = _Info()
        info.no_of_buf = 1 if (self.pos.get(h, 0) + self.pending.get(h, 0)) > self.freed_upto.get(h, 0) else 0
        info.no_of_ready_buf = 0
        return info

    def stream_buffer_size(self, h, b):
        return (self.pos.get(h, 0) + self.pending.get(h, 0) - self.freed_upto.get(h, 0)) * 4

    def buffer_from_stream(self, h, b, free=False):
        n = self.pos.get(h, 0) + self.pending.get(h, 0) - self.freed_upto.get(h, 0)
        if free:
            self.freed_upto[h] = self.freed_upto.get(h, 0) + n
        return np.full(n * 2, 0xABCD, dtype=np.uint16)

    def fifo_usage(self, mod):
        return 0.1

    def save_sdt(self, mod, data, path):  # no longer used by the writer; kept for older tests
        self.saved.append((mod, data.shape, str(path)))
        Path(path).write_bytes(b"SDT")

    # parameters for the .sdt description block
    class _Data:
        _fields_ = [("cfd_limit_low", None), ("tac_range", None), ("pixel_time", None)]
        cfd_limit_low = -31.37
        tac_range = 59.95
        pixel_time = 2e-7

    def get_parameters(self, mod):
        return self._Data()

    def version(self, mod):
        return 0x202

    def scan_clock_state(self, mod):
        return 7


class FifoFakeGVD(FakeGVD):
    """Reports the sequence finished a few state polls after start."""

    def __init__(self):
        super().__init__()
        self.polls = 0

    def start_scan(self, mod):
        super().start_scan(mod)
        self.polls = 0

    def state(self, mod, clear_flags=False):
        raw = super().state(mod, clear_flags).raw
        if self.scanning:
            self.polls += 1
            if self.polls > 3:
                raw |= 0x2  # GVD_EOF_SEQ
        return ScanState(raw)


def test_acquisition_with_fakes(tmp_path):
    sx, sy = 4, 3
    stream = make_stream(sx, sy, n_frames=2, photons_per_pixel=lambda y, x: 1 + x)
    spc = FakeFifoSPC(stream, n_modules=2)
    gvd = FifoFakeGVD()
    gvd.open()
    gvd.set_frame_size(0, 16)
    acq = FifoImagingAcquisition(spc, gvd)  # type: ignore[arg-type]
    cfg = FifoImagingConfig(size_x=sx, size_y=sy, time_bins=16, n_frames=2, timeout_s=10)
    acq.configure(cfg)
    assert spc.params[(0, SPCParam.MODE)] == spcm.MODE_FIFO_32M
    reports_before = len(spc.stream_types)
    assert int(spc.params[(1, SPCParam.ROUTING_MODE)]) & 0x800
    assert spc.params[(0, SPCParam.IMG_SIZE_X)] == sx

    reports = []
    img = acq.acquire(progress=lambda s, d: reports.append((s, d)))
    expected = np.array([[1 + x for x in range(sx)] for _ in range(sy)], dtype=np.uint32) * 2
    for m in (0, 1):
        np.testing.assert_array_equal(img.intensity[m], expected)
        assert img.cubes[m].shape == (sy, sx, 16)
        assert img.frames[m] == 3 and img.photons[m] == int(expected.sum())
    assert not img.fifo_overflow
    # without raw saving the streams free their buffers after extraction
    assert all(t & spcm.FREE_BUF_STREAM for t in spc.stream_types[reports_before:])
    # scanner runs continuously and is stopped after the 2nd stop call
    assert gvd.params[GVDParam.LIMIT_SCAN] == 0
    assert not gvd.scanning
    assert set(spc.closed) == {0, 1}
    # two-call stop per module (FIFO image): 1st when frame 2 began, 2nd after the next marker
    stops_in_run = [m for m in spc.stopped]
    assert stops_in_run.count(0) >= 2 and stops_in_run.count(1) >= 2
    assert "2 frame(s) reached" in img.stop_note and "frame completed" in img.stop_note
    assert img.stale_words == {0: 0, 1: 0}
    assert not img.triggered

    # marker timing captured for the .sdt description block
    tm = img.timing[0]
    assert tm["frame_time_s"] > 0 and tm["line_time_s"] > 0 and tm["pixel_time_s"] > 0 and tm["end_time_s"] > 0
    assert img.lines[0] == 2 * sy

    # saving: our own FIFO-image .sdt writer (SPCM layout), parameters from the module
    from pymmcore_bh_tcspc.sdt import read_image_block, read_sdt

    out = tmp_path / "m1.sdt"
    clipped = acq.save_sdt(0, img.cubes[0], out, img)
    assert clipped == 0 and out.exists()
    s = read_sdt(out)
    m = s.meas_infos[0]
    assert int(m["meas_mode"]) == 13 and int(m["image_x"]) == sx and int(m["image_y"]) == sy and int(m["adc_re"]) == 16
    assert int(m["FCSInfo"]["mt_resol"]) == 250 and int(m["FCSInfo"]["calc_photons"]) == img.photons[0]
    # SPCM's "current frame / line": whole frames accumulated, and the last line of the last one
    assert img.frames_complete == {0: 2, 1: 2} and img.partial_lines == {0: 0, 1: 0} and img.target_frames == 2
    assert int(m["HISTInfo"]["fida_points"]) == 2 and int(m["HISTInfo"]["filda_points"]) == sy
    assert not img.timed_out
    np.testing.assert_array_equal(read_image_block(out, s.blocks[0], m), img.cubes[0].astype(np.uint16))
    # SPCM frames the ID with 0x04; the sdtfile package rejects a file without that
    assert "\x04SPC FCS Data File\x04" in s.info  # setup section included, as in SPCM's own files

    # all modules in one file, one description + data block per module, in module order
    both = tmp_path / "both.sdt"
    assert acq.save_sdt_all(both, img) == 0
    s2 = read_sdt(both)
    assert int(s2.header["no_of_data_blocks"]) == 2 and int(s2.header["no_of_meas_desc_blocks"]) == 2
    assert [int(b.header["meas_desc_block_no"]) for b in s2.blocks] == [0, 1]
    assert [(int(b.header["lblock_no"]) >> 24) & 0x3 for b in s2.blocks] == [0, 1]
    for i, block in enumerate(s2.blocks):
        mi = s2.meas_infos[i]
        assert int(mi["FCSInfo"]["mod"]) == i and int(mi["FCSInfo"]["calc_photons"]) == img.photons[i]
        np.testing.assert_array_equal(read_image_block(both, block, mi), img.cubes[i].astype(np.uint16))
    npz = tmp_path / "m1.npz"
    save_cube_npz(npz, img, 0)
    with np.load(npz) as z:
        np.testing.assert_array_equal(z["cube"], img.cubes[0])
        assert int(z["time_bins"]) == 16


def _acq_with(stream, n_modules=1, **cfg_kw):
    spc = FakeFifoSPC(stream, n_modules=n_modules)
    gvd = FifoFakeGVD()
    gvd.open()
    gvd.set_frame_size(0, 16)
    acq = FifoImagingAcquisition(spc, gvd)  # type: ignore[arg-type]
    acq.configure(FifoImagingConfig(size_x=4, size_y=3, time_bins=16, timeout_s=10, **cfg_kw))
    return acq, spc, gvd


def test_frames_mode_ignores_photons_after_last_wanted_frame():
    # 3 scanned frames in the stream, but only 2 wanted: frame 3 must not land in the image
    stream = make_stream(4, 3, n_frames=3, photons_per_pixel=lambda y, x: 1)
    acq, spc, gvd = _acq_with(stream, n_frames=2)
    img = acq.acquire()
    np.testing.assert_array_equal(img.intensity[0], np.full((3, 4), 2, dtype=np.uint32))
    assert img.photons[0] == 24 and img.photons_total[0] == 36


FAKE_FRAME_TIME = 16 * 16 * 1e-6 + 1e-3  # FakeGVD at 16 x 16: frame + flyback = 1.256 ms


def test_time_exposure_is_whole_frames_without_the_collection_timer():
    """FIFO image by time = ceil(time / frame time) frames, two-call stop; no STOP_ON_TIME."""
    stream = make_stream(4, 3, n_frames=3, photons_per_pixel=lambda y, x: 1)
    acq, spc, gvd = _acq_with(stream, n_modules=2, exposure_mode="time", exposure_s=1.5 * FAKE_FRAME_TIME)
    assert spc.params[(0, SPCParam.STOP_ON_TIME)] == 0
    img = acq.acquire()
    assert spc.params[(0, SPCParam.COLLECT_TIME)] >= 100  # the timer cannot expire during the exposure
    # 1.5 frame times = 2 whole frames, for both modules; the 3rd scanned frame is not in the image
    assert img.target_frames == 2 and img.frames_complete == {0: 2, 1: 2} and img.partial_lines == {0: 0, 1: 0}
    for m in (0, 1):
        np.testing.assert_array_equal(img.intensity[m], np.full((3, 4), 2, dtype=np.uint32))
    assert "= 2 frame(s)" in img.stop_note and "frame completed" in img.stop_note
    assert not img.timed_out
    assert spc.stopped.count(0) >= 2 and spc.stopped.count(1) >= 2


class _StopAwareSPC(FakeFifoSPC):
    """Like the hardware: after the 2nd stop call of a run a module delivers nothing more."""

    def __init__(self, stream, n_modules=1, chunks=None):
        super().__init__(stream, n_modules=n_modules)
        self.chunks = chunks or {}
        self.stops_in_run: dict[int, int] = {}
        self.stop_positions: dict[int, list[int]] = {}

    def start_measurement(self, mod):
        super().start_measurement(mod)
        self.stops_in_run[mod] = 0
        self.stop_positions[mod] = []

    def stop_measurement(self, mod):
        if mod in self.stops_in_run:
            self.stops_in_run[mod] += 1
            self.stop_positions[mod].append(self.pos.get(mod, 0))
        return super().stop_measurement(mod)

    def _stopped(self, mod):
        # a module in SPC_WAIT_FR has recorded its stop point itself: the next call is the 2nd one
        calls_needed = 1 if (self.wait_fr_after is not None and self.pos.get(mod, 0) >= self.wait_fr_after) else 2
        return self.stops_in_run.get(mod, 0) >= calls_needed

    def test_state(self, mod):
        st = super().test_state(mod)
        if self._stopped(mod) and self.pending.get(mod, 0) == 0:
            st = (st | spcm.SPC_FEMPTY) & ~spcm.SPC_ARMED
        return st

    def read_fifo_to_stream(self, h, mod, max_words):
        if self._stopped(mod):
            return 0, 0
        self.chunk = self.chunks.get(mod, 50)
        return super().read_fifo_to_stream(h, mod, max_words)


def test_each_module_is_stopped_on_its_own_frame_marker():
    """Instrument, 2026-10-02: the stop was decided on M1's stream for both modules; M1 ended
    in the middle of a frame and M2 ran three frames longer. Every module must finish its own
    last frame, however far its stream has been read when the other one is done."""
    stream = make_stream(4, 3, n_frames=3, photons_per_pixel=lambda y, x: 1)
    spc = _StopAwareSPC(stream, n_modules=2, chunks={0: 50, 1: 7})  # M2's stream is read more slowly
    gvd = FifoFakeGVD()
    gvd.open()
    gvd.set_frame_size(0, 16)
    acq = FifoImagingAcquisition(spc, gvd)  # type: ignore[arg-type]
    acq.configure(FifoImagingConfig(size_x=4, size_y=3, time_bins=16, n_frames=2, timeout_s=10))
    img = acq.acquire()
    markers = np.flatnonzero(stream["flags"] & F)
    for m in (0, 1):
        np.testing.assert_array_equal(img.intensity[m], np.full((3, 4), 2, dtype=np.uint32))
        first, second = spc.stop_positions[m][:2]
        assert first > markers[1]  # 1st call once this module's frame 2 had begun
        assert second > markers[2]  # 2nd call only after this module read the marker closing frame 2
    assert img.frames_complete == {0: 2, 1: 2} and not img.timed_out


def test_finish_early_keeps_whole_frames():
    """Stop scan during an acquisition: the frame in progress is completed, the data kept."""
    import threading

    stream = make_stream(32, 32, n_frames=8, photons_per_pixel=lambda y, x: 1)
    spc = _StopAwareSPC(stream, n_modules=1, chunks={0: 1})  # one entry per read: slow enough to interrupt
    gvd = FifoFakeGVD()
    gvd.open()
    gvd.set_frame_size(0, 32)
    acq = FifoImagingAcquisition(spc, gvd)  # type: ignore[arg-type]
    acq.configure(FifoImagingConfig(size_x=32, size_y=32, time_bins=4, n_frames=8, timeout_s=60))
    threading.Timer(0.3, acq.finish_early).start()
    img = acq.acquire()
    n = img.frames_complete[0]
    assert 1 <= n < 8, n
    assert img.partial_lines == {0: 0} and not img.timed_out
    assert img.target_frames == n and f"stopped by the user after frame {n}" in img.stop_note
    np.testing.assert_array_equal(img.intensity[0], np.full((32, 32), n, dtype=np.uint32))


def test_collection_timer_expiring_by_itself_still_gives_whole_frames():
    """A module that reports SPC_WAIT_FR has recorded its stop point itself. A stop call in that
    state ends the measurement at once (the mid-frame stop seen on the instrument), so none may
    be issued before the frame in progress is complete; the short exposure is reported."""
    stream = make_stream(4, 3, n_frames=3, photons_per_pixel=lambda y, x: 1)
    markers = np.flatnonzero(stream["flags"] & F)
    spc = _StopAwareSPC(stream, n_modules=1, chunks={0: 5})
    gvd = FifoFakeGVD()
    gvd.open()
    gvd.set_frame_size(0, 16)
    acq = FifoImagingAcquisition(spc, gvd)  # type: ignore[arg-type]
    acq.configure(FifoImagingConfig(size_x=4, size_y=3, time_bins=16, n_frames=5, timeout_s=10))
    spc.wait_fr_after = int(markers[1]) + 6  # the timer expires in the middle of frame 2 of 5
    img = acq.acquire()
    assert spc.stop_positions[0][0] > markers[2]  # no stop call until frame 2 was complete
    np.testing.assert_array_equal(img.intensity[0], np.full((3, 4), 2, dtype=np.uint32))
    assert img.frames_complete == {0: 2} and img.partial_lines == {0: 0}
    assert img.timed_out and "collection timer expired in frame 2 of 5" in img.stop_note
    assert "frames in the image: M1 2 (wanted 5)" in img.stop_note


def test_rate_ranges_come_from_the_session_cache_and_reach_the_sdt(tmp_path):
    """pyTCSPC takes the laser period from StopInfo.min/max_sync_rate; SPCM stores the range seen."""
    import time

    from pymmcore_bh_tcspc.sdt import read_sdt
    from pymmcore_bh_tcspc.spc import Rates

    stream = make_stream(4, 3, n_frames=1, photons_per_pixel=lambda y, x: 1)
    acq, spc, gvd = _acq_with(stream, n_frames=1)
    ranges: dict = {}
    acq._track_rates(0, time.monotonic(), ranges)  # no cache, and the fake cannot read rates: nothing, no error
    assert ranges == {}
    # the rates panel polls SPC_read_rates; the acquisition only looks at what it left behind
    spc.last_rates = {0: (time.monotonic(), Rates(8.0e7, 1e5, 9e4, 8e4))}
    acq._track_rates(0, time.monotonic(), ranges)
    spc.last_rates = {0: (time.monotonic(), Rates(7.9e7, 2e5, 9e4, 8e4))}
    acq._track_rates(0, time.monotonic(), ranges)
    assert ranges[0]["sync"] == (7.9e7, 8.0e7) and ranges[0]["cfd"] == (1e5, 2e5)

    img = acq.acquire()
    assert img.rates[0]["sync"] == (7.9e7, 7.9e7)  # sampled from the cache while acquiring
    img.rates = ranges
    out = tmp_path / "rates.sdt"
    acq.save_sdt(0, img.cubes[0], out, img)
    stop = read_sdt(out).meas_infos[0]["StopInfo"]
    assert float(stop["min_sync_rate"]) == pytest.approx(7.9e7) and float(stop["max_sync_rate"]) == pytest.approx(8.0e7)
    assert float(stop["max_cfd_rate"]) == pytest.approx(2e5)


def test_stale_fifo_words_are_discarded_and_reported():
    stream = make_stream(4, 3, n_frames=1, photons_per_pixel=lambda y, x: 1)
    acq, spc, gvd = _acq_with(stream, n_frames=1)
    spc.stale_words = 1234
    img = acq.acquire()
    assert img.stale_words == {0: 1234}
    assert spc.stale_words == 0
    np.testing.assert_array_equal(img.intensity[0], np.ones((3, 4), dtype=np.uint32))


def test_trigger_words_for_two_modules_and_scanner():
    stream = make_stream(4, 3, n_frames=1, photons_per_pixel=lambda y, x: 1)
    acq, spc, gvd = _acq_with(stream, n_modules=2, trigger=2, trigger_scanner=True)
    assert spc.params[(0, SPCParam.TRIGGER)] == 2 | 0x3000  # master, active high
    assert spc.params[(1, SPCParam.TRIGGER)] == 0x1000  # slave
    gvd.version = lambda mod: 0x300  # FPGA > B0: scan trigger available
    acq.acquire()
    assert gvd.params[GVDParam.SCAN_TRIGGER] == 2
    # single module, falling edge, scanner not triggered
    acq2, spc2, gvd2 = _acq_with(stream, n_modules=1, trigger=1)
    assert spc2.params[(0, SPCParam.TRIGGER)] == 1
    acq2.acquire()
    assert gvd2.params[GVDParam.SCAN_TRIGGER] == 0


def test_live_histogram_and_trace():
    stream = make_stream(4, 3, n_frames=1, photons_per_pixel=lambda y, x: 2, micro=lambda y, x, k: 100 + k)
    b = PhotonBinner(4, 3, 16)
    b.set_trace_bin(seconds=10 * 250e-10, mt_clock_0p1ns=250)  # 10 ticks per trace bin
    assert b.trace_bin_ticks == 10
    b.add(stream)
    assert int(b.hist_micro.sum()) == 24 and b.hist_micro[100] == 12 and b.hist_micro[101] == 12
    assert int(b.trace.sum()) == 24 and b.trace.size >= 1
    snap = b.live_snapshot(250)
    assert snap["photons"] == 24 and snap["trace_bin_s"] == pytest.approx(10 * 250e-10)
    assert snap["hist_micro"] is not b.hist_micro
    # the live histogram uses the acquisition's time bins (16 here), not the raw 4096 channels
    assert snap["hist_micro"].shape == (16,) and int(snap["hist_micro"].sum()) == 24
    assert snap["hist_micro"][100 >> 8] == 24  # micro times 100, 101 land in bin 0 of 16


def test_stop_without_frame_marker_is_forced_and_data_kept():
    """If the frame marker that should close the last frame never arrives while photons keep
    coming, the acquisition must stop after the grace period and keep the data, not raise."""
    from pymmcore_bh_tcspc._dll import spcm as _spcm

    stream = make_stream(4, 3, n_frames=2, photons_per_pixel=lambda y, x: 1)
    filler = stream[(stream["flags"] & (_spcm.MARK_0 | _spcm.MARK_1 | _spcm.MARK_2)) == 0][:20].copy()

    class _EndlessPhotons(FakeFifoSPC):
        def _refill(self, mod):
            if self.pos.get(mod, 0) >= len(self.stream):
                # keep the FIFO non-empty with photon-only entries (no markers) forever
                self.stream = np.concatenate([self.stream, filler])

        def test_state(self, mod):
            self._refill(mod)
            return super().test_state(mod)

        def read_fifo_to_stream(self, h, mod, max_words):
            self._refill(mod)
            return super().read_fifo_to_stream(h, mod, max_words)

    spc = _EndlessPhotons(stream, n_modules=1)
    gvd = FifoFakeGVD()
    gvd.open()
    gvd.set_frame_size(0, 16)
    acq = FifoImagingAcquisition(spc, gvd)  # type: ignore[arg-type]
    # 3 frames wanted; the stream has the marker that opens frame 3 but never the one closing it
    acq.configure(FifoImagingConfig(size_x=4, size_y=3, time_bins=16, n_frames=3, timeout_s=30))
    img = acq.acquire()
    assert img.timed_out and "stopped anyway" in img.stop_note
    assert spc.stopped.count(0) >= 2  # both stop calls issued
    assert img.frames[0] == 3 and img.frames_complete[0] == 2 and img.photons[0] > 0  # the data was kept
    assert "frames in the image: M1 2 (wanted 3)" in img.stop_note


def test_config_validation():
    with pytest.raises(ValueError):
        FifoImagingConfig(time_bins=100).validate()
    with pytest.raises(ValueError):
        FifoImagingConfig(size_x=2048, size_y=2048, time_bins=4096).validate()
    with pytest.raises(ValueError):
        FifoImagingConfig(use_pixel_markers=False).validate()
    with pytest.raises(ValueError):
        FifoImagingConfig(format="bogus").validate()
    with pytest.raises(ValueError):
        FifoImagingConfig(exposure_mode="time", exposure_s=0).validate()
    with pytest.raises(ValueError):
        FifoImagingConfig(trigger=3).validate()
    FifoImagingConfig(size_x=512, size_y=512, time_bins=256).validate()
    # 4096 bins are allowed; big cubes switch to uint16
    c = FifoImagingConfig(size_x=512, size_y=512, time_bins=4096)
    c.validate()
    assert c.cube_dtype == np.uint16
    assert FifoImagingConfig(size_x=256, size_y=256, time_bins=256).cube_dtype == np.uint32


def test_binner_uint16_saturates_instead_of_wrapping():
    stream = make_stream(2, 1, n_frames=1, photons_per_pixel=lambda y, x: 3)
    b = PhotonBinner(2, 1, 1, dtype=np.uint16)
    b.cube[:] = 65534
    b.add(stream)
    assert b.cube.max() == 65535 and b.saturated == 2
    assert b.photons_binned == 6


def test_plain_fifo_format_enables_markers_via_routing_mode(tmp_path):
    stream = make_stream(4, 3, n_frames=1, photons_per_pixel=lambda y, x: 1)
    spc = FakeFifoSPC(stream, n_modules=1)
    gvd = FifoFakeGVD()
    gvd.open()
    gvd.set_frame_size(0, 16)
    acq = FifoImagingAcquisition(spc, gvd)  # type: ignore[arg-type]
    # pixel active high (bit2 of scan_polarity) -> marker 0 edge bit 12
    acq.configure(FifoImagingConfig(size_x=4, size_y=3, time_bins=16, format="fifo", scan_polarity=0x4, timeout_s=10))
    assert spc.params[(0, SPCParam.STOP_ON_TIME)] == 0
    assert spc.params[(0, SPCParam.MODE)] == spcm.MODE_ROUT_OUT
    assert spc.params[(0, SPCParam.ADC_RESOLUTION)] == 4  # 16 bins -> 4-bit micro time
    rout = int(spc.params[(0, SPCParam.ROUTING_MODE)])
    assert rout & 0x0F00 == 0x0F00  # markers 0-3 recorded
    assert rout & 0xF000 == 0x1000  # marker 0 (pixel) rising edge
    assert rout & 0xFF == 0  # undocumented low bits left as read from the module
    assert spc.params[(0, SPCParam.SCAN_POLARITY)] == 0x4
    img = acq.acquire()
    assert img.intensity[0].sum() == 12


def test_raw_spc_file_written(tmp_path):
    sx, sy = 4, 3
    stream = make_stream(sx, sy, n_frames=1, photons_per_pixel=lambda y, x: 1)
    spc = FakeFifoSPC(stream, n_modules=1)
    gvd = FifoFakeGVD()
    gvd.open()
    gvd.set_frame_size(0, 16)
    acq = FifoImagingAcquisition(spc, gvd)  # type: ignore[arg-type]
    raw = tmp_path / "raw_M1.spc"
    acq.configure(FifoImagingConfig(size_x=sx, size_y=sy, time_bins=16, timeout_s=10, raw_spc_paths={0: raw}))
    img = acq.acquire()
    # image still built from the stream; buffers were kept (no FREE_BUF_STREAM) and copied out
    np.testing.assert_array_equal(img.intensity[0], np.ones((sy, sx), dtype=np.uint32))
    assert not (spc.stream_types[0] & spcm.FREE_BUF_STREAM)
    assert spc.freed_upto[0] == len(stream)  # every buffer freed after saving
    assert img.raw_files == {0: raw}
    data = raw.read_bytes()
    header = np.frombuffer(data[:4], dtype="<u4")[0]
    assert header == spc.fifo_init_vars(0).spc_header
    body = np.frombuffer(data[4:], dtype="<u2")
    assert body.size == len(stream) * 2 and np.all(body == 0xABCD)
    assert img.raw_words[0] == 2 + body.size


@pytest.mark.skipif(find_dll("spcm64") is None, reason="spcm64.dll not found")
def test_sdt_with_parameters_from_simulated_module(tmp_path):
    """The description block is filled from the (simulated) module's parameters; large cubes work."""
    from pymmcore_bh_tcspc.gvd import GVD, SIMULATION_GVD_INI
    from pymmcore_bh_tcspc.sdt import read_image_block, read_sdt

    spc = SPC(SIMULATION_INI)
    gvd = GVD(SIMULATION_GVD_INI)
    with spc, gvd:
        spc.select_modules([0])
        acq = FifoImagingAcquisition(spc, gvd)
        acq.configure(FifoImagingConfig(size_x=512, size_y=512, time_bins=256, n_frames=1))
        # 512 x 512 x 256 = 64M words: far beyond the module's scan memory, fine for the writer
        cube = np.zeros((512, 512, 256), dtype=np.uint16)
        cube[10, 20, 30] = 5
        cube[0, 0, 0] = 65535
        out = tmp_path / "sim.sdt"
        clipped = acq.save_sdt(0, cube, out)
        assert clipped == 0
        s = read_sdt(out)
        m = s.meas_infos[0]
        assert m["mod_type"].item().rstrip(b"\x00") == b"SPC-150"
        assert m["cfd_ll"].item() == pytest.approx(spc.get_parameter(0, SPCParam.CFD_LIMIT_LOW))
        assert m["tac_r"].item() == pytest.approx(spc.get_parameter(0, SPCParam.TAC_RANGE) * 1e-9)
        assert int(m["image_x"]) == 512 and int(m["adc_re"]) == 256
        assert s.blocks[0].length == 512 * 512 * 256 * 2
        assert out.stat().st_size < 2_000_000  # zipped: sparse cube compresses well
        back = read_image_block(out, s.blocks[0], m)
        assert back[10, 20, 30] == 5 and back[0, 0, 0] == 65535 and int(back.sum()) == 65540
        assert int(spc.get_parameter(0, SPCParam.MODE)) == spcm.MODE_FIFO_32M  # untouched
        acq.stop()


@pytest.mark.parametrize("pixel_markers", [True, False])
def test_binner_skips_scanner_lead_in(pixel_markers):
    """GVD pixel clocks run for the whole line (first_pix lead-in) and lines may lead in too."""
    sx, sy, lead_x, lead_y = 4, 3, 2, 1
    ppp = lambda y, x: 1 + (y + 2 * x) % 5  # noqa: E731  (<= 5 photons: stays inside a 10-tick pixel)
    stream = make_stream(sx + lead_x + 1, sy + lead_y, n_frames=1, photons_per_pixel=ppp, pixel_mt=10)
    b = PhotonBinner(sx, sy, 1, use_pixel_markers=pixel_markers, pixel_mt=10.0, first_pix=lead_x, first_line=lead_y)
    b.add(stream)
    expected = np.array([[ppp(y + lead_y, x + lead_x) for x in range(sx)] for y in range(sy)], dtype=np.uint32)
    np.testing.assert_array_equal(b.intensity, expected)


def test_fifo_init_vars_tick_units():
    spc150 = FifoInitVars(fifo_type=spcm.FIFO_150, stream_type=spcm.BH_STREAM, mt_clock=250, spc_header=0)
    assert not spc150.mt_in_fs and spc150.mt_clock_0p1ns == 250 and spc150.tick_s == pytest.approx(25e-9)
    qc104 = FifoInitVars(fifo_type=spcm.FIFO_TDC, stream_type=spcm.BH_STREAM | spcm.TDC_STREAM, mt_clock=2048131, spc_header=0)
    assert qc104.mt_in_fs
    assert qc104.mt_clock_0p1ns == pytest.approx(20.48131)
    assert qc104.tick_s == pytest.approx(2.048131e-9)
