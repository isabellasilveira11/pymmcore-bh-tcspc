"""napari-micromanager is docked at the top from the start, so it never moves itself while shown.

Left to itself the widget re-docks from inside its first show, napari swaps
the dock's title bar there, and Qt's ``showChildren`` walks into the freed
title bar (exit 0xC0000005 in about three starts out of four with fresh
settings). The crash itself cannot be a test
(it would take pytest down), so this checks that the trigger is gone.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from qtpy.QtCore import Qt
from qtpy.QtWidgets import QWidget

pytest.importorskip("napari_micromanager")


class _Console(QWidget):
    """What napari-micromanager needs from the napari console (napari's test stub has no ``push``)."""

    def push(self, variables: dict) -> None:
        self.pushed = variables

    def _update_theme(self, *_args) -> None:
        pass


def test_tests_never_touch_the_real_napari_settings():
    from napari.settings import get_settings

    assert Path(get_settings().config_path) == Path(os.environ["NAPARI_CONFIG"])
    assert "bh_tests_napari_" in str(get_settings().config_path)


def test_micromanager_dock_is_created_at_the_top(make_napari_viewer, qtbot, monkeypatch):
    from napari.settings import get_settings

    from pymmcore_bh_tcspc.widgets import add_micromanager_dock, micromanager_dock_name

    monkeypatch.setattr("napari._qt.qt_viewer.QtViewer._get_console", lambda self: _Console())
    viewer = make_napari_viewer(show=True)
    main = viewer.window._qt_window

    name = micromanager_dock_name()
    assert name == "Main Window (napari-micromanager)"
    positions = get_settings().application.plugin_widget_positions
    positions[name] = "right"  # the crashing case: no (or another) saved area, napari docks it right

    dock, widget = add_micromanager_dock(viewer)
    assert positions[name] == "top"
    assert main.dockWidgetArea(dock) == Qt.DockWidgetArea.TopDockWidgetArea
    title_bar = dock.title

    # the first show is where the widget would have moved itself; nothing moves and the title
    # bar napari gave the dock stays the same object
    qtbot.waitUntil(widget.isVisible, timeout=5000)
    qtbot.wait(200)
    assert main.dockWidgetArea(dock) == Qt.DockWidgetArea.TopDockWidgetArea
    assert dock.title is title_bar
