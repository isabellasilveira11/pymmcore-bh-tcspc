"""pytest configuration (pytest-qt provides the ``qtbot`` fixture)."""

from __future__ import annotations

import os
import sys
import tempfile

import pytest

# napari's make_napari_viewer fixture resets napari's *real* settings object and closing the viewer
# writes it back: a run of tests/test_image_layers.py wiped the user's plugin_widget_positions, and
# the next napari start died in napari-micromanager's self re-dock (2026-10-14). napari reads NAPARI_CONFIG when napari.settings is imported, so point it at a
# throw-away file here, before any test module imports napari.
_NAPARI_TEST_SETTINGS = os.path.join(tempfile.mkdtemp(prefix="bh_tests_napari_"), "settings.yaml")
os.environ["NAPARI_CONFIG"] = _NAPARI_TEST_SETTINGS
for _mod in ("napari.settings", "napari.settings._napari_settings"):
    if _mod in sys.modules:  # imported before this file (by a pytest plugin): fix the path it read
        sys.modules[_mod]._CFG_PATH = _NAPARI_TEST_SETTINGS


@pytest.fixture(autouse=True)
def _isolated_panel_settings(tmp_path, monkeypatch):
    """Never let tests read or write the user's real panel_settings.json."""
    monkeypatch.setenv("PYMMCORE_BH_SETTINGS_FILE", str(tmp_path / "panel_settings.json"))
    monkeypatch.setenv("PYMMCORE_BH_NO_SAVE_PROMPT", "1")
    # the session log is opened once per process: the first test's tmp dir gets it
    monkeypatch.setenv("PYMMCORE_BH_LOG_FILE", str(tmp_path / "session.log"))


@pytest.fixture(autouse=True)
def _collect_garbage_between_tests():
    """Free the previous tests' closed panels now, not at a random moment inside a later test.

    Closed panels stay behind as cyclic garbage (Qt wrappers, pyqtgraph
    items). When Python's collector happened to run while a later test was
    repainting its plots, the process died: "wrapped C/C++ object of type
    AxisItem has been deleted" in ``AxisItem.paint``, then an access
    violation (every full run on 2026-10-03 once the control-panel tests had
    grown; any one of three earlier tests removed, or this fixture added,
    and it passes). Which object the collection takes down was not
    identified.
    """
    import gc

    gc.collect()
    yield
    gc.collect()
