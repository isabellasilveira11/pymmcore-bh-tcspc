"""Reader for BH ``.spc`` FIFO files (SPC-150 32-bit photon frames). No Qt, no DLL.

The point measurement (``point_fifo.py``) and FIFO imaging write one header
word from ``SPC_get_fifo_init_vars`` followed by the raw 32-bit FIFO words
that ``SPC_get_buffer_from_stream`` returned. This module turns such a file
back into the ``PHOTON_DTYPE`` entries ``SPC_get_photons_from_stream`` would
deliver, in numpy; the DLL route (``SPC_init_phot_stream`` on the file) is
not used because mixing raw words
and a stream crashes the DLL, and a numpy decode is what the correlator and
``scripts/correlate_spc.py`` want anyway.

Frame layout (``C:\\Program Files (x86)\\BH_with_DLL\\SPCM\\SPC_data_file_structure.h``,
"FIFO Data Files (SPC-13x, SPC-140, SPC-15x, SPC-830, ...)", read as one
little-endian 32-bit word) [doc]::

    bits  0-11  MT      macro time (12 bit, ticks of the macro-time clock)
    bits 12-15  R       routing signals (the header says "inverted") / marker bits M0..M3 of a marker frame
    bits 16-27  ADC     reversed micro time: micro time = 4095 - ADC
    bit  28     MARK    marker frame (together with INVALID = 1): R holds M[3:0], ADC unused
    bit  29     GAP     possible recording gap (FIFO was full) before this photon
    bit  30     MTOV    macro-time overflow (add 4096 ticks before this entry)
    bit  31     INVALID no valid photon (routing / ADC); with MTOV and no MARK: bits 0-27 =
                        number of overflows that passed without a photon (the entry is no photon)

The header word: bits 0-23 macro-time clock in 0.1 ns, bits 27-30 number of
routing bits, bit 25 markers recorded, bit 26 raw diagnostic data, bit 31 set.
The tests in ``tests/test_spc_file.py`` pin these constants against entries
the simulated DLL extracts from the same stream.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ._dll import spcm
from .spc import PHOTON_DTYPE

__all__ = [
    "SpcFile",
    "SpcHeader",
    "decode_fifo_words",
    "encode_fifo_words",
    "parse_header",
    "photon_times",
    "read_spc",
]

# frame fields (32-bit word) ------------------------------------------------ [doc]
MT_MASK = 0x00000FFF
MT_BITS = 12
MT_PERIOD = 1 << MT_BITS  # 4096 ticks per macro-time overflow
ROUT_SHIFT = 12
ROUT_MASK = 0x0000F000
ADC_SHIFT = 16
ADC_MASK = 0x0FFF0000
ADC_MAX = 4095
MARK_BIT = 0x10000000
GAP_BIT = 0x20000000
MTOV_BIT = 0x40000000
INVALID_BIT = 0x80000000
OVERFLOW_COUNT_MASK = 0x0FFFFFFF  # INVALID + MTOV entry: number of overflows without a photon
MARKER_FRAME = INVALID_BIT | MARK_BIT  # 0x90000000 (vendor: MARKER0 = 0x90001000 ...)

# header word ---------------------------------------------------------------- [doc]
HDR_MT_CLOCK_MASK = 0x00FFFFFF  # macro-time clock in 0.1 ns units
HDR_MARKERS_BIT = 0x02000000  # file with markers
HDR_RAW_BIT = 0x04000000  # raw diagnostic data (entries have no special meaning)
HDR_ROUT_BITS_MASK = 0x78000000  # number of routing bits
HDR_ROUT_BITS_SHIFT = 27
HDR_INVALID_BIT = 0x80000000

# the PHOTON_DTYPE marker flags are the frame's R field shifted to bits 12-15: identical bits
assert spcm.MARK_0 == 0x1000 and spcm.MARK_3 == 0x8000 and ROUT_MASK == spcm.MARK_0 | spcm.MARK_1 | spcm.MARK_2 | spcm.MARK_3


@dataclass(frozen=True)
class SpcHeader:
    word: int
    mt_clock_0p1ns: int  # macro-time clock in 0.1 ns units (250 = 25 ns)
    routing_bits: int
    markers: bool
    raw: bool

    @property
    def tick_s(self) -> float:
        return self.mt_clock_0p1ns * 1e-10


@dataclass
class SpcFile:
    path: Path
    header: SpcHeader
    words: np.ndarray  # raw 32-bit frames after the header (uint32)
    entries: np.ndarray  # PHOTON_DTYPE: photons (flags 0 / FI_OVR / INV_PH) and markers (MARK_x)
    overflow_entries: int  # INVALID+MTOV counter frames (not in ``entries``)

    @property
    def photons(self) -> np.ndarray:
        """Valid photon entries only (no markers, no invalid photons)."""
        bad = spcm.INV_PH | spcm.MARK_0 | spcm.MARK_1 | spcm.MARK_2 | spcm.MARK_3
        return self.entries[(self.entries["flags"] & bad) == 0]

    @property
    def times(self) -> np.ndarray:
        """Macro times (ticks, int64) of the valid photons: the correlator's input."""
        return photon_times(self.entries)


def parse_header(word: int) -> SpcHeader:
    w = int(word) & 0xFFFFFFFF
    return SpcHeader(
        word=w,
        mt_clock_0p1ns=w & HDR_MT_CLOCK_MASK,
        routing_bits=(w & HDR_ROUT_BITS_MASK) >> HDR_ROUT_BITS_SHIFT,
        markers=bool(w & HDR_MARKERS_BIT),
        raw=bool(w & HDR_RAW_BIT),
    )


def decode_fifo_words(words: np.ndarray, start_overflows: int = 0) -> tuple[np.ndarray, int, int]:
    """Decode raw 32-bit FIFO frames into ``PHOTON_DTYPE`` entries.

    Returns ``(entries, overflow_entries, overflows_total)``: the entries
    (photons and markers, in order; INVALID+MTOV overflow counters are
    consumed, not returned), how many such counter frames there were, and the
    running number of macro-time overflows after the last frame (pass it as
    ``start_overflows`` to decode the next piece of the same stream).

    Per entry: ``mtime`` = MT + 4096 * overflows so far (the overflow flagged
    on a photon counts before it); ``micro_time`` = 4095 - ADC (0 for markers);
    ``rout_chan`` = R field (0 for markers);
    ``flags`` = INV_PH for an invalid photon, FI_OVR for GAP, MARK_x for a
    marker frame (several bits when clocks coincided).
    """
    w = np.ascontiguousarray(words).view(np.uint32) if np.asarray(words).dtype != np.uint32 else np.asarray(words)
    w = w.astype(np.uint32, copy=False).ravel()
    if w.size == 0:
        return np.zeros(0, dtype=PHOTON_DTYPE), 0, int(start_overflows)
    invalid = (w & INVALID_BIT) != 0
    mtov = (w & MTOV_BIT) != 0
    mark = (w & MARK_BIT) != 0
    counter = invalid & mtov & ~mark
    inc = np.where(counter, (w & OVERFLOW_COUNT_MASK).astype(np.int64), mtov.astype(np.int64))
    overflows = np.cumsum(inc) + int(start_overflows)
    keep = ~counter
    wk = w[keep]
    out = np.zeros(int(wk.size), dtype=PHOTON_DTYPE)
    out["mtime"] = (wk & MT_MASK).astype(np.int64) + (overflows[keep] << MT_BITS)
    is_mark = mark[keep] & invalid[keep]
    micro = ADC_MAX - ((wk & ADC_MASK) >> ADC_SHIFT)
    out["micro_time"] = np.where(is_mark, 0, micro)
    rout = (wk & ROUT_MASK) >> ROUT_SHIFT
    out["rout_chan"] = np.where(is_mark, 0, rout)
    flags = np.zeros(wk.size, dtype=np.uint32)
    flags |= np.where(is_mark, wk & ROUT_MASK, 0).astype(np.uint32)  # MARK_0..3 = R bits in place
    flags |= np.where(invalid[keep] & ~is_mark, spcm.INV_PH, 0).astype(np.uint32)
    flags |= np.where((wk & GAP_BIT) != 0, spcm.FI_OVR, 0).astype(np.uint32)
    out["flags"] = flags
    return out, int(np.count_nonzero(counter)), int(overflows[-1])


def encode_fifo_words(entries: np.ndarray) -> np.ndarray:
    """Inverse of :func:`decode_fifo_words` (tests, synthetic .spc files).

    Macro times must be non-decreasing; the overflow between two entries is
    put on the next entry's MTOV bit when it is one period, otherwise an
    INVALID+MTOV counter frame is inserted (as the module does).
    """
    e = np.asarray(entries, dtype=PHOTON_DTYPE)
    if e.size == 0:
        return np.zeros(0, dtype=np.uint32)
    mt = e["mtime"].astype(np.int64)
    if np.any(np.diff(mt) < 0):
        raise ValueError("macro times must be non-decreasing")
    period = mt >> MT_BITS
    jumps = np.diff(np.concatenate([[0], period]))
    flags = e["flags"].astype(np.uint32)
    is_mark = (flags & ROUT_MASK) != 0
    words: list[np.ndarray] = []
    base = (mt & MT_MASK).astype(np.uint32)
    adc = (ADC_MAX - np.clip(e["micro_time"].astype(np.int64), 0, ADC_MAX)).astype(np.uint32)
    rout = (e["rout_chan"].astype(np.uint32) & 0xF) << ROUT_SHIFT
    w = base | np.where(is_mark, MARKER_FRAME | (flags & ROUT_MASK), (adc << ADC_SHIFT) | rout)
    w = w | np.where((flags & spcm.INV_PH) != 0, INVALID_BIT, 0).astype(np.uint32)
    w = w | np.where((flags & spcm.FI_OVR) != 0, GAP_BIT, 0).astype(np.uint32)
    w = w | np.where(jumps >= 1, MTOV_BIT, 0).astype(np.uint32)
    multi = np.flatnonzero(jumps > 1)
    if multi.size == 0:
        return w.astype(np.uint32)
    # insert a counter frame (jumps - 1 further overflows) before each entry with a multi-period jump
    pos = 0
    for i in multi:
        words.append(w[pos:i])
        words.append(np.array([INVALID_BIT | MTOV_BIT | ((int(jumps[i]) - 1) & OVERFLOW_COUNT_MASK)], dtype=np.uint32))
        pos = i
    words.append(w[pos:])
    return np.concatenate(words).astype(np.uint32)


def photon_times(entries: np.ndarray) -> np.ndarray:
    bad = spcm.INV_PH | spcm.MARK_0 | spcm.MARK_1 | spcm.MARK_2 | spcm.MARK_3
    return entries["mtime"][(entries["flags"] & bad) == 0].astype(np.int64)


def read_spc(path: str | Path) -> SpcFile:
    """Read a point / FIFO ``.spc`` written by this plugin (or SPCM / the old engine)."""
    path = Path(path)
    raw = np.fromfile(path, dtype="<u4")
    if raw.size == 0:
        raise ValueError(f"{path}: empty file")
    header = parse_header(int(raw[0]))
    if not header.word & HDR_INVALID_BIT:
        raise ValueError(f"{path}: first word 0x{header.word:08x} is not a .spc header (bit 31 clear)")
    words = raw[1:].astype(np.uint32, copy=False)
    entries, n_counter, _ = decode_fifo_words(words)
    return SpcFile(path=path, header=header, words=words, entries=entries, overflow_entries=n_counter)
