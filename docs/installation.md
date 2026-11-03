# Installation

## Supported platforms

The plugin runs on **Windows only**, with a **64-bit Python 3.10 or newer**. The BH
vendor DLLs are 64-bit Windows libraries, and the loader refuses to start on any other
platform or on a 32-bit interpreter. Without the DLLs the Qt-free modules (file readers,
the correlator, the photon binner) still import, which is how the tests run on a PC
without the cards.

| Component | Requirement |
|-----------|-------------|
| Operating system | Windows 10 / 11, 64-bit |
| Python | 3.10 or newer, 64-bit |
| Qt binding | PyQt6 (napari-micromanager 0.3.x needs Qt 6; PyQt5 does not work) |
| BH software | SPCM DLL package installed under `C:\Program Files (x86)\BH_with_DLL` (see below) |
| Hardware | SPC-150 module(s), DCC-100, GVD-120 in the same PC |

## BH driver and DLL prerequisites

The plugin talks to three vendor DLLs through `ctypes`:

| DLL | Hardware | Default location |
|-----|----------|------------------|
| `spcm64.dll` | SPC-150 TCSPC modules | `C:\Program Files (x86)\BH_with_DLL\SPCM\DLL\spcm64.dll` |
| `dcc64.dll` | DCC-100 detector controller | `C:\Program Files (x86)\BH_with_DLL\DCC\DLL\dcc64.dll` |
| `gvd64.dll` | GVD-120 scanner | `C:\Program Files (x86)\BH_with_DLL\GVD\DLL\gvd64.dll` |

Install BH's SPCM package (the "BH_with_DLL" installer that ships with the modules) and the
PCI / PCIe drivers for the cards. The DLLs are searched in this order:

1. the folder named in the `PYMMCORE_BH_DLL_DIR` environment variable (all three DLLs are
   expected there),
2. the default vendor layout under `BH_with_DLL` shown above,
3. the normal Windows DLL search path (System32, `PATH`).

The structures in the plugin follow `Spcm_def.h` from **SPCM DLL 5.0.0**; `.sdt` files are
written in the layout of **SPCM 9.82** (the version on the development instrument).

!!! todo
    Record the exact BH driver / DLL package version and the SPCM version that were
    installed on the instrument this plugin was developed on, and the BH download used.

!!! note "Simulation mode"
    The DLLs can simulate the hardware (`simulation = 150` in `spcm.ini`, and the
    `*_sim.ini` files for the DCC and GVD). The plugin can therefore be developed and
    exercised on a PC without the cards as long as the DLLs are installed. The simulated
    DLLs emit photons without scan markers, so simulated image acquisitions end with an
    empty image.

## Micro-Manager requirements

The plugin does **not** use a Micro-Manager C++ device adapter. The BH hardware is driven
from Python, and the two Micro-Manager devices it offers (`BH-Scanner`, `BH-Park`) are
pure-Python devices loaded into a pymmcore-plus `UniMMCore`. You therefore do not need an
entry for the BH hardware in the Hardware Configuration Wizard.

For the rest of the microscope (stages, shutters, filter wheels) you need the usual
Micro-Manager device adapters that pymmcore-plus loads. Install them once with:

```powershell
.venv\Scripts\python.exe -m pymmcore_plus.install
```

and pass your `MMConfig.cfg` to the launch script, which loads it into the shared core.

!!! todo
    Confirm the minimum pymmcore-plus / napari-micromanager versions that provide
    `UniMMCore` and `loadPyDevice`, and pin them in `pyproject.toml` if needed.

## Install the plugin

Create a virtual environment, install napari with PyQt6, then the plugin with its optional
extras:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install "napari[pyqt6]"
.venv\Scripts\python.exe -m pip install -e ".[napari,test]"
```

Extras:

| Extra | Contents |
|-------|----------|
| `napari` | `napari`, `napari-micromanager` |
| `test` | `pytest`, `pytest-qt` |
| `docs` | `zensical`, `mkdocstrings[python]` (to build this site) |

!!! todo
    The package is not on PyPI yet. Add the `pip install pymmcore-bh-tcspc` line once it is
    published.

## Check the installation

```powershell
.venv\Scripts\python.exe -c "import pymmcore_bh_tcspc; print(pymmcore_bh_tcspc.__version__)"
.venv\Scripts\python.exe -m npe2 validate pymmcore-bh-tcspc
```

Then start napari with the launch script and open the control panel:

=== "Instrument PC"

    ```powershell
    .venv\Scripts\python.exe scripts\launch_napari.py path\to\MMConfig.cfg
    ```

    The panels start with the hardware ini files (`spcm.ini`, `dcc100.ini`, `gvd120.ini`).
    Press **Connect** in the rates panel only with SPCM closed.

=== "Development PC (simulation)"

    ```powershell
    .venv\Scripts\python.exe scripts\launch_napari.py --sim
    ```

    `--sim` preselects the `*_sim` ini files, so the DLLs simulate two SPC-150 modules, a
    DCC-100 and a GVD-120. Rates and previews work; images stay empty because the simulated
    photon stream has no scan markers.

The [quick start](usage/quickstart.md) continues from here.
