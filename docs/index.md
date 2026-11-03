# pymmcore-bh-tcspc

A pure-Python plugin that controls a Becker & Hickl (BH) time-correlated single photon
counting (TCSPC) system from [napari-micromanager](https://github.com/pymmcore-plus/napari-micromanager)
and [pymmcore-plus](https://pymmcore-plus.github.io/pymmcore-plus/). The vendor DLLs
(`spcm64.dll`, `dcc64.dll`, `gvd64.dll`) are called directly through `ctypes`; no C++ build
and no Micro-Manager device adapter is needed.

It was developed with SPC-150 TCSPC modules, a DCC-100 detector controller and a GVD-120
scanner, and has not been tested with other BH hardware. See the
[hardware overview](hardware/index.md) for what is supported.

!!! warning "Disclaimer"
    This software is provided "as is", without warranty of any kind. There is no guarantee
    that it works, that it is fit for any purpose, or that it will not damage your hardware
    (detectors, TCSPC modules, detector controller, scanner, or anything connected to them),
    your data or your computer. The authors accept no liability for any such damage. Read the
    [safety page](safety.md) before connecting real hardware.

## What it does

- Live SYNC / CFD / TAC / ADC count rates of every SPC module, styled after BH's SPCM rate display.
- Scanner control (offset, zoom, frame size, timing, beam parking) as a panel and as Micro-Manager devices.
- Scan Sync In mode for a fast intensity preview of the scan area.
- FIFO / FIFO-image acquisition: photons plus scan markers binned into a `(Y, X, T)` cube per detector.
- Point measurement with the parked beam, with a live multi-tau auto- and cross-correlation (FCS).
- Saves `.sdt` files that open in SPCM and `sdtfile`, plus optional `.npz` cubes and raw `.spc` photon streams.
- Live intensity trace, arrival-time histogram and FCS curves while acquiring.

## Screenshot

!!! todo
    Add a screenshot of the BH control panel next to the napari window
    (`scripts\smoke_screenshot.py out.png` produces one in simulation mode).
    Save it as `docs/images/control-panel.png` and reference it here.

## Where to start

1. [Install](installation.md) the plugin, the BH DLLs and a Qt binding.
2. Read the [hardware pages](hardware/index.md) and check the [configuration files](configuration.md).
3. Follow the [quick start](usage/quickstart.md) for a first acquisition end to end.
4. Keep the [troubleshooting page](troubleshooting.md) at hand; it is organized by symptom.

The [API reference](api/index.md) documents the Qt-free acquisition engines
(`scan_sync`, `fifo_imaging`, `point_fifo`, `fcs`) and the file readers / writers for
use from scripts or an MDA engine.
