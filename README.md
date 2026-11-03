# pymmcore-bh-tcspc

A pure-Python plugin to control a Becker & Hickl TCSPC system (SPC-150 modules, DCC-100
detector controller, GVD-120 scanner) from
[napari-micromanager](https://github.com/pymmcore-plus/napari-micromanager) and
[pymmcore-plus](https://github.com/pymmcore-plus/pymmcore-plus). The vendor DLLs
(`spcm64.dll`, `dcc64.dll`, `gvd64.dll`) are called directly from Python through `ctypes`;
no C++ build is needed.

> **Disclaimer: use at your own risk.** This software is provided "as is", without warranty
> of any kind. There is no guarantee that it works, that it is fit for any purpose, or that it
> will not damage your hardware (including, but not limited to, detectors, TCSPC modules,
> detector controller, scanner, or anything connected to them), your data or your computer.
> The authors accept no liability for any such damage. It has been developed with SPC-150
> modules, a DCC-100 detector controller and a GVD-120 scanner and has not been tested with
> any other hardware. See [LICENSE](LICENSE).

## Documentation

[![docs](https://github.com/easunarunachalam/pymmcore-bh-tcspc/actions/workflows/docs.yml/badge.svg)](https://github.com/easunarunachalam/pymmcore-bh-tcspc/actions/workflows/docs.yml)

**<https://easunarunachalam.github.io/pymmcore-bh-tcspc/>**

Installation, the supported hardware and how to wire and configure it, every panel and
workflow, safety notes, troubleshooting by symptom and the API reference all live on the
documentation site. The site is built from `docs/` and `mkdocs.yml` with
[Zensical](https://zensical.org/); see the Contributing page there for building it locally.

## Features

- Live SYNC/CFD/TAC/ADC rates of every SPC module
- Scanner control (offset, zoom, frame size, timing, park) as a dock panel and as a Micro-Manager device
- Scan Sync In mode for previewing
- FIFO / FIFO image modes (markers + photon stream)
- Point measurement with the parked beam and live FCS
- Saves data in .sdt, .spc and .npz formats
- Live trace / histogram, and a live multi-tau auto- and cross-correlation display

## Quick install

Windows, 64-bit Python >= 3.10 and the BH DLLs are required
(see [Installation](https://easunarunachalam.github.io/pymmcore-bh-tcspc/installation/)).

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install "napari[pyqt6]"
.venv\Scripts\python.exe -m pip install -e ".[napari,test]"
```

## Run

```powershell
.venv\Scripts\python.exe scripts\launch_napari.py [path\to\MMConfig.cfg] [--sim] [--devices]
```

or, inside napari: `Plugins > Becker & Hickl TCSPC > BH Control Panel`. The
[Quick start](https://easunarunachalam.github.io/pymmcore-bh-tcspc/usage/quickstart/) walks
through a first acquisition.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest
```

Tests that need `spcm64.dll` run it in simulation mode and are skipped when the DLL is not
installed.

## License

MIT, see [LICENSE](LICENSE).
