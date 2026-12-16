"""ctypes bindings for the Becker & Hickl SPCM DLL (``spcm64.dll``).

Transcribed from ``Spcm_def.h`` shipped with SPCM DLL 5.0.0 (2022). All structs
are ``#pragma pack(1)``; all exported ``SPC_*`` functions use the cdecl calling
convention (the ``SPCstd_*`` variants are stdcall and not used here).

Only the thin layer lives here: constants, structs, prototypes and an error
helper. Higher-level, thread-safe access is in :mod:`pymmcore_bh_tcspc.spc`.
"""

from __future__ import annotations

import ctypes as C
from enum import IntEnum
from functools import lru_cache

from ._loader import load_dll, loaded_dll_version

MAX_NO_OF_SPC = 32

# --------------------------------------------------------------------------- #
# Error codes (DLL returns the negative of the enum value)
# --------------------------------------------------------------------------- #


class SPCError(IntEnum):
    NONE = 0
    OPEN_FILE = 1
    FILE_NVALID = 2
    MEM_ALLOC = 3
    READ_STR = 4
    WRONG_ID = 5
    EEPROM_CHKSUM = 6
    EEPROM_READ = 7
    EEPROM_WRITE = 8
    EEP_WR_DIS = 9
    BAD_PAR_ID = 10
    BAD_PAR_VAL = 11
    HARD_TEST = 12
    BAD_PARA1 = 13
    BAD_PARA2 = 14
    BAD_PARA3 = 15
    BAD_PARA4 = 16
    BAD_PARA5 = 17
    BAD_PARA6 = 18
    BAD_PARA7 = 19
    CANT_ARM = 20
    CANT_STOP = 21
    INV_REPT = 22
    NO_SEQ = 23
    SEQ_RUN = 24
    FILL_TOUT = 25
    BAD_FUNC = 26
    WINDRV_ERR = 27
    NOT_INIT = 28
    ERR_ID = 29
    RATES_NOT_RDY = 30
    NO_ACT_MOD = 31
    MOD_NO = 32
    NOT_ACTIVE = 33
    IN_USE = 34
    WINDRV_VER = 35
    DMA_ERR = 36
    WRONG_LICENSE = 37
    WRITE_STR = 38
    MAX_STREAM = 39
    XILINX_ERR = 40
    DET_NFOUND = 41
    FIRMWARE_VER = 42
    NO_LICENSE = 43
    LICENSE_NOT_VALID = 44
    LICENSE_DATE_EXP = 45
    DEEPROM_CHKSUM = 46
    DEEPROM_READ = 47
    DEEPROM_WRITE = 48
    RAM_BUSY = 49
    STR_TYPE = 50
    STR_SIZE = 51
    STR_BUF_NO = 52
    STR_NO_START = 53
    STR_NO_STOP = 54
    USBDRV_ERR = 55


# --------------------------------------------------------------------------- #
# Parameter ids for SPC_get_parameter / SPC_set_parameter
# --------------------------------------------------------------------------- #


class SPCParam(IntEnum):
    CFD_LIMIT_LOW = 0
    CFD_LIMIT_HIGH = 1
    CFD_ZC_LEVEL = 2
    CFD_HOLDOFF = 3
    SYNC_ZC_LEVEL = 4
    SYNC_FREQ_DIV = 5
    SYNC_HOLDOFF = 6
    SYNC_THRESHOLD = 7
    TAC_RANGE = 8
    TAC_GAIN = 9
    TAC_OFFSET = 10
    TAC_LIMIT_LOW = 11
    TAC_LIMIT_HIGH = 12
    ADC_RESOLUTION = 13
    EXT_LATCH_DELAY = 14
    COLLECT_TIME = 15
    DISPLAY_TIME = 16
    REPEAT_TIME = 17
    STOP_ON_TIME = 18
    STOP_ON_OVFL = 19
    DITHER_RANGE = 20
    COUNT_INCR = 21
    MEM_BANK = 22
    DEAD_TIME_COMP = 23
    SCAN_CONTROL = 24
    ROUTING_MODE = 25
    TAC_ENABLE_HOLD = 26
    MODE = 27
    SCAN_SIZE_X = 28
    SCAN_SIZE_Y = 29
    SCAN_ROUT_X = 30
    SCAN_ROUT_Y = 31
    SCAN_POLARITY = 32
    SCAN_FLYBACK = 33
    SCAN_BORDERS = 34
    PIXEL_TIME = 35
    PIXEL_CLOCK = 36
    LINE_COMPRESSION = 37
    TRIGGER = 38
    EXT_PIXCLK_DIV = 39
    RATE_COUNT_TIME = 40
    MACRO_TIME_CLK = 41
    ADD_SELECT = 42
    ADC_ZOOM = 43
    XY_GAIN = 44
    IMG_SIZE_X = 45
    IMG_SIZE_Y = 46
    IMG_ROUT_X = 47
    IMG_ROUT_Y = 48
    MASTER_CLOCK = 49
    ADC_SAMPLE_DELAY = 50
    DETECTOR_TYPE = 51
    TDC_CONTROL = 52  # DLL >= 5.0; SPC-QC-104: bits 4-7 enable IN1-4, bits 16-18 FIFO routing IN1-3
    X_AXIS_TYPE = 52  # pre-5.0 name of the same slot (alias)
    CHAN_ENABLE = 53
    CHAN_SLOPE = 54
    CHAN_SPEC_NO = 55
    TDC_OFFSET1 = 56  # SPC-QC-104 per-channel offsets, ns (0 .. 32.256 in 0.512 steps)
    TDC_OFFSET2 = 57
    TDC_OFFSET3 = 58
    TDC_OFFSET4 = 59


# --------------------------------------------------------------------------- #
# Modes, module types, status flags
# --------------------------------------------------------------------------- #

SPC_HARD = 0  # hardware mode (SPC_get_mode / SPC_set_mode)
SPC_SIMUL150 = 150  # simulation of SPC-150 (other SPC_SIMULxxx values == module type)
TDC_SIMUL104 = 104  # simulation of SPC-QC-104

M_WRONG_TYPE = -1
M_SPC130 = 130
M_SPC140 = 140
M_SPC150 = 150
M_SPC151 = 151
M_SPC152 = 152
M_SPC160 = 160
M_SPC180 = 180
M_SPC830 = 830
M_TDC104 = 104  # SPC-QC-104: four TDC (absolute photon timing) channels

# SPC-QC-104 TDC_CONTROL bits
TDC_IN_ENABLE = 0xF0  # bits 4-7: enable inputs IN1-4 (IN4 = sync)
TDC_FIFO_ROUTING = 0x70000  # bits 16-18: record the input channel (IN1-3) in FIFO modes

# initialization status (SPCModInfo.init / SPC_get_init_status)
INIT_SPC_OK = 0
INIT_SPC_NOT_DONE = -1
INIT_SPC_WRONG_EEP_CHKSUM = -2
INIT_SPC_WRONG_MOD_ID = -3
INIT_SPC_HARD_TEST_ERR = -4
INIT_SPC_CANT_OPEN_PCI_CARD = -5
INIT_SPC_MOD_IN_USE = -6
INIT_SPC_WINDRVR_VER = -7
INIT_SPC_WRONG_LICENSE = -8
INIT_SPC_FIRMWARE_VER = -9
INIT_SPC_NO_LICENSE = -10
INIT_SPC_LICENSE_NOT_VALID = -11
INIT_SPC_LICENSE_DATE_EXP = -12
INIT_SPC_CANT_OPEN_USB_CARD = -13
INIT_SPC_XILINX_ERR = -100  # SPC-930 only

INIT_STATUS_TEXT = {
    INIT_SPC_OK: "OK",
    INIT_SPC_NOT_DONE: "init not done",
    INIT_SPC_WRONG_EEP_CHKSUM: "wrong EEPROM checksum",
    INIT_SPC_WRONG_MOD_ID: "wrong module id",
    INIT_SPC_HARD_TEST_ERR: "hardware test failed",
    INIT_SPC_CANT_OPEN_PCI_CARD: "cannot open PCI card",
    INIT_SPC_MOD_IN_USE: "module in use by another application",
    INIT_SPC_WINDRVR_VER: "incorrect WinDriver version",
    INIT_SPC_WRONG_LICENSE: "corrupted license key",
    INIT_SPC_FIRMWARE_VER: "incorrect firmware version",
    INIT_SPC_NO_LICENSE: "license key not found in registry",
    INIT_SPC_LICENSE_NOT_VALID: "license not valid for SPCM DLL",
    INIT_SPC_LICENSE_DATE_EXP: "license date expired",
    INIT_SPC_CANT_OPEN_USB_CARD: "cannot open USB card",
    INIT_SPC_XILINX_ERR: "Xilinx chip not configured (SPC-930)",
}

# measurement state bits (SPC_test_state) for SPC-15x family
SPC_OVERFL = 0x1
SPC_OVERFLOW = 0x2
SPC_TIME_OVER = 0x4
SPC_COLTIM_OVER = 0x8
SPC_CMD_STOP = 0x10
SPC_REPTIM_OVER = 0x20
SPC_MEASURE = 0x40
SPC_ARMED = 0x80
SPC_COLTIM_2OVER = 0x100
SPC_REPTIM_2OVER = 0x200
SPC_FOVFL = 0x400  # fifo overflow (fifo modes)
SPC_FEMPTY = 0x800  # fifo empty (fifo modes)
SPC_SCRDY = 0x400  # scan ready (scan modes)
SPC_FBRDY = 0x800  # flyback finished (scan modes)
SPC_WAIT_TRG = 0x1000
SPC_WAIT_FR = 0x2000
SPC_SEQ_GAP150 = 0x2000
SPC_SEQ_STOP = 0x4000
SPC_HFILL_NRDY = 0x8000

# MODE parameter values for SPC-15x
MODE_ROUT_IN = 0  # normal (routing in) - histogramming in module memory
MODE_ROUT_OUT = 1  # FIFO mode
MODE_SCAN_IN = 2  # Scan Sync In
MODE_SCAN_OUT = 3
MODE_FIFO_32M = 5  # FIFO imaging with markers
MODE_TDC_ABS = 13  # SPC-QC-104 FIFO absolute time mode
# The SPC-QC-104 supports only ROUT_IN, ROUT_OUT, FIFO_32M and TDC_ABS (no Scan Sync In/Out).

# fifo types (SPC_get_fifo_init_vars)
FIFO_150 = 7
FIFO_IMG = 9
FIFO_TDC = 11  # SPC-QC-104
FIFO_TDC_ABS = 12

# photon flags (PhotInfo64.flags)
INV_PH = 1
FI_OVR = 2
MARK_0 = 0x1000
MARK_1 = 0x2000
MARK_2 = 0x4000
MARK_3 = 0x8000
P_MARK, L_MARK, F_MARK = MARK_0, MARK_1, MARK_2

# stream types
BH_STREAM = 0x1
DPC_STREAM = 0x100  # DPC-230 data: mt_clock in fs
MARK_STREAM = 0x200
TDC_STREAM = 0x800  # SPC-QC-104 data: mt_clock in fs (2048131 = 2.048 ns), not 0.1 ns
BUF_STREAM = 0x1000
FREE_BUF_STREAM = 0x2000

# --------------------------------------------------------------------------- #
# Structures (all packed to 1 byte)
# --------------------------------------------------------------------------- #


class _Packed(C.Structure):
    _pack_ = 1


class rate_values(_Packed):
    _fields_ = [
        ("sync_rate", C.c_float),
        ("cfd_rate", C.c_float),
        ("tac_rate", C.c_float),
        ("adc_rate", C.c_float),
    ]


class SPCMemConfig(_Packed):
    _fields_ = [
        ("max_block_no", C.c_long),
        ("blocks_per_frame", C.c_long),
        ("frames_per_page", C.c_long),
        ("maxpage", C.c_long),
        ("block_length", C.c_long),
    ]


class SPCdata(_Packed):
    _fields_ = [
        ("base_adr", C.c_ushort),
        ("init", C.c_short),
        ("cfd_limit_low", C.c_float),
        ("cfd_limit_high", C.c_float),
        ("cfd_zc_level", C.c_float),
        ("cfd_holdoff", C.c_float),
        ("sync_zc_level", C.c_float),
        ("sync_holdoff", C.c_float),
        ("sync_threshold", C.c_float),
        ("tac_range", C.c_float),
        ("sync_freq_div", C.c_short),
        ("tac_gain", C.c_short),
        ("tac_offset", C.c_float),
        ("tac_limit_low", C.c_float),
        ("tac_limit_high", C.c_float),
        ("adc_resolution", C.c_short),
        ("ext_latch_delay", C.c_short),
        ("collect_time", C.c_float),
        ("display_time", C.c_float),
        ("repeat_time", C.c_float),
        ("stop_on_time", C.c_short),
        ("stop_on_ovfl", C.c_short),
        ("dither_range", C.c_short),
        ("count_incr", C.c_short),
        ("mem_bank", C.c_short),
        ("dead_time_comp", C.c_short),
        ("scan_control", C.c_ushort),
        ("routing_mode", C.c_ushort),
        ("tac_enable_hold", C.c_float),
        ("pci_card_no", C.c_short),
        ("mode", C.c_ushort),
        ("scan_size_x", C.c_ulong),
        ("scan_size_y", C.c_ulong),
        ("scan_rout_x", C.c_ulong),
        ("scan_rout_y", C.c_ulong),
        ("scan_flyback", C.c_ulong),
        ("scan_borders", C.c_ulong),
        ("scan_polarity", C.c_ushort),
        ("pixel_clock", C.c_ushort),
        ("line_compression", C.c_ushort),
        ("trigger", C.c_ushort),
        ("pixel_time", C.c_float),
        ("ext_pixclk_div", C.c_ulong),
        ("rate_count_time", C.c_float),
        ("macro_time_clk", C.c_short),
        ("add_select", C.c_short),
        ("test_eep", C.c_short),
        ("adc_zoom", C.c_short),
        ("img_size_x", C.c_ulong),
        ("img_size_y", C.c_ulong),
        ("img_rout_x", C.c_ulong),
        ("img_rout_y", C.c_ulong),
        ("xy_gain", C.c_short),
        ("master_clock", C.c_short),
        ("adc_sample_delay", C.c_short),
        ("detector_type", C.c_short),
        ("chan_enable", C.c_ulong),
        ("chan_slope", C.c_ulong),
        ("chan_spec_no", C.c_ulong),
        # SPCM DLL > 5.0 (Spcm_def.h of 5.3): x_axis_type (short) became tdc_control (unsigned
        # long), followed by tdc_offset[4] and reserve[56] to keep the struct at 256 bytes.
        # SPC_get_parameters on DLL 5.3 writes all 256 bytes, so the buffer must be this large;
        # an older DLL writes fewer bytes, which is harmless.
        ("tdc_control", C.c_ulong),
        ("tdc_offset", C.c_float * 4),
        ("reserve", C.c_char * 56),
    ]


class SPCModInfo(_Packed):
    _fields_ = [
        ("module_type", C.c_short),
        ("bus_number", C.c_short),
        ("slot_number", C.c_short),
        ("in_use", C.c_short),
        ("init", C.c_short),
        ("base_adr", C.c_ushort),
    ]


class SPC_Adjust_Para(_Packed):
    _fields_ = [
        ("vrt1", C.c_short),
        ("vrt2", C.c_short),
        ("vrt3", C.c_short),
        ("dith_g", C.c_short),
        ("gain_1", C.c_float),
        ("gain_2", C.c_float),
        ("gain_4", C.c_float),
        ("gain_8", C.c_float),
        ("tac_r0", C.c_float),
        ("tac_r1", C.c_float),
        ("tac_r2", C.c_float),
        ("tac_r4", C.c_float),
        ("tac_r8", C.c_float),
        ("sync_div", C.c_short),
    ]


class SPC_EEP_Data(_Packed):
    _fields_ = [
        ("module_type", C.c_char * 16),
        ("serial_no", C.c_char * 16),
        ("date", C.c_char * 16),
        ("adj_para", SPC_Adjust_Para),
    ]


class PhotInfo64(_Packed):
    _fields_ = [
        ("mtime", C.c_uint64),
        ("micro_time", C.c_ushort),
        ("rout_chan", C.c_ushort),
        ("flags", C.c_ushort),
    ]


class PhotStreamInfo(_Packed):
    """State of a photon stream (``SPC_get_phot_stream_info``)."""

    _fields_ = [
        ("fifo_type", C.c_short),
        ("stream_type", C.c_short),
        ("mt_clock", C.c_int),
        ("rout_chan", C.c_short),
        ("what_to_read", C.c_short),
        ("no_of_files", C.c_short),
        ("no_of_ready_files", C.c_short),
        ("base_name", C.c_char * 264),
        ("cur_name", C.c_char * 264),
        ("first_no", C.c_short),
        ("cur_no", C.c_short),
        ("fifo_overruns", C.c_int),
        ("stream_size", C.c_uint64),
        ("cur_stream_offs", C.c_uint64),
        ("cur_file_offs", C.c_uint64),
        ("invalid_phot", C.c_uint64),
        ("read_photons", C.c_uint64),
        ("read_0_mark", C.c_uint64),
        ("read_1_mark", C.c_uint64),
        ("read_2_mark", C.c_uint64),
        ("read_3_mark", C.c_uint64),
        ("start01_offs", C.c_uint),
        ("no_of_buf", C.c_short),
        ("no_of_ready_buf", C.c_short),
        ("cur_buf_offs", C.c_uint),
        ("start_OR_mask", C.c_uint),
        ("start_AND_mask", C.c_uint),
        ("stop_OR_mask", C.c_uint),
        ("stop_AND_mask", C.c_uint),
        ("start_found", C.c_short),
        ("stop_reached", C.c_short),
        ("start_time", C.c_double),
        ("stop_time", C.c_double),
        ("curr_time", C.c_double),
        ("start_found_chan", C.c_uint),
        ("stop_found_chan", C.c_uint),
    ]


# --------------------------------------------------------------------------- #
# Prototypes
# --------------------------------------------------------------------------- #

_short = C.c_short
_ushort_p = C.POINTER(C.c_ushort)
_short_p = C.POINTER(C.c_short)
_float_p = C.POINTER(C.c_float)
_int_p = C.POINTER(C.c_int)
_uint_p = C.POINTER(C.c_uint)
_ulong_p = C.POINTER(C.c_ulong)

# name -> argtypes; every function returns short
_PROTOTYPES: dict[str, list] = {
    # general
    "SPC_init": [C.c_char_p],
    "SPC_close": [],
    "SPC_get_init_status": [_short],
    "SPC_get_mode": [],
    "SPC_set_mode": [_short, _short, _int_p],
    "SPC_get_module_info": [_short, C.POINTER(SPCModInfo)],
    "SPC_get_error_string": [_short, C.c_char_p, _short],
    "SPC_get_version": [_short, _ushort_p],
    "SPC_get_eeprom_data": [_short, C.POINTER(SPC_EEP_Data)],
    "SPC_test_id": [_short],
    # parameters
    "SPC_get_parameters": [_short, C.POINTER(SPCdata)],
    "SPC_set_parameters": [_short, C.POINTER(SPCdata)],
    "SPC_get_parameter": [_short, _short, _float_p],
    "SPC_set_parameter": [_short, _short, C.c_float],
    "SPC_read_parameters_from_inifile": [C.POINTER(SPCdata), C.c_char_p],
    "SPC_save_parameters_to_inifile": [C.POINTER(SPCdata), C.c_char_p, C.c_char_p, C.c_int],
    # rates / state
    "SPC_clear_rates": [_short],
    "SPC_read_rates": [_short, C.POINTER(rate_values)],
    "SPC_get_sync_state": [_short, _short_p],
    "SPC_get_scan_clk_state": [_short, _short_p],
    "SPC_get_fifo_usage": [_short, _float_p],
    "SPC_test_state": [_short, _short_p],
    "SPC_clear_status_flags": [_short, C.c_ushort],
    "SPC_get_time_from_start": [_short, _float_p],
    "SPC_get_break_time": [_short, _float_p],
    "SPC_get_actual_coltime": [_short, _float_p],
    # memory / measurement control
    "SPC_configure_memory": [_short, _short, _short, C.POINTER(SPCMemConfig)],
    "SPC_fill_memory": [_short, C.c_long, C.c_long, C.c_ushort],
    "SPC_set_page": [_short, C.c_long],
    "SPC_read_block": [_short, C.c_long, C.c_long, C.c_long, _short, _short, _ushort_p],
    "SPC_read_data_frame": [_short, C.c_long, C.c_long, _ushort_p],
    "SPC_read_data_page": [_short, C.c_long, C.c_long, _ushort_p],
    "SPC_start_measurement": [_short],
    "SPC_pause_measurement": [_short],
    "SPC_restart_measurement": [_short],
    "SPC_stop_measurement": [_short],
    "SPC_enable_sequencer": [_short, _short],
    "SPC_get_sequencer_state": [_short, _short_p],
    "SPC_save_data_to_sdtfile": [_short, _ushort_p, C.c_ulong, C.c_char_p],
    # fifo
    "SPC_read_fifo": [_short, _ulong_p, _ushort_p],
    "SPC_get_fifo_init_vars": [_short, _short_p, _short_p, _int_p, _uint_p],
    "SPC_init_buf_stream": [_short, _short, _short, C.c_int, C.c_uint],
    "SPC_add_data_to_stream": [_short, C.c_void_p, C.c_uint],
    "SPC_get_data_from_stream": [_short, C.c_void_p, _ulong_p],
    "SPC_get_phot_stream_info": [_short, C.POINTER(PhotStreamInfo)],
    "SPC_close_phot_stream": [_short],
    "SPC_read_fifo_to_stream": [_short, _short, _ulong_p],
    "SPC_get_photons_from_stream": [_short, C.POINTER(PhotInfo64), _int_p],
    "SPC_stream_reset": [_short],
    "SPC_stream_start_condition": [_short, C.c_double, C.c_uint, C.c_uint],
    "SPC_stream_stop_condition": [_short, C.c_double, C.c_uint, C.c_uint],
    "SPC_get_stream_buffer_size": [_short, C.c_ushort, _uint_p],
    "SPC_get_buffer_from_stream": [_short, C.c_ushort, _uint_p, C.c_char_p, _short],
}


# SPCM DLL 5.3 (and possibly 5.1/5.2, not checked) added a leading ``short mod_no`` to
# SPC_init_buf_stream. Calling it with the 5.0 argument list shifts every argument by one
# (fifo_type is taken as the module number) and fails with -33 "module not active".
_INIT_BUF_STREAM_WITH_MOD = [_short, _short, _short, _short, C.c_int, C.c_uint]


@lru_cache(maxsize=1)
def lib() -> C.CDLL:
    """Load ``spcm64.dll`` once and attach prototypes."""
    dll = load_dll("spcm64")
    for name, argtypes in _PROTOTYPES.items():
        fn = getattr(dll, name)
        fn.argtypes = argtypes
        fn.restype = C.c_short
    ver = loaded_dll_version(dll)
    dll.bh_file_version = ver
    dll.bh_stream_takes_mod = ver is None or ver[:2] > (5, 0)  # unknown version: assume a current DLL
    if dll.bh_stream_takes_mod:
        dll.SPC_init_buf_stream.argtypes = _INIT_BUF_STREAM_WITH_MOD
    return dll


def dll_version() -> tuple[int, int, int, int] | None:
    """File version of the loaded ``spcm64.dll`` (e.g. ``(5, 3, 0, 0)``), ``None`` if unknown."""
    return lib().bh_file_version


def init_buf_stream_takes_module(dll: C.CDLL | None = None) -> bool:
    """True when this DLL's SPC_init_buf_stream has the leading ``mod_no`` argument (DLL > 5.0)."""
    return bool((dll if dll is not None else lib()).bh_stream_takes_mod)


class SPCDLLError(RuntimeError):
    """An SPC_* call returned a negative status."""

    def __init__(self, code: int, func: str = "", message: str | None = None):
        self.code = code
        self.func = func
        if message is None:
            message = error_string(code)
        super().__init__(f"{func or 'SPC'} failed ({code}): {message}")

    @property
    def error(self) -> SPCError | None:
        try:
            return SPCError(-self.code)
        except ValueError:
            return None


def error_string(code: int) -> str:
    """Human readable description of a (negative) SPC return code."""
    buf = C.create_string_buffer(256)
    try:
        lib().SPC_get_error_string(code, buf, 255)
    except Exception:  # DLL missing or unexpected
        return f"SPC error {code}"
    text = buf.value.decode(errors="replace").strip()
    return text or f"SPC error {code}"


def check(ret: int, func: str = "", ok_codes: tuple[int, ...] = ()) -> int:
    """Raise :class:`SPCDLLError` when ``ret`` is negative (unless allowed)."""
    if ret < 0 and ret not in ok_codes:
        raise SPCDLLError(ret, func)
    return ret
