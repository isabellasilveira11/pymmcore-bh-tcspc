"""High-level, thread-safe access to Becker & Hickl SPC modules.

One :class:`SPC` object owns the DLL session for *all* SPC modules in the
machine (the DLL itself is a process-wide singleton: ``SPC_init`` initializes
every module it finds). Use :meth:`SPC.instance` to share a single session
between the rates panel, the camera device and anything else in the process.

Every DLL call is serialized through :attr:`SPC.lock`; the vendor DLL is not
documented as thread-safe.
"""

from __future__ import annotations

import atexit
import os
import ctypes as C
import threading
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Sequence

from ._dll import spcm
from ._dll.spcm import SPCDLLError, SPCParam, check
from ._log import install_file_log, log, param_name

_log = log.getChild("spc")

if TYPE_CHECKING:
    import numpy as np

__all__ = [
    "SPC",
    "SPCModule",
    "Rates",
    "MemConfig",
    "FifoInitVars",
    "PHOTON_DTYPE",
    "SPCDLLError",
    "SPCParam",
    "module_overrides_file",
    "read_module_overrides",
]

# Where the ini files live when nothing else is specified.
_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
# PYMMCORE_BH_SPCM_INI overrides the hardware default (e.g. config/spcm_qc104.ini on an SPC-QC-104:
# config/spcm.ini holds SPC-150 values that the QC-104 would read as other CFD settings)
DEFAULT_INI = Path(os.environ.get("PYMMCORE_BH_SPCM_INI") or (_CONFIG_DIR / "spcm.ini"))
HARDWARE_INI_QC104 = _CONFIG_DIR / "spcm_qc104.ini"
SIMULATION_INI = _CONFIG_DIR / "spcm_sim150.ini"
SIMULATION_INI_QC104 = _CONFIG_DIR / "spcm_sim104.ini"  # SPC-QC-104 simulation (vendor ini, simulation = 104)


def _mod_label(mod: int) -> str:
    return "all" if mod < 0 else f"M{mod + 1}"


def module_overrides_file(ini_file: str | Path) -> Path:
    """Per-module parameter file that belongs to ``ini_file``: ``spcm.ini`` -> ``spcm_modules.ini``."""
    ini_file = Path(ini_file)
    return ini_file.with_name(ini_file.stem + "_modules.ini")


def read_module_overrides(path: str | Path) -> dict[str, dict[str, float]]:
    """Parse a per-module parameter file: ``{section: {parameter name: value}}``.

    The vendor ini has one ``[spc_module]`` section that ``SPC_init`` applies
    to every card. SPCM itself keeps separate parameters per module (on this
    instrument M2 runs with a different TAC offset), so differences go into
    a second file::

        [3F0707]            ; module serial number, or M1 / M2 / ...
        tac_offset = 5.10   ; names as in spcm.ini

    Returns an empty dict when the file does not exist. Raises ``ValueError``
    for a value that is not a number.
    """
    import configparser

    path = Path(path)
    if not path.is_file():
        return {}
    cp = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)
    cp.read(path, encoding="utf-8")
    out: dict[str, dict[str, float]] = {}
    for section in cp.sections():
        values: dict[str, float] = {}
        for key, text in cp.items(section):
            try:
                values[key.strip().lower()] = float(text)
            except ValueError:
                raise ValueError(f"{path.name} [{section}] {key} = {text!r} is not a number") from None
        out[section.strip()] = values
    return out


@dataclass(frozen=True)
class Rates:
    """Count rates (counts / s) reported by ``SPC_read_rates``."""

    sync: float
    cfd: float
    tac: float
    adc: float

    @classmethod
    def from_struct(cls, rv: spcm.rate_values) -> Rates:
        return cls(rv.sync_rate, rv.cfd_rate, rv.tac_rate, rv.adc_rate)


@dataclass(frozen=True)
class SPCModule:
    """Static description of one SPC module slot as seen by the DLL."""

    index: int  # 0-based module number used by all SPC_* calls (M1 == 0)
    module_type: int  # e.g. 150
    init: int  # INIT_SPC_OK (0) or a negative INIT_SPC_* code
    in_use: int
    bus_number: int
    slot_number: int
    serial_no: str = ""

    @property
    def active(self) -> bool:
        return self.init == spcm.INIT_SPC_OK

    @property
    def label(self) -> str:
        """Human label matching the SPCM software convention (M1, M2, ...)."""
        return f"M{self.index + 1}"

    @property
    def is_tdc(self) -> bool:
        """SPC-QC-104 (TDC card: femtosecond macro-time units, inputs switched by TDC_CONTROL)."""
        return self.module_type == spcm.M_TDC104

    @property
    def type_name(self) -> str:
        if self.is_tdc:
            return "SPC-QC-104"
        return f"SPC-{self.module_type}" if self.module_type > 0 else "none"

    @property
    def init_text(self) -> str:
        return spcm.INIT_STATUS_TEXT.get(self.init, f"init code {self.init}")


class SPC:
    """Session with the SPCM DLL covering all SPC modules in the PC."""

    _instance: SPC | None = None
    _instance_lock = threading.Lock()
    # every open session, shared instance or not (the detector guard reads their rates)
    _open_sessions: weakref.WeakSet[SPC] = weakref.WeakSet()

    def __init__(self, ini_file: str | Path = DEFAULT_INI):
        self.ini_file = Path(ini_file)
        self.lock = threading.RLock()
        self._open = False
        self._modules: list[SPCModule] = []
        install_file_log()
        self.recovered: list[int] = []  # modules re-claimed with force_use at the last open()
        self.last_rates: dict[int, tuple[float, Rates]] = {}  # module -> (time.monotonic(), last rates read)
        # SPC-QC-104: SPC_read_rates returns 0 / stale values (not RATES_NOT_RDY) until a full
        # integration window has passed after SPC_clear_rates, and for ~2 s after the inputs are
        # switched on; read_rates reports "not ready" until this monotonic time (module -> t)
        self._rates_valid_after: dict[int, float] = {}
        # per-module parameters applied on top of the ini at the last open() (see apply_module_overrides)
        self.module_overrides: dict[int, dict[str, float]] = {}  # module -> {parameter name: value the DLL applied}
        self.override_warnings: list[str] = []  # what could not be applied, in plain words

    # ------------------------------------------------------------------ #
    # shared instance
    # ------------------------------------------------------------------ #
    @classmethod
    def instance(cls, ini_file: str | Path | None = None) -> SPC:
        """Return the process-wide session (created on first call)."""
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls(ini_file or DEFAULT_INI)
            elif ini_file is not None and Path(ini_file) != cls._instance.ini_file:
                if cls._instance.is_open:
                    raise RuntimeError(
                        "SPC session already open with a different ini file; "
                        "close it before switching."
                    )
                cls._instance.ini_file = Path(ini_file)
            return cls._instance

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    @property
    def is_open(self) -> bool:
        return self._open

    @classmethod
    def open_sessions(cls) -> list[SPC]:
        """Every currently open session (whether made with :meth:`instance` or directly)."""
        return [s for s in list(cls._open_sessions) if s.is_open]

    def open(self) -> list[SPCModule]:
        """``SPC_init`` and enumerate modules. Returns the active modules.

        Raises :class:`SPCDLLError` on fatal init errors (bad ini, missing
        license, no modules). Non-fatal per-module problems are reported
        through :attr:`modules` / :attr:`SPCModule.init` instead.
        """
        with self.lock:
            if self._open:
                return self.active_modules
            if not self.ini_file.is_file():
                raise FileNotFoundError(f"SPC ini file not found: {self.ini_file}")
            lib = spcm.lib()
            _log.info("SPC_init %s", self.ini_file)
            ret = lib.SPC_init(str(self.ini_file).encode("mbcs"))
            _log.info("SPC_init -> %d", ret)
            # Mirror the vendor example: some negative codes only mean that
            # individual modules failed, which we surface per module below.
            if ret < 0:
                fatal = (
                    -ret < spcm.SPCError.WRONG_ID
                    or -ret == spcm.SPCError.WRONG_LICENSE
                    or -ret >= spcm.SPCError.NO_LICENSE
                )
                if fatal:
                    raise SPCDLLError(ret, "SPC_init")
            self._open = True
            SPC._open_sessions.add(self)
            self._modules = self._enumerate()
            self.recovered = []
            if any(m.is_tdc for m in self.active_modules) and self.ini_file.resolve() == (_CONFIG_DIR / "spcm.ini").resolve():
                _log.warning(
                    "SPC-QC-104 opened with %s, which holds SPC-150 values the QC-104 reads as other CFD "
                    "settings; use %s (or set PYMMCORE_BH_SPCM_INI)", self.ini_file, HARDWARE_INI_QC104,
                )
            if not self.active_modules:
                # Nothing usable: release the DLL and report what was seen. Modules flagged
                # "in use" belong to another process (SPCM, or a crashed session). They are
                # deliberately NOT taken over with SPC_set_mode(force_use=1): doing that while
                # SPCM was running left the cards unusable for both sides (rates never ready,
                # sync state errors) - seen on hardware 2026-09-24.
                detail = self._describe_modules()
                locked = [m for m in self._modules if m.init == spcm.INIT_SPC_MOD_IN_USE or m.in_use == -1]
                hint = (
                    " Close BH's SPCM (or any other program using the cards) and connect again; if "
                    "the lock is left over from a crashed program, restart the PC."
                    if locked
                    else ""
                )
                _log.error("no active SPC modules: %s", detail)
                self.close()
                raise SPCDLLError(-spcm.SPCError.NO_ACT_MOD, "SPC_init", f"no active modules. {detail}{hint}")
            _log.info("open: %s", self._describe_modules())
            self.apply_module_overrides()
            if self.module_overrides:
                _log.info("per-module overrides applied: %s", self.module_overrides)
            for w in self.override_warnings:
                _log.warning("per-module overrides: %s", w)
            return self.active_modules

    def apply_module_overrides(self) -> dict[int, dict[str, float]]:
        """Apply the per-module parameters of ``<ini>_modules.ini`` on top of the ini file.

        ``SPC_init`` gives every module the same ``[spc_module]`` values;
        SPCM keeps a parameter set per module. Sections are matched to the
        active modules by serial number (preferred: it follows the card, not
        the slot) or by label (M1, M2, ...). Called by :meth:`open`; never
        raises: whatever cannot be applied is listed in
        :attr:`override_warnings` so the panel can show it, and the values
        the DLL actually took are in :attr:`module_overrides`.

        Parameters that an acquisition sets itself (mode, collection time,
        ADC resolution, scan and image sizes, trigger) are overwritten when
        it starts; this is meant for the detector channel: CFD, SYNC, TAC.
        """
        self.module_overrides = {}
        self.override_warnings = []
        path = module_overrides_file(self.ini_file)
        try:
            sections = read_module_overrides(path)
        except Exception as e:  # unreadable file: connect anyway, but say so
            self.override_warnings.append(f"{path.name} not applied: {e}")
            return {}
        active = self.active_modules
        for section, values in sections.items():
            key = section.upper()
            mods = [m for m in active if key in (m.serial_no.upper(), m.label.upper()) and key]
            if not mods:
                known = ", ".join(f"{m.label} {m.serial_no}".strip() for m in active)
                self.override_warnings.append(f"{path.name} [{section}] matches no active module ({known})")
                continue
            for m in mods:
                for name, value in values.items():
                    try:
                        par = SPCParam[name.upper()]
                    except KeyError:
                        self.override_warnings.append(f"{path.name} [{section}] unknown parameter {name!r}")
                        continue
                    try:
                        applied = self.set_parameter(m.index, par, value)
                    except Exception as e:
                        self.override_warnings.append(f"{path.name} [{section}] {name} = {value:g} on {m.label}: {e}")
                        continue
                    self.module_overrides.setdefault(m.index, {})[name] = applied
        return self.module_overrides

    def _describe_modules(self) -> str:
        if not self._modules:
            return "No SPC module detected at all (driver / PCI problem, or the DLL is still locked)."
        parts = []
        for m in self._modules:
            in_use = {-1: "locked by another application", 0: "not used", 1: "in use"}.get(m.in_use, str(m.in_use))
            parts.append(f"{m.label} ({m.type_name}): {m.init_text}, {in_use}")
        return "Detected: " + "; ".join(parts) + "."

    def close(self) -> None:
        """``SPC_close`` after disarming every active module.

        Closing the DLL while a module is measuring left M2 of the owner's
        instrument not counting at all (SYNC included), in SPCM too, until the
        hardware was power-cycled (2026-10-13: Disconnect in the rates panel
        while a preview ran). So every module gets ``SPC_stop_measurement``
        twice (the second call is what stops a FIFO-image measurement) before
        the session is closed; the callers that own a measurement thread stop
        it before they get here.
        """
        with self.lock:
            if not self._open:
                return
            try:
                lib = spcm.lib()
                for m in self.active_modules:
                    for _ in range(2):
                        try:
                            _log.info("SPC_stop_measurement M%d (before close) -> %d", m.index + 1, lib.SPC_stop_measurement(m.index))
                        except Exception:
                            pass
                _log.info("SPC_close")
                lib.SPC_close()
            finally:
                self._open = False
                SPC._open_sessions.discard(self)
                self._modules = []

    def __enter__(self) -> SPC:
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # module enumeration
    # ------------------------------------------------------------------ #
    def _enumerate(self) -> list[SPCModule]:
        lib = spcm.lib()
        mods: list[SPCModule] = []
        info = spcm.SPCModInfo()
        for i in range(spcm.MAX_NO_OF_SPC):
            lib.SPC_get_module_info(i, C.byref(info))
            if info.module_type == spcm.M_WRONG_TYPE:
                continue
            serial = ""
            if info.init == spcm.INIT_SPC_OK:
                eep = spcm.SPC_EEP_Data()
                if lib.SPC_get_eeprom_data(i, C.byref(eep)) >= 0:
                    serial = eep.serial_no.decode(errors="replace").strip("\x00 ")
            mods.append(
                SPCModule(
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

    def select_modules(self, indices: Sequence[int]) -> list[SPCModule]:
        """Keep only the given module indices active in the DLL.

        Mirrors the vendor example: ``SPC_set_mode(current_mode, 0, in_use)``
        deactivates every module whose ``in_use`` entry is 0. Useful to work
        with a subset of the cards, and in simulation mode where the DLL
        otherwise simulates all 32 slots. Returns the new active list.
        """
        wanted = set(int(i) for i in indices)
        with self.lock:
            lib = spcm.lib()
            in_use = (C.c_int * spcm.MAX_NO_OF_SPC)()
            for m in self._modules:
                in_use[m.index] = 1 if (m.active and m.index in wanted) else 0
            check(lib.SPC_set_mode(lib.SPC_get_mode(), 0, in_use), "SPC_set_mode")
            self._modules = self._enumerate()
            _log.info("SPC_set_mode: active modules now %s", [m.label for m in self.active_modules])
            return self.active_modules

    @property
    def modules(self) -> list[SPCModule]:
        """All detected module slots (including ones that failed to init)."""
        return list(self._modules)

    @property
    def active_modules(self) -> list[SPCModule]:
        return [m for m in self._modules if m.active]

    def __iter__(self) -> Iterator[SPCModule]:
        return iter(self.active_modules)

    def module(self, mod: int) -> SPCModule | None:
        """The active module with index ``mod`` (None if not active)."""
        return next((m for m in self.active_modules if m.index == mod), None)

    def is_tdc(self, mod: int) -> bool:
        """True when module ``mod`` is an SPC-QC-104."""
        info = self.module(mod)
        return bool(info and info.is_tdc)

    def enable_tdc_inputs(self, mod: int, fifo_routing: bool = True) -> None:
        """SPC-QC-104: switch on IN1-4 (and record the input channel in FIFO data).

        The vendor ini leaves TDC_CONTROL at 0, i.e. every input off: no sync,
        no photons. No-op on other cards.
        """
        if not self.is_tdc(mod):
            return
        cur = int(self.get_parameter(mod, SPCParam.TDC_CONTROL))
        want = cur | spcm.TDC_IN_ENABLE | (spcm.TDC_FIFO_ROUTING if fifo_routing else 0)
        if want != cur:
            self.set_parameter(mod, SPCParam.TDC_CONTROL, want)
            # the first readings after switching inputs on are wrong (4 MHz, then 78.7 MHz for a
            # 79.85 MHz sync on the instrument): hold them back
            self._hold_rates(mod, 2.2)

    @property
    def mode(self) -> int:
        """``SPC_HARD`` (0) or the simulated module type (e.g. 150)."""
        with self.lock:
            return int(spcm.lib().SPC_get_mode())

    @property
    def is_simulation(self) -> bool:
        return self.mode != spcm.SPC_HARD

    def version(self, mod: int) -> int:
        """FPGA version word of module ``mod``."""
        v = C.c_ushort()
        with self.lock:
            check(spcm.lib().SPC_get_version(mod, C.byref(v)), "SPC_get_version")
        return v.value

    # ------------------------------------------------------------------ #
    # parameters
    # ------------------------------------------------------------------ #
    def get_parameter(self, mod: int, par: SPCParam | int) -> float:
        val = C.c_float()
        with self.lock:
            check(spcm.lib().SPC_get_parameter(mod, int(par), C.byref(val)), "SPC_get_parameter")
        return val.value

    def set_parameter(self, mod: int, par: SPCParam | int, value: float) -> float:
        """Set a parameter and return the value actually applied by the DLL.

        ``mod = -1`` applies to all active modules (value read back from the
        first active one).
        """
        with self.lock:
            check(spcm.lib().SPC_set_parameter(mod, int(par), float(value)), "SPC_set_parameter")
            first = mod if mod >= 0 else self.active_modules[0].index
            applied = self.get_parameter(first, par)
        _log.info("SPC_set_parameter %s %s = %g -> %g", _mod_label(mod), param_name(SPCParam, par), value, applied)
        return applied

    def get_parameters(self, mod: int) -> spcm.SPCdata:
        data = spcm.SPCdata()
        with self.lock:
            check(spcm.lib().SPC_get_parameters(mod, C.byref(data)), "SPC_get_parameters")
        return data

    def set_parameters(self, mod: int, data: spcm.SPCdata) -> None:
        with self.lock:
            check(spcm.lib().SPC_set_parameters(mod, C.byref(data)), "SPC_set_parameters")
        _log.info("SPC_set_parameters %s (whole set)", _mod_label(mod))

    # ------------------------------------------------------------------ #
    # rates
    # ------------------------------------------------------------------ #
    def clear_rates(self, mod: int) -> None:
        with self.lock:
            check(spcm.lib().SPC_clear_rates(mod), "SPC_clear_rates")
        _log.info("SPC_clear_rates %s", _mod_label(mod))
        if self.is_tdc(mod):
            try:
                window = float(self.get_parameter(mod, SPCParam.RATE_COUNT_TIME)) or 1.0
            except Exception:
                window = 1.0
            self._hold_rates(mod, window + 0.1)

    def wait_rates_ready(self, mod: int, timeout: float = 3.0) -> bool:
        """Sleep until :meth:`read_rates` may return valid values (SPC-QC-104 settling); False on timeout."""
        wait = self._rates_valid_after.get(mod, 0.0) - time.monotonic()
        if wait > timeout:
            return False
        while wait > 0:  # loop: time.monotonic() ticks in ~16 ms steps on Windows
            time.sleep(wait + 0.02)
            wait = self._rates_valid_after.get(mod, 0.0) - time.monotonic()
        return True

    def _hold_rates(self, mod: int, seconds: float) -> None:
        until = time.monotonic() + seconds
        self._rates_valid_after[mod] = max(self._rates_valid_after.get(mod, 0.0), until)

    def read_rates(self, mod: int) -> Rates | None:
        """Latest rates of module ``mod``; ``None`` if the DLL has none yet.

        The DLL integrates rates over ``RATE_COUNT_TIME`` seconds (1 s default,
        0.25/0.1/0.05 s possible on SPC-15x) and returns ``SPC_RATES_NOT_RDY``
        until the first interval has elapsed.
        """
        if time.monotonic() < self._rates_valid_after.get(mod, 0.0):
            return None  # SPC-QC-104 rate counters not settled yet (see _rates_valid_after)
        rv = spcm.rate_values()
        with self.lock:
            ret = spcm.lib().SPC_read_rates(mod, C.byref(rv))
        if ret == -spcm.SPCError.RATES_NOT_RDY:
            return None
        check(ret, "SPC_read_rates")
        rates = Rates.from_struct(rv)
        _log.info("rates %s sync=%.3g cfd=%.3g tac=%.3g adc=%.3g", _mod_label(mod), rates.sync, rates.cfd, rates.tac, rates.adc)
        # a successful read restarts the DLL's integration: a second poller would mostly get
        # "not ready", so the latest values are kept for others (the acquisition's .sdt rates)
        self.last_rates[mod] = (time.monotonic(), rates)
        return rates

    def set_rate_count_time(self, seconds: float, mod: int = -1) -> float:
        """Set the rate integration time (s). Returns the value applied."""
        return self.set_parameter(mod, SPCParam.RATE_COUNT_TIME, seconds)

    def sync_state(self, mod: int) -> int:
        """``SPC_get_sync_state``: 0 = no sync, 1 = sync OK, 2 or 3 = sync overload."""
        st = C.c_short()
        with self.lock:
            check(spcm.lib().SPC_get_sync_state(mod, C.byref(st)), "SPC_get_sync_state")
        return st.value

    # ------------------------------------------------------------------ #
    # measurement control (histogram / scan modes)
    # ------------------------------------------------------------------ #
    def enable_sequencer(self, mod: int, enable: int) -> None:
        if not enable and self.is_tdc(mod):
            return  # the SPC-QC-104 has no sequencer (the DLL returns -23); off is its only state
        with self.lock:
            check(spcm.lib().SPC_enable_sequencer(mod, int(enable)), "SPC_enable_sequencer")
        _log.info("SPC_enable_sequencer %s %d", _mod_label(mod), int(enable))

    def configure_memory(self, mod: int, adc_resolution: int = -1, routing_bits: int = 0) -> MemConfig:
        """``SPC_configure_memory``; ``adc_resolution=-1`` only reads the current layout (scan modes)."""
        info = spcm.SPCMemConfig()
        with self.lock:
            check(
                spcm.lib().SPC_configure_memory(mod, int(adc_resolution), int(routing_bits), C.byref(info)),
                "SPC_configure_memory",
            )
        return MemConfig.from_struct(info)

    def fill_memory(self, mod: int, page: int = -1, value: int = 0, timeout_s: float = 2.5) -> None:
        """Clear (fill) memory and wait for the hardware fill to finish."""
        import time

        with self.lock:
            ret = check(spcm.lib().SPC_fill_memory(mod, -1, int(page), int(value)), "SPC_fill_memory")
            if ret > 0:  # fill started, not finished: poll SPC_HFILL_NRDY
                mods = [m.index for m in self.active_modules] if mod < 0 else [mod]
                t0 = time.monotonic()
                for i in mods:
                    while self.test_state(i) & spcm.SPC_HFILL_NRDY:
                        if time.monotonic() - t0 > timeout_s:
                            raise SPCDLLError(-spcm.SPCError.FILL_TOUT, "SPC_fill_memory")
                        time.sleep(0.002)

    def set_page(self, mod: int, page: int) -> None:
        with self.lock:
            check(spcm.lib().SPC_set_page(mod, int(page)), "SPC_set_page")

    def start_measurement(self, mod: int) -> None:
        with self.lock:
            ret = spcm.lib().SPC_start_measurement(mod)
        _log.info("SPC_start_measurement %s -> %d", _mod_label(mod), ret)
        check(ret, "SPC_start_measurement")

    def stop_measurement(self, mod: int) -> int:
        """``SPC_stop_measurement``. Returns the raw code (-21 = will stop after the current frame)."""
        with self.lock:
            ret = spcm.lib().SPC_stop_measurement(mod)
        _log.info("SPC_stop_measurement %s -> %d", _mod_label(mod), ret)
        if ret < 0 and ret != -spcm.SPCError.CANT_STOP:
            raise SPCDLLError(ret, "SPC_stop_measurement")
        return int(ret)

    def test_state(self, mod: int) -> int:
        """Raw ``SPC_test_state`` bit mask (SPC_ARMED, SPC_MEASURE, ...)."""
        st = C.c_short()
        with self.lock:
            check(spcm.lib().SPC_test_state(mod, C.byref(st)), "SPC_test_state")
        return st.value & 0xFFFF

    def scan_clock_state(self, mod: int) -> int:
        """Bits: 1 = external pixel clock, 2 = line clock, 4 = frame clock present (Scan In only)."""
        st = C.c_short()
        with self.lock:
            check(spcm.lib().SPC_get_scan_clk_state(mod, C.byref(st)), "SPC_get_scan_clk_state")
        return st.value & 0x7

    def time_from_start(self, mod: int) -> float:
        t = C.c_float()
        with self.lock:
            check(spcm.lib().SPC_get_time_from_start(mod, C.byref(t)), "SPC_get_time_from_start")
        return t.value

    def read_data_page(self, mod: int, page: int, words: int) -> "np.ndarray":
        """Read one memory page (``words`` 16-bit words) into a uint16 array."""
        import numpy as np

        buf = np.empty(int(words), dtype=np.uint16)
        ptr = buf.ctypes.data_as(C.POINTER(C.c_ushort))
        with self.lock:
            check(spcm.lib().SPC_read_data_page(mod, int(page), int(page), ptr), "SPC_read_data_page")
        return buf

    # ------------------------------------------------------------------ #
    # FIFO / buffered photon streams
    # ------------------------------------------------------------------ #
    def fifo_init_vars(self, mod: int) -> FifoInitVars:
        """``SPC_get_fifo_init_vars``: fifo type, stream type, macro-time clock, .spc header."""
        ft, st = C.c_short(), C.c_short()
        mt, hdr = C.c_int(), C.c_uint()
        with self.lock:
            ret = spcm.lib().SPC_get_fifo_init_vars(mod, C.byref(ft), C.byref(st), C.byref(mt), C.byref(hdr))
        if ret == -spcm.SPCError.RATES_NOT_RDY:
            # mt clock derived from the SYNC rate is not ready yet: retry once after a rate window
            import time

            time.sleep(1.1)
            with self.lock:
                ret = spcm.lib().SPC_get_fifo_init_vars(mod, C.byref(ft), C.byref(st), C.byref(mt), C.byref(hdr))
        check(ret, "SPC_get_fifo_init_vars")
        return FifoInitVars(ft.value, st.value, mt.value, hdr.value)

    def init_buf_stream(self, fifo_type: int, stream_type: int, what_to_read: int, mt_clock: int, mod: int = 0) -> int:
        """Create a buffered photon stream; returns the stream handle.

        ``mod`` is passed only to SPCM DLLs newer than 5.0, whose SPC_init_buf_stream takes the
        module number as its first argument.
        """
        args = (int(fifo_type), int(stream_type), int(what_to_read), int(mt_clock), 0)
        with self.lock:
            lib = spcm.lib()
            if spcm.init_buf_stream_takes_module(lib):
                args = (int(mod), *args)
            hndl = lib.SPC_init_buf_stream(*args)
        check(hndl, "SPC_init_buf_stream")
        return int(hndl)

    def close_phot_stream(self, hndl: int) -> None:
        with self.lock:
            check(spcm.lib().SPC_close_phot_stream(hndl), "SPC_close_phot_stream")

    def read_fifo_to_stream(self, hndl: int, mod: int, max_words: int) -> tuple[int, int]:
        """Move FIFO contents into the stream. Returns (words read, raw return code: 1 = stop point reached)."""
        cnt = C.c_ulong(int(max_words))
        with self.lock:
            ret = spcm.lib().SPC_read_fifo_to_stream(hndl, mod, C.byref(cnt))
        check(ret, "SPC_read_fifo_to_stream")
        return int(cnt.value), int(ret)

    def read_fifo(self, mod: int, max_words: int) -> "np.ndarray":
        """``SPC_read_fifo``: raw 16-bit words from the FIFO (2 words per 32-bit event)."""
        import numpy as np

        buf = np.empty(int(max_words), dtype=np.uint16)
        cnt = C.c_ulong(int(max_words))
        ptr = buf.ctypes.data_as(C.POINTER(C.c_ushort))
        with self.lock:
            ret = spcm.lib().SPC_read_fifo(mod, C.byref(cnt), ptr)
        check(ret, "SPC_read_fifo")
        return buf[: int(cnt.value)]

    def add_data_to_stream(self, hndl: int, words: "np.ndarray") -> None:
        """``SPC_add_data_to_stream``: feed raw FIFO words (uint16 array) into a buffered stream."""
        import numpy as np

        arr = np.ascontiguousarray(words, dtype=np.uint16)
        if arr.size == 0:
            return
        with self.lock:
            check(
                spcm.lib().SPC_add_data_to_stream(hndl, arr.ctypes.data_as(C.c_void_p), int(arr.nbytes)),
                "SPC_add_data_to_stream",
            )

    def data_from_stream(self, hndl: int, max_words: int) -> "np.ndarray":
        """``SPC_get_data_from_stream``: raw 16-bit FIFO words already added to the stream.

        Same data ``SPC_read_fifo`` would have returned (DLL >= 4.5.0); lets a
        measurement be read once with ``SPC_read_fifo_to_stream`` and still
        keep the raw events, e.g. for a .spc file.
        """
        import numpy as np

        buf = np.empty(int(max_words), dtype=np.uint16)
        cnt = C.c_ulong(int(max_words))
        with self.lock:
            ret = spcm.lib().SPC_get_data_from_stream(hndl, buf.ctypes.data_as(C.c_void_p), C.byref(cnt))
        check(ret, "SPC_get_data_from_stream")
        return buf[: int(cnt.value)]

    def stream_info(self, hndl: int) -> spcm.PhotStreamInfo:
        info = spcm.PhotStreamInfo()
        with self.lock:
            check(spcm.lib().SPC_get_phot_stream_info(hndl, C.byref(info)), "SPC_get_phot_stream_info")
        return info

    def stream_buffer_size(self, hndl: int, buf_no: int) -> int:
        """Bytes held by stream buffer ``buf_no`` (0 if it was already freed)."""
        size = C.c_uint()
        with self.lock:
            check(spcm.lib().SPC_get_stream_buffer_size(hndl, int(buf_no), C.byref(size)), "SPC_get_stream_buffer_size")
        return int(size.value)

    def buffer_from_stream(self, hndl: int, buf_no: int, free: bool = False) -> "np.ndarray":
        """Copy stream buffer ``buf_no`` out as raw 16-bit FIFO words; optionally free it."""
        import numpy as np

        nbytes = self.stream_buffer_size(hndl, buf_no)
        if nbytes == 0:
            return np.empty(0, dtype=np.uint16)
        buf = np.empty(nbytes // 2 + 1, dtype=np.uint16)
        size = C.c_uint(nbytes)
        with self.lock:
            check(
                spcm.lib().SPC_get_buffer_from_stream(
                    hndl, int(buf_no), C.byref(size), buf.ctypes.data_as(C.c_char_p), 1 if free else 0
                ),
                "SPC_get_buffer_from_stream",
            )
        return buf[: int(size.value) // 2]

    def photons_from_stream(self, hndl: int, max_photons: int) -> tuple["np.ndarray", int]:
        """Extract up to ``max_photons`` entries (photons and markers) as a structured array.

        Returns (array with fields mtime/micro_time/rout_chan/flags, return code):
        code 0 = more available, 2 = end of stream reached, 1 = stop condition.
        """
        import numpy as np

        buf = np.empty(int(max_photons), dtype=PHOTON_DTYPE)
        n = C.c_int(int(max_photons))
        ptr = buf.ctypes.data_as(C.POINTER(spcm.PhotInfo64))
        with self.lock:
            ret = spcm.lib().SPC_get_photons_from_stream(hndl, ptr, C.byref(n))
        if ret < 0 and ret not in (-spcm.SPCError.STR_NO_START, -spcm.SPCError.STR_NO_STOP):
            raise SPCDLLError(ret, "SPC_get_photons_from_stream")
        return buf[: max(0, n.value)], int(ret)

    def fifo_usage(self, mod: int) -> float:
        u = C.c_float()
        with self.lock:
            check(spcm.lib().SPC_get_fifo_usage(mod, C.byref(u)), "SPC_get_fifo_usage")
        return u.value

    def save_sdt(self, mod: int, data: "np.ndarray", path: str | Path) -> None:
        """``SPC_save_data_to_sdtfile``: write ``data`` (uint16 page) with the module's parameters."""
        import numpy as np

        arr = np.ascontiguousarray(data, dtype=np.uint16)
        ptr = arr.ctypes.data_as(C.POINTER(C.c_ushort))
        with self.lock:
            check(
                spcm.lib().SPC_save_data_to_sdtfile(mod, ptr, int(arr.nbytes), str(path).encode("mbcs")),
                "SPC_save_data_to_sdtfile",
            )


@dataclass(frozen=True)
class FifoInitVars:
    fifo_type: int
    stream_type: int
    mt_clock: int  # raw DLL value: 0.1 ns units for SPC cards, fs for TDC/DPC streams (see tick_s)
    spc_header: int  # first 32-bit word of a BH .spc file

    @property
    def mt_in_fs(self) -> bool:
        """True when ``mt_clock`` is in femtoseconds (SPC-QC-104 / DPC-230 streams)."""
        return bool(self.stream_type & (spcm.TDC_STREAM | spcm.DPC_STREAM))

    @property
    def tick_s(self) -> float:
        """Macro-time tick in seconds, whatever the card."""
        return self.mt_clock_0p1ns * 1e-10

    @property
    def mt_clock_0p1ns(self) -> float:
        """Macro-time tick in 0.1 ns units (exact for SPC cards; 20.48131 on the SPC-QC-104)."""
        return self.mt_clock / 1e5 if self.mt_in_fs else float(self.mt_clock)


# numpy view of PhotInfo64 (packed: u8 mtime, u2 micro_time, u2 rout_chan, u2 flags = 14 bytes)
def _photon_dtype():
    import numpy as np

    return np.dtype(
        [("mtime", "<u8"), ("micro_time", "<u2"), ("rout_chan", "<u2"), ("flags", "<u2")], align=False
    )


try:
    PHOTON_DTYPE = _photon_dtype()
except Exception:  # numpy missing at import time (type-checking only)
    PHOTON_DTYPE = None  # type: ignore[assignment]


@dataclass(frozen=True)
class MemConfig:
    """Layout of the SPC memory as reported by ``SPC_configure_memory``."""

    max_block_no: int
    blocks_per_frame: int
    frames_per_page: int
    maxpage: int
    block_length: int

    @classmethod
    def from_struct(cls, s: spcm.SPCMemConfig) -> MemConfig:
        return cls(s.max_block_no, s.blocks_per_frame, s.frames_per_page, s.maxpage, s.block_length)

    @property
    def page_words(self) -> int:
        return self.blocks_per_frame * self.frames_per_page * self.block_length


def _close_at_exit() -> None:
    """Release the SPC modules (``SPC_close``) when the interpreter exits."""
    inst = SPC._instance
    try:
        if inst is not None and inst.is_open:
            inst.close()
    except Exception:
        pass


atexit.register(_close_at_exit)
