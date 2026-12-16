"""Becker & Hickl ``.sdt`` files: structures, a reader and a FIFO-image writer.

Layouts follow ``SPC_data_file_structure.h`` shipped with SPCM (valid for
SPCM 9.66 and newer, file revision 15). Everything is little-endian and packed.

The DLL's own ``SPC_save_data_to_sdtfile`` refuses FIFO modes and is limited
to data that fits the module memory, so FIFO-imaging results are written here
directly, in the block types SPCM uses for its own FIFO-image files.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

__all__ = [
    "BH_HDR_LENGTH",
    "FILE_HEADER",
    "MEASURE_INFO",
    "BLOCK_HEADER",
    "SdtSummary",
    "fifo_image_part",
    "read_sdt",
    "write_fifo_image_sdt",
    "write_fifo_images_sdt",
]

BH_HDR_LENGTH = 42
BH_HEADER_CHKSUM = 0x55AA
BH_HEADER_VALID = 0x5555
SOFTWARE_REV = 15
MEASURE_INFO_SIZE = 2048
MAX_BLOCK_BYTES = 2 * 1024**3  # "block length ... up to 2GB" (uncompressed)

# block_type bits 0-3: creation mode
MEAS_DATA = 1
SIM_DATA = 5
FIFO_DATA = 8
FIFO_DATA_FROM_FILE = 9
# bits 4-7: contents
DECAY_BLOCK = 0x00
PAGE_BLOCK = 0x10
IMG_BLOCK = 0x60
# bits 8-11: data type
DATA_USHORT = 0x000
DATA_ULONG = 0x100
DATA_ZIPPED = 0x1000  # data block is a ZIP archive with one member "data_block" (deflate)

# MeasureInfo.meas_mode values seen in files (SPCM "SP_MODE"): 9 = Scan Sync In (DLL-written
# file), 13 = FIFO_IMAGE (SPCM-written file). Not defined in SPC_data_file_structure.h.
MEAS_MODE_SCAN_SYNC_IN = 9
MEAS_MODE_FIFO_IMAGE = 13
# SPCM's SP_MODE: 9 Scan Sync In, 13 FIFO Image (files from this instrument) and 11 FIFO
# (SPCM 9.82 FIFO-mode files of 2026-10-14, "SPCM_A488_FIFO_test_*.sdt": SP_MODE,I,11)
MEAS_MODE_FIFO = 11
# the "Version" line of the identification block starts with the file type (SPC_data_file_structure.h):
# 1 non-FIFO modes, 2 FIFO mode, 3 FIFO image mode; then the writing software's version ("982" =
# SPCM 9.82 on this instrument: SPCM 9.82 warned "created in a newer software" about our files)
FILE_TYPE_FIFO = 2
FILE_TYPE_FIFO_IMAGE = 3
SPCM_VERSION_TEXT = "982"
# SPCM 9.82 reads measurement description blocks of 512 bytes (the MeasureInfo without the
# MeasureInfoExt extension, extension_used = 0): with 2048-byte blocks it warned "Measurement Info
# block ... is too long" and "Block Info in the file longer than current size" [hw 10-14]
MEAS_DESC_BLOCK_BYTES = 512
# Setup sections cloned from SPCM 9.82 files of this instrument (the owner's FIFO measurement of
# 2026-10-14 and the FIFO-image file emb_c001.sdt): SPCM loads a file without a setup section as
# DLL data to be placed in module memory ("No blocks which fit to SPC memory!" for a FIFO image).
# The ASCII part (#SP / #MPn parameter lines) is patched per file; the binary part (SPCM panel
# state) is copied as it is. Missing template file -> DLL-style file without a setup section.
_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
SETUP_TEMPLATES = {
    "fifo": _CONFIG_DIR / "spcm_setup_fifo.bin",
    "fifo_image": _CONFIG_DIR / "spcm_setup_fifo_image.bin",
}
ID_WITH_SETUP = "SPC FCS Data File"  # what SPCM writes for FIFO / FIFO-image files (setup + data)
ID_WITHOUT_SETUP = "SPC DLL Data File"  # DLL-written: data only
ZIP_MEMBER = "data_block"
# SPCM writes the identification as "ID : \x04SPC FCS Data File\x04" (seen in its own files);
# the sdtfile package compares against the framed strings and rejects an unframed ID.
ID_FRAME = "\x04"

MODULE_TYPE_CODES = {  # bhfile_header.revision bits 11-4
    130: 0x20, 600: 0x21, 630: 0x22, 700: 0x23, 730: 0x24, 830: 0x25, 140: 0x26, 930: 0x27,
    150: 0x28, 230: 0x29, 131: 0x2A, 160: 0x2B, 151: 0x2E, 152: 0x80, 161: 0x81, 162: 0x82,
    132: 0x83, 180: 0x84, 181: 0x85, 182: 0x86, 185: 0x87, 104: 0x8B,  # SPC-QC-104
}

FILE_HEADER = np.dtype(
    [
        ("revision", "<i2"),
        ("info_offs", "<i4"),
        ("info_length", "<i2"),
        ("setup_offs", "<i4"),
        ("setup_length", "<u2"),
        ("data_block_offs", "<i4"),
        ("no_of_data_blocks", "<i2"),
        ("data_block_length", "<u4"),
        ("meas_desc_block_offs", "<i4"),
        ("no_of_meas_desc_blocks", "<i2"),
        ("meas_desc_block_length", "<i2"),
        ("header_valid", "<u2"),
        ("reserved1", "<u4"),
        ("reserved2", "<u2"),
        ("chksum", "<u2"),
    ],
    align=False,
)
assert FILE_HEADER.itemsize == BH_HDR_LENGTH

MEAS_STOP_INFO = np.dtype(
    [
        ("status", "<u2"), ("flags", "<u2"), ("stop_time", "<f4"), ("cur_step", "<i4"), ("cur_cycle", "<i4"),
        ("cur_page", "<i4"), ("min_sync_rate", "<f4"), ("min_cfd_rate", "<f4"), ("min_tac_rate", "<f4"),
        ("min_adc_rate", "<f4"), ("max_sync_rate", "<f4"), ("max_cfd_rate", "<f4"), ("max_tac_rate", "<f4"),
        ("max_adc_rate", "<f4"), ("reserved1", "<i4"), ("reserved2", "<f4"),
    ],
    align=False,
)
MEAS_FCS_INFO = np.dtype(
    [
        ("chan", "<u2"), ("fcs_decay_calc", "<u2"), ("mt_resol", "<u4"), ("cortime", "<f4"),
        ("calc_photons", "<u4"), ("fcs_points", "<i4"), ("end_time", "<f4"), ("overruns", "<u2"),
        ("fcs_type", "<u2"), ("cross_chan", "<u2"), ("mod", "<u2"), ("cross_mod", "<u2"), ("cross_mt_resol", "<u4"),
    ],
    align=False,
)
MEAS_HIST_INFO = np.dtype(
    [
        ("fida_time", "<f4"), ("filda_time", "<f4"), ("fida_points", "<i4"), ("filda_points", "<i4"),
        ("mcs_time", "<f4"), ("mcs_points", "<i4"), ("cross_calc_phot", "<u4"), ("mcsta_points", "<u2"),
        ("mcsta_flags", "<u2"), ("mcsta_tpp", "<u4"), ("calc_markers", "<u4"), ("fcs_calc_phot", "<u4"),
        ("reserved3", "<u4"),
    ],
    align=False,
)
MEAS_HIST_INFO_EXT = np.dtype(
    [
        ("first_frame_time", "<f4"), ("frame_time", "<f4"), ("line_time", "<f4"), ("pixel_time", "<f4"),
        ("scan_type", "<i2"), ("skip_2nd_line_clk", "<i2"), ("right_border", "<u4"), ("info", "S40"),
    ],
    align=False,
)
MEASURE_INFO_EXT = np.dtype(
    [
        ("DCU_in_use", "<u4"), ("dcu_ser_no", "S16", (4,)), ("axio_name", "S32"), ("axio_lens_name", "S64"),
        ("SIS_in_use", "<u4"), ("sis_ser_no", "S16", (4,)), ("gvd_ser_no", "S16"), ("gvd_zoom_factor", "<f4"),
        ("DCS_FOV_at_zoom_1", "<f4"), ("axio_connected", "<i2"), ("axio_lens_magnifier", "<f4"),
        ("axio_FOV", "<f4"), ("reserve", "S1270"),
    ],
    align=False,
)
MEASURE_INFO = np.dtype(
    [
        ("time", "S9"), ("date", "S11"), ("mod_ser_no", "S16"), ("meas_mode", "<i2"),
        ("cfd_ll", "<f4"), ("cfd_lh", "<f4"), ("cfd_zc", "<f4"), ("cfd_hf", "<f4"), ("syn_zc", "<f4"),
        ("syn_fd", "<i2"), ("syn_hf", "<f4"), ("tac_r", "<f4"), ("tac_g", "<i2"), ("tac_of", "<f4"),
        ("tac_ll", "<f4"), ("tac_lh", "<f4"), ("adc_re", "<i2"), ("eal_de", "<i2"), ("ncx", "<i2"),
        ("ncy", "<i2"), ("page", "<u2"), ("col_t", "<f4"), ("rep_t", "<f4"), ("stopt", "<i2"),
        ("overfl", "S1"), ("use_motor", "<i2"), ("steps", "<u2"), ("offset", "<f4"), ("dither", "<i2"),
        ("incr", "<i2"), ("mem_bank", "<i2"), ("mod_type", "S16"), ("syn_th", "<f4"),
        ("dead_time_comp", "<i2"), ("polarity_l", "<i2"), ("polarity_f", "<i2"), ("polarity_p", "<i2"),
        ("linediv", "<i2"), ("accumulate", "<i2"), ("flbck_y", "<i4"), ("flbck_x", "<i4"),
        ("bord_u", "<i4"), ("bord_l", "<i4"), ("pix_time", "<f4"), ("pix_clk", "<i2"), ("trigger", "<i2"),
        ("scan_x", "<i4"), ("scan_y", "<i4"), ("scan_rx", "<i4"), ("scan_ry", "<i4"), ("fifo_typ", "<i2"),
        ("epx_div", "<i4"), ("mod_type_code", "<u2"), ("mod_fpga_ver", "<u2"),
        ("overflow_corr_factor", "<f4"), ("adc_zoom", "<i4"), ("cycles", "<i4"),
        ("StopInfo", MEAS_STOP_INFO), ("FCSInfo", MEAS_FCS_INFO),
        ("image_x", "<i4"), ("image_y", "<i4"), ("image_rx", "<i4"), ("image_ry", "<i4"),
        ("xy_gain", "<i2"), ("dig_flags", "<i2"), ("adc_de", "<i2"), ("det_type", "<i2"), ("x_axis", "<i2"),
        ("HISTInfo", MEAS_HIST_INFO), ("HISTInfoExt", MEAS_HIST_INFO_EXT),
        ("sync_delay", "<f4"), ("sdel_ser_no", "<u2"), ("sdel_input", "i1"), ("mosaic_ctrl", "i1"),
        ("mosaic_x", "u1"), ("mosaic_y", "u1"), ("frames_per_el", "<i2"), ("chan_per_el", "<i2"),
        ("mosaic_cycles_done", "<i4"), ("mla_ser_no", "<u2"), ("DCC_in_use", "u1"), ("dcc_ser_no", "S12"),
        ("TiSaLas_status", "<u2"), ("TiSaLas_wav", "<u2"), ("AOM_status", "u1"), ("AOM_power", "u1"),
        ("ddg_ser_no", "S8"), ("prior_ser_no", "<i4"), ("mosaic_x_hi", "u1"), ("mosaic_y_hi", "u1"),
        ("reserve", "S11"), ("extension_used", "i1"), ("minfo_ext", MEASURE_INFO_EXT),
    ],
    align=False,
)
assert MEASURE_INFO.itemsize == MEASURE_INFO_SIZE, MEASURE_INFO.itemsize

BLOCK_HEADER = np.dtype(  # revision 15
    [
        ("data_offs_ext", "u1"), ("next_block_offs_ext", "u1"), ("data_offs", "<u4"),
        ("next_block_offs", "<u4"), ("block_type", "<u2"), ("meas_desc_block_no", "<i2"),
        ("lblock_no", "<u4"), ("block_length", "<u4"),
    ],
    align=False,
)
assert BLOCK_HEADER.itemsize == 22


def header_checksum(header_bytes: bytes) -> int:
    """SPCM header checksum: 16-bit sum of the first 40 bytes complemented to 0x55AA."""
    words = np.frombuffer(header_bytes[:40], dtype="<u2")
    return (BH_HEADER_CHKSUM - int(words.sum())) & 0xFFFF


# --------------------------------------------------------------------------- #
# reading
# --------------------------------------------------------------------------- #
@dataclass
class SdtBlock:
    header: np.ndarray  # BLOCK_HEADER record
    data_offset: int
    length: int

    @property
    def block_type(self) -> int:
        return int(self.header["block_type"])


@dataclass
class SdtSummary:
    path: Path
    header: np.ndarray
    info: str
    setup: bytes
    meas_infos: list[np.ndarray]
    blocks: list[SdtBlock]

    def describe(self) -> str:
        h = self.header
        lines = [
            f"{self.path.name}: revision 0x{int(h['revision']):x} (sw rev {int(h['revision']) & 0xF}, "
            f"module code 0x{(int(h['revision']) >> 4) & 0xFF:x}), info {int(h['info_length'])} B, "
            f"setup {int(h['setup_length'])} B, {len(self.meas_infos)} meas desc block(s) of "
            f"{int(h['meas_desc_block_length'])} B, {len(self.blocks)} data block(s), "
            f"longest {int(h['data_block_length'])} B, chksum ok={header_checksum(h.tobytes()) == int(h['chksum'])}",
            "INFO: " + " | ".join(ln.strip() for ln in self.info.splitlines() if ln.strip()),
        ]
        if self.setup:
            asc = self.setup.split(b"BIN_PARA_BEGIN")[0].decode("latin1", errors="replace")
            lines.append(f"SETUP ascii {len(asc)} chars, binary part: {b'BIN_PARA_BEGIN' in self.setup}")
        for i, m in enumerate(self.meas_infos):
            keys = (
                "meas_mode", "adc_re", "scan_x", "scan_y", "scan_rx", "scan_ry", "image_x", "image_y",
                "image_rx", "image_ry", "fifo_typ", "mod_type", "mod_ser_no", "mod_type_code", "mod_fpga_ver",
                "col_t", "pix_time", "pix_clk", "polarity_l", "polarity_f", "polarity_p", "linediv", "trigger",
                "tac_r", "tac_g", "tac_of", "syn_fd", "dead_time_comp", "cycles", "extension_used",
            )
            vals = {k: (m[k].item() if m[k].dtype.kind != "S" else m[k].item().rstrip(b"\x00").decode("latin1")) for k in keys}
            lines.append(f"MEAS[{i}]: {vals}")
            fcs = {k: m["FCSInfo"][k].item() for k in ("chan", "fcs_decay_calc", "mt_resol", "calc_photons", "end_time", "overruns", "mod")}
            hist = {k: m["HISTInfo"][k].item() for k in ("fida_points", "filda_points", "mcs_points", "calc_markers", "fcs_calc_phot")}
            ext = {k: m["HISTInfoExt"][k].item() for k in ("first_frame_time", "frame_time", "line_time", "pixel_time", "scan_type")}
            stop = {k: m["StopInfo"][k].item() for k in ("status", "flags", "stop_time")}
            lines.append(f"  FCSInfo {fcs}\n  HISTInfo {hist}\n  HISTInfoExt {ext}\n  StopInfo {stop}")
            mx = m["minfo_ext"]
            lines.append(
                f"  ext: gvd_ser_no={mx['gvd_ser_no'].item()!r} zoom={mx['gvd_zoom_factor'].item()} "
                f"DCC_in_use={m['DCC_in_use'].item()} dcc_ser_no={m['dcc_ser_no'].item()!r}"
            )
        for i, b in enumerate(self.blocks):
            bh = b.header
            bt = b.block_type
            lines.append(
                f"BLOCK[{i}]: type 0x{bt:x} (mode {bt & 0xF}, contents 0x{bt & 0xF0:x}, data 0x{bt & 0xF00:x}"
                f"{', zipped' if bt & 0x1000 else ''}), meas_desc {int(bh['meas_desc_block_no'])}, "
                f"lblock_no 0x{int(bh['lblock_no']):x}, length {b.length} B at {b.data_offset}, "
                f"next 0x{int(bh['next_block_offs']):x}"
            )
        return "\n".join(lines)


def read_sdt(path: str | Path) -> SdtSummary:
    path = Path(path)
    data = path.read_bytes()
    h = np.frombuffer(data[:BH_HDR_LENGTH], dtype=FILE_HEADER)[0]
    info = data[int(h["info_offs"]) : int(h["info_offs"]) + int(h["info_length"])].decode("latin1", errors="replace")
    setup = data[int(h["setup_offs"]) : int(h["setup_offs"]) + int(h["setup_length"])]
    n_meas = int(h["no_of_meas_desc_blocks"])
    ml = int(h["meas_desc_block_length"])
    meas = []
    for i in range(n_meas):
        off = int(h["meas_desc_block_offs"]) + i * ml
        raw = data[off : off + ml]
        if len(raw) >= MEASURE_INFO_SIZE:
            meas.append(np.frombuffer(raw[:MEASURE_INFO_SIZE], dtype=MEASURE_INFO)[0])
        else:
            meas.append(np.frombuffer(raw.ljust(MEASURE_INFO_SIZE, b"\x00"), dtype=MEASURE_INFO)[0])
    n_blocks = int(h["no_of_data_blocks"])
    if n_blocks == 0x7FFF:
        n_blocks = int(h["reserved1"])
    blocks: list[SdtBlock] = []
    off = int(h["data_block_offs"])
    for _ in range(n_blocks):
        if off + BLOCK_HEADER.itemsize > len(data):
            break
        bh = np.frombuffer(data[off : off + BLOCK_HEADER.itemsize], dtype=BLOCK_HEADER)[0]
        data_off = int(bh["data_offs"]) | (int(bh["data_offs_ext"]) << 32)
        blocks.append(SdtBlock(bh, data_off, int(bh["block_length"])))
        nxt = int(bh["next_block_offs"]) | (int(bh["next_block_offs_ext"]) << 32)
        if nxt <= off:
            break
        off = nxt
    return SdtSummary(path, h, info, setup, meas, blocks)


def read_block(path: str | Path, block: SdtBlock) -> np.ndarray:
    """Return a data block's counts as a flat array (uint16 or uint32 as stored).

    Compressed blocks (DATA_ZIPPED) are a ZIP archive whose single member holds
    the uncompressed block; ``block.length`` is the uncompressed size.
    """
    import io
    import zipfile

    with open(path, "rb") as f:
        f.seek(block.data_offset)
        if block.block_type & DATA_ZIPPED:
            # the archive ends where the next block starts; read generously
            nxt = int(block.header["next_block_offs"]) | (int(block.header["next_block_offs_ext"]) << 32)
            raw = f.read(max(nxt - block.data_offset, 0) or -1)
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                raw = z.read(z.infolist()[0].filename)
        else:
            raw = f.read(block.length)
    dt = np.uint32 if block.block_type & DATA_ULONG else np.uint16
    return np.frombuffer(raw, dtype=dt)


def read_image_block(path: str | Path, block: SdtBlock, meas: np.ndarray, x: int | None = None, y: int | None = None) -> np.ndarray:
    """Return an IMG/PAGE block as a (Y, X, T) array (uint16 or uint32 as stored)."""
    arr = read_block(path, block)
    t = int(meas["adc_re"]) or 65536
    x = x or int(meas["image_x"]) or int(meas["scan_x"])
    y = y or int(meas["image_y"]) or int(meas["scan_y"])
    return arr.reshape(y, x, t)


def read_decay_block(path: str | Path, block: SdtBlock, meas: np.ndarray) -> np.ndarray:
    """Return a DECAY block (one curve of ``adc_re`` points) as a 1-D array."""
    arr = read_block(path, block)
    t = int(meas["adc_re"]) or 65536
    return arr.reshape(-1, t)[0] if arr.size == t else arr.reshape(-1, t)


# --------------------------------------------------------------------------- #
# writing
# --------------------------------------------------------------------------- #
def measure_info_from_parameters(
    *,
    module_type: int,
    serial_no: str,
    fpga_version: int,
    params: dict,
) -> np.ndarray:
    """Build a MEASURE_INFO record from a module's DLL parameter set (``SPCdata`` fields).

    Field mapping follows what ``SPC_save_data_to_sdtfile`` writes for the same
    module (checked against a DLL-written file): TAC range in seconds, ADC
    resolution as number of points, 'N'/'O' for the overflow flag, etc.
    """
    m = np.zeros(1, dtype=MEASURE_INFO)[0]
    g = params.get
    m["mod_ser_no"] = serial_no.encode()[:15]
    m["mod_type"] = ("SPC-QC-104" if module_type == 104 else f"SPC-{module_type}").encode()[:15]
    m["mod_type_code"] = module_type
    m["mod_fpga_ver"] = fpga_version
    m["cfd_ll"] = g("cfd_limit_low", 0.0)
    m["cfd_lh"] = g("cfd_limit_high", 0.0)
    m["cfd_zc"] = g("cfd_zc_level", 0.0)
    m["cfd_hf"] = g("cfd_holdoff", 0.0)
    m["syn_zc"] = g("sync_zc_level", 0.0)
    m["syn_fd"] = int(g("sync_freq_div", 1))
    m["syn_hf"] = g("sync_holdoff", 0.0)
    m["syn_th"] = g("sync_threshold", 0.0)
    m["tac_r"] = float(g("tac_range", 50.0)) * 1e-9  # ns -> s
    m["tac_g"] = int(g("tac_gain", 1))
    m["tac_of"] = g("tac_offset", 0.0)
    m["tac_ll"] = g("tac_limit_low", 0.0)
    m["tac_lh"] = g("tac_limit_high", 0.0)
    m["eal_de"] = int(g("ext_latch_delay", 0))
    m["rep_t"] = g("repeat_time", 10.0)
    m["stopt"] = int(g("stop_on_time", 0))
    m["overfl"] = b"O" if int(g("stop_on_ovfl", 0)) else b"N"
    m["dither"] = int(g("dither_range", 0))
    m["incr"] = int(g("count_incr", 1))
    m["mem_bank"] = int(g("mem_bank", 0))
    m["dead_time_comp"] = int(g("dead_time_comp", 1))
    m["linediv"] = int(np.log2(max(int(g("line_compression", 1)), 1)))
    fb = int(g("scan_flyback", 0))
    m["flbck_x"], m["flbck_y"] = fb & 0xFFFF, fb >> 16
    bd = int(g("scan_borders", 0))
    m["bord_u"], m["bord_l"] = bd & 0xFFFF, bd >> 16
    m["pix_time"] = g("pixel_time", 200e-9)
    m["pix_clk"] = int(g("pixel_clock", 0))
    m["trigger"] = int(g("trigger", 0))
    m["epx_div"] = int(g("ext_pixclk_div", 1))
    m["adc_zoom"] = int(g("adc_zoom", 0))
    m["cycles"] = 1
    m["steps"] = 1
    m["overflow_corr_factor"] = 0.0
    m["StopInfo"]["status"] = 0x10  # SPC_CMD_STOP: stopped by software command
    m["StopInfo"]["min_sync_rate"] = -1.0
    m["StopInfo"]["min_cfd_rate"] = -1.0
    m["StopInfo"]["min_tac_rate"] = -1.0
    m["StopInfo"]["min_adc_rate"] = -1.0
    m["StopInfo"]["max_sync_rate"] = -1.0
    m["StopInfo"]["max_cfd_rate"] = -1.0
    m["StopInfo"]["max_tac_rate"] = -1.0
    m["StopInfo"]["max_adc_rate"] = -1.0
    return m


def write_fifo_image_sdt(
    path: str | Path,
    cube: np.ndarray,
    meas: np.ndarray,
    *,
    title: str = "",
    contents: str = "",
    compress: bool = True,
    when: datetime | None = None,
    setup: bytes | None | str = "auto",
    **module_fields,
) -> Path:
    """Write one module's (Y, X, T) cube as a FIFO-image .sdt (see :func:`write_fifo_images_sdt`).

    ``module_fields`` are the per-module keywords of :func:`fifo_image_part`
    (``module_index``, ``photons``, ``frames``, ...).
    """
    return write_fifo_images_sdt(
        path, [fifo_image_part(cube, meas, **module_fields)], title=title, contents=contents, compress=compress,
        when=when, setup=setup,
    )



def _mt_resol(part: dict) -> int:
    """FCSInfo.mt_resol for a part: the raw DLL ``mt_clock`` when given (fs on the
    SPC-QC-104, as SPCM writes it), else the 0.1 ns macro-time clock rounded."""
    raw = part.get("mt_resol")
    if raw is not None:
        return int(raw)
    return int(round(float(part["mt_clock_0p1ns"])))


def fifo_image_part(
    cube: np.ndarray,
    meas: np.ndarray,
    *,
    module_index: int = 0,
    mt_clock_0p1ns: float = 0,
    mt_resol: int | None = None,
    photons: int = 0,
    frames: int = 0,
    lines: int = 0,
    collect_time_s: float = 0.0,
    end_time_s: float = 0.0,
    frame_time_s: float = 0.0,
    line_time_s: float = 0.0,
    pixel_time_s: float = 0.0,
    first_frame_time_s: float = 0.0,
    polarity: tuple[int, int, int] = (0, 0, 0),
    pixel_markers: bool = True,
    scan_clocks: int = 0,
    overruns: int = 0,
    rates: dict[str, tuple[float, float]] | None = None,
) -> dict:
    """One module's share of a FIFO-image .sdt: its cube and what describes it.

    ``meas`` is a MEASURE_INFO record (see :func:`measure_info_from_parameters`)
    whose module and discriminator fields are kept; geometry, mode, timing
    and photon-count fields are filled by the writer. ``frames`` is the number
    of frames accumulated in the cube and ``lines`` the line reached in the
    last one (SPCM: "current frame / line number", e.g. 23 and 512).
    ``collect_time_s`` is the collection time asked for. ``rates`` maps
    "sync" / "cfd" / "tac" / "adc" to (min, max) counts/s seen during the
    measurement; analysis code takes the laser period from the SYNC rate.
    """
    return dict(locals())


def _fifo_image_measure_info(part: dict, when: datetime) -> tuple[np.ndarray, np.ndarray]:
    """(MEASURE_INFO record, 16-bit data) for one :func:`fifo_image_part`."""
    cube = part["cube"]
    y, x, t = cube.shape
    if t < 1 or t > 4096 or (t & (t - 1)):
        raise ValueError("time bins must be a power of two <= 4096")
    nbytes = x * y * t * 2
    if nbytes > MAX_BLOCK_BYTES:
        raise ValueError(
            f"{x} x {y} x {t} = {nbytes / 2**30:.1f} GiB of 16-bit counts exceeds the 2 GiB "
            "maximum of an .sdt data block; reduce frame size or time bins"
        )
    data = np.ascontiguousarray(np.clip(cube, 0, 65535).astype("<u2"))
    module_index = int(part["module_index"])
    mt_clock = _mt_resol(part)

    m = part["meas"].copy()
    m["time"] = when.strftime("%H:%M:%S").encode()
    m["date"] = when.strftime("%Y-%m-%d").encode()
    m["meas_mode"] = MEAS_MODE_FIFO_IMAGE
    m["adc_re"] = t
    m["ncx"] = 1
    m["ncy"] = 1
    m["page"] = 1
    m["col_t"] = part["collect_time_s"]
    m["scan_x"] = x
    m["scan_y"] = y
    m["scan_rx"] = 1
    m["scan_ry"] = 1
    m["image_x"] = x
    m["image_y"] = y
    m["image_rx"] = 1
    m["image_ry"] = 1
    m["fifo_typ"] = 0  # as in SPCM-written FIFO image files
    m["polarity_l"], m["polarity_f"], m["polarity_p"] = part["polarity"]
    m["pix_clk"] = 1 if part["pixel_markers"] else 0
    if part["pixel_time_s"]:
        m["pix_time"] = part["pixel_time_s"]
    m["StopInfo"]["status"] = 0x10
    m["StopInfo"]["flags"] = (int(part["scan_clocks"]) & 0x7) | 0x0080 | 0x0100  # end of frame found, measurement was running
    m["StopInfo"]["stop_time"] = part["end_time_s"]
    for key, (lo, hi) in (part["rates"] or {}).items():  # SPCM stores the range seen while measuring
        m["StopInfo"][f"min_{key}_rate"] = lo
        m["StopInfo"][f"max_{key}_rate"] = hi
    m["FCSInfo"]["chan"] = 0
    m["FCSInfo"]["fcs_decay_calc"] = 0x20  # 3D image calculated (as SPCM)
    m["FCSInfo"]["mt_resol"] = mt_clock
    m["FCSInfo"]["calc_photons"] = min(int(part["photons"]), 0xFFFFFFFF)
    m["FCSInfo"]["end_time"] = part["end_time_s"]
    m["FCSInfo"]["overruns"] = min(int(part["overruns"]), 0xFFFF)
    m["FCSInfo"]["mod"] = module_index
    m["FCSInfo"]["cross_chan"] = 0
    m["FCSInfo"]["cross_mod"] = module_index
    m["FCSInfo"]["cross_mt_resol"] = mt_clock
    m["HISTInfo"]["fida_points"] = part["frames"]  # current frame number (fifo_image)
    m["HISTInfo"]["filda_points"] = part["lines"]  # current line number (fifo_image)
    m["HISTInfoExt"]["first_frame_time"] = part["first_frame_time_s"]
    m["HISTInfoExt"]["frame_time"] = part["frame_time_s"]
    m["HISTInfoExt"]["line_time"] = part["line_time_s"]
    m["HISTInfoExt"]["pixel_time"] = part["pixel_time_s"]
    m["HISTInfoExt"]["scan_type"] = 0
    return m, data


def write_fifo_images_sdt(
    path: str | Path,
    parts: list[dict],
    *,
    title: str = "",
    contents: str = "",
    compress: bool = True,
    when: datetime | None = None,
    setup: bytes | None | str = "auto",
) -> Path:
    """Write the (Y, X, T) cubes of one or more modules as one FIFO-image .sdt, as SPCM does.

    Layout (from SPCM-written FIFO_IMAGE files of this instrument): an
    identification block, a setup section (SPCM's, cloned from a file of
    this instrument and patched: mode 13, image size, time bins, collection
    time, discriminator settings per module; ``setup`` = ``"auto"`` takes
    the template in ``config/``, ``None`` writes no setup section as the DLL
    does, bytes are used as given), then per module one 512-byte measurement
    description block (``meas_mode`` 13, image geometry in ``image_x/y`` and
    ``adc_re``) and one data block typed FIFO_DATA_FROM_FILE | IMG_BLOCK
    (SPCM's own block mode) with 16-bit counts (clipped at 65535), stored as
    a ZIP archive with a single deflated member ``data_block`` when
    ``compress`` is set. Data block *i* points at description block *i* and
    carries the module number in ``lblock_no``, so readers return the
    modules in the order given (M1, M2, ...). The identification is "SPC
    FCS Data File" with a setup section (SPCM's FIFO files) and "SPC DLL
    Data File" without; SPCM frames the ID with 0x04 characters and the
    ``sdtfile`` package refuses a file without them.

    ``parts`` come from :func:`fifo_image_part`.
    """
    if not parts:
        raise ValueError("nothing to write")
    when = when or datetime.now()
    filled = [_fifo_image_measure_info(p, when) for p in parts]
    y, x, t = parts[0]["cube"].shape
    shapes = ", ".join(f"{p['cube'].shape[1]}x{p['cube'].shape[0]}x{p['cube'].shape[2]}" for p in parts)
    if isinstance(setup, str) and setup == "auto":
        template = load_setup_template("fifo_image")
        setup = patch_setup(template, _setup_values(filled, path, image_size=(x, y))) if template else None
    return _write_fifo_sdt(
        path,
        filled,
        [int(p["module_index"]) for p in parts],
        block_type=FIFO_DATA_FROM_FILE | IMG_BLOCK | DATA_USHORT,
        contents_code=IMG_BLOCK,
        file_type=FILE_TYPE_FIFO_IMAGE,
        adc_bits=int(np.log2(t)) if t > 1 else 0,
        title=title,
        contents=contents or "Results from FIFO_IMAGE measurement (" + shapes + ")",
        compress=compress,
        when=when,
        setup=setup,
    )


# --------------------------------------------------------------------------- #
# setup section (cloned from SPCM files)
# --------------------------------------------------------------------------- #
_SETUP_LINE = re.compile(rb"^(\s*#(SP|MP(\d+)) \[)([A-Z0-9_]+),([A-Z]),(.*?)\]\s*$")


def load_setup_template(kind: str) -> bytes | None:
    """The setup section cloned from an SPCM file ("fifo" or "fifo_image"), or None if not shipped."""
    p = SETUP_TEMPLATES[kind]
    try:
        return p.read_bytes()
    except OSError:
        return None


def setup_parameters(setup: bytes) -> dict[str, object]:
    """Parse the ``#SP [KEY,T,value]`` lines of a setup section; ``#MPn`` lines as ``"MPn:KEY"``.

    Values: I/L/U -> int, F -> float, B -> bool, C/S -> str.
    """
    out: dict[str, object] = {}
    ascii_part = setup.split(b"BIN_PARA_BEGIN")[0]
    for line in ascii_part.splitlines():
        m = _SETUP_LINE.match(line)
        if not m:
            continue
        kind, mod, key, typ, raw = m.group(2).decode(), m.group(3), m.group(4).decode(), m.group(5).decode(), m.group(6)
        text = raw.decode("latin1")
        if typ in ("I", "L", "U"):
            val: object = int(text)
        elif typ == "F":
            val = float(text)
        elif typ == "B":
            val = bool(int(text))
        else:
            val = text
        out[key if kind == "SP" else f"MP{mod.decode()}:{key}"] = val
    return out


def _format_setup_value(typ: str, value) -> bytes:
    if typ in ("I", "L", "U"):
        return str(int(value)).encode()
    if typ == "B":
        return b"1" if value else b"0"
    if typ == "F":
        return f"{float(value):.8g}".encode()  # SPCM prints floats with up to 8 significant digits
    return str(value).encode("latin1")


def patch_setup(setup: bytes, values: dict[str, object]) -> bytes:
    """Return ``setup`` with the ``#SP`` / ``#MPn`` parameter lines in ``values`` rewritten.

    Keys are ``"SP_MODE"`` style for ``#SP`` lines and ``"MP0:MP_CFD_LL"`` for
    the per-module ``#MPn`` lines; the type letter of the line is kept and the
    value formatted for it. Lines whose key is not in ``values`` and the
    binary part after ``BIN_PARA_BEGIN`` are copied unchanged. Keys that are
    not present in the template are ignored (SPCM versions differ).
    """
    marker = b"BIN_PARA_BEGIN"
    idx = setup.find(marker)
    ascii_part, rest = (setup, b"") if idx < 0 else (setup[:idx], setup[idx:])
    out_lines = []
    for line in ascii_part.split(b"\n"):
        m = _SETUP_LINE.match(line)
        if m:
            kind, mod, key, typ = m.group(2).decode(), m.group(3), m.group(4).decode(), m.group(5).decode()
            name = key if kind == "SP" else f"MP{mod.decode()}:{key}"
            if name in values:
                tail = line[len(line.rstrip(b"\r")) :]  # keep the CR of CRLF lines
                line = m.group(1) + key.encode() + b"," + typ.encode() + b"," + _format_setup_value(typ, values[name]) + b"]" + tail
        out_lines.append(line)
    return b"\n".join(out_lines) + rest


def _setup_values(
    filled: list[tuple[np.ndarray, np.ndarray]],
    path: str | Path,
    *,
    image_size: tuple[int, int] | None = None,
) -> dict[str, object]:
    """SP_* / MPn:* values for a cloned setup section, from the description blocks being written."""
    m0 = filled[0][0]
    t = int(m0["adc_re"]) or 65536
    values: dict[str, object] = {
        "SP_MODE": int(m0["meas_mode"]),
        "SP_ADC_RE": t,
        "SP_COL_T": float(m0["col_t"]),
        "SP_REP_T": float(m0["rep_t"]),
        "SP_STOPT": int(m0["stopt"]),
        "SP_OVERFL": m0["overfl"].item().decode("latin1") or "N",
        "SP_TAC_R": float(m0["tac_r"]),
        "SP_TAC_G": int(m0["tac_g"]),
        "SP_TAC_OF": float(m0["tac_of"]),
        "SP_TAC_LL": float(m0["tac_ll"]),
        "SP_TAC_LH": float(m0["tac_lh"]),
        "SP_CFD_LL": float(m0["cfd_ll"]),
        "SP_CFD_LH": float(m0["cfd_lh"]),
        "SP_CFD_ZC": float(m0["cfd_zc"]),
        "SP_CFD_HF": float(m0["cfd_hf"]),
        "SP_SYN_ZC": float(m0["syn_zc"]),
        "SP_SYN_FD": int(m0["syn_fd"]),
        "SP_SYN_HF": float(m0["syn_hf"]),
        "SP_SYN_FQ": float(m0["syn_th"]),
        "SP_DITH": int(m0["dither"]),
        "SP_DTCOMP": int(m0["dead_time_comp"]),
        "SP_MEM_BANK": int(m0["mem_bank"]),
        "SP_PIX_T": float(m0["pix_time"]),
        "SP_PIX_CLK": int(m0["pix_clk"]),
        "SP_POL_L": int(m0["polarity_l"]),
        "SP_POL_F": int(m0["polarity_f"]),
        "SP_POL_P": int(m0["polarity_p"]),
        "SP_TRIGGER": int(m0["trigger"]),
        "SP_SPE_FN": str(Path(path)),
    }
    if image_size is not None:
        x, y = image_size
        values.update({"SP_IMG_X": x, "SP_IMG_Y": y, "SP_SCAN_X": x, "SP_SCAN_Y": y, "SP_IMG_RX": 1, "SP_IMG_RY": 1})
    for i, (m, _) in enumerate(filled):
        pre = f"MP{i}:MP_"
        values.update({
            pre + "CFD_LL": float(m["cfd_ll"]), pre + "CFD_LH": float(m["cfd_lh"]), pre + "CFD_ZC": float(m["cfd_zc"]),
            pre + "CFD_HF": float(m["cfd_hf"]), pre + "SYN_ZC": float(m["syn_zc"]), pre + "SYN_FD": int(m["syn_fd"]),
            pre + "SYN_FQ": float(m["syn_th"]), pre + "SYN_HF": float(m["syn_hf"]), pre + "TAC_LL": float(m["tac_ll"]),
            pre + "TAC_LH": float(m["tac_lh"]), pre + "TAC_OF": float(m["tac_of"]), pre + "TRIGGER": int(m["trigger"]),
        })
    return values


def fifo_decay_part(
    hist: np.ndarray,
    meas: np.ndarray,
    *,
    module_index: int = 0,
    mt_clock_0p1ns: float = 0,
    mt_resol: int | None = None,
    photons: int = 0,
    collect_time_s: float = 0.0,
    end_time_s: float = 0.0,
    overruns: int = 0,
    rates: dict[str, tuple[float, float]] | None = None,
    stop_status: int = 0x10,
) -> dict:
    """One module's share of a FIFO (point measurement) .sdt: its decay histogram.

    ``hist`` is the micro-time histogram (``adc_re`` points, a power of two
    <= 4096); ``meas`` a MEASURE_INFO record from
    :func:`measure_info_from_parameters`. ``collect_time_s`` is the exposure
    asked for, ``end_time_s`` the macro time of the last photon.
    """
    return dict(locals())


def _fifo_decay_measure_info(part: dict, when: datetime) -> tuple[np.ndarray, np.ndarray]:
    """(MEASURE_INFO record, 32-bit data) for one :func:`fifo_decay_part`."""
    hist = np.asarray(part["hist"]).reshape(-1)
    t = hist.size
    if t < 1 or t > 4096 or (t & (t - 1)):
        raise ValueError("histogram bins must be a power of two <= 4096")
    # SPC_data_file_structure.h: a FIFO_DATA decay curve holds adc_re unsigned long (32-bit) points
    data = np.ascontiguousarray(np.clip(hist, 0, 0xFFFFFFFF).astype("<u4"))
    module_index = int(part["module_index"])
    mt_clock = _mt_resol(part)

    m = part["meas"].copy()
    m["time"] = when.strftime("%H:%M:%S").encode()
    m["date"] = when.strftime("%Y-%m-%d").encode()
    m["meas_mode"] = MEAS_MODE_FIFO
    m["adc_re"] = t
    m["ncx"] = 1
    m["ncy"] = 1
    m["page"] = 1
    m["col_t"] = part["collect_time_s"]
    m["stopt"] = 1
    # no scan / image geometry: readers (sdtfile) then shape the block as (1, adc_re)
    m["scan_x"] = m["scan_y"] = m["scan_rx"] = m["scan_ry"] = 0
    m["image_x"] = m["image_y"] = m["image_rx"] = m["image_ry"] = 0
    m["fifo_typ"] = 0
    m["StopInfo"]["status"] = int(part["stop_status"])
    m["StopInfo"]["flags"] = 0x0100  # measurement was running
    m["StopInfo"]["stop_time"] = part["end_time_s"]
    for key, (lo, hi) in (part["rates"] or {}).items():
        m["StopInfo"][f"min_{key}_rate"] = lo
        m["StopInfo"][f"max_{key}_rate"] = hi
    m["FCSInfo"]["chan"] = 0
    m["FCSInfo"]["fcs_decay_calc"] = 0x1  # bit 0: decay curve calculated
    m["FCSInfo"]["mt_resol"] = mt_clock
    m["FCSInfo"]["calc_photons"] = min(int(part["photons"]), 0xFFFFFFFF)
    m["FCSInfo"]["end_time"] = part["end_time_s"]
    m["FCSInfo"]["overruns"] = min(int(part["overruns"]), 0xFFFF)
    m["FCSInfo"]["mod"] = module_index
    m["FCSInfo"]["cross_chan"] = 0
    m["FCSInfo"]["cross_mod"] = module_index
    m["FCSInfo"]["cross_mt_resol"] = mt_clock
    return m, data


def write_fifo_decays_sdt(
    path: str | Path,
    parts: list[dict],
    *,
    title: str = "",
    contents: str = "",
    compress: bool = False,
    when: datetime | None = None,
    setup: bytes | None | str = "auto",
) -> Path:
    """Write the decay histograms of one or more modules as one FIFO-mode .sdt (point measurement).

    Same file layout as :func:`write_fifo_images_sdt` (setup section cloned
    from SPCM's FIFO file of this instrument, mode 11), with per module a
    512-byte description block (``meas_mode`` 11, ``adc_re`` points, no scan
    or image geometry) and a data block typed FIFO_DATA_FROM_FILE |
    DECAY_BLOCK | DATA_ULONG: one curve of ``adc_re`` 32-bit counts, not
    zipped unless ``compress`` is set (SPCM's own FIFO files keep their decay
    blocks plain). ``parts`` come from :func:`fifo_decay_part`.
    """
    if not parts:
        raise ValueError("nothing to write")
    when = when or datetime.now()
    filled = [_fifo_decay_measure_info(p, when) for p in parts]
    t = int(filled[0][1].size)
    if isinstance(setup, str) and setup == "auto":
        template = load_setup_template("fifo")
        setup = patch_setup(template, _setup_values(filled, path)) if template else None
    return _write_fifo_sdt(
        path,
        filled,
        [int(p["module_index"]) for p in parts],
        block_type=FIFO_DATA_FROM_FILE | DECAY_BLOCK | DATA_ULONG,
        contents_code=DECAY_BLOCK,
        file_type=FILE_TYPE_FIFO,
        adc_bits=int(np.log2(t)) if t > 1 else 0,
        title=title,
        contents=contents or f"Results from FIFO measurement (decay curve, {t} points, {len(parts)} module(s))",
        compress=compress,
        when=when,
        setup=setup,
    )


def _write_fifo_sdt(
    path: str | Path,
    filled: list[tuple[np.ndarray, np.ndarray]],
    module_indices: list[int],
    *,
    block_type: int,
    contents_code: int,
    file_type: int,
    adc_bits: int,
    title: str,
    contents: str,
    compress: bool,
    when: datetime,
    setup: bytes | None = None,
) -> Path:
    """Write ``filled`` = [(MEASURE_INFO, data array)] per module as one .sdt (SPCM layout).

    With ``setup`` (a cloned, patched SPCM setup section) the file is what
    SPCM writes itself: ID "SPC FCS Data File", setup after the
    identification, then the 512-byte description blocks and the data
    blocks. Without it the file is DLL-style ("SPC DLL Data File", no setup).
    """
    import io
    import zipfile

    path = Path(path)
    setup = setup or b""
    info = (
        "*IDENTIFICATION\r\n"
        f"  ID        : {ID_FRAME}{ID_WITH_SETUP if setup else ID_WITHOUT_SETUP}{ID_FRAME}\r\n"
        f"  Title     : {title or path.stem}\r\n"
        f"  Version   : {file_type}  {SPCM_VERSION_TEXT} M\r\n"
        f"  Revision  : {adc_bits} bits ADC\r\n"
        f"  Date      : {when.strftime('%Y-%m-%d')}\r\n"
        f"  Time      : {when.strftime('%H:%M:%S')}\r\n"
        "  Author    : pymmcore-bh-tcspc\r\n"
        "  Company   : Unknown\r\n"
        f"  Contents  : {contents}\r\n"
        "*END\r\n\r\n"
    ).encode("latin1")

    payloads = []
    for _, data in filled:
        if compress:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                z.writestr(ZIP_MEMBER, data.tobytes())
            payloads.append(buf.getvalue())
        else:
            payloads.append(data.tobytes())

    info_offs = BH_HDR_LENGTH
    setup_offs = info_offs + len(info)
    meas_offs = setup_offs + len(setup)
    # SPCM 9.82 reads 512-byte description blocks (MeasureInfo without the extension; ours has
    # extension_used = 0 at byte 511): longer blocks drew its "too long" warnings [hw 10-14]
    meas_blocks = [m.tobytes()[:MEAS_DESC_BLOCK_BYTES] for m, _ in filled]
    first_block_offs = meas_offs + MEAS_DESC_BLOCK_BYTES * len(filled)

    block_headers = []
    offs = first_block_offs
    for i, (module_index, (_, data), payload) in enumerate(zip(module_indices, filled, payloads)):
        data_offs = offs + BLOCK_HEADER.itemsize
        end = data_offs + len(payload)
        bh = np.zeros(1, dtype=BLOCK_HEADER)[0]
        bh["data_offs_ext"] = (data_offs >> 32) & 0xFF
        bh["data_offs"] = data_offs & 0xFFFFFFFF
        bh["next_block_offs_ext"] = (end >> 32) & 0xFF
        bh["next_block_offs"] = end & 0xFFFFFFFF
        bh["block_type"] = block_type | (DATA_ZIPPED if compress else 0)
        bh["meas_desc_block_no"] = i
        # as SPCM: bits 23-20 = contents (0x6 = IMG, 0 = DECAY), bits 25-24 = module, low bits = 1
        # (numbering from 1)
        bh["lblock_no"] = ((contents_code >> 4) << 20) | ((module_index & 0x3) << 24) | 1
        bh["block_length"] = data.nbytes  # uncompressed length
        block_headers.append(bh)
        offs = end

    h = np.zeros(1, dtype=FILE_HEADER)[0]
    h["revision"] = (MODULE_TYPE_CODES.get(int(filled[0][0]["mod_type_code"]), 0x28) << 4) | SOFTWARE_REV
    h["info_offs"] = info_offs
    h["info_length"] = len(info)
    h["setup_offs"] = setup_offs
    h["setup_length"] = len(setup)
    h["data_block_offs"] = first_block_offs
    h["no_of_data_blocks"] = len(filled)
    h["data_block_length"] = max(data.nbytes for _, data in filled)  # longest block
    h["meas_desc_block_offs"] = meas_offs
    h["no_of_meas_desc_blocks"] = len(filled)
    h["meas_desc_block_length"] = MEAS_DESC_BLOCK_BYTES
    h["header_valid"] = BH_HEADER_VALID
    h["reserved1"] = len(filled)
    h["reserved2"] = 0
    h["chksum"] = header_checksum(h.tobytes())

    with open(path, "wb") as f:
        f.write(h.tobytes())
        f.write(info)
        f.write(setup)
        for mb in meas_blocks:
            f.write(mb)
        for bh, payload in zip(block_headers, payloads):
            f.write(bh.tobytes())
            f.write(payload)
    return path
