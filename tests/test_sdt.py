"""The .sdt writer/reader: structure sizes, round trips, and SPCM/DLL reference files."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from pymmcore_bh_tcspc import sdt
from pymmcore_bh_tcspc.sdt import (
    BLOCK_HEADER,
    FILE_HEADER,
    MEASURE_INFO,
    header_checksum,
    measure_info_from_parameters,
    read_image_block,
    read_sdt,
    write_fifo_image_sdt,
)

SAMPLE = Path(os.environ.get("PYMMCORE_BH_SAMPLE_SDT", r"C:\Users\FLIM\Desktop\data\2024-11-10-data\negative_control\control2\emb_c001.sdt"))


def test_structure_sizes():
    assert FILE_HEADER.itemsize == 42
    assert MEASURE_INFO.itemsize == 2048
    assert BLOCK_HEADER.itemsize == 22
    # first 512 bytes are the old MeasureInfo, the rest the extension
    assert MEASURE_INFO.fields["extension_used"][1] == 511
    assert MEASURE_INFO.fields["StopInfo"][1] == 211
    assert MEASURE_INFO.fields["image_x"][1] == 309


def _params():
    return dict(
        cfd_limit_low=-31.37, cfd_limit_high=5.02, cfd_zc_level=-9.83, cfd_holdoff=5.0, sync_zc_level=-9.83,
        sync_freq_div=1, sync_holdoff=4.0, sync_threshold=-70.59, tac_range=59.95, tac_gain=5, tac_offset=5.88,
        tac_limit_low=3.53, tac_limit_high=96.47, ext_latch_delay=0, repeat_time=1.0, stop_on_time=0,
        stop_on_ovfl=0, dither_range=0, count_incr=1, mem_bank=0, dead_time_comp=1, line_compression=1,
        scan_flyback=(1 << 16) | 1, scan_borders=0, pixel_time=200e-9, pixel_clock=1, trigger=0,
        ext_pixclk_div=1, adc_zoom=0,
    )


@pytest.mark.parametrize("compress", [True, False])
def test_write_and_read_back(tmp_path, compress):
    y, x, t = 12, 20, 16
    rng = np.random.default_rng(1)
    cube = rng.integers(0, 40, size=(y, x, t)).astype(np.uint32)
    cube[0, 0, 0] = 70000  # clipped in the file
    meas = measure_info_from_parameters(module_type=150, serial_no="3F0193", fpga_version=0x202, params=_params())
    out = tmp_path / "img.sdt"
    write_fifo_image_sdt(
        out, cube, meas, module_index=1, mt_clock_0p1ns=250, photons=int(cube.sum()), frames=3, lines=36,
        collect_time_s=2.5, end_time_s=2.4, frame_time_s=0.68, line_time_s=1.3e-3, pixel_time_s=2e-6,
        first_frame_time_s=0.05, polarity=(1, 1, 1), scan_clocks=7, compress=compress,
        when=datetime(2026, 9, 22, 12, 0, 0),
    )
    s = read_sdt(out)
    h = s.header
    assert header_checksum(h.tobytes()) == int(h["chksum"])
    assert int(h["header_valid"]) == 0x5555
    assert (int(h["revision"]) >> 4) & 0xFF == 0x28 and int(h["revision"]) & 0xF == 15
    assert int(h["no_of_meas_desc_blocks"]) == 1 and int(h["no_of_data_blocks"]) == 1
    # SPCM 9.82 reads 512-byte description blocks and wants a setup section (its own FIFO files)
    assert int(h["meas_desc_block_length"]) == 512 and int(h["meas_desc_block_offs"]) == int(h["setup_offs"]) + int(h["setup_length"])
    assert int(h["setup_length"]) == len(s.setup) > 20000 and s.setup.startswith(b"*SETUP") and b"BIN_PARA_BEGIN" in s.setup
    sp = sdt.setup_parameters(s.setup)
    assert sp["SP_MODE"] == 13 and sp["SP_ADC_RE"] == t and sp["SP_IMG_X"] == x and sp["SP_IMG_Y"] == y
    assert sp["SP_COL_T"] == pytest.approx(2.5) and sp["SP_TAC_R"] == pytest.approx(59.95e-9) and sp["SP_SPE_FN"] == str(out)
    assert sp["MP0:MP_CFD_LL"] == pytest.approx(-31.37) and sp["SP_POL_L"] == 1 and sp["SP_PIX_CLK"] == 1
    assert "SPC FCS Data File" in s.info and "Version   : 3  982 M" in s.info and "4 bits ADC" in s.info
    m = s.meas_infos[0]
    assert int(m["meas_mode"]) == 13
    assert int(m["adc_re"]) == t and int(m["image_x"]) == x and int(m["image_y"]) == y
    assert int(m["scan_x"]) == x and int(m["scan_y"]) == y
    assert m["mod_type"].item().rstrip(b"\x00") == b"SPC-150" and m["mod_ser_no"].item().rstrip(b"\x00") == b"3F0193"
    assert int(m["mod_type_code"]) == 150 and int(m["mod_fpga_ver"]) == 0x202
    assert m["tac_r"].item() == pytest.approx(59.95e-9)
    assert (int(m["polarity_l"]), int(m["polarity_f"]), int(m["polarity_p"])) == (1, 1, 1)
    assert int(m["FCSInfo"]["mt_resol"]) == 250 and int(m["FCSInfo"]["calc_photons"]) == int(cube.sum())
    assert int(m["FCSInfo"]["mod"]) == 1 and int(m["FCSInfo"]["fcs_decay_calc"]) == 0x20
    assert int(m["HISTInfo"]["fida_points"]) == 3 and int(m["HISTInfo"]["filda_points"]) == 36
    assert m["HISTInfoExt"]["frame_time"].item() == pytest.approx(0.68)
    assert m["StopInfo"]["flags"].item() & 0x7 == 7
    b = s.blocks[0]
    # SPCM's own block mode for its saved FIFO-image data is 9 (FIFO_DATA_FROM_FILE)
    assert b.block_type & 0xF == 9 and b.block_type & 0xF0 == 0x60 and b.block_type & 0xF00 == 0
    assert bool(b.block_type & 0x1000) == compress
    assert b.length == y * x * t * 2
    assert int(b.header["lblock_no"]) == (0x6 << 20) | (1 << 24) | 1
    back = read_image_block(out, b, m)
    assert back.shape == (y, x, t) and back.dtype == np.uint16
    expected = np.clip(cube, 0, 65535)
    np.testing.assert_array_equal(back, expected)
    if compress:
        assert out.stat().st_size - b.data_offset < b.length  # payload smaller than the raw block
    else:
        assert out.stat().st_size - b.data_offset == b.length


def test_dll_style_file_without_setup(tmp_path):
    """setup=None gives the old DLL-style file (no setup section, "SPC DLL Data File")."""
    meas = measure_info_from_parameters(module_type=150, serial_no="x", fpga_version=0, params=_params())
    out = tmp_path / "dll.sdt"
    write_fifo_image_sdt(out, np.ones((2, 3, 4), dtype=np.uint32), meas, setup=None)
    s = read_sdt(out)
    assert int(s.header["setup_length"]) == 0 and "SPC DLL Data File" in s.info
    assert int(s.header["meas_desc_block_length"]) == 512
    np.testing.assert_array_equal(read_image_block(out, s.blocks[0], s.meas_infos[0]), np.ones((2, 3, 4), dtype=np.uint16))


def test_setup_templates_are_spcm_sections_and_patch_cleanly():
    """The templates are the setup sections of SPCM 9.82 files of this instrument; patching rewrites
    only the named parameter lines and keeps the binary part byte for byte."""
    for kind, mode in (("fifo", 11), ("fifo_image", 13)):
        tpl = sdt.load_setup_template(kind)
        assert tpl is not None and tpl.startswith(b"*SETUP\r\n") and tpl.rstrip().endswith(b"*END")
        marker = tpl.find(b"BIN_PARA_BEGIN")
        assert marker > 0 and len(tpl) - marker == 22084  # the binary panel-state part of SPCM 9.82
        sp = sdt.setup_parameters(tpl)
        assert sp["SP_MODE"] == mode and sp["SP_TAC_R"] == pytest.approx(5.9954019e-08) and sp["SP_DITH"] == 128
        assert "MP1:MP_TAC_OF" in sp
        patched = sdt.patch_setup(tpl, {"SP_MODE": 11, "SP_ADC_RE": 64, "SP_COL_T": 3.25, "SP_STOPT": 1,
                                        "MP1:MP_TAC_OF": 5.1, "SP_SPE_FN": r"c:\out\x.sdt", "NOT_A_KEY": 1})
        assert patched[patched.find(b"BIN_PARA_BEGIN"):] == tpl[marker:]  # binary part untouched
        sp2 = sdt.setup_parameters(patched)
        assert sp2["SP_MODE"] == 11 and sp2["SP_ADC_RE"] == 64 and sp2["SP_COL_T"] == pytest.approx(3.25)
        assert sp2["SP_STOPT"] is True and sp2["MP1:MP_TAC_OF"] == pytest.approx(5.1) and sp2["SP_SPE_FN"] == r"c:\out\x.sdt"
        assert sp2["MP0:MP_TAC_OF"] == sp["MP0:MP_TAC_OF"]  # other lines unchanged
        assert {k for k in sp if k != "SP_SPE_FN"} == {k for k in sp2 if k != "SP_SPE_FN"}
        assert b"#SP [SP_COL_T,F,3.25]\r\n" in patched  # SPCM's own line format kept (CRLF)


def test_block_size_limit(tmp_path):
    meas = measure_info_from_parameters(module_type=150, serial_no="x", fpga_version=0, params=_params())
    big = np.zeros((1, 1, 1), dtype=np.uint16)
    # fake a cube shape beyond 2 GiB without allocating: use a strided view
    huge = np.lib.stride_tricks.as_strided(big, shape=(4096, 4096, 256), strides=(0, 0, 0))
    with pytest.raises(ValueError, match="2 GiB"):
        write_fifo_image_sdt(tmp_path / "x.sdt", huge, meas)


@pytest.mark.skipif(not SAMPLE.exists(), reason="SPCM sample .sdt not available")
def test_spcm_sample_file_is_understood():
    s = read_sdt(SAMPLE)
    assert header_checksum(s.header.tobytes()) == int(s.header["chksum"])
    m = s.meas_infos[0]
    assert int(m["meas_mode"]) == sdt.MEAS_MODE_FIFO_IMAGE
    assert "SPC FCS Data File" in s.info and "Version   : 3" in s.info
    b = s.blocks[0]
    assert b.block_type & 0x1000  # zipped
    cube = read_image_block(SAMPLE, b, m)
    assert cube.shape == (int(m["image_y"]), int(m["image_x"]), int(m["adc_re"]))
    assert int(cube.sum()) == int(m["FCSInfo"]["calc_photons"])


def test_qc104_module_code_and_raw_mt_resol(tmp_path):
    """SPC-QC-104: module code 0x8b and FCSInfo.mt_resol = the DLL's femtosecond mt_clock."""
    from pymmcore_bh_tcspc.sdt import fifo_decay_part, write_fifo_decays_sdt

    meas = measure_info_from_parameters(module_type=104, serial_no="x", fpga_version=0, params=_params())
    hist = np.arange(256, dtype=np.uint32)
    part = fifo_decay_part(hist, meas, mt_clock_0p1ns=20.48131, mt_resol=2048131, photons=int(hist.sum()))
    out = write_fifo_decays_sdt(tmp_path / "qc.sdt", [part])
    s = read_sdt(out)
    assert (int(s.header["revision"]) >> 4) & 0xFF == 0x8B
    m = s.meas_infos[0]
    assert m["mod_type"].rstrip(b"\x00") == b"SPC-QC-104"
    assert int(m["FCSInfo"]["mt_resol"]) == 2048131
    # without a raw value the 0.1 ns clock is rounded (SPC cards: exact)
    part2 = fifo_decay_part(hist, meas, mt_clock_0p1ns=250.0, photons=1)
    s2 = read_sdt(write_fifo_decays_sdt(tmp_path / "spc.sdt", [part2]))
    assert int(s2.meas_infos[0]["FCSInfo"]["mt_resol"]) == 250
