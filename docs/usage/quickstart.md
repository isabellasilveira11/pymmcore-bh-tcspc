# Quick start

A first FLIM image end to end, from a fresh napari start to an `.sdt` file on disk. Run it
once in simulation mode (no hardware needed, the image will be empty) and then on the
instrument.

## 1. Start napari with the control panel

```powershell
.venv\Scripts\python.exe scripts\launch_napari.py [path\to\MMConfig.cfg] [--sim] [--devices]
```

- The optional Micro-Manager config file is loaded into the shared core so the existing
  stage / shutter / filter wheel devices are available too.
- `--sim` preselects the simulation ini files in the panels.
- `--devices` also loads the BH Python devices (scanner properties and the beam-park XY stage)
  into the core.

Alternatively, inside napari: **Plugins > Becker & Hickl TCSPC > BH Control Panel**.
The [control panel](control-panel.md) opens as a window of its own.

## 2. Connect the TCSPC modules and the detector controller

In the **BH Rates** column, check the `spcm.ini` and `dcc100.ini` paths (`hw` / `sim`
buttons), then press **Connect**. One bar-graph panel per active SPC module (M1, M2, ...)
shows SYNC / CFD / TAC / ADC rates. The status line lists the module settings read back
from the hardware and anything in `spcm_modules.ini` that could not be applied.

The **DCC-100** row connects the detector controller alongside. Outputs are always off after
connecting. With the room dark and the laser blocked, press **Enable outputs**; the status
line lists the supplies, gain / HV and cooler values the module reports. See
[count rates and detectors](rates-and-detectors.md).

## 3. Connect the scanner and set the scan area

In the **BH Scanner** column, pick `gvd120.ini` (`hw` / `sim`) and press **Connect**. Set
offset, zoom and frame size (e.g. 256 x 256), leave timing on *auto*. Settings are sent when
a field is confirmed with Enter or Tab; the panel shows the pixel, line and frame times the
DLL computed. See [scanner](scanner.md).

## 4. Preview

Press **Preview** in the scanner panel. The scanner runs continuously, the SPC modules go to
Scan Sync In mode and an intensity image per module (`BH M1`, `BH M2`, ...) updates in napari
after every accumulation period. Adjust zoom and offsets until the field of view is right,
then **Stop scan**. See [preview](preview.md).

## 5. Acquire

In the **TCSPC data collection** tab:

1. Choose **Format** *FIFO image*, **Time bins** 256, and **Exposure** *Frames* = 10 (or
   *Time* = 15 s).
2. Set the shared **Output** box: folder, base name, `.sdt` checked.
3. Press **Acquire**. The modules are connected if they are not yet, the scanner runs, and the
   intensity layers update while photons are binned. The **BH Live** column shows the
   intensity trace and the arrival-time histogram.

When the last wanted frame ends, `<base>_<timestamp>.sdt` holding all detectors is written;
the status line reports the frames per detector, FIFO usage and clipping. See
[TCSPC data collection](data-collection.md) and [data files](data-files.md).

## 6. Disconnect

Press **Disconnect** in the rates panel (it asks for confirmation): outputs go off and the
SPC and DCC cards are released. **Disconnect** in the scanner panel releases the GVD. Closing
napari does the same and offers to [remember the panel settings](settings-and-logs.md).

!!! todo
    Add typical values for the development instrument (zoom, frame size, exposure, count
    rates to expect) so a new user can tell a healthy run from a broken one.
