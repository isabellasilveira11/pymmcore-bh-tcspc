# Control panel

**Plugins > Becker & Hickl TCSPC > BH Control Panel** (or the launch script) opens every BH
panel in one window with three columns:

```
+-----------------------+-------------------------+------------------------+
| BH Rates              | BH Scanner              | BH Live                |
| (count rates, DCC)    |   scan settings         |   intensity trace      |
+-----------------------+   start / stop / preview|                        |
| [Image measurement |  |   preview settings      |   arrival-time         |
|  Point measurement]   |   park beam             |   histogram, FCS       |
| Output (shared box:   |                         |                        |
|  folder, base, files) |                         |                        |
+-----------------------+-------------------------+------------------------+
```

- Left: [count rates](rates-and-detectors.md) and, as two tabs,
  [TCSPC data collection](data-collection.md) (images) and the
  [point measurement](point-measurement.md) (parked beam), with one shared **Output** box
  below the tabs.
- Middle: the [scanner](scanner.md) with its [preview](preview.md) settings.
- Right: the [live panel](live-panel.md).

## An independent window

The control panel is a window of its own, not a napari dock: it has its own taskbar entry,
**Alt+Tab switches between it and the napari window**, and it can be minimized, maximized or
left behind napari. It uses napari's theme and follows theme changes. On a PC with two
monitors it opens centered on the second one (a saved window position takes precedence),
leaving the napari window to napari-micromanager. The columns are splitters.

While napari is open, the window's close button only minimizes it: the hardware stays
connected and a running acquisition continues. The taskbar, Alt+Tab or the Plugins menu
entry bring it back. Closing napari closes it for real, which stops the workers and
disconnects the hardware.

## Individual panels

The same five panels (BH Rates, BH Scanner, BH TCSPC Data Collection, BH Point Measurement,
BH Live) are available separately from the same menu as ordinary dock widgets; their settings
are remembered in the same way. A panel used on its own has a private Output box inside its
own layout.

## From a script

```python
from pymmcore_bh_tcspc.widgets import open_control_panel

panel = open_control_panel(viewer)   # one window per viewer; a second call shows the existing one
panel.rates, panel.scanner           # the sub-panels
```

`scripts\launch_napari.py` does this and additionally docks napari-micromanager at the top
of the napari window from the start (`add_micromanager_dock`), which avoids a crash in
napari-micromanager's own re-docking on a first start with fresh napari settings.

## Lock-outs

The image acquisition, the point measurement and the preview all use the SPC modules in
different modes, so only one of them, or a plain scan, may run at a time: Start scan, Preview
and Snap are disabled while an acquisition runs, Acquire is disabled while a preview runs.
