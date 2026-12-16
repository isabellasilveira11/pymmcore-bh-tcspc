"""ctypes bindings for the Becker & Hickl GVD DLL (``gvd64.dll``), GVD-120/140.

Transcribed from ``gvd_def.h`` v2.00 (28 Sep 2021). Structs are
``#pragma pack(1)``; ``GVD_*`` exports are cdecl. DCS-box functions are not bound.
"""

from __future__ import annotations

import ctypes as C
from enum import IntEnum
from functools import lru_cache

from ._loader import load_dll

MAX_NO_OF_GVD = 4


class GVDError(IntEnum):
    NONE = 0
    OPEN_FILE = 1
    FILE_NVALID = 2
    MEM_ALLOC = 3
    READ_STR = 4
    NO_ACT_MOD = 5
    MOD_NO = 6
    NOT_INIT = 7
    NOT_ACTIVE = 8
    IN_USE = 9
    EEPROM_READ = 10
    EEPROM_WRITE = 11
    EEP_CHKSUM = 12
    EEP_WR_DIS = 13
    BAD_PAR_ID = 14
    BAD_PAR_VAL = 15
    WINDRV_ERR = 16
    HARD_TEST = 17
    CANT_START = 18
    CANT_STOP = 19
    DCS_INIT_ERR = 20
    DCS_EEPROM_READ = 21
    DCS_EEPROM_WRITE = 22
    DCS_EEP_CHKSUM = 23
    DCS_NOT_ACTIVE = 24
    ERR_ID = 25
    NO_LICENSE = 26
    WRONG_LICENSE = 27
    LICENSE_NOT_VALID = 28
    LICENSE_DATE_EXP = 29
    FIRMWARE_VER = 30


class GVDParam(IntEnum):
    """Parameter ids for GVD_get_parameter / GVD_set_parameter."""

    ACTIVE = 0
    FRAME_SIZE = 1
    LASERS_ACTIVE = 2
    MULTIPLEX = 3
    LIMIT_SCAN = 4
    FRAME_COUNTER = 5
    SCAN_POLAR = 6
    SCAN_TYPE = 7
    LINE_TIME = 8
    SCAN_RATE = 9
    ZOOM_FACTOR = 10
    OFFSET_X = 11
    OFFSET_Y = 12
    PARK_OFFS_X = 13
    PARK_OFFS_Y = 14
    PARK_CENTER = 15
    L1_POWER = 16
    L2_POWER = 17
    DCS_CTRL = 18
    SCAN_TRIGGER = 19
    RECT_ZOOM_X = 20
    RECT_ZOOM_Y = 21
    L3_POWER = 22
    L4_POWER = 23
    MULTIPLEX2 = 24
    MULTIPLEX3 = 25
    LASERS_ACTIVE1_4 = 26
    CONTROL2 = 27


GVD_HARD = 0
GVD_SIMUL120 = 120
GVD_SIMUL140 = 140

M_GVD_WRONG_TYPE = -1
M_GVD120 = 120
M_GVD140 = 140

INIT_GVD_OK = 0
INIT_GVD_NOT_DONE = -1
INIT_GVD_WRONG_EEP_CHKSUM = -2
INIT_GVD_HARD_TEST_ERR = -4
INIT_GVD_CANT_OPEN_PCI_CARD = -5
INIT_GVD_MOD_IN_USE = -6
INIT_GVD_WRONG_LICENSE = -7
INIT_GVD_NO_LICENSE = -8
INIT_GVD_LICENSE_NOT_VALID = -9
INIT_GVD_LICENSE_DATE_EXP = -10
INIT_GVD_FIRMWARE_VER = -11

INIT_STATUS_TEXT = {
    INIT_GVD_OK: "OK",
    INIT_GVD_NOT_DONE: "init not done (active = 0 in ini)",
    INIT_GVD_WRONG_EEP_CHKSUM: "wrong EEPROM checksum",
    INIT_GVD_HARD_TEST_ERR: "hardware test failed",
    INIT_GVD_CANT_OPEN_PCI_CARD: "cannot open PCI card",
    INIT_GVD_MOD_IN_USE: "module in use by another application",
    INIT_GVD_WRONG_LICENSE: "corrupted license key",
    INIT_GVD_NO_LICENSE: "license key not found in registry",
    INIT_GVD_LICENSE_NOT_VALID: "license not valid for GVD DLL",
    INIT_GVD_LICENSE_DATE_EXP: "license date expired",
    INIT_GVD_FIRMWARE_VER: "incorrect firmware version",
}

# GVD_test_state flags
GVD_RUNNING = 1  # started by software
GVD_EOF_SEQ = 2  # scan of sequence of frames finished
GVD_WAIT_TRG = 4  # waiting for trigger
GVD_SCAN = 8  # module delivers scan signals
GVD_PARKED = 0x10  # beam is parked

MAX_GVD_ZOOM = 1024

# scan_type bits
SCAN_TYPE_LINE_ONLY = 0x1  # bit 0: scan one line only
SCAN_TYPE_RAMP_CONTINUOUS = 0  # bits 3-1 = 0
SCAN_TYPE_RAMP_STEPS = 0x2  # bits 3-1 = 1
SCAN_TYPE_SINUS = 0x4  # bits 3-1 = 2


class _Packed(C.Structure):
    _pack_ = 1


class GVDdata(_Packed):
    _fields_ = [
        ("active", C.c_short),
        ("frame_size", C.c_ushort),
        ("lasers_active", C.c_short),
        ("multiplex", C.c_ushort),
        ("limit_scan", C.c_short),
        ("frame_counter", C.c_ushort),
        ("scan_polarity", C.c_ushort),
        ("scan_type", C.c_short),
        ("line_time", C.c_float),
        ("zoom_factor", C.c_float),
        ("offset_x", C.c_float),
        ("offset_y", C.c_float),
        ("park_offs_x", C.c_float),
        ("park_offs_y", C.c_float),
        ("l1_power", C.c_float),
        ("l2_power", C.c_float),
        ("rect_zoom_x", C.c_float),
        ("rect_zoom_y", C.c_float),
        ("scan_rate", C.c_short),
        ("park_center", C.c_short),
        ("scan_trigger", C.c_short),
        ("control2", C.c_ushort),  # gvd_def.h (GVD DLL 2.2): control2 follows scan_trigger
        ("l3_power", C.c_float),
        ("l4_power", C.c_float),
        ("multiplex2", C.c_ushort),
        ("multiplex3", C.c_ushort),
        ("lasers_active1_4", C.c_ushort),
        ("sreserve", C.c_short),
    ]


class GVDScanInfo(_Packed):
    _fields_ = [
        ("scan_valid", C.c_short),
        ("first_pix", C.c_short),
        ("pix_per_line", C.c_short),
        ("first_line", C.c_short),
        ("pixel_time", C.c_double),
        ("line_time", C.c_double),
        ("x_flyback_time", C.c_double),
        ("frame_time", C.c_double),
        ("y_flyback_time", C.c_double),
        ("tick_time", C.c_double),
        ("line_per_frame", C.c_short),
        ("steps_per_pix", C.c_short),
        ("DAC_per_step", C.c_short),
        ("line_pulse_shift", C.c_short),
    ]


class GVDModInfo(_Packed):
    _fields_ = [
        ("module_type", C.c_short),
        ("bus_number", C.c_short),
        ("slot_number", C.c_short),
        ("in_use", C.c_short),
        ("init", C.c_short),
        ("base_adr", C.c_ushort),
        ("serial_no", C.c_char * 16),
    ]


class GVD_EEP_Data(_Packed):
    _fields_ = [
        ("module_type", C.c_char * 16),
        ("serial_no", C.c_char * 16),
        ("date", C.c_char * 16),
    ]


_short = C.c_short
_short_p = C.POINTER(C.c_short)
_float_p = C.POINTER(C.c_float)
_int_p = C.POINTER(C.c_int)

_PROTOTYPES: dict[str, list] = {
    "GVD_init": [C.c_char_p],
    "GVD_close": [],
    "GVD_test_if_active": [_short],
    "GVD_get_init_status": [_short, _short_p],
    "GVD_get_mode": [],
    "GVD_set_mode": [_short, _short, _int_p],
    "GVD_get_module_info": [_short, C.POINTER(GVDModInfo)],
    "GVD_get_error_string": [_short, C.c_char_p, _short],
    "GVD_get_version": [_short, C.POINTER(C.c_ushort)],
    "GVD_get_parameter": [_short, _short, _float_p],
    "GVD_set_parameter": [_short, _short, C.c_float],
    "GVD_get_parameters": [_short, C.POINTER(GVDdata)],
    "GVD_set_parameters": [_short, C.POINTER(GVDdata)],
    "GVD_get_eeprom_data": [_short, C.POINTER(GVD_EEP_Data)],
    "GVD_test_state": [_short, _short_p, _short],
    "GVD_start_scan": [_short],
    "GVD_stop_scan": [_short],
    "GVD_prepare_scan_curve": [_short],
    "GVD_park_beam": [_short, _short, _short, _float_p, _float_p],
    "GVD_get_scan_info": [_short, C.POINTER(GVDScanInfo)],
}


@lru_cache(maxsize=1)
def lib() -> C.CDLL:
    dll = load_dll("gvd64")
    for name, argtypes in _PROTOTYPES.items():
        fn = getattr(dll, name)
        fn.argtypes = argtypes
        fn.restype = C.c_short
    return dll


class GVDDLLError(RuntimeError):
    """A GVD_* call returned a negative status."""

    def __init__(self, code: int, func: str = "", message: str | None = None):
        self.code = code
        self.func = func
        if message is None:
            message = error_string(code)
        super().__init__(f"{func or 'GVD'} failed ({code}): {message}")


def error_string(code: int) -> str:
    buf = C.create_string_buffer(256)
    try:
        lib().GVD_get_error_string(code, buf, 255)
    except Exception:
        return f"GVD error {code}"
    text = buf.value.decode(errors="replace").strip()
    return text or f"GVD error {code}"


def check(ret: int, func: str = "") -> int:
    if ret < 0:
        raise GVDDLLError(ret, func)
    return ret
