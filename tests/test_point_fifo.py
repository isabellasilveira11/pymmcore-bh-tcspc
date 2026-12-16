"""Point measurement (parked beam): counter on synthetic streams, acquisition with fakes, simulated DLL."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np
import pytest

from pymmcore_bh_tcspc._dll import find_dll, spcm
from pymmcore_bh_tcspc.point_fifo import (
    TRIGGER_ACTIVE_HIGH,
    PointAcquisition,
    PointConfig,
    PointCounter,
    save_point_npz,
)
from pymmcore_bh_tcspc.spc import PHOTON_DTYPE, SPC, SIMULATION_INI, SPCParam
from test_fifo_imaging import FakeFifoSPC
from test_scanner_widget import FakeGVD


def make_point_stream(n_photons: int, mt_step: int = 10, micro=lambda k: (100 + k) % 4096, start_mt: int = 100):
    """Photon-only entries (no markers), evenly spaced in macro time."""
    rows = [(start_mt + k * mt_step, micro(k), 0, 0) for k in range(n_photons)]
    return np.array(rows, dtype=PHOTON_DTYPE)


class FakePointSPC(FakeFifoSPC):
    """FakeFifoSPC whose collection timer "expires" once the stream is exhausted (SPC_ARMED clears),
    and which delivers nothing more after a stop call (plain FIFO: the first call stops)."""

    def __init__(self, stream, n_modules=1, endless=False, never_disarm=False):
        super().__init__(stream, n_modules)
        self.endless = endless  # photons keep coming until stopped
        self.never_disarm = never_disarm  # the timer never ends the measurement
        self.stops_in_run: dict[int, int] = {}
        self.stop_positions: dict[int, list[int]] = {}
        self.base = stream
        self.trigger_pending: set[int] = set()  # modules armed with TRIGGER != 0, waiting for fire_trigger()

    def fire_trigger(self):
        self.trigger_pending.clear()

    def init_buf_stream(self, fifo_type, stream_type, what, mt_clock, mod=0):
        # FakeFifoSPC maps stream handle -> module by index; several runs on one fake (the
        # widget tests measure twice) must hand out the module indices again
        h = len(self.streams) % len(self.active_modules)
        self.streams.append(h)
        self.stream_types.append(int(stream_type))
        return h

    def start_measurement(self, mod):
        super().start_measurement(mod)
        self.stops_in_run[mod] = 0
        self.stop_positions[mod] = []
        self.freed_upto[mod] = 0
        if self.params.get((mod, int(SPCParam.TRIGGER)), 0):
            self.trigger_pending.add(mod)

    def stop_measurement(self, mod):
        if mod in self.stops_in_run:
            self.stops_in_run[mod] += 1
            self.stop_positions[mod].append(self.pos.get(mod, 0))
        return super().stop_measurement(mod)

    def _refill(self, mod):
        if self.endless and self.pos.get(mod, 0) + 50 >= len(self.stream):
            nxt = self.base.copy()
            nxt["mtime"] += self.stream["mtime"][-1] + 10
            self.stream = np.concatenate([self.stream, nxt])

    def _exhausted(self, mod):
        return self.pos.get(mod, 0) >= len(self.stream) and self.pending.get(mod, 0) == 0

    def test_state(self, mod):
        self._refill(mod)
        st = super().test_state(mod)
        stopped = self.stops_in_run.get(mod, 0) > 0
        if stopped or (self._exhausted(mod) and not self.never_disarm):
            st &= ~spcm.SPC_ARMED
        if stopped:
            st |= spcm.SPC_FEMPTY
        if mod in self.trigger_pending and not stopped:
            st |= spcm.SPC_WAIT_TRG
        return st

    def read_fifo_to_stream(self, h, mod, max_words):
        if self.stops_in_run.get(mod, 0) > 0 or mod in self.trigger_pending:
            return 0, 0
        self._refill(mod)
        return super().read_fifo_to_stream(h, mod, max_words)


def test_counter_histogram_and_trace():
    stream = make_point_stream(40, mt_step=10, micro=lambda k: 100 + (k % 2))
    c = PointCounter(hist_bins=16)
    c.set_trace_bin(seconds=100 * 250e-10, mt_clock_0p1ns=250)  # 100 ticks per trace bin = 10 photons
    assert c.trace_bin_ticks == 100
    for chunk in np.array_split(stream, [3, 17, 18]):
        c.add(chunk)
    assert c.photons_seen == 40 and c.markers_seen == 0 and c.overflow_entries == 0
    assert int(c.hist_micro.sum()) == 40 and c.hist_micro[100] == 20 and c.hist_micro[101] == 20
    assert c.hist.shape == (16,) and int(c.hist[100 >> 8]) == 40
    assert int(c.trace.sum()) == 40 and c.trace.max() == 10
    snap = c.live_snapshot(250)
    assert snap["photons"] == 40 and snap["hist_micro"].shape == (16,) and snap["trace_bin_s"] == pytest.approx(2.5e-6)
    assert snap["end_time_s"] == pytest.approx((100 + 39 * 10) * 250e-10)
    # markers and invalid entries are counted, never histogrammed
    extra = np.array([(1000, 5, 0, spcm.MARK_2), (1001, 5, 0, spcm.INV_PH), (1002, 5, 0, spcm.FI_OVR)], dtype=PHOTON_DTYPE)
    c.add(extra)
    assert c.markers_seen == 1 and c.overflow_entries == 1 and c.photons_seen == 41 and c.hist_micro[5] == 1


def _parked_gvd():
    gvd = FakeGVD()
    gvd.open()
    gvd.park_beam(0, 12.5, -3.0)
    gvd.calls.clear()
    return gvd


def test_acquisition_with_fakes_never_touches_the_scan(tmp_path):
    stream = make_point_stream(120, micro=lambda k: 300)
    spc = FakePointSPC(stream, n_modules=2)
    gvd = _parked_gvd()
    acq = PointAcquisition(spc, gvd)  # type: ignore[arg-type]
    cfg = PointConfig(exposure_s=2.0, hist_bins=64, trace_bin_s=100 * 250e-10)
    acq.configure(cfg)
    for m in (0, 1):
        assert spc.params[(m, SPCParam.MODE)] == spcm.MODE_ROUT_OUT
        assert spc.params[(m, SPCParam.STOP_ON_TIME)] == 1 and spc.params[(m, SPCParam.COLLECT_TIME)] == 2.0
        assert spc.params[(m, SPCParam.ADC_RESOLUTION)] == 6  # 64 bins
        assert int(spc.params[(m, SPCParam.ROUTING_MODE)]) & 0xFF00 == 0  # no markers recorded
        assert spc.params[(m, SPCParam.TRIGGER)] == 0
    spc.stale_words = 5
    reports = []
    res = acq.acquire(progress=lambda s, d: reports.append((s, d)))
    for m in (0, 1):
        assert res.photons[m] == 120 and int(res.hist[m].sum()) == 120 and res.hist[m].shape == (64,)
        assert int(res.hist[m][300 >> 6]) == 120
        assert int(res.trace[m].sum()) == 120 and res.trace_bin_s[m] == pytest.approx(2.5e-6)
        assert res.markers[m] == 0 and res.overruns[m] == 0
        assert spc.stops_in_run[m] >= 1
    assert res.stale_words == {0: 5, 1: 0}  # the fake has one stale-word counter: M1 drains it
    assert "collection time 2 s expired" in res.stop_note and not res.timed_out
    assert not res.fifo_overflow
    assert res.parked is True and res.park_offsets == (12.5, -3.0)
    assert res.end_time_s[0] == pytest.approx((100 + 119 * 10) * 250e-10)
    # the scanner was only read (state, park offsets): no stop_scan / start_scan / prepare / park
    assert gvd.calls == [] and gvd.parked
    assert set(spc.closed) == {0, 1}
    assert all(t & spcm.FREE_BUF_STREAM for t in spc.stream_types)
    assert res.live[0]["photons"] == 120
    npz = tmp_path / "m1.npz"
    save_point_npz(npz, res, 0)
    with np.load(npz) as z:
        np.testing.assert_array_equal(z["hist"], res.hist[0])
        assert int(z["photons"]) == 120 and float(z["park_x_percent"]) == 12.5 and int(z["hist_bins"]) == 64


def test_refuses_to_start_unless_parked():
    stream = make_point_stream(10)
    spc = FakePointSPC(stream)
    gvd = FakeGVD()
    gvd.open()
    acq = PointAcquisition(spc, gvd)  # type: ignore[arg-type]
    acq.configure(PointConfig(exposure_s=1.0))
    with pytest.raises(RuntimeError, match="not parked"):
        acq.acquire()
    assert spc.started == set()  # nothing was armed
    # explicitly allowed: measures wherever the mirrors are (a fresh fake per run: its stream
    # handles are tied to the fake's lifetime)
    acq = PointAcquisition(FakePointSPC(stream), gvd)  # type: ignore[arg-type]
    acq.configure(PointConfig(exposure_s=1.0, require_parked=False))
    res = acq.acquire()
    assert res.photons[0] == 10 and res.parked is False
    # without a scanner session the flag is unknown: refused by default, allowed on request
    acq2 = PointAcquisition(FakePointSPC(stream), None)  # type: ignore[arg-type]
    acq2.configure(PointConfig(exposure_s=1.0))
    with pytest.raises(RuntimeError, match="no scanner session"):
        acq2.acquire()
    acq3 = PointAcquisition(FakePointSPC(stream), None)  # type: ignore[arg-type]
    acq3.configure(PointConfig(exposure_s=1.0, require_parked=False))
    assert acq3.acquire().parked is None


def test_raw_spc_file_written(tmp_path):
    stream = make_point_stream(30)
    spc = FakePointSPC(stream)
    acq = PointAcquisition(spc, _parked_gvd())  # type: ignore[arg-type]
    raw = tmp_path / "point_M1.spc"
    acq.configure(PointConfig(exposure_s=1.0, raw_spc_paths={0: raw}))
    res = acq.acquire()
    assert res.photons[0] == 30
    assert not (spc.stream_types[0] & spcm.FREE_BUF_STREAM)  # buffers kept until copied out
    assert spc.freed_upto[0] == len(stream)
    assert res.raw_files == {0: raw}
    data = raw.read_bytes()
    assert np.frombuffer(data[:4], dtype="<u4")[0] == spc.fifo_init_vars(0).spc_header
    body = np.frombuffer(data[4:], dtype="<u2")
    assert body.size == len(stream) * 2 and res.raw_words[0] == 2 + body.size


def test_finish_early_keeps_the_data():
    stream = make_point_stream(200)
    spc = FakePointSPC(stream, endless=True)
    spc.chunk = 2  # slow enough to interrupt
    acq = PointAcquisition(spc, _parked_gvd())  # type: ignore[arg-type]
    acq.configure(PointConfig(exposure_s=100.0))
    threading.Timer(0.3, acq.finish_early).start()
    res = acq.acquire()
    assert res.photons[0] > 0 and "stopped by the user" in res.stop_note and not res.timed_out
    assert spc.stops_in_run[0] >= 1


def test_abort_drops_the_data():
    spc = FakePointSPC(make_point_stream(200), endless=True)
    spc.chunk = 2
    acq = PointAcquisition(spc, _parked_gvd())  # type: ignore[arg-type]
    acq.configure(PointConfig(exposure_s=100.0))
    threading.Timer(0.2, acq.abort).start()
    with pytest.raises(InterruptedError):
        acq.acquire()
    assert spc.stops_in_run[0] >= 1 and set(spc.closed) == {0}


def test_module_that_never_disarms_is_stopped_and_data_kept():
    """If the collection timer does not end the measurement, stop from software after the
    exposure + grace (timeout_s) and keep what was collected, with a warning."""
    spc = FakePointSPC(make_point_stream(200), endless=True, never_disarm=True)
    spc.chunk = 5
    acq = PointAcquisition(spc, _parked_gvd())  # type: ignore[arg-type]
    acq.configure(PointConfig(exposure_s=0.2, timeout_s=0.5))
    res = acq.acquire()
    assert res.timed_out and "still armed" in res.stop_note and "data kept" in res.stop_note
    assert res.photons[0] > 0 and 0.4 < res.elapsed_s < 10


def test_external_trigger_starts_all_modules_on_one_edge():
    stream = make_point_stream(60, micro=lambda k: 300)
    spc = FakePointSPC(stream, n_modules=2)
    acq = PointAcquisition(spc, _parked_gvd())  # type: ignore[arg-type]
    cfg = PointConfig(exposure_s=1.0, hist_bins=64, trigger=TRIGGER_ACTIVE_HIGH, master_clock=True, trigger_timeout_s=5.0)
    acq.configure(cfg)
    # M1 is the trigger-bus master and defines the edge, M2 waits on the bus; a common macro clock
    assert spc.params[(0, SPCParam.TRIGGER)] == 0x3000 | 2 and spc.params[(1, SPCParam.TRIGGER)] == 0x1000
    assert spc.params[(0, SPCParam.MASTER_CLOCK)] == 1 and spc.params[(1, SPCParam.MASTER_CLOCK)] == 1
    states: list[str] = []
    out: dict = {}
    th = threading.Thread(target=lambda: out.setdefault("res", acq.acquire(progress=lambda s, d: states.append(s))))
    th.start()
    time.sleep(0.3)
    assert th.is_alive() and "waiting for trigger" in states  # the exposure has not begun
    spc.fire_trigger()
    th.join(10)
    res = out["res"]
    assert res.triggered and res.trigger_wait_s >= 0.25
    assert res.photons == {0: 60, 1: 60} and not res.timed_out
    assert "collection time 1 s expired" in res.stop_note


def test_no_trigger_stops_after_the_trigger_timeout():
    spc = FakePointSPC(make_point_stream(10), n_modules=1)
    acq = PointAcquisition(spc, _parked_gvd())  # type: ignore[arg-type]
    acq.configure(PointConfig(exposure_s=1.0, trigger=TRIGGER_ACTIVE_HIGH, trigger_timeout_s=0.3))
    assert spc.params[(0, SPCParam.TRIGGER)] == 2  # a single module: no trigger bus
    assert spc.params[(0, SPCParam.MASTER_CLOCK)] == 0
    t0 = time.monotonic()
    res = acq.acquire()
    assert res.triggered and res.timed_out and "no trigger within 0.3 s" in res.stop_note
    assert 0.25 < time.monotonic() - t0 < 5.0
    with pytest.raises(ValueError):
        PointConfig(trigger=3).validate()


def test_point_sdt_holds_one_decay_block_per_module(tmp_path):
    """Default output: one FIFO-mode .sdt with the decay histogram of every module (SPCM layout)."""
    from pymmcore_bh_tcspc.sdt import (
        DATA_ULONG,
        DATA_ZIPPED,
        DECAY_BLOCK,
        FIFO_DATA_FROM_FILE,
        MEAS_MODE_FIFO,
        read_decay_block,
        read_sdt,
    )
    from pymmcore_bh_tcspc.spc import Rates
    import time

    stream = make_point_stream(90, micro=lambda k: 300 + (k % 3) * 16)
    spc = FakePointSPC(stream, n_modules=2)
    acq = PointAcquisition(spc, _parked_gvd())  # type: ignore[arg-type]
    acq.configure(PointConfig(exposure_s=3.0, hist_bins=256))
    spc.last_rates = {0: (time.monotonic() + 100, Rates(8.0e7, 1e5, 9e4, 8e4)), 1: (time.monotonic() + 100, Rates(8.0e7, 2e5, 9e4, 8e4))}
    res = acq.acquire()
    out = tmp_path / "point.sdt"
    assert acq.save_sdt_all(out, res) == out and out.exists()
    s = read_sdt(out)
    assert "\x04SPC FCS Data File\x04" in s.info and "Version   : 2  982 M" in s.info and "8 bits ADC" in s.info
    assert int(s.header["no_of_data_blocks"]) == 2 and int(s.header["no_of_meas_desc_blocks"]) == 2
    assert int(s.header["meas_desc_block_length"]) == 512
    # setup section cloned from SPCM's FIFO file, patched to this measurement
    from pymmcore_bh_tcspc.sdt import setup_parameters

    sp = setup_parameters(s.setup)
    assert sp["SP_MODE"] == 11 and sp["SP_ADC_RE"] == 256 and sp["SP_COL_T"] == pytest.approx(3.0) and sp["SP_STOPT"] is True
    assert sp["SP_SPE_FN"] == str(out) and sp["SP_TAC_R"] == pytest.approx(59.95e-9)
    for i, block in enumerate(s.blocks):
        m = s.meas_infos[int(block.header["meas_desc_block_no"])]
        assert int(m["meas_mode"]) == MEAS_MODE_FIFO and int(m["adc_re"]) == 256
        assert int(m["image_x"]) == 0 and int(m["scan_x"]) == 0  # no geometry: a decay curve
        assert float(m["col_t"]) == pytest.approx(3.0) and int(m["stopt"]) == 1
        assert int(m["FCSInfo"]["mod"]) == i and int(m["FCSInfo"]["fcs_decay_calc"]) == 1
        assert int(m["FCSInfo"]["calc_photons"]) == 90 and int(m["FCSInfo"]["mt_resol"]) == 250
        assert float(m["FCSInfo"]["end_time"]) == pytest.approx(res.end_time_s[i], rel=1e-6)
        assert float(m["StopInfo"]["max_sync_rate"]) == pytest.approx(8.0e7)
        assert m["tac_r"].item() == pytest.approx(59.95e-9)  # from the (fake) module parameters
        bt = block.block_type
        # as SPCM's own FIFO files: mode 9 (from file), decay, 32-bit, not zipped (type 0x109)
        assert bt & 0xF == FIFO_DATA_FROM_FILE and bt & 0xF0 == DECAY_BLOCK and bt & 0xF00 == DATA_ULONG
        assert not (bt & DATA_ZIPPED) and bt == 0x109
        assert (int(block.header["lblock_no"]) >> 24) & 0x3 == i and int(block.header["lblock_no"]) & 0xFFFFFF == 1
        assert block.length == 256 * 4
        curve = read_decay_block(out, block, m)
        assert curve.dtype == np.uint32 and curve.shape == (256,)
        np.testing.assert_array_equal(curve, res.hist[i])
        assert int(curve.sum()) == 90 and curve[300 >> 4] == 30


def test_live_fcs_curves_in_snapshot_result_npz_and_csv(tmp_path):
    """With fcs on: an autocorrelation per module, the M1 x M2 cross-correlation, the curves in the
    live snapshots and the result, in the .npz and in one .csv; and they equal a one-piece
    correlation of the same photon times."""
    from pymmcore_bh_tcspc.fcs import correlate, cross_correlate
    from pymmcore_bh_tcspc.point_fifo import save_point_fcs_csv

    rng = np.random.default_rng(11)
    n = 3000
    mt = np.cumsum(rng.integers(1, 400, size=n)).astype(np.int64)
    stream = np.zeros(n, dtype=PHOTON_DTYPE)
    stream["mtime"] = mt
    stream["micro_time"] = 500
    stream["flags"][::700] = spcm.INV_PH  # invalid photons are not correlated
    # the endless fake repeats the stream (shifted in macro time) until Stop; the two modules consume
    # it at their own pace, so the cross-correlator sees one stream ahead of the other. Paced to
    # ~5E4 photons/s per module (an unpaced fake delivers millions per second and the live
    # correlation legitimately falls behind its 0.1 s interval)

    class _PacedFake(FakePointSPC):
        def read_fifo_to_stream(self, h, mod, max_words):
            import time as _t

            _t.sleep(0.001)
            return super().read_fifo_to_stream(h, mod, max_words)

    spc = _PacedFake(stream, n_modules=2, endless=True)
    spc.chunk = 100
    acq = PointAcquisition(spc, _parked_gvd())  # type: ignore[arg-type]
    cfg = PointConfig(exposure_s=100.0, hist_bins=64, fcs=True, fcs_max_lag_s=0.01, fcs_update_s=0.1)
    acq.configure(cfg)
    reports = []
    threading.Timer(1.3, acq.finish_early).start()
    res = acq.acquire(progress=lambda s, d: reports.append((s, d)))
    assert "stopped by the user" in res.stop_note
    consumed = {m: spc.stream[: spc.pos[m]] for m in (0, 1)}
    valid = {m: e["mtime"][(e["flags"] & spcm.INV_PH) == 0].astype(np.int64) for m, e in consumed.items()}
    assert all(v.size > 500 for v in valid.values())
    ref = {m: correlate(valid[m], 250e-10, max_lag_s=0.01) for m in (0, 1)}
    assert set(res.fcs) == {0, 1} and res.fcs_cross is not None and res.fcs_cross_modules == (0, 1)
    for m in (0, 1):
        cur = res.fcs[m]
        assert cur.label == f"M{m + 1}" and cur.photons == (valid[m].size,) and cur.pending == 0
        np.testing.assert_array_equal(cur.G, ref[m].G)
        np.testing.assert_allclose(cur.lag_s, ref[m].lag_s, rtol=1e-12)  # tick: 250 * 1e-10 vs 250e-10
        assert res.live[m]["fcs"]["lag_s"].shape == ref[m].lag_s.shape
        np.testing.assert_array_equal(res.live[m]["fcs"]["G"], ref[m].G)
    xref = cross_correlate(valid[0], valid[1], 250e-10, max_lag_s=0.01)
    np.testing.assert_array_equal(res.fcs_cross.G, xref.G)
    assert res.fcs_cross.label == "M1xM2" and res.fcs_cross.streams == ("M1", "M2")
    assert sum(res.fcs_cross.photons) + res.fcs_cross.pending == valid[0].size + valid[1].size
    assert res.fcs_note == ""
    # live snapshots carried the curves (and the cross) while acquiring (reports every 0.5 s,
    # flushes every 0.1 s: the first report has no curve yet, the later ones do)
    live_reports = [d for s, d in reports if "live" in d]
    assert len(live_reports) >= 2 and "fcs" not in live_reports[0]["live"][0]
    assert "fcs" in live_reports[-1]["live"][0] and live_reports[-1]["fcs_cross"]["modules"] == (0, 1)
    assert live_reports[-1]["live"][0]["fcs"]["photons"][0] <= valid[0].size
    assert any(s == "correlating" for s, _ in reports)
    ref = ref[0]
    xref_same = cross_correlate(valid[0], valid[0], 250e-10, max_lag_s=0.01)
    np.testing.assert_array_equal(xref_same.G, ref.G)
    # files
    npz = tmp_path / "m1.npz"
    save_point_npz(npz, res, 0)
    with np.load(npz) as z:
        np.testing.assert_array_equal(z["fcs_G"], ref.G)
        np.testing.assert_allclose(z["fcs_lag_s"], ref.lag_s, rtol=1e-12)
        assert int(z["fcs_photons"]) == valid[0].size and float(z["fcs_max_lag_s"]) == 0.01
        np.testing.assert_array_equal(z["fcs_cross_G"], xref.G)
        assert list(z["fcs_cross_modules"]) == [0, 1]
    files = save_point_fcs_csv(tmp_path / "point_fcs.csv", res, {0: "M1", 1: "M2"})
    assert files == [tmp_path / "point_fcs.csv"]
    lines = files[0].read_text().splitlines()
    header = next(line for line in lines if not line.startswith("#"))
    assert header == "lag_s,G_M1,G_M2,G_M1xM2"
    assert any("beam parked at X = 12.500 %" in line for line in lines)
    data = np.genfromtxt(files[0], delimiter=",", comments="#", skip_header=lines.index(header) + 1)
    assert data.shape == (ref.lag_s.size, 4)
    np.testing.assert_allclose(data[:, 1], ref.G, rtol=1e-6, equal_nan=True)
    np.testing.assert_allclose(data[:, 3], xref.G, rtol=1e-6, equal_nan=True)
    # without fcs nothing of this exists
    acq2 = PointAcquisition(FakePointSPC(stream), _parked_gvd())  # type: ignore[arg-type]
    acq2.configure(PointConfig(exposure_s=1.0))
    res2 = acq2.acquire()
    assert res2.fcs == {} and res2.fcs_cross is None and "fcs" not in res2.live[0]
    assert save_point_fcs_csv(tmp_path / "none.csv", res2) == [] and not (tmp_path / "none.csv").exists()
    save_point_npz(tmp_path / "plain.npz", res2, 0)
    with np.load(tmp_path / "plain.npz") as z:
        assert "fcs_G" not in z


def test_live_fcs_interval_grows_when_correlation_is_slow(monkeypatch):
    from pymmcore_bh_tcspc import point_fifo

    stream = make_point_stream(400)
    spc = FakePointSPC(stream)
    spc.chunk = 20
    acq = PointAcquisition(spc, _parked_gvd())  # type: ignore[arg-type]
    acq.configure(PointConfig(exposure_s=1.0, fcs=True, fcs_update_s=0.02))
    orig_add = point_fifo.MultiTauCorrelator.add

    def slow_add(self, times, stream=0):
        import time as _t

        _t.sleep(0.03)
        return orig_add(self, times, stream)

    monkeypatch.setattr(point_fifo.MultiTauCorrelator, "add", slow_add)
    res = acq.acquire()
    assert res.fcs[0].photons == (400,) and "update interval grew" in res.fcs_note
    assert PointConfig(fcs=True, fcs_max_lag_s=0).validate is not None
    with pytest.raises(ValueError):
        PointConfig(fcs=True, fcs_max_lag_s=0).validate()
    with pytest.raises(ValueError):
        PointConfig(fcs=True, fcs_update_s=0).validate()
    PointConfig(fcs=False, fcs_max_lag_s=0).validate()  # ignored when fcs is off


def test_config_validation():
    with pytest.raises(ValueError):
        PointConfig(exposure_s=0).validate()
    with pytest.raises(ValueError):
        PointConfig(hist_bins=100).validate()
    with pytest.raises(ValueError):
        PointConfig(trace_bin_s=-1).validate()
    assert PointConfig(hist_bins=2048).adc_resolution_bits == 12  # 11 bits is not accepted
    assert PointConfig(hist_bins=256).adc_resolution_bits == 8
    assert PointConfig(hist_bins=16).adc_resolution_bits == 4
    PointConfig().validate()


@pytest.mark.skipif(find_dll("spcm64") is None or find_dll("gvd64") is None, reason="BH DLLs not found")
def test_point_measurement_with_simulated_dlls(tmp_path):
    """The simulated SPC emits photons without markers: a point measurement in simulation
    yields a histogram and a trace, writes an .spc, and leaves the simulated beam parked."""
    from pymmcore_bh_tcspc.gvd import GVD, SIMULATION_GVD_INI

    spc = SPC(SIMULATION_INI)
    gvd = GVD(SIMULATION_GVD_INI)
    with spc, gvd:
        spc.select_modules([0])
        gm = gvd.active_modules[0].index
        gvd.park_beam(gm, 10.0, -5.0)
        acq = PointAcquisition(spc, gvd)
        raw = tmp_path / "sim_point_M1.spc"
        acq.configure(PointConfig(exposure_s=1.0, hist_bins=256, raw_spc_paths={0: raw}))
        assert int(spc.get_parameter(0, SPCParam.MODE)) == spcm.MODE_ROUT_OUT
        assert int(spc.get_parameter(0, SPCParam.STOP_ON_TIME)) == 1
        res = acq.acquire()
        assert res.parked is True and res.park_offsets == (10.0, -5.0)
        assert gvd.state(gm).parked and not gvd.state(gm).scanning
        assert res.photons[0] > 0 and int(res.hist[0].sum()) == res.photons[0] and res.hist[0].shape == (256,)
        assert res.trace[0].size > 0 and int(res.trace[0].sum()) == res.photons[0]
        assert raw.exists() and raw.stat().st_size > 4
        header = np.frombuffer(raw.read_bytes()[:4], dtype="<u4")[0]
        assert header == spc.fifo_init_vars(0).spc_header
        assert res.elapsed_s < 1.0 + 6.0  # the exposure plus at most the grace / drain time
        print("sim point:", res.stop_note, res.photons, res.elapsed_s, res.end_state)
        # the .sdt description block is filled from the (simulated) module's parameters
        from pymmcore_bh_tcspc.sdt import read_decay_block, read_sdt

        out = tmp_path / "sim_point.sdt"
        acq.save_sdt_all(out, res)
        s = read_sdt(out)
        m = s.meas_infos[0]
        assert m["mod_type"].item().rstrip(b"\x00") == b"SPC-150"
        assert m["cfd_ll"].item() == pytest.approx(spc.get_parameter(0, SPCParam.CFD_LIMIT_LOW))
        assert m["tac_r"].item() == pytest.approx(spc.get_parameter(0, SPCParam.TAC_RANGE) * 1e-9)
        assert int(m["adc_re"]) == 256 and int(m["dither"]) == int(spc.get_parameter(0, SPCParam.DITHER_RANGE))
        np.testing.assert_array_equal(read_decay_block(out, s.blocks[0], m), res.hist[0])
        assert int(spc.get_parameter(0, SPCParam.MODE)) == spcm.MODE_ROUT_OUT  # untouched by saving
