"""Persisted panel settings.

Every BH panel implements ``SETTINGS_KEY``, ``settings_state() -> dict`` and
``apply_settings_state(dict)``. Panels register themselves here when created;
when the napari main window closes, :func:`prompt_and_save` asks once whether
to keep the current values and writes them to :func:`settings_file`. On
creation each panel restores its section.

The file lives at ``%APPDATA%\\pymmcore_bh_tcspc\\panel_settings.json``
(override with the ``PYMMCORE_BH_SETTINGS_FILE`` environment variable).
"""

from __future__ import annotations

import json
import os
import weakref
from pathlib import Path
from typing import Callable

from qtpy.QtCore import QEvent, QObject
from qtpy.QtWidgets import QMessageBox, QWidget

from .._log import install_file_log, log

panel_log = log.getChild("panel")  # what the user did in the panels (connect, acquire, ...)

__all__ = [
    "install_close_hook",
    "load_settings",
    "prompt_and_save",
    "register",
    "save_settings",
    "settings_file",
    "shutdown_panels",
    "shutting_down",
]

_REGISTRY: "weakref.WeakSet[QWidget]" = weakref.WeakSet()
_SHUTTING_DOWN = False


def settings_file() -> Path:
    env = os.environ.get("PYMMCORE_BH_SETTINGS_FILE")
    if env:
        return Path(env)
    base = os.environ.get("APPDATA") or str(Path.home())
    new = Path(base) / "pymmcore_bh_tcspc" / "panel_settings.json"
    old = Path(base) / "pymmcore_bh_plugin" / "panel_settings.json"  # name before the repo rename
    if not new.exists() and old.exists():
        return old
    return new


def load_settings() -> dict:
    try:
        with open(settings_file(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> Path:
    path = settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    return path


def register(widget: QWidget) -> None:
    """Track a panel so its state can be collected when the window closes."""
    _REGISTRY.add(widget)


def collect_states() -> dict:
    states: dict = {}
    for w in list(_REGISTRY):
        key = getattr(w, "SETTINGS_KEY", None)
        fn = getattr(w, "settings_state", None)
        if not key or fn is None:
            continue
        try:
            states[key] = fn()
        except RuntimeError:  # underlying C++ object deleted
            continue
    return states


def prompt_and_save(parent: QWidget | None = None, ask: Callable[[QWidget | None, int], bool] | None = None) -> bool:
    """Ask whether to save the panel settings; save if yes. Returns True when saved.

    ``ask(parent, n_panels)`` can replace the modal dialog (tests).
    """
    states = collect_states()
    if not states:
        return False
    if ask is None:
        ask = _ask_dialog
    if not ask(parent, len(states)):
        return False
    merged = load_settings()
    merged.update(states)
    save_settings(merged)
    return True


def _ask_dialog(parent: QWidget | None, n: int) -> bool:
    answer = QMessageBox.question(
        parent,
        "Becker & Hickl panels",
        f"Save the current settings of the {n} BH panel(s) (zoom, offsets, frame sizes, ...)\n"
        "so they are restored the next time napari starts?",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.Yes,
    )
    return answer == QMessageBox.StandardButton.Yes


def shutdown_panels() -> int:
    """Close every registered BH panel: stops worker threads, releases the hardware.

    napari hides dock widgets instead of closing them, so a panel's
    ``closeEvent`` never runs on its own when the main window closes. A
    worker ``QThread`` still running when Qt tears the widgets down is fatal
    (Qt aborts the process, so not even the atexit hooks run and the SPC
    modules stay locked for the next start). Returns the number of panels closed.
    """
    global _SHUTTING_DOWN
    n = 0
    panel_log.info("napari closing: shutting the panels down")
    _SHUTTING_DOWN = True
    try:
        for w in list(_REGISTRY):
            try:
                w.close()  # delivers a QCloseEvent even to a child widget
                n += 1
            except RuntimeError:  # underlying C++ object already deleted
                continue
    finally:
        _SHUTTING_DOWN = False
    return n


def shutting_down() -> bool:
    """True while :func:`shutdown_panels` is closing the panels.

    The control panel window only hides on its own close button while napari
    is open; this tells it that the close is the real one.
    """
    return _SHUTTING_DOWN


class _CloseFilter(QObject):
    """Intercepts the napari main window's close event: offer saving, then shut the panels down."""

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self._done = False

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Close and not self._done:
            self._done = True
            # PYMMCORE_BH_NO_SAVE_PROMPT=1 disables the dialog (scripts, tests)
            if not os.environ.get("PYMMCORE_BH_NO_SAVE_PROMPT"):
                try:
                    prompt_and_save(obj if isinstance(obj, QWidget) else None)
                except Exception:
                    pass
            try:
                shutdown_panels()
            except Exception:
                pass
        return False


def install_close_hook(napari_viewer) -> bool:
    """Install the close prompt on the viewer's Qt main window (once)."""
    try:
        # napari hands plugins a PublicOnlyProxy; unwrap to reach the real Qt objects
        viewer = getattr(napari_viewer, "__wrapped__", napari_viewer)
        win = viewer.window._qt_window
        win = getattr(win, "__wrapped__", win)
    except Exception:
        return False
    if getattr(win, "_bh_close_filter", None) is not None:
        return True
    flt = _CloseFilter(win)
    win.installEventFilter(flt)
    win._bh_close_filter = flt
    return True


def init_panel(widget: QWidget, napari_viewer=None) -> None:
    """Common start-up for a BH panel: register, hook the window, restore state, start the log."""
    install_file_log()
    panel_log.info("panel created: %s", type(widget).__name__)
    register(widget)
    if napari_viewer is not None:
        install_close_hook(napari_viewer)
    key = getattr(widget, "SETTINGS_KEY", None)
    if key:
        state = load_settings().get(key)
        if isinstance(state, dict) and state:
            try:
                widget.apply_settings_state(state)
            except Exception:
                pass
