"""Start napari with napari-micromanager and the BH control panel (its own window).

Run from the repo's virtual environment:

    .venv\\Scripts\\python.exe scripts\\launch_napari.py [path\\to\\MMConfig.cfg] [--sim] [--devices]

* The optional Micro-Manager config file is loaded into the shared core so
  the existing stage / shutter / filter wheel devices are available too.
* ``--sim`` preselects the simulation ini files in the panels.
* ``--devices`` also loads the BH python devices (scanner properties and the
  beam-park XY stage) into the core so they show up in Micro-Manager's
  property browser and can be used by the MDA.

The core is a pymmcore-plus ``UniMMCore`` (created first, so it becomes the
global ``CMMCorePlus.instance()`` that napari-micromanager uses); it behaves
like a normal core but can additionally host pure-Python devices.
"""

from __future__ import annotations

import os
import sys

# napari's console imports debugpy/pydevd, which prints a "frozen modules" warning
# on Python 3.11+; this silences it (it only concerns breakpoints in a debugger).
os.environ.setdefault("PYDEVD_DISABLE_FILE_VALIDATION", "1")

import napari  # noqa: E402
from pymmcore_plus.experimental.unicore import UniMMCore


def main(argv: list[str]) -> None:
    args = [a for a in argv[1:] if not a.startswith("--")]
    flags = {a for a in argv[1:] if a.startswith("--")}

    core = UniMMCore()  # first core created == CMMCorePlus.instance()

    viewer = napari.Viewer()
    # docked at the top from the start: left to itself napari-micromanager moves its dock there
    # while it is being shown, and that crashed about three starts in four with fresh napari
    # settings (widgets/_micromanager.py)
    from pymmcore_bh_tcspc.widgets import add_micromanager_dock, open_control_panel

    add_micromanager_dock(viewer)
    # all BH panels in one window of their own (Alt+Tab, taskbar; second monitor by default)
    panel = open_control_panel(viewer)

    if "--sim" in flags:
        panel.rates._use_simulation_inis()
        from pymmcore_bh_tcspc.gvd import SIMULATION_GVD_INI

        panel.scanner._ini_edit.setText(str(SIMULATION_GVD_INI))

    if args:
        core.loadSystemConfiguration(args[0])

    if "--devices" in flags:
        from pymmcore_bh_tcspc.devices import load_bh_devices

        print("loaded BH devices:", load_bh_devices(core))

    napari.run()
    # keep `core` alive until napari exits (it is held only by a weakref globally)
    del core


if __name__ == "__main__":
    main(sys.argv)
