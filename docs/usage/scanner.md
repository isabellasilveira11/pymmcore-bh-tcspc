# Scanner

**Plugins > Becker & Hickl TCSPC > BH Scanner**, or the middle column of the control panel,
drives the GVD-120. Connect with `config/gvd120.ini` (`hw`) or the simulation ini (`sim`),
then:

## Scan area and timing

- **Scan area**: offset X / Y from the center of the full scan range (%), zoom factor, square
  frame size (16 .. 4096 pixels).
- **Scan timing**: frame or single-line scan, auto (fastest) or explicit line time,
  continuous / N frames / N frames repeated on trigger.
- Settings are sent to the scanner when a numeric field is confirmed (Enter, or focus moving
  to another control) or a dropdown is changed; there is no timer. Each apply loads the scan
  curve (`GVD_prepare_scan_curve`) and shows the pixel, line and frame times the DLL
  computed. Zoom values the DLL clamps are reported and read back. If a scan is running it is
  stopped, updated and restarted.
- **Start / Stop scan** with the module state polled twice a second.

The frame size, zoom and offset set here are what [FIFO imaging](data-collection.md) uses;
the [preview](preview.md) has its own frame size.

## Parking the beam

**Park beam** at an X / Y position (%), at the center of the scan area, or unpark. Parking
stops a running scan. From a script or the napari console the beam can also be parked on an
image pixel (x = column, y = row; napari's status bar shows `[y x]`), using the scanner's
current frame size, zoom and offsets:

```python
from pymmcore_bh_tcspc.widgets import open_control_panel

scanner = open_control_panel(viewer).scanner
scanner.park_at_pixel(300, 120)                  # returns the park offsets in %, shown in the panel
scanner.park_at_pixel(75, 30, frame_size=128)    # coordinates of a 128 x 128 image of the same area
scanner.unpark()
```

`GVD.instance().park_at_pixel(mod, x, y)` does the same without the panel. The mapping
follows the scanner's parameter definitions and has not yet been checked against a real image
(see [GVD-120](../hardware/gvd-120.md#scan-geometry)).

The park position is also exposed as the `BH-Park` XY stage for
[Micro-Manager](micromanager-devices.md), so stage widgets and MDA position lists can target
points.

## Remembered settings

Offsets, zoom, frame size, timing and park position are saved with the other
[panel settings](settings-and-logs.md); the restored scan settings are sent to the GVD when
you connect, so the zoom you had last time is in force again.

!!! todo
    Add a screenshot of the scanner column and a table of the frame times the DLL reports
    for common frame sizes on the instrument.
