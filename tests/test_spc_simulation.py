"""Exercise the real spcm64.dll in SPC-150 simulation mode (no hardware needed)."""

from __future__ import annotations

import ctypes
import time

import pytest

from pymmcore_bh_tcspc import SPC, SPCParam
from pymmcore_bh_tcspc._dll import find_dll, spcm
from pymmcore_bh_tcspc.spc import SIMULATION_INI

requires_spcm_dll = pytest.mark.skipif(
    find_dll("spcm64") is None, reason="spcm64.dll not found on this machine"
)


def test_struct_sizes_match_header():
    # Sizes computed by hand from Spcm_def.h (pack 1).
    assert ctypes.sizeof(spcm.rate_values) == 16
    assert ctypes.sizeof(spcm.SPCModInfo) == 12
    assert ctypes.sizeof(spcm.SPCMemConfig) == 20
    assert ctypes.sizeof(spcm.SPC_Adjust_Para) == 4 * 2 + 9 * 4 + 2
    assert ctypes.sizeof(spcm.SPC_EEP_Data) == 48 + ctypes.sizeof(spcm.SPC_Adjust_Para)
    assert ctypes.sizeof(spcm.PhotInfo64) == 14
    assert ctypes.sizeof(spcm.SPCdata) == 256  # SPCM DLL 5.3 header: "keep always total size = 256 B"


@requires_spcm_dll
def test_open_simulation_and_read_rates():
    spc = SPC(SIMULATION_INI)
    with spc:
        assert spc.is_open
        assert spc.is_simulation
        mods = spc.active_modules
        assert mods, "simulation should expose at least one SPC module"
        assert all(m.module_type == spcm.M_SPC150 for m in mods)

        m0 = mods[0].index
        applied = spc.set_parameter(m0, SPCParam.RATE_COUNT_TIME, 0.1)
        assert applied == pytest.approx(0.1)

        rates = None
        deadline = time.monotonic() + 3.0
        while rates is None and time.monotonic() < deadline:
            rates = spc.read_rates(m0)
            time.sleep(0.05)
        assert rates is not None, "rates never became ready"
        assert rates.sync >= 0 and rates.cfd >= 0 and rates.tac >= 0 and rates.adc >= 0
        assert spc.sync_state(m0) in (0, 1, 2)
    assert not spc.is_open


@requires_spcm_dll
def test_select_modules_restricts_active_set():
    with SPC(SIMULATION_INI) as spc:
        all_mods = spc.active_modules
        assert len(all_mods) >= 2
        kept = spc.select_modules([all_mods[0].index, all_mods[1].index])
        assert [m.index for m in kept] == [all_mods[0].index, all_mods[1].index]
        assert len(spc.active_modules) == 2
        # rates still readable on the kept modules
        for _ in range(40):
            if spc.read_rates(kept[1].index) is not None:
                break
            time.sleep(0.05)
        else:
            pytest.fail("rates not ready on selected module")


def test_module_overrides_file_is_parsed(tmp_path):
    from pymmcore_bh_tcspc.spc import module_overrides_file, read_module_overrides

    ini = tmp_path / "spcm.ini"
    path = module_overrides_file(ini)
    assert path == tmp_path / "spcm_modules.ini"
    assert read_module_overrides(path) == {}  # no file: nothing to apply
    path.write_text("; comment\n[3F0707]   ; M2\ntac_offset = 5.10   ; as SPCM\nCFD_ZC_Level = -9.83\n[M1]\n")
    assert read_module_overrides(path) == {"3F0707": {"tac_offset": 5.10, "cfd_zc_level": -9.83}, "M1": {}}
    path.write_text("[M2]\ntac_offset = five\n")
    with pytest.raises(ValueError, match="tac_offset"):
        read_module_overrides(path)


def test_the_shipped_overrides_give_m2_the_tac_offset_spcm_uses():
    """SPCM's own file of this instrument (2026-10-02): M1 5.88 %, M2 (serial 3F0707) 5.10 %."""
    from pymmcore_bh_tcspc.spc import DEFAULT_INI, module_overrides_file, read_module_overrides

    assert read_module_overrides(module_overrides_file(DEFAULT_INI)) == {"3F0707": {"tac_offset": 5.10}}
    # the simulation ini has no such file, so simulated modules stay identical
    assert not module_overrides_file(SIMULATION_INI).exists()


@requires_spcm_dll
def test_per_module_overrides_are_applied_on_open(tmp_path):
    """One ini for all cards, differences per module on top (the DLL has no per-module ini section)."""
    import shutil

    ini = tmp_path / "spcm_sim150.ini"
    shutil.copy(SIMULATION_INI, ini)
    (tmp_path / "spcm_sim150_modules.ini").write_text(
        "[M2]\ntac_offset = 5.10\nno_such_parameter = 1\n[NOSERIAL]\ntac_gain = 3\n"
    )
    with SPC(ini) as spc:
        m1, m2 = spc.active_modules[0].index, spc.active_modules[1].index
        base = spc.get_parameter(m1, SPCParam.TAC_OFFSET)
        other = spc.get_parameter(m2, SPCParam.TAC_OFFSET)
        # the TAC offset is an 8-bit setting: 5.10 % becomes 13/255 = 5.098 %, the value in SPCM's file
        assert other == pytest.approx(5.098, abs=0.01) and base != pytest.approx(other, abs=0.01)
        assert spc.module_overrides == {m2: {"tac_offset": pytest.approx(5.098, abs=0.01)}}
        assert spc.get_parameter(m2, SPCParam.TAC_GAIN) == spc.get_parameter(m1, SPCParam.TAC_GAIN)
        # nothing is dropped silently
        assert len(spc.override_warnings) == 2
        assert any("unknown parameter 'no_such_parameter'" in w for w in spc.override_warnings)
        assert any("[NOSERIAL] matches no active module" in w for w in spc.override_warnings)
        # a re-init applies them again
        spc.close()
        spc.open()
        assert spc.get_parameter(m2, SPCParam.TAC_OFFSET) == pytest.approx(5.098, abs=0.01)
    # without the file the modules are identical
    with SPC(SIMULATION_INI) as spc:
        m1, m2 = spc.active_modules[0].index, spc.active_modules[1].index
        assert spc.get_parameter(m1, SPCParam.TAC_OFFSET) == spc.get_parameter(m2, SPCParam.TAC_OFFSET)
        assert spc.module_overrides == {} and spc.override_warnings == []


@requires_spcm_dll
def test_close_disarms_a_running_measurement_first():
    """SPC_close under a running measurement left a module dead on the instrument (10-13)."""
    spc = SPC(SIMULATION_INI)
    spc.open()
    m = spc.active_modules[0].index
    spc.set_parameter(m, SPCParam.MODE, spcm.MODE_FIFO_32M)
    spc.set_parameter(m, SPCParam.STOP_ON_TIME, 0)
    spc.start_measurement(m)
    assert spc.test_state(m) & spcm.SPC_ARMED
    spc.close()  # stops the measurement itself, no error
    assert not spc.is_open
    with spc:
        assert not (spc.test_state(m) & spcm.SPC_ARMED)


@requires_spcm_dll
def test_atexit_hook_closes_shared_instance():
    from pymmcore_bh_tcspc import spc as spc_mod

    inst = SPC.instance(SIMULATION_INI)
    inst.open()
    assert inst.is_open
    spc_mod._close_at_exit()
    assert not inst.is_open
    spc_mod._close_at_exit()  # idempotent when already closed


@requires_spcm_dll
def test_error_string_roundtrip():
    txt = spcm.error_string(-spcm.SPCError.RATES_NOT_RDY)
    assert "rate" in txt.lower()


@requires_spcm_dll
def test_qc104_simulation_point_fifo(tmp_path):
    """SPC-QC-104 simulation: inputs switched on, femtosecond macro-time clock, QC-104 .sdt header."""
    from pymmcore_bh_tcspc.gvd import GVD, SIMULATION_GVD_INI
    from pymmcore_bh_tcspc.point_fifo import PointAcquisition, PointConfig
    from pymmcore_bh_tcspc.sdt import read_sdt
    from pymmcore_bh_tcspc.spc import SIMULATION_INI_QC104

    spc, gvd = SPC(SIMULATION_INI_QC104), GVD(SIMULATION_GVD_INI)
    with spc, gvd:
        mods = spc.active_modules
        assert mods and all(m.is_tdc and m.type_name == "SPC-QC-104" for m in mods)
        spc.select_modules([0])
        assert int(spc.get_parameter(0, SPCParam.TDC_CONTROL)) == 0  # vendor ini: every input off
        gvd.park_beam(gvd.active_modules[0].index, 0.0, 0.0)
        acq = PointAcquisition(spc, gvd)
        acq.configure(PointConfig(exposure_s=0.5, hist_bins=4096))
        ctrl = int(spc.get_parameter(0, SPCParam.TDC_CONTROL))
        assert ctrl & spcm.TDC_IN_ENABLE == spcm.TDC_IN_ENABLE and ctrl & spcm.TDC_FIFO_ROUTING == spcm.TDC_FIFO_ROUTING
        res = acq.acquire()
        fv = spc.fifo_init_vars(0)
        assert fv.fifo_type == spcm.FIFO_TDC and fv.mt_in_fs
        assert res.photons[0] > 0
        assert 0 in res.rates  # read after the counters settled, even for a short exposure
        assert res.mt_resol[0] == fv.mt_clock and res.tick_s[0] == pytest.approx(fv.mt_clock * 1e-15)
        assert 1e-9 < res.tick_s[0] < 1e-8  # ~2.05 ns, not the 0.1 ns-unit misreading (20 us)
        s = read_sdt(acq.save_sdt_all(tmp_path / "qc.sdt", res))
    assert (int(s.header["revision"]) >> 4) & 0xFF == 0x8B
    assert int(s.meas_infos[0]["FCSInfo"]["mt_resol"]) == fv.mt_clock
