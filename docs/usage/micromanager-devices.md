# Micro-Manager devices

`pymmcore_bh_tcspc.devices.load_bh_devices(core)` loads two pure-Python devices into a
pymmcore-plus `UniMMCore`, so the scanner shows up in Micro-Manager's property browser and
can be used by the MDA:

| Label | Type | What it exposes |
|-------|------|-----------------|
| `BH-Scanner` | generic device | the scan parameters as properties: `offset_x`, `offset_y`, `zoom`, `frame_size`, `scan_type`, `scan_rate`, `line_time`, `limit_scan`, `frame_count`, plus read-only `pixel_time_s`, `frame_time_s`, `scan_curve_valid` |
| `BH-Park` | XY stage | the beam park position as a stage whose units are % of the full scan range, so stage widgets and MDA position lists can target points; `home` parks at the center of the scan area, `stop` unparks |

Properties are applied to the hardware immediately; the scan curve is reloaded lazily
before a scan starts. Both devices share the one GVD session with the scanner panel.

## Loading them

```powershell
.venv\Scripts\python.exe scripts\launch_napari.py --devices
```

or from Python:

```python
from pymmcore_plus.experimental.unicore import UniMMCore
from pymmcore_bh_tcspc.devices import load_bh_devices

core = UniMMCore()                    # must be created before napari-micromanager
load_bh_devices(core, set_xy_stage=False)
```

The core must be a `UniMMCore` created before napari-micromanager (the launch script does
that; the first core created becomes `CMMCorePlus.instance()`). `set_xy_stage=True` makes
the park position the core's default XY stage, useful for MDA position lists; leave it off
when a real XY stage is in the Micro-Manager configuration.

## Limitations

- The devices cannot be added through the Hardware Configuration Wizard or a `.cfg` file:
  pure-Python devices exist only in the process that loaded them.
- `set_origin_x` / `set_origin_y` raise: park offsets are absolute (% of the scan range).
- There is no camera device yet; acquisitions are driven by the panels or the Qt-free
  engines, not by the core's snap / sequence.

!!! todo
    Describe an MDA workflow (position list of park positions, point measurement at each)
    once an MDA engine integration exists.
