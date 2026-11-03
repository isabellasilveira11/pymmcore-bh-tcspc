"""Dock napari-micromanager so that it does not move itself while it is being shown.

napari-micromanager's main widget (``MicroManagerToolbar``) wants the *top*
dock area. An npe2 plugin cannot ask napari for an area, so the widget
installs an event filter on itself and, on its first ``Move`` event, removes
its own dock from the napari window and adds it again at the top
(``_initialize``). That first Move event is delivered from inside the dock's
``show``: Qt's ``show_helper`` sends the pending move / resize events of a
child while ``showChildren`` is still iterating a *copy* of the dock's child
list. The re-dock changes the dock area, and napari's
``QtViewerDockWidget._set_title_orientation`` then replaces the title bar
(``_update_title_bar``: ``setParent(None)``, ``deleteLater()`` and a
synchronous ``sendPostedEvents(DeferredDelete)``). The copied list still
holds the old title bar, so the next loop step calls
``QObject::isWidgetType`` on freed memory: exit code 0xC0000005 in about
three starts out of four, with napari + napari-micromanager alone
(2026-10-14).

napari creates a plugin dock in the area saved under
``settings.application.plugin_widget_positions``; napari-micromanager stores
"top" there as soon as it has moved itself, so only the *first* start with
fresh napari settings crashes (or the first start after something reset the
settings, which this project's test suite used to do). Writing "top" before
the dock is created makes napari put it at the top straight away, and the
widget's own re-dock never runs.
"""

from __future__ import annotations

__all__ = ["MICROMANAGER_PLUGIN", "add_micromanager_dock", "micromanager_dock_name", "pin_micromanager_dock_at_top"]

MICROMANAGER_PLUGIN = "napari-micromanager"
_TOP = "top"


def micromanager_dock_name() -> str:
    """The key napari files the napari-micromanager dock under ("Main Window (napari-micromanager)")."""
    from napari.plugins import menu_item_template
    from napari.plugins._npe2 import get_widget_contribution

    found = get_widget_contribution(MICROMANAGER_PLUGIN)
    widget_name = found[1] if found else "Main Window"
    return menu_item_template.format(MICROMANAGER_PLUGIN, widget_name)


def pin_micromanager_dock_at_top() -> str:
    """Record "top" as the napari-micromanager dock area in napari's settings; returns the dock name.

    Always "top", whatever was saved: the widget moves itself there on its
    first show in any case, and that move is what crashes.
    """
    from napari.settings import get_settings

    name = micromanager_dock_name()
    get_settings().application.plugin_widget_positions[name] = _TOP
    return name


def add_micromanager_dock(viewer):
    """``viewer.window.add_plugin_dock_widget("napari-micromanager")``, docked at the top from the start.

    Returns napari's ``(dock_widget, widget)`` pair. Use this instead of the
    plain call wherever napari-micromanager is docked by code
    (``scripts/launch_napari.py``, ``scripts/smoke_screenshot.py``).
    """
    pin_micromanager_dock_at_top()
    return viewer.window.add_plugin_dock_widget(MICROMANAGER_PLUGIN)
