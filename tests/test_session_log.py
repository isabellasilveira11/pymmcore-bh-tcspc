"""The session log: DLL commands and panel actions end up in one file with timestamps."""

from __future__ import annotations

import logging

from pymmcore_bh_tcspc import _log


def test_log_file_location(monkeypatch, tmp_path):
    monkeypatch.delenv("PYMMCORE_BH_LOG_FILE", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert _log.log_file() == tmp_path / "pymmcore_bh_tcspc" / "session.log"
    monkeypatch.setenv("PYMMCORE_BH_LOG_FILE", str(tmp_path / "x.log"))
    assert _log.log_file() == tmp_path / "x.log"


def test_attach_other_logger(monkeypatch, tmp_path):
    """A launcher's own logger writes into the same session file (one chronological log)."""
    monkeypatch.setenv("PYMMCORE_BH_LOG_FILE", str(tmp_path / "session.log"))
    monkeypatch.setattr(_log, "_handler", None)
    monkeypatch.setattr(_log, "_tried", False)
    other = logging.getLogger("test_hummingbird_attach")
    try:
        path = _log.attach(other)
        assert path == tmp_path / "session.log"
        assert _log.attach(other) == path and other.handlers.count(_log._handler) == 1  # idempotent
        other.info("click 'Home' in Rotation Stages")
        _log.log.getChild("spc").info("SPC_start_measurement M1 -> 0")
        text = path.read_text(encoding="utf-8")
        assert "=== session start" in text
        assert "test_hummingbird_attach: click 'Home' in Rotation Stages" in text
        assert text.index("click 'Home'") < text.index("SPC_start_measurement")
    finally:
        if _log._handler is not None:
            other.removeHandler(_log._handler)
            _log.log.removeHandler(_log._handler)
            _log._handler.close()


def test_dll_commands_and_panel_actions_are_logged(qtbot, caplog):
    """Every command to the (fake) sessions and every status line of a panel is one log line."""
    from pymmcore_bh_tcspc.widgets._rates import BHRatesWidget
    from test_rates_widget import FakeDCC, FakeSPC

    caplog.set_level(logging.INFO, logger="pymmcore_bh_tcspc")
    w = BHRatesWidget(spc=FakeSPC(n_modules=1), dcc=FakeDCC())
    qtbot.addWidget(w)
    w.connect_spc()
    w._timer.stop()
    w._outputs_btn.click()
    w.ask_disconnect = lambda: True
    w._connect_btn.click()
    text = caplog.text
    assert "panel created: BHRatesWidget" in text
    assert "rates: " in text and "mode" in text  # the connect status line
    assert "DCC outputs ENABLED" in text
    assert "rates: Disconnect pressed, asking" in text


def test_simulated_sessions_log_their_dll_calls(caplog):
    import pytest

    from pymmcore_bh_tcspc._dll import find_dll
    from pymmcore_bh_tcspc.spc import SIMULATION_INI, SPC, SPCParam

    if find_dll("spcm64") is None:
        pytest.skip("spcm64.dll not found")
    caplog.set_level(logging.INFO, logger="pymmcore_bh_tcspc")
    with SPC(SIMULATION_INI) as spc:
        m = spc.active_modules[0].index
        spc.set_parameter(m, SPCParam.TAC_OFFSET, 5.1)
        spc.start_measurement(m)
        spc.stop_measurement(m)
    text = caplog.text
    assert "SPC_init" in text and "open: Detected" in text
    assert "SPC_set_parameter M1 TAC_OFFSET = 5.1 ->" in text
    assert "SPC_start_measurement M1 -> " in text and "SPC_stop_measurement M1 -> " in text
    assert "SPC_stop_measurement M1 (before close)" in text and "SPC_close" in text
