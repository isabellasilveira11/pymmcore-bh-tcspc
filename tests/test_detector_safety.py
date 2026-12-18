"""Detector protection: safe default ini, gain cap, gain ramp and the guard (DCC simulation)."""

from __future__ import annotations

import configparser
import threading
import time

import pytest

from pymmcore_bh_tcspc._dll import find_dll
from pymmcore_bh_tcspc.dcc import (
    DCC,
    DEFAULT_DCC_INI,
    GAIN_PARAMS,
    LEGACY_DCC_INI,
    SIMULATION_DCC_INI,
    DCCParam,
    GainLimitError,
)
from pymmcore_bh_tcspc.detector_guard import DetectorGuard

requires_dcc_dll = pytest.mark.skipif(find_dll("dcc64") is None, reason="dcc64.dll not found on this machine")


def _ini(path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(inline_comment_prefixes=(";",))
    cp.read(path)
    return cp


def test_default_ini_is_safe():
    # DCC_init returns -2 "not valid configuration file" unless the first line is exactly this
    assert DEFAULT_DCC_INI.read_text().splitlines()[0] == ";      DCC100 initialisation file"
    assert DEFAULT_DCC_INI.name == "dcc100_hpm.ini" and DEFAULT_DCC_INI != LEGACY_DCC_INI
    m = _ini(DEFAULT_DCC_INI)["dcc_module1"]
    assert float(m["c1_gain_HV"]) == 0 and float(m["c3_gain_HV"]) == 0
    assert int(m["c3_cooling"]) == 0
    assert int(m["c3_p12V"]) == 0 and int(m["c3_p5V"]) == 0 and int(m["c3_m5V"]) == 0
    assert int(_ini(DEFAULT_DCC_INI)["dcc_base"]["simulation"]) == 0


def test_gain_limit_is_sane():
    assert 0 < DCC.GAIN_LIMIT_PCT <= 80.0
    assert DCC.GAIN_RAMP_STEP_PCT <= 5.0 and DCC.GAIN_RAMP_DWELL_S >= 0.1


@pytest.fixture
def sim_dcc(monkeypatch):
    monkeypatch.setattr(DCC, "GAIN_RAMP_DWELL_S", 0.0)
    dcc = DCC(SIMULATION_DCC_INI)  # the sim ini asks for 80.5 % on C1 and C3
    dcc.open()
    try:
        yield dcc, dcc.active_modules[0].index
    finally:
        dcc.release()


@requires_dcc_dll
def test_open_zeroes_gain_whatever_the_ini(sim_dcc):
    dcc, m = sim_dcc
    for par in GAIN_PARAMS.values():
        assert dcc.get_parameter(m, par) == 0.0
    assert dcc.outputs_enabled(m) is False


@requires_dcc_dll
def test_gain_writes_are_capped(sim_dcc):
    dcc, m = sim_dcc
    with pytest.raises(GainLimitError):
        dcc.set_parameter(m, DCCParam.C1_GAIN_HV, DCC.GAIN_LIMIT_PCT + 1)
    with pytest.raises(GainLimitError):
        dcc.ramp_gain(m, DCC.GAIN_LIMIT_PCT + 0.5)
    assert dcc.get_parameter(m, DCCParam.C1_GAIN_HV) == 0.0
    # other parameters are not affected by the cap
    dcc.set_parameter(m, DCCParam.C3_COOLVOLT, 0.0)


@requires_dcc_dll
def test_ramp_goes_up_in_steps_and_down_at_once(sim_dcc, monkeypatch):
    dcc, m = sim_dcc
    seen = []
    orig = DCC.set_parameter

    def spy(self, mod, par, value, send_to_hardware=True):
        if par == DCCParam.C1_GAIN_HV:
            seen.append(float(value))
        return orig(self, mod, par, value, send_to_hardware)

    monkeypatch.setattr(DCC, "set_parameter", spy)
    reached = dcc.ramp_gain(m, 9.0)
    assert reached == pytest.approx(9.0, abs=0.1)
    steps = [b - a for a, b in zip([0.0] + seen, seen)]
    assert max(steps) <= DCC.GAIN_RAMP_STEP_PCT + 1e-6 and len(seen) == 5
    seen.clear()
    assert dcc.ramp_gain(m, 0.0) == 0.0
    assert seen == [0.0]


@requires_dcc_dll
def test_ramp_overload_switches_everything_off(sim_dcc, monkeypatch):
    dcc, m = sim_dcc
    dcc.enable_outputs(m, True)
    calls = {"n": 0}

    def ovl(mod):
        calls["n"] += 1
        return 1 if calls["n"] >= 3 else 0

    monkeypatch.setattr(dcc, "overload_state", ovl)
    dcc._stop_guard()  # this test is about the ramp's own check
    reached = dcc.ramp_gain(m, 20.0)
    assert reached == 0.0
    assert dcc.outputs_enabled(m) is False
    assert dcc.last_trip is not None and "overload" in dcc.last_trip[1]


@requires_dcc_dll
def test_guard_runs_only_while_outputs_are_on(sim_dcc):
    dcc, m = sim_dcc
    assert dcc.guard is None or not dcc.guard.running
    dcc.enable_outputs(m, True)
    assert dcc.guard is not None and dcc.guard.running
    dcc.enable_outputs(m, False)
    assert not dcc.guard.running


@requires_dcc_dll
def test_guard_trips_on_rate(sim_dcc):
    dcc, m = sim_dcc
    dcc.enable_outputs(m, True)
    dcc._stop_guard()
    dcc.set_parameter(m, DCCParam.C1_GAIN_HV, 10.0)
    rate = {"v": 1e3}
    guard = DetectorGuard(dcc, max_rate=1e6, period_s=0.02, rate_source=lambda: rate["v"])
    dcc._guard = guard
    guard.start()
    time.sleep(0.1)
    assert dcc.outputs_enabled(m) and dcc.last_trip is None
    rate["v"] = 2e6
    t0 = time.monotonic()
    while guard.running and time.monotonic() - t0 < 2:
        time.sleep(0.02)
    assert not guard.running
    assert dcc.outputs_enabled(m) is False
    assert dcc.get_parameter(m, DCCParam.C1_GAIN_HV) == 0.0
    assert "rate" in dcc.last_trip[1]


@requires_dcc_dll
def test_guard_trips_on_overload(sim_dcc, monkeypatch):
    dcc, m = sim_dcc
    dcc.enable_outputs(m, True)
    dcc._stop_guard()
    flag = threading.Event()
    monkeypatch.setattr(dcc, "overload_state", lambda mod: 1 if flag.is_set() else 0)
    guard = DetectorGuard(dcc, max_rate=1e9, period_s=0.02, rate_source=lambda: None)
    dcc._guard = guard
    guard.start()
    flag.set()
    t0 = time.monotonic()
    while guard.running and time.monotonic() - t0 < 2:
        time.sleep(0.02)
    assert dcc.outputs_enabled(m) is False
    assert "overload" in dcc.last_trip[1] and "connector 1" in dcc.last_trip[1]


@requires_dcc_dll
def test_close_zeroes_gain_and_stops_guard(monkeypatch):
    monkeypatch.setattr(DCC, "GAIN_RAMP_DWELL_S", 0.0)
    dcc = DCC(SIMULATION_DCC_INI)
    dcc.open()
    m = dcc.active_modules[0].index
    dcc.enable_outputs(m, True)
    dcc.ramp_gain(m, 6.0)
    guard = dcc.guard
    dcc.close()
    assert not guard.running
    dcc.open()
    try:
        assert dcc.get_parameter(m, DCCParam.C1_GAIN_HV) == 0.0
    finally:
        dcc.release()


@requires_dcc_dll
def test_guard_sees_rates_of_a_directly_made_spc_session():
    """Bench scripts make SPC(...) themselves, not SPC.instance(): the guard must still see
    their rates (hardware test 2026-12-18 missed a rate trip because of this)."""
    from pymmcore_bh_tcspc._dll import find_dll as _find
    from pymmcore_bh_tcspc.spc import SIMULATION_INI_QC104, SPC, Rates

    if _find("spcm64") is None:
        pytest.skip("spcm64.dll not found")
    spc = SPC(SIMULATION_INI_QC104)
    assert SPC._instance is not spc
    spc.open()
    try:
        assert spc in SPC.open_sessions()
        for i, mod in enumerate(spc.active_modules):  # fresh values: the guard must not read the card
            spc.last_rates[mod.index] = (time.monotonic(), Rates(8e7, 1234.0 if i == 0 else 10.0, 0.0, 0.0))
        guard = DetectorGuard(dcc=None, max_rate=1e6)
        assert guard.detector_rate() == 1234.0
    finally:
        spc.close()
    assert spc not in SPC.open_sessions()


@requires_dcc_dll
def test_trip_hooks_run_after_the_detector_is_off(sim_dcc):
    from pymmcore_bh_tcspc.dcc import add_trip_hook, remove_trip_hook

    dcc, m = sim_dcc
    dcc.enable_outputs(m, True)
    dcc.set_parameter(m, DCCParam.C1_GAIN_HV, 10.0)
    seen = []

    def bad(reason):
        raise RuntimeError("hook failure must not stop the others")

    def good(reason):  # state at the time the hook runs
        seen.append((reason, dcc.outputs_enabled(m), dcc.get_parameter(m, DCCParam.C1_GAIN_HV)))

    add_trip_hook(bad)
    add_trip_hook(good)
    add_trip_hook(good)  # no duplicates
    try:
        dcc.emergency_off("test trip")
    finally:
        remove_trip_hook(bad)
        remove_trip_hook(good)
    assert seen == [("test trip", False, 0.0)]
