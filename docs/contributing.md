# Contributing

## Development install

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install "napari[pyqt6]"
.venv\Scripts\python.exe -m pip install -e ".[napari,test,docs]"
```

Windows and a 64-bit Python 3.10+ are required for anything that touches the DLLs. The
Qt-free modules and their tests run anywhere.

## Running the tests

```powershell
.venv\Scripts\python.exe -m pytest
```

Tests that need `spcm64.dll` run it in simulation mode and are skipped when the DLL is not
installed. The Qt tests use pytest-qt with PyQt6 (`qt_api = "pyqt6"` in `pyproject.toml`).
`tests/conftest.py` points napari's settings and the plugin's panel settings and session log
at temporary files, so a test run never touches your real configuration. Validate the npe2
manifest with:

```powershell
.venv\Scripts\python.exe -m npe2 validate pymmcore-bh-tcspc
```

## Building the docs locally

The site is built with [Zensical](https://zensical.org/) from `mkdocs.yml` and the `docs/`
folder; API pages come from the docstrings through mkdocstrings.

```powershell
.venv\Scripts\zensical.exe serve
```

opens a live preview at <http://localhost:8000>. A full build with warnings treated as errors,
which is what CI runs:

```powershell
.venv\Scripts\zensical.exe build --strict --clean
```

The output goes to `site/`. Every page in `docs/` must be listed in the `nav` of
`mkdocs.yml`, and every `:::` directive in `docs/api/index.md` must name an importable
module.

Docstrings use Sphinx-style cross references (`:class:`, `:meth:`) with free-form prose;
mkdocstrings is configured with `docstring_style: sphinx`. Keep new docstrings in that style.

## Layout

| Path | Contents |
|------|----------|
| `src/pymmcore_bh_tcspc/_dll/` | ctypes constants, structs and prototypes from the vendor headers; the DLL loader |
| `src/pymmcore_bh_tcspc/spc.py`, `dcc.py`, `gvd.py` | thread-safe sessions, one per DLL |
| `src/pymmcore_bh_tcspc/scan_sync.py`, `fifo_imaging.py`, `point_fifo.py`, `fcs.py` | Qt-free acquisition engines and the correlator |
| `src/pymmcore_bh_tcspc/sdt.py`, `spc_file.py` | file formats |
| `src/pymmcore_bh_tcspc/widgets/` | napari panels and the control-panel window |
| `src/pymmcore_bh_tcspc/devices/` | pymmcore-plus pure-Python devices |
| `config/` | vendor ini files, simulation variants, SPCM setup templates |
| `scripts/` | launcher, smoke screenshot, offline correlation, .sdt merge |
| `docs/`, `mkdocs.yml` | this site |

## Conventions

- Every DLL call goes through the session object's lock and is logged with its return code.
- Hardware observations that shaped the code are recorded in the docstrings with their date;
  keep doing that.
- Nothing may enable detector outputs except the button in the rates panel.

!!! todo
    Add the code style / linting setup (ruff, formatting) once one is chosen, and a note on
    how to run the hardware-only checks on the instrument.
