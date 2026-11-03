"""High-level, thread-safe access to the Becker & Hickl GVD-120 scanner controller.

Same shape as :mod:`pymmcore_bh_tcspc.dcc`: one :class:`GVD` session per
process, DLL initialized once and kept alive across logical close/open, all
calls serialized through :attr:`GVD.lock`.

Scan geometry (from ``gvd_def.h``):

* ``frame_size`` encodes the square frame as log2(pixels) in bits 0-3
  (4 = 16x16 ... 12 = 4096x4096); bit 15 selects a rectangular frame with
  log2(X) in bits 4-7 and log2(Y) in bits 8-11.
* ``zoom_factor`` divides the full scan amplitude (1 .. 1024; the DLL clamps
  it depending on frame size: 4 for 2048, 8 for 1024, 16 for 512, 32 below).
* ``offset_x`` / ``offset_y`` place the center of the zoomed area relative to
  the center of the full scan range, in -100 .. 100 %.
* ``park_offs_x`` / ``park_offs_y`` are the beam park position, same units.
* After changing parameters ``GVD_prepare_scan_curve`` must be called before
  ``GVD_start_scan``; ``GVD_stop_scan`` must always be called at the end of a
  scan or the next scan will not start.
"""

from __future__ import annotations

import atexit
import ctypes as C
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ._dll import gvd as gvddll
from ._dll.gvd import GVDDLLError, GVDParam, check
from ._log import install_file_log, log, param_name

_log = log.getChild("gvd")

__all__ = ["GVD", "GVDModule", "GVDDLLError", "GVDParam", "ScanInfo", "ScanState", "pixel_to_park_offset"]

_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
DEFAULT_GVD_INI = _CONFIG_DIR / "gvd120.ini"
SIMULATION_GVD_INI = _CONFIG_DIR / "gvd120_sim.ini"

FRAME_SIZES = tuple(2**n for n in range(4, 13))  # 16 .. 4096


def pixel_to_park_offset(
    x: float,
    y: float,
    frame_size: int | tuple[int, int],
    zoom: float,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
) -> tuple[float, float]:
    """Park offsets (% of the full scan range from its center) of image pixel (x, y).

    ``x`` is the column and ``y`` the row of the image, counted from 0 at the
    top left; integer values mean the center of that pixel (as in napari,
    whose status bar shows ``[row column]`` = ``[y x]``). ``frame_size`` is
    the image size in pixels (one number for a square image, or ``(x, y)``),
    ``zoom`` and ``offset_x/y`` the scanner settings the image was scanned
    with.

    Geometry, from the parameter descriptions in ``gvd_def.h``: offsets run
    from -100 to +100 % across the full range, the zoom factor divides the
    scan amplitude, and the offset is the center of the zoomed area. So the
    scanned area spans ``offset +- 100 / zoom`` % and pixel center ``i`` of
    ``n`` sits at ``offset + ((i + 0.5) / n * 2 - 1) * 100 / zoom``.

    Not verified on the instrument: that the image is not mirrored against
    the scanner axes, and that the recorded pixels cover exactly that span
    (no margin at the line start). Check once with a visible feature.
    """
    nx, ny = (frame_size, frame_size) if isinstance(frame_size, (int, float)) else frame_size
    nx, ny = int(nx), int(ny)
    if nx < 1 or ny < 1:
        raise ValueError("frame size must be at least 1 pixel")
    if zoom <= 0:
        raise ValueError("zoom must be positive")
    if not (-0.5 <= x <= nx - 0.5 and -0.5 <= y <= ny - 0.5):
        raise ValueError(f"pixel ({x:g}, {y:g}) is outside the {nx} x {ny} image")
    half = 100.0 / float(zoom)
    return (
        float(offset_x) + ((x + 0.5) / nx * 2.0 - 1.0) * half,
        float(offset_y) + ((y + 0.5) / ny * 2.0 - 1.0) * half,
    )


@dataclass(frozen=True)
class GVDModule:
    index: int
    module_type: int
    init: int
    in_use: int
    bus_number: int
    slot_number: int
    serial_no: str = ""

    @property
    def active(self) -> bool:
        return self.init == gvddll.INIT_GVD_OK

    @property
    def label(self) -> str:
        return f"GVD{self.index + 1}"

    @property
    def type_name(self) -> str:
        return f"GVD-{self.module_type}" if self.module_type > 0 else "none"

    @property
    def init_text(self) -> str:
        return gvddll.INIT_STATUS_TEXT.get(self.init, f"init code {self.init}")


@dataclass(frozen=True)
class ScanInfo:
    """Timing computed by the DLL for the current parameters (``GVD_get_scan_info``)."""

    scan_valid: bool
    pix_per_line: int
    line_per_frame: int
    pixel_time: float  # s
    line_time: float  # s
    x_flyback_time: float
    frame_time: float
    y_flyback_time: float
    first_pix: int
    first_line: int

    @classmethod
    def from_struct(cls, s: gvddll.GVDScanInfo) -> ScanInfo:
        return cls(
            scan_valid=bool(s.scan_valid),
            pix_per_line=s.pix_per_line,
            line_per_frame=s.line_per_frame,
            pixel_time=s.pixel_time,
            line_time=s.line_time,
            x_flyback_time=s.x_flyback_time,
            frame_time=s.frame_time,
            y_flyback_time=s.y_flyback_time,
            first_pix=s.first_pix,
            first_line=s.first_line,
        )


@dataclass(frozen=True)
class ScanState:
    raw: int

    @property
    def running(self) -> bool:
        return bool(self.raw & gvddll.GVD_RUNNING)

    @property
    def sequence_done(self) -> bool:
        return bool(self.raw & gvddll.GVD_EOF_SEQ)

    @property
    def waiting_for_trigger(self) -> bool:
        return bool(self.raw & gvddll.GVD_WAIT_TRG)

    @property
    def scanning(self) -> bool:
        return bool(self.raw & gvddll.GVD_SCAN)

    @property
    def parked(self) -> bool:
        return bool(self.raw & gvddll.GVD_PARKED)

    def __str__(self) -> str:
        flags = [
            name
            for name, on in (
                ("running", self.running),
                ("scanning", self.scanning),
                ("wait-trigger", self.waiting_for_trigger),
                ("sequence-done", self.sequence_done),
                ("parked", self.parked),
            )
            if on
        ]
        return ", ".join(flags) or "idle"


def encode_frame_size(x: int, y: int | None = None) -> int:
    """Encode a frame size (pixels, powers of two) into the FRAME_SIZE word."""
    lx = x.bit_length() - 1
    if x != 1 << lx or not 4 <= lx <= 12:
        raise ValueError(f"frame size X must be a power of two in 16..4096, got {x}")
    if y is None or y == x:
        return lx
    ly = y.bit_length() - 1
    if y != 1 << ly or not 4 <= ly <= 14:
        raise ValueError(f"frame size Y must be a power of two in 16..16384, got {y}")
    return 0x8000 | (lx << 4) | (ly << 8)


def decode_frame_size(word: int) -> tuple[int, int]:
    """Inverse of :func:`encode_frame_size` -> (x, y) pixels."""
    word = int(word)
    if word & 0x8000:
        return 1 << ((word >> 4) & 0xF), 1 << ((word >> 8) & 0xF)
    n = 1 << (word & 0xF)
    return n, n


class GVD:
    """Session with the GVD DLL covering all GVD modules in the PC."""

    _instance: GVD | None = None
    _instance_lock = threading.Lock()
    _dll_initialized: bool = False  # see DCC for why the DLL stays initialized

    def __init__(self, ini_file: str | Path = DEFAULT_GVD_INI):
        self.ini_file = Path(ini_file)
        self.lock = threading.RLock()
        install_file_log()
        self._open = False
        self._modules: list[GVDModule] = []
        self.recovered: list[int] = []

    @classmethod
    def instance(cls, ini_file: str | Path | None = None) -> GVD:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls(ini_file or DEFAULT_GVD_INI)
            elif ini_file is not None and Path(ini_file) != cls._instance.ini_file:
                if cls._instance.is_open:
                    raise RuntimeError("GVD session already open with a different ini file")
                cls._instance.ini_file = Path(ini_file)
            return cls._instance

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    @property
    def is_open(self) -> bool:
        return self._open

    def open(self, recover_in_use: bool = True) -> list[GVDModule]:
        with self.lock:
            if self._open:
                return self.active_modules
            lib = gvddll.lib()
            self.recovered = []

            if GVD._dll_initialized:
                self._modules = self._enumerate()
                if not self.active_modules:
                    lib.GVD_close()
                    GVD._dll_initialized = False

            if not GVD._dll_initialized:
                if not self.ini_file.is_file():
                    raise FileNotFoundError(f"GVD ini file not found: {self.ini_file}")
                ini = str(self.ini_file).encode("mbcs")
                for attempt in range(2):
                    _log.info("GVD_init %s (attempt %d)", self.ini_file, attempt + 1)
                    ret = lib.GVD_init(ini)
                    _log.info("GVD_init -> %d", ret)
                    if ret < 0 and (-ret < gvddll.GVDError.NO_ACT_MOD or -ret >= gvddll.GVDError.NO_LICENSE):
                        raise GVDDLLError(ret, "GVD_init")
                    GVD._dll_initialized = True
                    self._modules = self._enumerate()
                    if self.active_modules or attempt:
                        break
                    # same precaution as the DCC: an init right after a close may find nothing
                    lib.GVD_close()
                    GVD._dll_initialized = False
                    time.sleep(1.0)

                if not self.active_modules and recover_in_use and lib.GVD_get_mode() == gvddll.GVD_HARD:
                    stuck = [
                        m
                        for m in self._modules
                        if m.module_type in (gvddll.M_GVD120, gvddll.M_GVD140)
                        and (m.in_use == -1 or m.init == gvddll.INIT_GVD_MOD_IN_USE)
                    ]
                    if stuck:
                        in_use = (C.c_int * gvddll.MAX_NO_OF_GVD)()
                        for m in stuck:
                            in_use[m.index] = 1
                        if lib.GVD_set_mode(gvddll.GVD_HARD, 1, in_use) >= 0:
                            self._modules = self._enumerate()
                            self.recovered = [m.index for m in self.active_modules]

            if not self.active_modules:
                detail = self._describe_modules()
                self._modules = []
                raise GVDDLLError(-gvddll.GVDError.NO_ACT_MOD, "GVD_init", f"no active modules. {detail}")

            self._open = True
            _log.info("open: %s%s", self._describe_modules(), f" recovered {self.recovered}" if self.recovered else "")
            return self.active_modules

    def _describe_modules(self) -> str:
        if not self._modules:
            return "No GVD card detected at all (driver / PCI problem?)."
        parts = []
        for m in self._modules:
            in_use = {-1: "locked by another application", 0: "not used", 1: "in use"}.get(m.in_use, str(m.in_use))
            parts.append(f"{m.label}: {m.init_text}, {in_use}")
        return "Detected: " + "; ".join(parts) + "."

    def close(self, release: bool = False) -> None:
        """Stop any scan and end this session (DLL stays initialized unless ``release``)."""
        with self.lock:
            if self._open:
                _log.info("close (release=%s)", release)
                try:
                    for m in self.active_modules:
                        try:
                            self.stop_scan(m.index)
                        except Exception:
                            pass
                finally:
                    self._open = False
                    self._modules = []
            if release and GVD._dll_initialized:
                try:
                    _log.info("GVD_close")
                    gvddll.lib().GVD_close()
                finally:
                    GVD._dll_initialized = False

    def release(self) -> None:
        self.close(release=True)

    def __enter__(self) -> GVD:
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    def _enumerate(self) -> list[GVDModule]:
        lib = gvddll.lib()
        mods: list[GVDModule] = []
        info = gvddll.GVDModInfo()
        for i in range(gvddll.MAX_NO_OF_GVD):
            lib.GVD_get_module_info(i, C.byref(info))
            if info.module_type == gvddll.M_GVD_WRONG_TYPE:
                continue
            serial = info.serial_no.decode(errors="replace").strip("\x00 ")
            if not serial and info.init == gvddll.INIT_GVD_OK:
                eep = gvddll.GVD_EEP_Data()
                if lib.GVD_get_eeprom_data(i, C.byref(eep)) >= 0:
                    serial = eep.serial_no.decode(errors="replace").strip("\x00 ")
            mods.append(
                GVDModule(
                    index=i,
                    module_type=info.module_type,
                    init=info.init,
                    in_use=info.in_use,
                    bus_number=info.bus_number,
                    slot_number=info.slot_number,
                    serial_no=serial,
                )
            )
        return mods

    @property
    def modules(self) -> list[GVDModule]:
        return list(self._modules)

    @property
    def active_modules(self) -> list[GVDModule]:
        return [m for m in self._modules if m.active]

    @property
    def mode(self) -> int:
        with self.lock:
            return int(gvddll.lib().GVD_get_mode())

    @property
    def is_simulation(self) -> bool:
        return self.mode != gvddll.GVD_HARD

    def version(self, mod: int) -> int:
        v = C.c_ushort()
        with self.lock:
            check(gvddll.lib().GVD_get_version(mod, C.byref(v)), "GVD_get_version")
        return v.value

    # ------------------------------------------------------------------ #
    # parameters
    # ------------------------------------------------------------------ #
    def get_parameter(self, mod: int, par: GVDParam | int) -> float:
        val = C.c_float()
        with self.lock:
            check(gvddll.lib().GVD_get_parameter(mod, int(par), C.byref(val)), "GVD_get_parameter")
        return val.value

    def set_parameter(self, mod: int, par: GVDParam | int, value: float) -> float:
        """Set a parameter and read back the value the DLL actually applied."""
        with self.lock:
            check(gvddll.lib().GVD_set_parameter(mod, int(par), float(value)), f"GVD_set_parameter({GVDParam(par).name})")
            applied = self.get_parameter(mod, par)
        _log.info("GVD_set_parameter GVD%d %s = %g -> %g", mod + 1, param_name(GVDParam, par), value, applied)
        return applied

    def get_parameters(self, mod: int) -> gvddll.GVDdata:
        data = gvddll.GVDdata()
        with self.lock:
            check(gvddll.lib().GVD_get_parameters(mod, C.byref(data)), "GVD_get_parameters")
        return data

    def set_parameters(self, mod: int, data: gvddll.GVDdata) -> None:
        with self.lock:
            check(gvddll.lib().GVD_set_parameters(mod, C.byref(data)), "GVD_set_parameters")

    # convenience accessors ------------------------------------------------
    def get_frame_size(self, mod: int) -> tuple[int, int]:
        return decode_frame_size(int(self.get_parameter(mod, GVDParam.FRAME_SIZE)))

    def set_frame_size(self, mod: int, x: int, y: int | None = None) -> tuple[int, int]:
        return decode_frame_size(int(self.set_parameter(mod, GVDParam.FRAME_SIZE, encode_frame_size(x, y))))

    # ------------------------------------------------------------------ #
    # scanning
    # ------------------------------------------------------------------ #
    def prepare_scan_curve(self, mod: int) -> ScanInfo:
        """Load the scan curve for the current parameters and return the timing."""
        with self.lock:
            check(gvddll.lib().GVD_prepare_scan_curve(mod), "GVD_prepare_scan_curve")
            info = self.scan_info(mod)
        _log.info("GVD_prepare_scan_curve GVD%d: %d x %d, pixel %.3g s, line %.3g s, frame %.3g s (+%.3g flyback)",
                  mod + 1, info.pix_per_line, info.line_per_frame, info.pixel_time, info.line_time, info.frame_time,
                  info.y_flyback_time)
        return info

    def scan_info(self, mod: int) -> ScanInfo:
        info = gvddll.GVDScanInfo()
        with self.lock:
            check(gvddll.lib().GVD_get_scan_info(mod, C.byref(info)), "GVD_get_scan_info")
        return ScanInfo.from_struct(info)

    def start_scan(self, mod: int) -> None:
        with self.lock:
            check(gvddll.lib().GVD_start_scan(mod), "GVD_start_scan")
        _log.info("GVD_start_scan GVD%d", mod + 1)

    def stop_scan(self, mod: int) -> None:
        with self.lock:
            check(gvddll.lib().GVD_stop_scan(mod), "GVD_stop_scan")
        _log.info("GVD_stop_scan GVD%d", mod + 1)

    def state(self, mod: int, clear_flags: bool = False) -> ScanState:
        st = C.c_short()
        with self.lock:
            check(gvddll.lib().GVD_test_state(mod, C.byref(st), 1 if clear_flags else 0), "GVD_test_state")
        return ScanState(st.value)

    # ------------------------------------------------------------------ #
    # beam parking
    # ------------------------------------------------------------------ #
    def park_beam(self, mod: int, x: float, y: float) -> tuple[float, float]:
        """Park the beam at (x, y) in % of the full scan range from center.

        Returns the park offsets the DLL applied (read back).
        """
        ox, oy = C.c_float(float(x)), C.c_float(float(y))
        with self.lock:
            check(gvddll.lib().GVD_park_beam(mod, 1, 0, C.byref(ox), C.byref(oy)), "GVD_park_beam")
            applied = (
                self.get_parameter(mod, GVDParam.PARK_OFFS_X),
                self.get_parameter(mod, GVDParam.PARK_OFFS_Y),
            )
        _log.info("GVD_park_beam GVD%d at (%g, %g) %% -> (%g, %g)", mod + 1, x, y, *applied)
        return applied

    def park_at_pixel(
        self, mod: int, x: float, y: float, frame_size: int | tuple[int, int] | None = None
    ) -> tuple[float, float]:
        """Park the beam on image pixel ``(x, y)`` = (column, row) of the current scan area.

        Uses the scanner's present zoom and offsets, so call it while they
        are still the ones the image was scanned with. ``frame_size`` is the
        size of the image the coordinates refer to (default: the scanner's
        current frame size; pass e.g. 128 for a 128 x 128 preview image of
        the same area). Returns the park offsets (%) the scanner applied.
        See :func:`pixel_to_park_offset` for the geometry and its caveats.
        """
        with self.lock:
            size = frame_size if frame_size is not None else self.get_frame_size(mod)
            px, py = pixel_to_park_offset(
                x,
                y,
                size,
                self.get_parameter(mod, GVDParam.ZOOM_FACTOR),
                self.get_parameter(mod, GVDParam.OFFSET_X),
                self.get_parameter(mod, GVDParam.OFFSET_Y),
            )
            return self.park_beam(mod, px, py)

    def park_center(self, mod: int) -> None:
        """Park the beam in the center of the (zoomed, offset) scanned area."""
        ox, oy = C.c_float(0.0), C.c_float(0.0)
        with self.lock:
            check(gvddll.lib().GVD_park_beam(mod, 1, 1, C.byref(ox), C.byref(oy)), "GVD_park_beam")
        _log.info("GVD_park_beam GVD%d at the center of the scan area", mod + 1)

    def unpark(self, mod: int) -> None:
        ox, oy = C.c_float(0.0), C.c_float(0.0)
        with self.lock:
            check(gvddll.lib().GVD_park_beam(mod, 0, 0, C.byref(ox), C.byref(oy)), "GVD_park_beam")
        _log.info("GVD_park_beam GVD%d unpark", mod + 1)


def _release_at_exit() -> None:
    inst = GVD._instance
    try:
        if inst is not None:
            inst.release()
        elif GVD._dll_initialized:
            gvddll.lib().GVD_close()
            GVD._dll_initialized = False
    except Exception:
        pass


atexit.register(_release_at_exit)
