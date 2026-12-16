"""Widget tests with a fake rates source (no DLL required)."""

from __future__ import annotations

from pathlib import Path

import pytest

from pymmcore_bh_tcspc.dcc import DCCModule
from pymmcore_bh_tcspc.spc import Rates, SPCModule
from pymmcore_bh_tcspc.widgets._rates import BHRatesWidget, _log_fraction, format_rate


class FakeSPC:
    def __init__(self, n_modules: int = 2):
        self.ini_file = Path("fake.ini")
        self.is_open = False
        self.is_simulation = True
        self.rate_count_time = 1.0
        self._mods = [
            SPCModule(index=i, module_type=150, init=0, in_use=1, bus_number=0, slot_number=i, serial_no=f"SN{i}")
            for i in range(n_modules)
        ]
        self.calls = 0

    @property
    def active_modules(self):
        return self._mods if self.is_open else []

    def open(self):
        self.is_open = True
        return self._mods

    def close(self):
        self.is_open = False

    def read_rates(self, mod: int):
        self.calls += 1
        if self.calls < 2 or self.calls in self.not_ready_calls:
            return None  # rates not ready
        return Rates(sync=6.68e7, cfd=4.59e4 * (mod + 1), tac=4.55e4, adc=2.33e4)

    not_ready_calls: set[int] = set()

    def sync_state(self, mod: int) -> int:
        return 1

    def clear_rates(self, mod: int) -> None:
        self.cleared = getattr(self, "cleared", 0) + 1

    def set_rate_count_time(self, seconds: float, mod: int = -1) -> float:
        self.rate_count_time = seconds
        return seconds


class FakeDCC:
    def __init__(self):
        self.ini_file = Path("fake_dcc.ini")
        self.is_open = False
        self.is_simulation = True
        self._mods = [DCCModule(index=0, module_type=100, init=0, in_use=1, bus_number=0, slot_number=3, serial_no="D1")]
        self.enabled: dict[int, bool] = {}
        self.overload = 0
        self.curr_lmt = 0
        self.closed = 0

    @property
    def active_modules(self):
        return self._mods if self.is_open else []

    def open(self):
        self.is_open = True
        self.enabled = {0: False}
        return self._mods

    def close(self, release: bool = False):
        self.closed += 1
        self.released = getattr(self, "released", 0) + int(release)
        self.enabled = {}
        self.is_open = False

    def enable_outputs(self, mod: int, enable: bool) -> None:
        self.enabled[mod] = enable

    def outputs_enabled(self, mod: int) -> bool:
        return self.enabled.get(mod, False)

    def overload_state(self, mod: int) -> int:
        return self.overload

    def current_limit_state(self, mod: int) -> int:
        return self.curr_lmt

    def clear_overload(self, mod: int) -> None:
        self.cleared_overload = getattr(self, "cleared_overload", 0) + 1
        self.overload = 0

    def describe_outputs(self, mod: int) -> str:
        return "C1 +5V/-5V/+12V, gain/HV 80.5%; C3 +5V/-5V/+12V, gain/HV 80.5%, cooler 1.0 V / 1.0 A"


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, "-"),
        (0.0, "0.00E0"),
        (123.0, "1.23E2"),
        (1234.0, "1.23E3"),
        (6.54e7, "6.54E7"),
        (9.999e4, "1.00E5"),
        (2.5e9, "2.50E9"),
    ],
)
def test_format_rate(value, expected):
    assert format_rate(value) == expected


def test_log_fraction():
    assert _log_fraction(None) == 0.0
    assert _log_fraction(0.0) == 0.0
    assert _log_fraction(10.0) == pytest.approx(0.0)
    assert _log_fraction(1e8) == pytest.approx(1.0)
    assert _log_fraction(10**4.5) == pytest.approx(0.5)
    assert _log_fraction(1e12) == 1.0


def test_widget_connect_poll_disconnect(qtbot):
    fake = FakeSPC(n_modules=2)
    w = BHRatesWidget(spc=fake, dcc=FakeDCC())
    qtbot.addWidget(w)
    w.show()

    assert w.panels == []
    w.connect_spc()
    assert fake.is_open
    panels = w.panels
    assert [p.module.label for p in panels] == ["M1", "M2"]
    # 250 ms polling -> integration window strictly shorter: 0.1 s
    assert fake.rate_count_time == pytest.approx(0.1)
    # the poll timer must be running (regression: it was once started behind a return)
    assert w._timer.isActive() and w._timer.interval() == 250
    assert "SPC settings" not in w._status.text() or "CFD low" in w._status.text()
    w._timer.stop()  # the rest of the test drives the poll by hand

    w._poll()  # first poll: not ready
    assert panels[0].value_texts() == ["-", "-", "-", "-"]
    w._poll()
    assert panels[0].value_texts() == ["6.68E7", "4.59E4", "4.55E4", "2.33E4"]
    assert panels[1].value_texts()[1] == "9.18E4"
    assert w.last_rates[1].cfd == pytest.approx(9.18e4)

    # SPC_clear_rates was called once per module before the first read
    assert fake.cleared == 2

    # a "not ready" answer must keep the previous values on screen for a while
    fake.not_ready_calls = {fake.calls + 1, fake.calls + 2}
    w._poll()
    assert panels[0].value_texts() == ["6.68E7", "4.59E4", "4.55E4", "2.33E4"]
    assert panels[1].value_texts()[1] == "9.18E4"

    # ... but not forever: once no fresh value arrived for longer than the
    # stale timeout, the panel blanks and the status line explains why
    fake.not_ready_calls = set(range(fake.calls + 1, fake.calls + 10))
    for k in w._last_ok:
        w._last_ok[k] -= w._stale_after() + 1.0
    w._poll()
    assert panels[0].value_texts() == ["-", "-", "-", "-"]
    assert panels[1].value_texts() == ["-", "-", "-", "-"]
    assert "not ready" in w._status.text()

    # readings are back: the values return AND the "not ready" message goes (it stayed on
    # screen after a scripted run on 2026-10-16)
    fake.not_ready_calls = set()
    w._poll()
    assert panels[0].value_texts()[0] == "6.68E7"
    assert "not ready" not in w._status.text() and "Active modules" in w._status.text()

    # another reader (an acquisition recording the rates for its .sdt) took the DLL's window:
    # the panel shows the values from the session cache instead of going stale
    import time as _time

    fake.not_ready_calls = set(range(fake.calls + 1, fake.calls + 10))
    for k in w._last_ok:
        w._last_ok[k] -= w._stale_after() + 1.0
    fake.last_rates = {0: (_time.monotonic(), Rates(sync=1.0e7, cfd=1.0e3, tac=1.0e3, adc=1.0e3)),
                       1: (_time.monotonic(), Rates(sync=1.0e7, cfd=2.0e3, tac=1.0e3, adc=1.0e3))}
    w._poll()
    assert panels[0].value_texts() == ["1.00E7", "1.00E3", "1.00E3", "1.00E3"]
    assert panels[1].value_texts()[1] == "2.00E3"
    assert "not ready" not in w._status.text()
    del fake.last_rates
    fake.not_ready_calls = set()
    w._poll()

    def boom(mod):
        raise RuntimeError("SPC_read_rates failed (-28): SPC is not yet initialized")

    fake.read_rates = boom
    w._poll()
    assert panels[0].value_texts() == ["-", "-", "-", "-"]
    assert "not yet initialized" in w._status.text()
    fake.read_rates = FakeSPC.read_rates.__get__(fake)

    # panels paint without error
    panels[0].repaint()

    # the Disconnect button asks first; "No" leaves everything connected
    w.ask_disconnect = lambda: False
    w._connect_btn.click()
    assert fake.is_open and w._connect_btn.isChecked() and w._connect_btn.text() == "Disconnect"
    assert len(w.panels) == 2
    w.ask_disconnect = lambda: True
    w._connect_btn.click()
    assert not fake.is_open
    assert w.panels == []
    assert not w._connect_btn.isChecked() and w._connect_btn.text() == "Connect"


def test_dcc_outputs_button(qtbot):
    spc = FakeSPC(n_modules=1)
    dcc = FakeDCC()
    w = BHRatesWidget(spc=spc, dcc=dcc)
    qtbot.addWidget(w)

    # not connected: button disabled
    assert not w._outputs_btn.isEnabled()

    w.connect_spc()
    assert dcc.is_open
    assert w._outputs_btn.isEnabled()
    assert not w._outputs_btn.isChecked()
    assert dcc.outputs_enabled(0) is False  # outputs OFF after connect
    assert "outputs OFF" in w._status.text()

    # click -> outputs on; the status shows what the DCC drives
    w._outputs_btn.click()
    assert dcc.outputs_enabled(0) is True
    assert w._outputs_btn.text() == "Outputs ON"
    assert "gain/HV 80.5%" in w._status.text() and "latch cleared" in w._status.text()
    assert w._clear_ovl_btn.isEnabled()
    w._clear_ovl_btn.click()
    assert dcc.cleared_overload >= 1 and "latch cleared" in w._status.text()
    w._poll()
    assert w._overload_lbl.text() == "overload: NO"
    assert w._curr_lmt_lbl.text() == "cooler limit: NO"

    # click again -> off
    w._outputs_btn.click()
    assert dcc.outputs_enabled(0) is False
    assert w._outputs_btn.text() == "Enable outputs"

    # overload while enabled: reported, but the outputs are NOT switched off (the DCC hardware
    # disables the affected HV itself; cutting everything also killed the cooling)
    w._outputs_btn.click()
    assert dcc.outputs_enabled(0) is True
    dcc.overload = 0b001
    w._poll()
    assert dcc.outputs_enabled(0) is True
    assert w._outputs_btn.isChecked()
    assert "OVERLOAD (connector 1)" in w._overload_lbl.text()  # DCC manual: bit 0 = connector 1, bit 1 = connector 3
    assert "OVERLOAD on connector 1" in w._status.text() and "Clear overload" in w._status.text()
    # the cooler current limit is normal operation on this system: indicator only
    dcc.overload = 0
    dcc.curr_lmt = 1
    w._poll()
    assert dcc.outputs_enabled(0) is True and "current limit" in w._curr_lmt_lbl.text()
    dcc.curr_lmt = 0

    # disconnect closes the DCC (which switches outputs off) and disables the button
    w.disconnect_spc()
    assert dcc.closed == 1
    assert not dcc.is_open
    assert not w._outputs_btn.isEnabled()


def test_close_panel_disconnects_everything(qtbot):
    spc = FakeSPC(n_modules=1)
    dcc = FakeDCC()
    w = BHRatesWidget(spc=spc, dcc=dcc)
    qtbot.addWidget(w)
    w.connect_spc()
    w._outputs_btn.click()
    assert spc.is_open and dcc.outputs_enabled(0)
    w.close()
    assert not spc.is_open
    assert dcc.closed == 1 and not dcc.is_open
    assert not w._timer.isActive()


def test_dcc_failure_is_non_fatal(qtbot):
    spc = FakeSPC(n_modules=1)
    dcc = FakeDCC()

    def fail():
        raise RuntimeError("DCC_init failed (-5): no active modules")

    dcc.open = fail
    w = BHRatesWidget(spc=spc, dcc=dcc)
    qtbot.addWidget(w)
    w.connect_spc()
    assert spc.is_open
    assert w.panels
    assert not w._outputs_btn.isEnabled()
    assert "DCC not connected" in w._status.text()

def test_status_shows_how_the_modules_differ(qtbot):
    """SPCM keeps a parameter set per module; the status line must show what each module really has."""
    from types import SimpleNamespace

    def params(tac_offset):
        return SimpleNamespace(
            cfd_limit_low=-31.37, cfd_zc_level=-9.83, sync_threshold=-70.59, sync_zc_level=-9.83, sync_freq_div=1,
            tac_range=59.95, tac_gain=5, tac_offset=tac_offset, tac_limit_low=3.53, tac_limit_high=96.47,
            dither_range=128,
        )

    fake = FakeSPC(n_modules=2)
    fake.get_parameters = lambda mod: params(5.882 if mod == 0 else 5.098)  # read back from the modules
    fake.override_warnings = []
    w = BHRatesWidget(spc=fake, dcc=FakeDCC())
    qtbot.addWidget(w)
    w.connect_spc()
    w._timer.stop()
    text = w._status.text()
    assert "SPC settings (M1)" in text and "offset 5.88%" in text
    assert "M2: TAC offset 5.10%." in text
    assert "NOT APPLIED" not in text

    # a per-module file that could not be applied is never silent
    fake.override_warnings = ["spcm_modules.ini [3F0000] matches no active module (M1 3F0193, M2 3F0707)"]
    fake.get_parameters = lambda mod: params(5.882)
    text = w._describe_spc_settings()
    assert "M2: same." in text and "PER-MODULE SETTINGS NOT APPLIED" in text and "3F0000" in text


def test_qc104_rate_bars_are_named_after_its_inputs():
    from types import SimpleNamespace

    from pymmcore_bh_tcspc.widgets._rates import _tdc_settings_text, channel_labels

    assert channel_labels(SPCModule(0, 150, 0, 1, 0, 0)) == ("SYNC", "CFD", "TAC", "ADC")
    assert channel_labels(SPCModule(0, 104, 0, 1, 0, 0)) == ("SYNC4", "CH1", "CH2", "CH3")
    d = SimpleNamespace(cfd_limit_low=-30.0, cfd_limit_high=-40.0, cfd_zc_level=-50.0, sync_threshold=-20.0,
                        tac_limit_high=1.0, sync_holdoff=2.0, cfd_holdoff=3.0, sync_zc_level=4.0,
                        tac_range=16.385, tdc_control=0x700F0)
    text = _tdc_settings_text("M1", d)
    assert "CH1 thr -30.0 mV zc 1.0 mV" in text and "CH4 thr -20.0 mV zc 4.0 mV" in text
    assert "inputs on: IN1, IN2, IN3, IN4" in text
    assert "none (TDC_CONTROL 0)" in _tdc_settings_text("M1", SimpleNamespace(**{**vars(d), "tdc_control": 0}))
