"""ctypes bindings for the Becker & Hickl DCC DLL (``dcc64.dll``), DCC-100 part.

Transcribed from ``dcc_def.h`` (2021, DCC DLL for Windows 8/10). Structs are
``#pragma pack(1)``; ``DCC_*`` exports are cdecl. The DCU-USB (``DCCUSB_*``)
functions are not bound.
"""

from __future__ import annotations

import ctypes as C
from enum import IntEnum

from ._loader import load_dll

MAX_NO_OF_DCC = 8


class DCCError(IntEnum):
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
    ERR_ID = 17
    WRONG_LICENSE = 18
    NO_LICENSE = 19
    LICENSE_NOT_VALID = 20
    LICENSE_DATE_EXP = 21
    NO_USB_MOD = 22
    CONNECT_USB_MOD = 23
    ERR_USB = 24
    FIRMWARE_VER = 25


class DCCParam(IntEnum):
    """Parameter ids for DCC_get_parameter / DCC_set_parameter (DCC-100)."""

    DCC_ACTIVE = 0
    PCI_BUS_NO = 1
    C1_P5V = 2
    C1_M5V = 3
    C1_P12V = 4
    C1_GAIN_HV = 5
    C2_P5V = 6
    C2_M5V = 7
    C2_P12V = 8
    C2_DIGOUT = 9
    C3_COOLING = 10
    C3_COOLVOLT = 11
    C3_COOLCURR = 12
    C3_GAIN_HV = 13
    C3_P5V = 14
    C3_M5V = 15
    C3_P12V = 16


DCC_HARD = 0
DCC_SIMUL100 = 100

M_WRONG_TYPE = -1
M_DCC100 = 100

INIT_DCC_OK = 0
INIT_DCC_NOT_DONE = -1
INIT_DCC_WRONG_EEP_CHKSUM = -2
INIT_DCC_CANT_OPEN_PCI_CARD = -3
INIT_DCC_MOD_IN_USE = -4
INIT_DCC_WRONG_LICENSE = -5
INIT_DCC_NO_LICENSE = -6
INIT_DCC_LICENSE_NOT_VALID = -7
INIT_DCC_LICENSE_DATE_EXP = -8
INIT_DCC_CANT_OPEN_USB = -9
INIT_DCC_FIRMWARE_VER = -10

INIT_STATUS_TEXT = {
    INIT_DCC_OK: "OK",
    INIT_DCC_NOT_DONE: "init not done (active = 0 in ini)",
    INIT_DCC_WRONG_EEP_CHKSUM: "wrong EEPROM checksum",
    INIT_DCC_CANT_OPEN_PCI_CARD: "cannot open PCI card",
    INIT_DCC_MOD_IN_USE: "module in use by another application",
    INIT_DCC_WRONG_LICENSE: "corrupted license key",
    INIT_DCC_NO_LICENSE: "license key not found in registry",
    INIT_DCC_LICENSE_NOT_VALID: "license not valid for DCC DLL",
    INIT_DCC_LICENSE_DATE_EXP: "license date expired",
    INIT_DCC_CANT_OPEN_USB: "cannot open DCU-USB",
    INIT_DCC_FIRMWARE_VER: "incorrect firmware version",
}


class _Packed(C.Structure):
    _pack_ = 1


class DCCdata(_Packed):
    _fields_ = [
        ("base_adr", C.c_ushort),
        ("active", C.c_short),
        ("c1_p5V", C.c_short),
        ("c1_m5V", C.c_short),
        ("c1_gain_HV", C.c_float),
        ("c1_p12V", C.c_short),
        ("c2_p5V", C.c_short),
        ("c2_m5V", C.c_short),
        ("c2_p12V", C.c_short),
        ("c2_digout", C.c_short),
        ("c3_p5V", C.c_short),
        ("c3_m5V", C.c_short),
        ("c3_p12V", C.c_short),
        ("c3_coolVolt", C.c_float),
        ("c3_coolCurr", C.c_float),
        ("c3_gain_HV", C.c_float),
        ("c3_cooling", C.c_short),
    ]


class DCCModInfo(_Packed):
    _fields_ = [
        ("module_type", C.c_short),
        ("bus_number", C.c_short),
        ("slot_number", C.c_short),
        ("in_use", C.c_short),
        ("init", C.c_short),
        ("base_adr", C.c_ushort),
        ("serial_no", C.c_char * 12),
    ]


class DCC_EEP_Data(_Packed):
    _fields_ = [
        ("serial_no", C.c_char * 12),
        ("date", C.c_char * 12),
    ]


_short = C.c_short
_short_p = C.POINTER(C.c_short)
_float_p = C.POINTER(C.c_float)

_PROTOTYPES: dict[str, list] = {
    "DCC_init": [C.c_char_p],
    "DCC_close": [],
    "DCC_test_if_active": [_short],
    "DCC_get_init_status": [_short, _short_p],
    "DCC_get_mode": [],
    "DCC_set_mode": [_short, _short, _short_p],  # note: short *in_use (SPC uses int*)
    "DCC_get_module_info": [_short, C.POINTER(DCCModInfo)],
    "DCC_get_version": [_short, C.POINTER(C.c_ushort)],
    "DCC_get_error_string": [_short, C.c_char_p, _short],
    "DCC_get_parameter": [_short, _short, _float_p],
    "DCC_set_parameter": [_short, _short, _short, C.c_float],
    "DCC_get_parameters": [_short, C.POINTER(DCCdata)],
    "DCC_set_parameters": [_short, _short, C.POINTER(DCCdata)],
    "DCC_get_eeprom_data": [_short, C.POINTER(DCC_EEP_Data)],
    "DCC_get_gain_HV_limit": [_short, _short, _short_p],
    "DCC_enable_outputs": [_short, _short],
    "DCC_clear_overload": [_short],
    "DCC_get_overload_state": [_short, _short_p],
    "DCC_get_curr_lmt_state": [_short, _short_p],
}


_LIB: C.CDLL | None = None
_LOADS = 0  # how often the DLL was loaded in this process (tests, session log)


def lib() -> C.CDLL:
    """The loaded ``dcc64.dll`` (loaded on first use, and again after :func:`unload`)."""
    global _LIB, _LOADS
    if _LIB is None:
        dll = load_dll("dcc64")
        for name, argtypes in _PROTOTYPES.items():
            fn = getattr(dll, name)
            fn.argtypes = argtypes
            fn.restype = C.c_short
        _LIB = dll
        _LOADS += 1
    return _LIB


def unload() -> bool:
    """``FreeLibrary`` the DLL so the next :func:`lib` loads a fresh copy.

    On the instrument the card stays "in use" for a later ``DCC_init`` in
    the same process after our own ``DCC_close`` (every retry, even minutes
    later), while a new process gets it at once (2026-10-14). The lock is
    therefore state the DLL keeps for the life of the process; unloading
    the module runs its ``DLL_PROCESS_DETACH`` and drops that state, which
    is the nearest thing to a new process without restarting napari.
    Nothing may hold a function pointer across this call: every caller goes
    through :func:`lib` each time. Returns False if the DLL was not loaded.
    """
    global _LIB
    if _LIB is None:
        return False
    handle = int(_LIB._handle)
    _LIB = None
    kernel32 = C.WinDLL("kernel32", use_last_error=True)
    kernel32.FreeLibrary.argtypes = [C.c_void_p]
    kernel32.FreeLibrary.restype = C.c_int
    if not kernel32.FreeLibrary(handle):
        raise OSError(C.get_last_error(), "FreeLibrary(dcc64.dll) failed")
    return True


class DCCDLLError(RuntimeError):
    """A DCC_* call returned a negative status."""

    def __init__(self, code: int, func: str = "", message: str | None = None):
        self.code = code
        self.func = func
        if message is None:
            message = error_string(code)
        super().__init__(f"{func or 'DCC'} failed ({code}): {message}")


def error_string(code: int) -> str:
    buf = C.create_string_buffer(256)
    try:
        lib().DCC_get_error_string(code, buf, 255)
    except Exception:
        return f"DCC error {code}"
    text = buf.value.decode(errors="replace").strip()
    return text or f"DCC error {code}"


def check(ret: int, func: str = "") -> int:
    if ret < 0:
        raise DCCDLLError(ret, func)
    return ret
