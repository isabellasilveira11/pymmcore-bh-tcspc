"""High-level, thread-safe access to the Becker & Hickl DCC-100 detector controller.

Mirrors :mod:`pymmcore_bh_tcspc.spc`: one :class:`DCC` session per process
(the DLL initializes every DCC-100 it finds), all calls serialized through
:attr:`DCC.lock`.

Safety notes (from the vendor example and the old FCS engine):

* outputs are **disabled** after ``DCC_init``; nothing is powered until
  :meth:`DCC.enable_outputs` is called;
* :meth:`DCC.close` disables outputs first;
* :meth:`DCC.overload_state` / :meth:`DCC.current_limit_state` should be
  polled while outputs are enabled.
"""

from __future__ import annotations

import atexit
import ctypes as C
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ._dll import dcc as dccdll
from ._dll.dcc import DCCDLLError, DCCParam, check
from ._log import install_file_log, log, param_name

_log = log.getChild("dcc")

__all__ = ["DCC", "DCCModule", "DCCDLLError", "DCCParam"]

_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
DEFAULT_DCC_INI = _CONFIG_DIR / "dcc100.ini"
SIMULATION_DCC_INI = _CONFIG_DIR / "dcc100_sim.ini"


@dataclass(frozen=True)
class DCCModule:
    index: int
    module_type: int
    init: int
    in_use: int
    bus_number: int
    slot_number: int
    serial_no: str = ""

    @property
    def active(self) -> bool:
        return self.init == dccdll.INIT_DCC_OK

    @property
    def label(self) -> str:
        return f"DCC{self.index + 1}"

    @property
    def init_text(self) -> str:
        return dccdll.INIT_STATUS_TEXT.get(self.init, f"init code {self.init}")


class DCC:
    """Session with the DCC DLL covering all DCC-100 modules in the PC."""

    _instance: DCC | None = None
    _instance_lock = threading.Lock()
    INIT_ATTEMPTS = 4  # DCC_init tries before giving up on a card that reports no active module
    INIT_RETRY_S = 1.5  # pause between them

    def __init__(self, ini_file: str | Path = DEFAULT_DCC_INI):
        self.ini_file = Path(ini_file)
        self.lock = threading.RLock()
        install_file_log()
        self._open = False
        self._modules: list[DCCModule] = []
        self._outputs_enabled: dict[int, bool] = {}
        self.recovered: list[int] = []

    @classmethod
    def instance(cls, ini_file: str | Path | None = None) -> DCC:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls(ini_file or DEFAULT_DCC_INI)
            elif ini_file is not None and Path(ini_file) != cls._instance.ini_file:
                if cls._instance.is_open:
                    raise RuntimeError("DCC session already open with a different ini file")
                cls._instance.ini_file = Path(ini_file)
            return cls._instance

    # ------------------------------------------------------------------ #
    @property
    def is_open(self) -> bool:
        return self._open

    # On real hardware, DCC_close followed immediately by another DCC_init once
    # failed with "no active modules" (-5). close() therefore keeps the DLL
    # initialized by default (a later open() only re-enumerates), while
    # close(release=True) / release() call DCC_close so BH's own software can
    # use the card; open() then retries the init once after a short pause.
    _dll_initialized: bool = False
    # After DCC_close the card stays "in use" for every later DCC_init in the same process (hw
    # 10-14: two Disconnect / Connect rounds, SPCM closed; a napari restart cured it at once).
    # release() therefore also unloads dcc64.dll (FreeLibrary) so the next open() loads a fresh
    # copy with fresh DLL state, as a new process would. [sim ok; hardware: open question 15]
    UNLOAD_DLL_ON_RELEASE = True

    def open(self, recover_in_use: bool = False) -> list[DCCModule]:
        """Initialize (once per process) and enumerate modules. Returns the active ones.

        ``DCC_init`` is retried for a few seconds when the card comes back
        with no active module (seen right after a ``DCC_close`` in the same
        process). ``recover_in_use`` (default off) would then force a module
        flagged "in use" back with ``DCC_set_mode(DCC_HARD, force_use=1)``
        as the vendor example does. **Do not.** On the instrument that left
        both detectors unpowered with the outputs "on", and the cooled one on
        connector 3 stayed dark until a hardware power cycle (session log of
        2026-10-14 12:42, and the same symptom on 09-24). A card that stays
        "in use" is reported instead; waiting, or restarting napari, has
        always cleared it.
        """
        with self.lock:
            if self._open:
                return self.active_modules
            lib = dccdll.lib()
            self.recovered = []

            if DCC._dll_initialized:
                # Re-use the existing DLL session (see class comment).
                self._modules = self._enumerate()
                if not self.active_modules:
                    # Nothing usable any more; fall through to a fresh init.
                    lib.DCC_close()
                    DCC._dll_initialized = False

            if not DCC._dll_initialized:
                if not self.ini_file.is_file():
                    raise FileNotFoundError(f"DCC ini file not found: {self.ini_file}")
                ini = str(self.ini_file).encode("mbcs")
                for attempt in range(self.INIT_ATTEMPTS):
                    _log.info("DCC_init %s (attempt %d)", self.ini_file, attempt + 1)
                    ret = lib.DCC_init(ini)
                    _log.info("DCC_init -> %d", ret)
                    # As in the vendor example: codes below NO_ACT_MOD (file/memory
                    # problems) and license problems are fatal, the rest is per module.
                    if ret < 0 and (-ret < dccdll.DCCError.NO_ACT_MOD or -ret >= dccdll.DCCError.WRONG_LICENSE):
                        raise DCCDLLError(ret, "DCC_init")
                    DCC._dll_initialized = True
                    self._modules = self._enumerate()
                    if self.active_modules or attempt == self.INIT_ATTEMPTS - 1:
                        break
                    # DCC_init right after a DCC_close in the same process has come back with the
                    # card "in use" / no active module (hardware, 09-24 and 10-14); give the driver
                    # a moment and try again rather than forcing the card
                    _log.info("DCC_init found no active module: %s; retrying", self._describe_modules())
                    lib.DCC_close()
                    DCC._dll_initialized = False
                    time.sleep(self.INIT_RETRY_S)

                if not self.active_modules and recover_in_use and lib.DCC_get_mode() == dccdll.DCC_HARD:
                    stuck = [
                        m
                        for m in self._modules
                        if m.module_type == dccdll.M_DCC100
                        and (m.in_use == -1 or m.init == dccdll.INIT_DCC_MOD_IN_USE)
                    ]
                    if stuck:
                        in_use = (C.c_short * dccdll.MAX_NO_OF_DCC)()
                        for m in stuck:
                            in_use[m.index] = 1
                        if lib.DCC_set_mode(dccdll.DCC_HARD, 1, in_use) >= 0:
                            self._modules = self._enumerate()
                            self.recovered = [m.index for m in self.active_modules]

            if not self.active_modules:
                detail = self._describe_modules()
                stuck = any(m.in_use == -1 or m.init == dccdll.INIT_DCC_MOD_IN_USE for m in self._modules)
                self._modules = []
                hint = (
                    " The card is still marked in use (by this program's previous session, or by SPCM)."
                    " Wait a few seconds and Connect again, close SPCM, or restart napari; it is not"
                    " taken over by force, that left the detectors unpowered."
                    if stuck
                    else ""
                )
                _log.error("DCC: no active modules. %s%s", detail, hint)
                raise DCCDLLError(-dccdll.DCCError.NO_ACT_MOD, "DCC_init", f"no active modules. {detail}{hint}")

            self._open = True
            self._outputs_enabled = {m.index: False for m in self.active_modules}
            _log.info("open: %s%s", self._describe_modules(), f" recovered {self.recovered}" if self.recovered else "")
            # A fresh DCC_init leaves outputs off; make sure a re-used session does too.
            for m in self.active_modules:
                try:
                    self.enable_outputs(m.index, False)
                except DCCDLLError:
                    pass
            return self.active_modules

    def _describe_modules(self) -> str:
        if not self._modules:
            return "No DCC-100 card detected at all (driver / PCI problem?)."
        parts = []
        for m in self._modules:
            in_use = {-1: "locked by another application", 0: "not used", 1: "in use"}.get(m.in_use, str(m.in_use))
            parts.append(f"{m.label}: {m.init_text}, {in_use}")
        return "Detected: " + "; ".join(parts) + "."

    def close(self, release: bool = False) -> None:
        """Switch outputs off and end this session.

        The DLL stays initialized (see class comment) unless ``release`` is
        true, in which case ``DCC_close`` frees the card for other programs
        and, with :attr:`UNLOAD_DLL_ON_RELEASE`, ``dcc64.dll`` is unloaded
        from the process so the next :meth:`open` starts from a freshly
        loaded DLL (the card otherwise stays "in use" for this process).
        """
        with self.lock:
            if self._open:
                _log.info("close (release=%s): outputs off", release)
                try:
                    for m in self.active_modules:
                        try:
                            self.enable_outputs(m.index, False)
                        except Exception:
                            pass
                finally:
                    self._open = False
                    self._modules = []
                    self._outputs_enabled = {}
            if release and DCC._dll_initialized:
                try:
                    _log.info("DCC_close")
                    dccdll.lib().DCC_close()
                finally:
                    DCC._dll_initialized = False
                if self.UNLOAD_DLL_ON_RELEASE:
                    try:
                        if dccdll.unload():
                            _log.info("dcc64.dll unloaded (FreeLibrary); the next open loads it afresh")
                    except Exception as e:  # keep going: the next open() then re-uses the loaded DLL
                        _log.warning("dcc64.dll could not be unloaded: %s", e)

    def release(self) -> None:
        """Close the session and ``DCC_close`` the DLL (frees the card)."""
        self.close(release=True)

    def __enter__(self) -> DCC:
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    def _enumerate(self) -> list[DCCModule]:
        lib = dccdll.lib()
        mods: list[DCCModule] = []
        info = dccdll.DCCModInfo()
        for i in range(dccdll.MAX_NO_OF_DCC):
            lib.DCC_get_module_info(i, C.byref(info))
            if info.module_type == dccdll.M_WRONG_TYPE:
                continue
            serial = info.serial_no.decode(errors="replace").strip("\x00 ")
            if not serial and info.init == dccdll.INIT_DCC_OK:
                eep = dccdll.DCC_EEP_Data()
                if lib.DCC_get_eeprom_data(i, C.byref(eep)) >= 0:
                    serial = eep.serial_no.decode(errors="replace").strip("\x00 ")
            mods.append(
                DCCModule(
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
    def modules(self) -> list[DCCModule]:
        return list(self._modules)

    @property
    def active_modules(self) -> list[DCCModule]:
        return [m for m in self._modules if m.active]

    @property
    def mode(self) -> int:
        with self.lock:
            return int(dccdll.lib().DCC_get_mode())

    @property
    def is_simulation(self) -> bool:
        return self.mode != dccdll.DCC_HARD

    # ------------------------------------------------------------------ #
    # outputs / protection
    # ------------------------------------------------------------------ #
    def enable_outputs(self, mod: int, enable: bool) -> None:
        """Switch all outputs of module ``mod`` on or off (``DCC_enable_outputs``).

        Enabling first clears the overload latch: after an overload the DCC
        hardware keeps the affected output (the detector HV) disabled until
        ``DCC_clear_overload`` is called, whatever ``DCC_enable_outputs`` says
        (manual: "it will enable again the outputs disabled by overload"). Seen
        on hardware as SYNC present but zero CFD counts with outputs "on".
        """
        with self.lock:
            _log.info("DCC_enable_outputs DCC%d %s", mod + 1, "ON" if enable else "OFF")
            if enable:
                # Re-send the whole parameter set to the hardware registers first
                # (DCC_set_parameters with send_to_hard = 1). On the microscope PC
                # DCC_enable_outputs after DCC_init alone left the detectors unpowered
                # (zero counts, cooler not at its current limit) while SPCM, with the
                # identical settings, powered them; SPCM's Enable re-sends the parameters.
                data = self.get_parameters(mod)
                check(dccdll.lib().DCC_set_parameters(mod, 1, C.byref(data)), "DCC_set_parameters")
            check(dccdll.lib().DCC_enable_outputs(mod, 1 if enable else 0), "DCC_enable_outputs")
            self._outputs_enabled[mod] = bool(enable)
            if enable:
                # per-connector gain/HV once more with the outputs live (the vendor example
                # sets the gain with DCC_set_parameter individually). Both detectors count on
                # the instrument with this sequence; which step is essential is not isolated.
                for par in (DCCParam.C1_GAIN_HV, DCCParam.C3_GAIN_HV):
                    try:
                        self.set_parameter(mod, par, self.get_parameter(mod, par), send_to_hardware=True)
                    except DCCDLLError:
                        pass
                # after enabling, so the clear acts on live outputs (the manual's wording:
                # "it will enable again the outputs disabled by overload")
                try:
                    self.clear_overload(mod)
                except DCCDLLError:
                    pass

    def describe_outputs(self, mod: int) -> str:
        """Human summary of what the module drives (from ``DCC_get_parameters``)."""
        d = self.get_parameters(mod)

        def supplies(p5: int, m5: int, p12: int) -> str:
            on = [n for n, v in (("+5V", p5), ("-5V", m5), ("+12V", p12)) if v]
            return "/".join(on) if on else "no supply"

        c1 = f"C1 {supplies(d.c1_p5V, d.c1_m5V, d.c1_p12V)}, gain/HV {d.c1_gain_HV:.1f}%"
        c3 = f"C3 {supplies(d.c3_p5V, d.c3_m5V, d.c3_p12V)}, gain/HV {d.c3_gain_HV:.1f}%"
        if d.c3_cooling:
            c3 += f", cooler {d.c3_coolVolt:.1f} V / {d.c3_coolCurr:.1f} A"
        return f"{c1}; {c3}"

    def outputs_enabled(self, mod: int) -> bool:
        """Last state requested through :meth:`enable_outputs` (the DLL has no getter)."""
        return self._outputs_enabled.get(mod, False)

    def overload_state(self, mod: int) -> int:
        """Overload bits of module ``mod`` (0 = none): bit 0 = connector 1, bit 1 = connector 3 (DCC manual)."""
        st = C.c_short()
        with self.lock:
            check(dccdll.lib().DCC_get_overload_state(mod, C.byref(st)), "DCC_get_overload_state")
        return st.value

    def current_limit_state(self, mod: int) -> int:
        """Cooler current-limit state of module ``mod`` (0 = not reached)."""
        st = C.c_short()
        with self.lock:
            check(dccdll.lib().DCC_get_curr_lmt_state(mod, C.byref(st)), "DCC_get_curr_lmt_state")
        return st.value

    def clear_overload(self, mod: int) -> None:
        with self.lock:
            check(dccdll.lib().DCC_clear_overload(mod), "DCC_clear_overload")
        _log.info("DCC_clear_overload DCC%d", mod + 1)

    # ------------------------------------------------------------------ #
    # parameters
    # ------------------------------------------------------------------ #
    def get_parameter(self, mod: int, par: DCCParam | int) -> float:
        val = C.c_float()
        with self.lock:
            check(dccdll.lib().DCC_get_parameter(mod, int(par), C.byref(val)), "DCC_get_parameter")
        return val.value

    def set_parameter(self, mod: int, par: DCCParam | int, value: float, send_to_hardware: bool = True) -> float:
        with self.lock:
            check(
                dccdll.lib().DCC_set_parameter(mod, int(par), 1 if send_to_hardware else 0, float(value)),
                "DCC_set_parameter",
            )
            applied = self.get_parameter(mod, par)
        _log.info("DCC_set_parameter DCC%d %s = %g -> %g%s", mod + 1, param_name(DCCParam, par), value, applied,
                  "" if send_to_hardware else " (not sent)")
        return applied

    def get_parameters(self, mod: int) -> dccdll.DCCdata:
        data = dccdll.DCCdata()
        with self.lock:
            check(dccdll.lib().DCC_get_parameters(mod, C.byref(data)), "DCC_get_parameters")
        return data


def _release_at_exit() -> None:
    inst = DCC._instance
    try:
        if inst is not None:
            inst.release()
        elif DCC._dll_initialized:
            dccdll.lib().DCC_close()
            DCC._dll_initialized = False
    except Exception:
        pass


atexit.register(_release_at_exit)
