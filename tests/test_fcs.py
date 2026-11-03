"""Multi-tau correlator on synthetic photon streams (no DLL, no Qt)."""

from __future__ import annotations

import numpy as np
import pytest

from pymmcore_bh_tcspc.fcs import (
    FCSCurve,
    MultiTauCorrelator,
    correlate,
    cross_correlate,
    lag_grid_ticks,
    save_fcs_csv,
)

TICK = 25e-9  # SPC-150 internal macro-time clock


def poisson_times(rate: float, duration_s: float, rng, tick_s: float = TICK) -> np.ndarray:
    """Uncorrelated photons: exponential waiting times, quantized to ticks (int64)."""
    n = int(rate * duration_s * 1.2) + 100
    t = np.cumsum(rng.exponential(1.0 / rate, size=n))
    t = t[t < duration_s]
    return np.floor(t / tick_s).astype(np.int64)


def telegraph_times(i_on: float, k_on: float, k_off: float, duration_s: float, rng, tick_s: float = TICK) -> np.ndarray:
    """Two-state blinking: emits ``i_on`` counts/s while on, nothing while off.

    Dwell times are exponential with rates ``k_off`` (on -> off) and ``k_on``
    (off -> on); the intensity correlation is ``(1 - p_on) / p_on * exp(-(k_on + k_off) tau)``
    with ``p_on = k_on / (k_on + k_off)``.
    """
    n_dwell = int(duration_s * (k_on + k_off)) + 200
    on_d = rng.exponential(1.0 / k_off, size=n_dwell)
    off_d = rng.exponential(1.0 / k_on, size=n_dwell)
    dwell = np.empty(2 * n_dwell)
    dwell[0::2] = on_d
    dwell[1::2] = off_d
    edges = np.concatenate([[0.0], np.cumsum(dwell)])
    on_start, on_end = edges[0:-1:2], edges[1::2]
    keep = on_start < duration_s
    on_start, on_end = on_start[keep], np.minimum(on_end[keep], duration_s)
    counts = rng.poisson(i_on * (on_end - on_start))
    starts = np.repeat(on_start, counts)
    lengths = np.repeat(on_end - on_start, counts)
    t = np.sort(starts + rng.random(starts.size) * lengths)
    return np.floor(t / tick_s).astype(np.int64)


# --------------------------------------------------------------------------- #
def test_lag_grid_is_multi_tau_to_at_least_ten_seconds():
    c = MultiTauCorrelator(TICK, channels_per_octave=16, max_lag_s=10.0)
    lag = c.lag_s
    assert lag[0] == pytest.approx(TICK) and lag[-1] >= 10.0
    assert np.all(np.diff(lag) > 0)
    assert c.n_levels == 25 and c.n_lags == 32 + 24 * 16
    # level 0: 32 single-tick lags; every further level 16 lags in one octave with doubled spacing
    levels = lag_grid_ticks(16, int(np.ceil(10.0 / TICK)))
    assert list(levels[0][1]) == list(range(1, 33))
    for k, (shift, lags) in enumerate(levels[1:], start=1):
        assert shift == k and lags.size == 16 and lags[0] == 17 << k and lags[-1] == 32 << k
        assert lags[-1] == 2 * lags[0] - (2 << k)  # one octave: from (m+1) to 2m bins
    with pytest.raises(ValueError):
        lag_grid_ticks(0, 10)


def test_poisson_stream_is_uncorrelated():
    rng = np.random.default_rng(1)
    t = poisson_times(5e4, 10.0, rng)
    cur = correlate(t, TICK, max_lag_s=1.0)
    assert isinstance(cur, FCSCurve) and cur.photons == (t.size,)
    assert cur.duration_s == pytest.approx((t[-1] - t[0]) * TICK)
    g = cur.G[cur.valid]
    assert g.size > 300
    # the first lags have ~600 coincidences each (4 % noise), coarser lags many more
    assert np.max(np.abs(g)) < 0.25
    assert abs(np.mean(g)) < 0.01
    assert np.all(np.abs(cur.G[cur.lag_s > 1e-4][np.isfinite(cur.G[cur.lag_s > 1e-4])]) < 0.03)
    assert int(cur.pairs.sum()) > 0


def test_blinking_stream_gives_the_analytic_correlation_time():
    rng = np.random.default_rng(2)
    k_on = k_off = 2000.0  # tau_c = 1 / (k_on + k_off) = 250 us, amplitude (1 - p_on) / p_on = 1
    t = telegraph_times(2e5, k_on, k_off, 6.0, rng)
    cur = correlate(t, TICK, max_lag_s=0.1)
    tau_c = 1.0 / (k_on + k_off)
    sel = (cur.lag_s >= 2e-6) & (cur.lag_s <= 2 * tau_c) & np.isfinite(cur.G) & (cur.G > 0)
    x, y = cur.lag_s[sel], np.log(cur.G[sel])
    slope, intercept = np.polyfit(x, y, 1)
    assert -1.0 / slope == pytest.approx(tau_c, rel=0.10)
    assert np.exp(intercept) == pytest.approx(1.0, rel=0.15)
    # far beyond tau_c the correlation is gone
    far = cur.G[(cur.lag_s > 20 * tau_c) & np.isfinite(cur.G)]
    assert np.all(np.abs(far) < 0.05)


def test_chunked_feeding_equals_one_piece():
    rng = np.random.default_rng(3)
    t = telegraph_times(1e5, 500.0, 1500.0, 2.0, rng)
    whole = correlate(t, TICK, max_lag_s=5.0)
    # chunks of random length, several cutting through a bin with several photons
    cuts = np.sort(rng.integers(1, t.size, size=40))
    c = MultiTauCorrelator(TICK, max_lag_s=5.0)
    for chunk in np.split(t, cuts):
        c.add(chunk)
    piece = c.result()
    np.testing.assert_array_equal(piece.pairs, whole.pairs)
    np.testing.assert_array_equal(piece.G, whole.G)
    assert piece.photons == whole.photons and piece.duration_s == whole.duration_s
    # chunk boundaries exactly on repeated ticks
    dup = np.repeat(t[:2000], 3)
    whole2 = correlate(dup, TICK, max_lag_s=0.01)
    c2 = MultiTauCorrelator(TICK, max_lag_s=0.01)
    for chunk in np.split(dup, [1, 2, 4, 7, 300, 301, 302, 5999]):
        c2.add(chunk)
    np.testing.assert_array_equal(c2.result().pairs, whole2.pairs)
    np.testing.assert_array_equal(c2.result().G, whole2.G)


def test_cross_correlation_of_identical_streams_equals_autocorrelation():
    rng = np.random.default_rng(4)
    t = telegraph_times(1e5, 1000.0, 1000.0, 2.0, rng)
    auto = correlate(t, TICK, max_lag_s=2.0)
    cross = cross_correlate(t, t, TICK, max_lag_s=2.0, labels=("M1", "M2"))
    np.testing.assert_array_equal(cross.G, auto.G)
    np.testing.assert_array_equal(cross.pairs, 2 * auto.pairs)
    assert cross.photons == (t.size, t.size) and cross.streams == ("M1", "M2")
    # one direction only
    one = cross_correlate(t, t, TICK, max_lag_s=2.0, symmetric=False)
    np.testing.assert_array_equal(one.G, auto.G)


def test_cross_correlation_waits_for_the_slower_stream():
    rng = np.random.default_rng(5)
    t1 = poisson_times(2e4, 1.0, rng)
    t2 = poisson_times(2e4, 1.0, rng)
    whole = cross_correlate(t1, t2, TICK, max_lag_s=0.5)
    c = MultiTauCorrelator(TICK, max_lag_s=0.5, n_streams=2)
    # stream 1 arrives in big pieces, stream 2 in small ones, interleaved
    p1 = np.array_split(t1, 3)
    p2 = np.array_split(t2, 11)
    c.add(p1[0], stream=0)
    assert c.horizon is None and c.pending == p1[0].size  # nothing paired before stream 2 delivers
    for i, chunk in enumerate(p2):
        c.add(chunk, stream=1)
        if i == 4:
            c.add(p1[1], stream=0)
        if i == 8:
            c.add(p1[2], stream=0)
    res = c.result()
    np.testing.assert_array_equal(res.pairs, whole.pairs)
    np.testing.assert_array_equal(res.G, whole.G)
    assert res.pending == whole.pending and res.photons == whole.photons
    # the stream ahead keeps its tail pending; both streams were used up to the common horizon
    assert c.horizon == min(t1[-1], t2[-1])
    assert sum(res.photons) + res.pending == t1.size + t2.size
    # uncorrelated independent streams: G ~ 0
    g = res.G[np.isfinite(res.G) & (res.lag_s > 1e-5)]
    assert np.max(np.abs(g)) < 0.2


def test_unsorted_and_late_photons():
    rng = np.random.default_rng(6)
    t = poisson_times(1e4, 0.5, rng)
    ref = correlate(t, TICK, max_lag_s=0.2)
    c = MultiTauCorrelator(TICK, max_lag_s=0.2)
    shuffled = t.copy()
    rng.shuffle(shuffled)
    c.add(shuffled)  # sorted inside
    np.testing.assert_array_equal(c.result().pairs, ref.pairs)
    c.add(np.array([t[0], t[-1] + 10]))  # one photon earlier than the last seen: dropped
    assert c.dropped == 1 and c.received == [t.size + 1]
    # uint64 input (PHOTON_DTYPE mtime) is accepted
    c2 = MultiTauCorrelator(TICK, max_lag_s=0.2)
    c2.add(t.astype(np.uint64))
    np.testing.assert_array_equal(c2.result().G, ref.G)
    # before any photon: all NaN, nothing crashes
    empty = MultiTauCorrelator(TICK).result()
    assert np.all(np.isnan(empty.G)) and empty.photons == (0,) and empty.duration_s == 0.0
    with pytest.raises(ValueError):
        MultiTauCorrelator(0.0)
    with pytest.raises(ValueError):
        MultiTauCorrelator(TICK, n_streams=3)


def test_short_data_gives_nan_at_long_lags_and_csv_round_trip(tmp_path):
    rng = np.random.default_rng(7)
    t = poisson_times(1e4, 0.05, rng)  # 50 ms of data, lags to 10 s
    cur = correlate(t, TICK, max_lag_s=10.0, label="M1")
    assert np.all(np.isnan(cur.G[cur.lag_s > 0.05]))
    assert np.any(np.isfinite(cur.G[cur.lag_s < 0.01]))
    cross = cross_correlate(t, t, TICK, max_lag_s=10.0, labels=("M1", "M2"), label="M1xM2")
    path = save_fcs_csv(tmp_path / "fcs.csv", [cur, cross], comments=["exposure 0.05 s"])
    text = path.read_text().splitlines()
    assert text[0].startswith("#") and "# exposure 0.05 s" in text
    header_idx = next(i for i, line in enumerate(text) if not line.startswith("#"))
    assert text[header_idx] == "lag_s,G_M1,G_M1xM2"
    data = np.genfromtxt(path, delimiter=",", comments="#", skip_header=header_idx + 1)
    assert data.shape == (cur.lag_s.size, 3)
    np.testing.assert_allclose(data[:, 0], cur.lag_s, rtol=1e-6)
    np.testing.assert_allclose(data[:, 1], cur.G, rtol=1e-6, equal_nan=True)
    other = correlate(t, TICK, max_lag_s=1.0)
    with pytest.raises(ValueError):
        save_fcs_csv(tmp_path / "bad.csv", [cur, other])
    d = cur.as_dict()
    assert d["photons"] == (t.size,) and d["lag_s"].shape == cur.lag_s.shape and d["streams"] == ("M1",)
