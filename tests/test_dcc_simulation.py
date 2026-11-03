"""Exercise dcc64.dll in DCC-100 simulation mode (no hardware needed)."""

from __future__ import annotations

import ctypes

import pytest

from pymmcore_bh_tcspc._dll import dcc as dccdll
from pymmcore_bh_tcspc._dll import find_dll
from pymmcore_bh_tcspc.dcc import DCC, DCCParam, SIMULATION_DCC_INI

requires_dcc_dll = pytest.mark.skipif(find_dll("dcc64") is None, reason="dcc64.dll not found on this machine")


def test_dcc_is_never_taken_over_by_force():
    """Forcing a card marked 'in use' (DCC_set_mode force_use=1) left the detectors unpowered and the
    cooled one dark until a power cycle (instrument, 2026-10-14): off by default, retries instead."""
    import inspect

    from pymmcore_bh_tcspc.dcc import DCC

    assert inspect.signature(DCC.open).parameters["recover_in_use"].default is False
    assert DCC.INIT_ATTEMPTS >= 3 and DCC.INIT_RETRY_S >= 1.0


def test_struct_sizes_match_header():
    assert ctypes.sizeof(dccdll.DCCdata) == 2 + 12 * 2 + 4 * 4  # 42 bytes
    assert ctypes.sizeof(dccdll.DCCModInfo) == 12 + 12
    assert ctypes.sizeof(dccdll.DCC_EEP_Data) == 24


@requires_dcc_dll
def test_open_simulation_enable_outputs():
    dcc = DCC(SIMULATION_DCC_INI)
    with dcc:
        assert dcc.is_open
        assert dcc.is_simulation
        mods = dcc.active_modules
        assert mods
        m0 = mods[0].index
        assert mods[0].module_type == dccdll.M_DCC100

        assert dcc.outputs_enabled(m0) is False
        dcc.enable_outputs(m0, True)
        assert dcc.outputs_enabled(m0) is True
        assert dcc.overload_state(m0) >= 0
        assert dcc.current_limit_state(m0) >= 0

        gain = dcc.get_parameter(m0, DCCParam.C1_GAIN_HV)
        assert 0 <= gain <= 100
        dcc.enable_outputs(m0, False)
    assert not dcc.is_open


@requires_dcc_dll
def test_reopen_after_close():
    """Connect / disconnect / connect must work (regression: DCC_init -5 on 2nd open).

    A logical close keeps the DLL initialized; open() re-enumerates and makes
    sure outputs are off again.
    """
    dcc = DCC(SIMULATION_DCC_INI)
    dcc.release()  # start from a clean DLL state whatever earlier tests did
    for _ in range(3):
        mods = dcc.open()
        assert mods
        assert DCC._dll_initialized
        assert dcc.outputs_enabled(mods[0].index) is False
        # re-sends the parameters (DCC_set_parameters), enables, clears the overload latch
        dcc.enable_outputs(mods[0].index, True)
        assert dcc.outputs_enabled(mods[0].index) is True
        assert "gain/HV" in dcc.describe_outputs(mods[0].index)
        dcc.close()
        assert not dcc.is_open
        assert DCC._dll_initialized  # DLL kept alive across logical close
    dcc.release()
    assert not DCC._dll_initialized
    # and a fresh init after a real release still works
    assert dcc.open()
    dcc.release()


@requires_dcc_dll
def test_release_unloads_the_dll_and_open_reloads_it():
    """Instrument, 2026-10-14: after our own DCC_close the card stayed in use for every later
    DCC_init in the same process; a new process got it at once. release() therefore unloads
    dcc64.dll (FreeLibrary) and the next open() loads a fresh copy, with fresh DLL state."""
    assert DCC.UNLOAD_DLL_ON_RELEASE
    dcc = DCC(SIMULATION_DCC_INI)
    dcc.release()
    assert dccdll._LIB is None  # unloaded
    loads = dccdll._LOADS
    for _ in range(3):
        mods = dcc.open()  # loads the DLL again, DCC_init on the fresh copy
        assert mods and dccdll._LIB is not None and dccdll._LOADS == loads + 1
        handle = int(dccdll._LIB._handle)
        dcc.enable_outputs(mods[0].index, True)
        assert dcc.outputs_enabled(mods[0].index)
        dcc.release()
        assert not dcc.is_open and not DCC._dll_initialized and dccdll._LIB is None
        assert dccdll.unload() is False  # already unloaded: a no-op
        loads += 1
        # a later load gets a new module handle or the same one: either way DCC_init works on it
        assert handle
    # the DLL can be used again by anything that needs it (error strings, another session)
    assert dccdll.error_string(-5)
    assert dcc.open()
    dcc.release()


@requires_dcc_dll
def test_release_without_unload_keeps_the_loaded_dll(monkeypatch):
    monkeypatch.setattr(DCC, "UNLOAD_DLL_ON_RELEASE", False)
    dcc = DCC(SIMULATION_DCC_INI)
    dcc.open()
    lib = dccdll.lib()
    dcc.release()
    assert dccdll._LIB is lib
    assert dcc.open()
    dcc.release()
