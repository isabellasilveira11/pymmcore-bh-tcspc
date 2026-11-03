"""Streaming multi-tau photon correlator for the point measurement.

No Qt in here.

Input: photon macro times as integer ticks (``PhotInfo64.mtime`` of the SPC
photon stream, one tick = ``mt_clock_0p1ns * 0.1 ns``, 25 ns on the SPC-150
with the internal clock), fed in time-ordered chunks exactly as
:meth:`~pymmcore_bh_tcspc.point_fifo.PointCounter.add` receives them. The
result is the normalized correlation ``G(tau) - 1`` on a multi-tau lag grid,
available at any moment (live) and identical whether the photons arrived in
one piece or in many (the tests assert it).

Lag grid (``channels_per_octave = m``, default 16): level 0 has lags
``1..2m`` ticks in bins of one tick; level ``k >= 1`` has lags
``(m+1..2m) * 2**k`` ticks in bins of ``2**k`` ticks, so every octave beyond
the first carries ``m`` logarithmically spaced channels. Levels are added
until the largest lag reaches ``max_lag_s`` (25 levels, 416 lags, 13.4 s for
25 ns ticks and 10 s).

Estimator per level, with ``n(b)`` the photons in bin ``b`` of width
``2**k`` ticks and ``N`` the number of bins elapsed (symmetric normalization,
Schaetzel 1990):

    G(j) - 1 = A(j) * (N - j) / (M_left(j) * M_right(j)) - 1

    A(j)       = sum_b n_A(b) * n_B(b + j)            coincidences at lag j
    M_left(j)  = photons of stream A in bins  b <  N - j
    M_right(j) = photons of stream B in bins  b >= j

For the autocorrelation A = B. For the cross-correlation M1 x M2 both
directions (A = M1, B = M2 and the reverse) are accumulated and the two
normalized curves averaged (``symmetric=True``), which halves the noise for a
stationary pair of streams whose cross-correlation is even in tau.

Streaming is exact because every pair ``(b, b + j)`` is counted once, when the
*later* bin ``b + j`` is fed: the earlier bin ``b < b + j`` is then complete
(photons arrive in time order), so a bin split across two chunks multiplies
the same, final ``n(b)``. For two streams the pairs are only formed up to the
horizon ``H = min(last time of M1, last time of M2)``; photons beyond ``H``
wait in a pending buffer until the other stream catches up (the acquisition
reads both FIFOs in one loop, so the pending part is at most one read).

The coincidences are found per level with ``searchsorted`` on the sorted,
unique bin indices and one ``bincount``; the cost per chunk is
``O(n log n + pairs)`` with at most ``2m`` pairs per bin, so a level whose
bins hold several photons each costs about ``2m`` operations per bin, not per
photon. One second at 1E5 counts/s correlates in a few hundred ms on this PC;
at 1E6 counts/s the live correlation falls behind and
:class:`~pymmcore_bh_tcspc.point_fifo.PointAcquisition` lengthens its update
interval (the .spc keeps every photon for ``scripts/correlate_spc.py``).

The owner's old C++ engine (``2pscopecontrol/bh/FCS_engine``) only wrote
``.spc`` files; the correlator math here follow Schaetzel's multi-tau scheme
and Wahl et al. 2003 (Opt. Express 11, 3583) for the photon-time (sparse)
evaluation.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import numpy as np

__all__ = [
    "FCSCurve",
    "MultiTauCorrelator",
    "correlate",
    "cross_correlate",
    "lag_grid_ticks",
    "save_fcs_csv",
]

DEFAULT_CHANNELS_PER_OCTAVE = 16
DEFAULT_MAX_LAG_S = 10.0


# --------------------------------------------------------------------------- #
# result
# --------------------------------------------------------------------------- #
@dataclass
class FCSCurve:
    """``G(tau) - 1`` on the multi-tau lag grid, plus what went into it."""

    lag_s: np.ndarray  # (n_lags,) lag in seconds, increasing
    G: np.ndarray  # (n_lags,) G(tau) - 1; NaN where the data is too short for the lag
    pairs: np.ndarray  # (n_lags,) raw coincidence counts A(j) (both directions summed for a cross)
    photons: tuple[int, ...]  # photons used, one entry per stream (correlated up to the horizon)
    duration_s: float  # time span used (first photon to the horizon)
    tick_s: float  # macro-time tick in seconds
    channels_per_octave: int
    label: str = ""
    streams: tuple[str, ...] = ()  # names of the streams (e.g. ("M1",) or ("M1", "M2"))
    pending: int = 0  # photons received but not yet correlated (cross: the stream ahead)
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        """Plain dict for the live snapshot / ``np.savez`` (arrays are copies)."""
        return {
            "lag_s": self.lag_s.copy(),
            "G": self.G.copy(),
            "pairs": self.pairs.copy(),
            "photons": tuple(int(n) for n in self.photons),
            "duration_s": float(self.duration_s),
            "tick_s": float(self.tick_s),
            "channels_per_octave": int(self.channels_per_octave),
            "label": self.label,
            "streams": tuple(self.streams),
            "pending": int(self.pending),
        }

    @property
    def valid(self) -> np.ndarray:
        return np.isfinite(self.G)


# --------------------------------------------------------------------------- #
# lag grid
# --------------------------------------------------------------------------- #
def lag_grid_ticks(channels_per_octave: int, max_lag_ticks: int) -> list[tuple[int, np.ndarray]]:
    """``[(shift, lags_in_ticks), ...]`` per level: bins of ``2**shift`` ticks.

    Level 0 holds lags ``1..2m`` (one-tick bins), every further level
    ``(m+1..2m) * 2**shift``; levels are added until the largest lag is at
    least ``max_lag_ticks``.
    """
    m = int(channels_per_octave)
    if m < 1:
        raise ValueError("channels_per_octave must be >= 1")
    if max_lag_ticks < 1:
        raise ValueError("max_lag_ticks must be >= 1")
    levels = [(0, np.arange(1, 2 * m + 1, dtype=np.int64))]
    shift = 1
    while int(levels[-1][1][-1]) < max_lag_ticks:
        levels.append((shift, np.arange(m + 1, 2 * m + 1, dtype=np.int64) << shift))
        shift += 1
    return levels


# --------------------------------------------------------------------------- #
# internals
# --------------------------------------------------------------------------- #
class _Direction:
    """Accumulators of one ordered pair of streams (A earlier, B later) at one level."""

    __slots__ = ("acc", "hb", "hc", "head", "nA", "nB")

    def __init__(self, n_lags: int, jmax: int):
        self.acc = np.zeros(n_lags, dtype=np.int64)  # A(j) for j = jmin..jmax
        self.hb = np.zeros(0, dtype=np.int64)  # recent A bins (sorted, unique) ...
        self.hc = np.zeros(0, dtype=np.int64)  # ... and their photon counts
        self.head = np.zeros(jmax, dtype=np.int64)  # B photons in bins 0..jmax-1
        self.nA = 0
        self.nB = 0


class _Level:
    __slots__ = ("shift", "lags", "jmin", "jmax", "dirs")

    def __init__(self, shift: int, lags_ticks: np.ndarray, n_dirs: int):
        self.shift = int(shift)
        self.lags = (lags_ticks >> shift).astype(np.int64)  # in bins of this level
        self.jmin = int(self.lags[0])
        self.jmax = int(self.lags[-1])
        if not np.array_equal(self.lags, np.arange(self.jmin, self.jmax + 1)):
            raise ValueError("lags of a level must be consecutive bin multiples")
        self.dirs = [_Direction(self.lags.size, self.jmax) for _ in range(n_dirs)]

    # -------------------------------------------------------------- #
    def process(self, d: _Direction, a_b: np.ndarray, a_c: np.ndarray, b_b: np.ndarray, b_c: np.ndarray, h_bin: int) -> None:
        """Fold new bins of A and of B (all at or before the horizon bin ``h_bin``) into ``d``."""
        jmin, jmax = self.jmin, self.jmax
        if a_b.size:
            d.nA += int(a_c.sum())
            if d.hb.size and d.hb[-1] == a_b[0]:  # a bin split across two chunks
                d.hc[-1] += a_c[0]
                a_b, a_c = a_b[1:], a_c[1:]
            if a_b.size:
                d.hb = np.concatenate([d.hb, a_b])
                d.hc = np.concatenate([d.hc, a_c])
        if b_b.size:
            d.nB += int(b_c.sum())
            if d.hb.size:
                lo = np.searchsorted(d.hb, b_b - jmax, side="left")
                hi = np.searchsorted(d.hb, b_b - jmin, side="right")
                cnt = hi - lo
                total = int(cnt.sum())
                if total:
                    rep = np.repeat(np.arange(b_b.size), cnt)
                    starts = np.cumsum(cnt) - cnt
                    aidx = np.repeat(lo - starts, cnt) + np.arange(total)
                    lag = b_b[rep] - d.hb[aidx]
                    w = b_c[rep] * d.hc[aidx]
                    # integer products summed exactly (< 2**53), so chunking never changes a count
                    d.acc += np.bincount(lag - jmin, weights=w, minlength=jmax - jmin + 1).astype(np.int64)
            early = b_b < jmax
            if early.any():
                d.head[b_b[early]] += b_c[early]  # bins are unique: plain fancy add is exact
        keep_from = h_bin - jmax
        if d.hb.size and d.hb[0] < keep_from:
            i = int(np.searchsorted(d.hb, keep_from, side="left"))
            d.hb = d.hb[i:]
            d.hc = d.hc[i:]

    def curve(self, d: _Direction, h_bin: int) -> tuple[np.ndarray, np.ndarray]:
        """``(G - 1, valid)`` of one direction with the horizon at bin ``h_bin``."""
        n_bins = h_bin + 1
        n_minus_j = n_bins - self.lags
        csum = np.concatenate([[0], np.cumsum(d.hc)])
        idx = np.searchsorted(d.hb, n_minus_j, side="left")
        tail = csum[-1] - csum[idx]  # A photons in the last j bins
        m_left = d.nA - tail
        cum_head = np.concatenate([[0], np.cumsum(d.head)])
        m_right = d.nB - cum_head[self.lags]  # B photons in bins >= j
        valid = (n_minus_j > 0) & (m_left > 0) & (m_right > 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            g = d.acc.astype(np.float64) * n_minus_j.astype(np.float64) / (m_left.astype(np.float64) * m_right.astype(np.float64)) - 1.0
        return np.where(valid, g, np.nan), valid


def _coarsen(b: np.ndarray, c: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Bins of the next level (half the index), counts of equal bins summed. Input sorted."""
    if b.size == 0:
        return b, c
    b2 = b >> 1
    starts = np.flatnonzero(np.diff(b2)) + 1
    if starts.size == 0:
        return b2[:1], np.array([int(c.sum())], dtype=np.int64)
    starts = np.concatenate([[0], starts])
    return b2[starts], np.add.reduceat(c, starts)


# --------------------------------------------------------------------------- #
# the correlator
# --------------------------------------------------------------------------- #
class MultiTauCorrelator:
    """Streaming multi-tau auto- (one stream) or cross-correlator (two streams).

    ``add(times)`` / ``add(times, stream=1)`` take macro-time ticks (integers,
    non-decreasing within and across chunks; a chunk is sorted if needed and
    photons earlier than the last one seen are dropped and counted in
    ``dropped``). ``result()`` returns the current :class:`FCSCurve`.

    ``t0`` is the origin of the bin grid in ticks; ``None`` uses the first
    photon (of either stream), so a macro time that does not start at zero
    does not inflate the normalization with empty bins.
    """

    def __init__(
        self,
        tick_s: float,
        channels_per_octave: int = DEFAULT_CHANNELS_PER_OCTAVE,
        max_lag_s: float = DEFAULT_MAX_LAG_S,
        n_streams: int = 1,
        symmetric: bool = True,
        t0: int | None = None,
        labels: Sequence[str] = (),
    ):
        if tick_s <= 0:
            raise ValueError("tick_s must be > 0")
        if n_streams not in (1, 2):
            raise ValueError("n_streams must be 1 (auto) or 2 (cross)")
        self.tick_s = float(tick_s)
        self.channels_per_octave = int(channels_per_octave)
        self.max_lag_s = float(max_lag_s)
        self.n_streams = int(n_streams)
        self.symmetric = bool(symmetric)
        self.labels = tuple(labels) if labels else tuple(f"S{i + 1}" for i in range(self.n_streams))
        max_lag_ticks = max(int(math.ceil(self.max_lag_s / self.tick_s)), 1)
        if self.n_streams == 1:
            self._pairs = [(0, 0)]
        else:
            self._pairs = [(0, 1), (1, 0)] if self.symmetric else [(0, 1)]
        self._levels = [_Level(shift, lags, len(self._pairs)) for shift, lags in lag_grid_ticks(self.channels_per_octave, max_lag_ticks)]
        self._lag_ticks = np.concatenate([lags for _, lags in lag_grid_ticks(self.channels_per_octave, max_lag_ticks)])
        self._t0 = None if t0 is None else int(t0)
        self._pending: list[list[np.ndarray]] = [[] for _ in range(self.n_streams)]
        self._last: list[int | None] = [None] * self.n_streams  # last time delivered per stream
        self._horizon: int | None = None  # absolute ticks up to which pairs are formed
        self._first: list[int | None] = [None] * self.n_streams
        self.received = [0] * self.n_streams
        self.correlated = [0] * self.n_streams
        self.dropped = 0

    # -------------------------------------------------------------- #
    @property
    def lag_s(self) -> np.ndarray:
        return self._lag_ticks.astype(np.float64) * self.tick_s

    @property
    def n_lags(self) -> int:
        return int(self._lag_ticks.size)

    @property
    def n_levels(self) -> int:
        return len(self._levels)

    @property
    def t0(self) -> int | None:
        return self._t0

    @property
    def horizon(self) -> int | None:
        """Absolute tick up to which both streams are correlated (None before any photon)."""
        return self._horizon

    @property
    def pending(self) -> int:
        return sum(int(a.size) for lst in self._pending for a in lst)

    @property
    def duration_s(self) -> float:
        if self._horizon is None or self._t0 is None:
            return 0.0
        return (self._horizon - self._t0) * self.tick_s

    # -------------------------------------------------------------- #
    def add(self, times, stream: int = 0) -> None:
        """Feed photon macro times (ticks) of ``stream``; correlates what both streams cover."""
        if stream < 0 or stream >= self.n_streams:
            raise ValueError(f"stream must be in 0..{self.n_streams - 1}")
        t = np.asarray(times)
        if t.dtype.kind == "u":
            t = t.astype(np.int64)
        else:
            t = t.astype(np.int64, copy=False)
        t = t.ravel()
        if t.size == 0:
            return
        if t.size > 1 and np.any(np.diff(t) < 0):
            t = np.sort(t, kind="stable")
        last = self._last[stream]
        if last is not None and t[0] < last:
            i = int(np.searchsorted(t, last, side="left"))
            self.dropped += i
            t = t[i:]
            if t.size == 0:
                return
        self.received[stream] += int(t.size)
        if self._first[stream] is None:
            self._first[stream] = int(t[0])
        self._last[stream] = int(t[-1])
        self._pending[stream].append(t)
        self._process_pending()

    def _process_pending(self) -> None:
        if any(v is None for v in self._last):
            return  # a stream has not delivered yet: nothing can be paired safely
        horizon = min(int(v) for v in self._last if v is not None)
        if self._t0 is None:
            self._t0 = min(int(v) for v in self._first if v is not None)
        chunks: list[np.ndarray] = []
        for s in range(self.n_streams):
            if not self._pending[s]:
                chunks.append(np.zeros(0, dtype=np.int64))
                continue
            t = np.concatenate(self._pending[s]) if len(self._pending[s]) > 1 else self._pending[s][0]
            if t.size and t[0] < self._t0:  # only with a caller-supplied t0
                i = int(np.searchsorted(t, self._t0, side="left"))
                self.dropped += i
                t = t[i:]
            cut = int(np.searchsorted(t, horizon, side="right"))
            chunks.append(t[:cut])
            rest = t[cut:]
            self._pending[s] = [rest] if rest.size else []
        if self._horizon is None or horizon > self._horizon:
            self._horizon = horizon
        if all(c.size == 0 for c in chunks):
            return
        h_rel = self._horizon - self._t0
        # per stream: level-0 bins (= ticks relative to t0) with multiplicities
        per_stream: list[tuple[np.ndarray, np.ndarray]] = []
        for s, c in enumerate(chunks):
            if c.size:
                self.correlated[s] += int(c.size)
                b, n = np.unique(c - self._t0, return_counts=True)
                per_stream.append((b.astype(np.int64), n.astype(np.int64)))
            else:
                per_stream.append((np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)))
        for level in self._levels:
            h_bin = h_rel >> level.shift
            for d, (ia, ib) in zip(level.dirs, self._pairs):
                a_b, a_c = per_stream[ia]
                b_b, b_c = per_stream[ib]
                level.process(d, a_b, a_c, b_b, b_c, h_bin)
            per_stream = [_coarsen(b, c) for b, c in per_stream]

    # -------------------------------------------------------------- #
    def result(self, label: str = "") -> FCSCurve:
        """The curve from everything correlated so far (NaN where the data is too short)."""
        n = self.n_lags
        if self._horizon is None or self._t0 is None:
            return FCSCurve(
                lag_s=self.lag_s,
                G=np.full(n, np.nan),
                pairs=np.zeros(n, dtype=np.int64),
                photons=tuple(0 for _ in range(self.n_streams)),
                duration_s=0.0,
                tick_s=self.tick_s,
                channels_per_octave=self.channels_per_octave,
                label=label,
                streams=self.labels,
                pending=self.pending,
            )
        h_rel = self._horizon - self._t0
        g_dirs = []
        pairs = np.zeros(n, dtype=np.int64)
        for k in range(len(self._pairs)):
            parts = []
            pos = 0
            for level in self._levels:
                g, _ = level.curve(level.dirs[k], h_rel >> level.shift)
                parts.append(g)
                pairs[pos : pos + level.lags.size] += level.dirs[k].acc
                pos += level.lags.size
            g_dirs.append(np.concatenate(parts))
        if len(g_dirs) == 1:
            G = g_dirs[0]
        else:  # average of the directions that are defined (plain nanmean warns on all-NaN lags)
            stack = np.vstack(g_dirs)
            ok = np.isfinite(stack)
            cnt = ok.sum(axis=0)
            with np.errstate(invalid="ignore", divide="ignore"):
                G = np.where(cnt > 0, np.where(ok, stack, 0.0).sum(axis=0) / np.maximum(cnt, 1), np.nan)
        return FCSCurve(
            lag_s=self.lag_s,
            G=G,
            pairs=pairs,
            photons=tuple(int(v) for v in self.correlated),
            duration_s=h_rel * self.tick_s,
            tick_s=self.tick_s,
            channels_per_octave=self.channels_per_octave,
            label=label,
            streams=self.labels,
            pending=self.pending,
        )


# --------------------------------------------------------------------------- #
# convenience
# --------------------------------------------------------------------------- #
def correlate(
    times,
    tick_s: float,
    channels_per_octave: int = DEFAULT_CHANNELS_PER_OCTAVE,
    max_lag_s: float = DEFAULT_MAX_LAG_S,
    label: str = "",
) -> FCSCurve:
    """Autocorrelation of one photon stream (macro-time ticks) in one go."""
    c = MultiTauCorrelator(tick_s, channels_per_octave, max_lag_s, labels=(label,) if label else ())
    c.add(times)
    return c.result(label=label)


def cross_correlate(
    times_a,
    times_b,
    tick_s: float,
    channels_per_octave: int = DEFAULT_CHANNELS_PER_OCTAVE,
    max_lag_s: float = DEFAULT_MAX_LAG_S,
    symmetric: bool = True,
    labels: Sequence[str] = (),
    label: str = "",
) -> FCSCurve:
    """Cross-correlation of two photon streams on the same tick."""
    c = MultiTauCorrelator(tick_s, channels_per_octave, max_lag_s, n_streams=2, symmetric=symmetric, labels=labels)
    c.add(times_a, stream=0)
    c.add(times_b, stream=1)
    return c.result(label=label)


def save_fcs_csv(path: str | Path, curves: Sequence[FCSCurve], comments: Sequence[str] = ()) -> Path:
    """Plain-text table ``lag_s, G_<label>, ...`` of curves sharing one lag grid.

    Lines starting with ``#`` carry the metadata (photons, duration, tick,
    channels per octave) and any ``comments``. A curve on a different lag grid
    raises ``ValueError``; write it to a file of its own.
    """
    curves = list(curves)
    if not curves:
        raise ValueError("no curves")
    lag = curves[0].lag_s
    for c in curves[1:]:
        if c.lag_s.shape != lag.shape or not np.allclose(c.lag_s, lag):
            raise ValueError(f"curve {c.label!r} is on a different lag grid")
    path = Path(path)
    cols = [c.label or f"G{i + 1}" for i, c in enumerate(curves)]
    lines = ["# pymmcore-bh-tcspc FCS curve(s): G(tau) - 1, multi-tau, symmetric normalization"]
    for text in comments:
        lines.append(f"# {text}")
    for c in curves:
        lines.append(
            f"# {c.label or 'G'}: streams {'/'.join(c.streams)}, photons {'/'.join(str(n) for n in c.photons)}, "
            f"duration {c.duration_s:.6g} s, tick {c.tick_s:.6g} s, {c.channels_per_octave} channels/octave, "
            f"pending {c.pending}"
        )
    lines.append("lag_s," + ",".join(f"G_{name}" for name in cols))
    body = np.column_stack([lag] + [c.G for c in curves])
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
        np.savetxt(f, body, delimiter=",", fmt="%.9g")
    return path
