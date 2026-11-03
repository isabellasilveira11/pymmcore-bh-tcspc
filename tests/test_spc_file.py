"""BH .spc FIFO-word decoding: round trip through the encoder, and against the simulated DLL."""

from __future__ import annotations

import numpy as np
import pytest

from pymmcore_bh_tcspc import point_fifo, spc_file
from pymmcore_bh_tcspc._dll import find_dll, spcm
from pymmcore_bh_tcspc.point_fifo import PointAcquisition, PointConfig, PointCounter
from pymmcore_bh_tcspc.spc import PHOTON_DTYPE, SPC, SIMULATION_INI
from pymmcore_bh_tcspc.spc_file import (
    decode_fifo_words,
    encode_fifo_words,
    parse_header,
    photon_times,
    read_spc,
)


def test_layout_constants_match_the_vendor_header():
    # SPC_data_file_structure.h: INVALID32 / MTOV32 / OVRUN32 / ROUT32 / MT32 / ADC32 and MARKERx
    assert spc_file.INVALID_BIT == 0x80000000 and spc_file.MTOV_BIT == 0x40000000
    assert spc_file.GAP_BIT == 0x20000000 and spc_file.MARK_BIT == 0x10000000
    assert spc_file.ROUT_MASK == 0xF000 and spc_file.MT_MASK == 0xFFF and spc_file.ADC_MASK == 0x0FFF0000
    assert spc_file.MARKER_FRAME | 0x1000 == 0x90001000 and spc_file.MARKER_FRAME | 0x8000 == 0x90008000
    assert spc_file.HDR_ROUT_BITS_MASK == 0x78000000 and spc_file.HDR_MT_CLOCK_MASK == 0x00FFFFFF
    assert spc_file.HDR_MARKERS_BIT == 0x02000000 and spc_file.HDR_RAW_BIT == 0x04000000
    h = parse_header(0xA00000FA)  # what the simulated SPC-150 reports
    assert h.mt_clock_0p1ns == 250 and h.routing_bits == 4 and not h.markers and not h.raw
    assert h.tick_s == pytest.approx(25e-9)
    assert parse_header(0x8A0001F4).routing_bits == 1 and parse_header(0x8A0001F4).markers and parse_header(0x8A0001F4).mt_clock_0p1ns == 500


def test_decode_hand_made_frames():
    words = np.array(
        [
            0x0FFF0005,  # MT 5, ADC 0xFFF -> micro 0, rout 0
            0x0ABC3010,  # MT 0x10, rout 3, ADC 0xABC -> micro 4095 - 0xABC
            0x40000002,  # MTOV: one overflow before this photon, MT 2 -> 4096 + 2
            0xC0000003,  # INVALID + MTOV counter: 3 further overflows, no photon
            0x20000007,  # GAP photon: FI_OVR, MT 7 in period 4
            0x80001234,  # invalid photon (routing / ADC): INV_PH, still carries a macro time
            0x90002009,  # marker frame: line marker (M1) at MT 9
            0xD0004001,  # marker frame with MTOV: frame marker (M2), one more overflow
        ],
        dtype=np.uint32,
    )
    entries, n_counter, overflows = decode_fifo_words(words)
    assert n_counter == 1 and overflows == 5
    assert entries.dtype == PHOTON_DTYPE and entries.size == 7
    assert list(entries["mtime"]) == [5, 0x10, 4096 + 2, 4 * 4096 + 7, 4 * 4096 + 0x234, 4 * 4096 + 9, 5 * 4096 + 1]
    assert list(entries["micro_time"]) == [0, 4095 - 0xABC, 4095, 4095, 4095 - 0, 0, 0]
    assert list(entries["rout_chan"]) == [0, 3, 0, 0, 1, 0, 0]
    assert list(entries["flags"]) == [0, 0, 0, spcm.FI_OVR, spcm.INV_PH, spcm.MARK_1, spcm.MARK_2]
    # continuing a stream: the overflow count carries over
    more, _, total = decode_fifo_words(np.array([0x00000001], dtype=np.uint32), start_overflows=overflows)
    assert more["mtime"][0] == 5 * 4096 + 1 and total == 5
    assert list(photon_times(entries)) == [5, 0x10, 4098, 4 * 4096 + 7]
    empty, n, ov = decode_fifo_words(np.zeros(0, dtype=np.uint32), start_overflows=2)
    assert empty.size == 0 and n == 0 and ov == 2


def test_encode_decode_round_trip_with_long_gaps(tmp_path):
    rng = np.random.default_rng(0)
    n = 5000
    gaps = rng.exponential(300.0, size=n).astype(np.int64)
    gaps[::500] += 4096 * rng.integers(2, 40, size=gaps[::500].size)  # several overflows without a photon
    mt = np.cumsum(gaps)
    entries = np.zeros(n, dtype=PHOTON_DTYPE)
    entries["mtime"] = mt
    entries["micro_time"] = rng.integers(0, 4096, size=n)
    entries["rout_chan"] = rng.integers(0, 16, size=n)
    entries["flags"][10] = spcm.FI_OVR
    entries["flags"][20] = spcm.INV_PH
    entries["flags"][30] = spcm.MARK_0 | spcm.MARK_2
    entries["micro_time"][30] = 0
    entries["rout_chan"][30] = 0
    words = encode_fifo_words(entries)
    assert words.size > n  # counter frames inserted
    back, n_counter, _ = decode_fifo_words(words)
    # one counter frame per jump of more than one period, the jump from macro time 0 included
    assert n_counter == int(np.count_nonzero(np.diff(np.concatenate([[0], mt >> 12])) > 1))
    np.testing.assert_array_equal(back, entries)
    # as a .spc file with a header word
    path = tmp_path / "synthetic_M1.spc"
    header = 0xA00000FA
    path.write_bytes(np.array([header], dtype="<u4").tobytes() + words.astype("<u4").tobytes())
    f = read_spc(path)
    assert f.header.mt_clock_0p1ns == 250 and f.words.size == words.size and f.overflow_entries == n_counter
    np.testing.assert_array_equal(f.entries, entries)
    assert f.photons.size == n - 2 and f.times.size == n - 2
    (tmp_path / "empty.spc").write_bytes(b"")
    with pytest.raises(ValueError):
        read_spc(tmp_path / "empty.spc")
    (tmp_path / "noheader.spc").write_bytes(np.array([0x00000005], dtype="<u4").tobytes())
    with pytest.raises(ValueError):
        read_spc(tmp_path / "noheader.spc")
    with pytest.raises(ValueError):
        encode_fifo_words(entries[::-1])


class _RecordingCounter(PointCounter):
    """PointCounter that keeps every entry the DLL extracted."""

    records: list[np.ndarray] = []

    def add(self, entries: np.ndarray) -> None:
        if entries.size:
            _RecordingCounter.records.append(entries.copy())
        super().add(entries)


@pytest.mark.skipif(find_dll("spcm64") is None or find_dll("gvd64") is None, reason="BH DLLs not found")
def test_decoding_matches_the_simulated_dll(tmp_path, monkeypatch):
    """The raw words copied out with SPC_get_buffer_from_stream, decoded here, must give the same
    entries SPC_get_photons_from_stream extracted from the same stream (point measurement in sim)."""
    from pymmcore_bh_tcspc.gvd import GVD, SIMULATION_GVD_INI

    _RecordingCounter.records = []
    monkeypatch.setattr(point_fifo, "PointCounter", _RecordingCounter)
    spc = SPC(SIMULATION_INI)
    gvd = GVD(SIMULATION_GVD_INI)
    with spc, gvd:
        spc.select_modules([0])
        gvd.park_beam(gvd.active_modules[0].index, 0.0, 0.0)
        acq = PointAcquisition(spc, gvd)
        raw = tmp_path / "sim_M1.spc"
        acq.configure(PointConfig(exposure_s=1.0, hist_bins=4096, raw_spc_paths={0: raw}))
        res = acq.acquire()
        fv = spc.fifo_init_vars(0)
    dll = np.concatenate(_RecordingCounter.records)
    assert dll.size == res.photons[0] + res.markers[0] + int(np.count_nonzero(dll["flags"] & spcm.INV_PH))
    f = read_spc(raw)
    assert f.header.word == fv.spc_header and f.header.mt_clock_0p1ns == fv.mt_clock == res.mt_clock_0p1ns[0]
    mine = f.entries
    print(
        f"sim: {f.words.size} words, {mine.size} decoded entries ({f.overflow_entries} overflow counters), "
        f"{dll.size} DLL entries; first words {[hex(int(w)) for w in f.words[:4]]}; "
        f"DLL first {dll[:3].tolist()}; mine first {mine[:3].tolist()}"
    )
    # the DLL stream was opened with what_to_read = photons + markers: drop invalid photons from ours
    mine_valid = mine[(mine["flags"] & spcm.INV_PH) == 0]
    assert mine_valid.size == dll.size, (mine_valid.size, dll.size, f.words.size)
    np.testing.assert_array_equal(mine_valid["flags"], dll["flags"])
    np.testing.assert_array_equal(mine_valid["micro_time"], dll["micro_time"])
    np.testing.assert_array_equal(mine_valid["rout_chan"], dll["rout_chan"])
    np.testing.assert_array_equal(mine_valid["mtime"], dll["mtime"])
