# Data files and scripts

Files are named `<base>_<timestamp>.sdt` (all detectors in one file), and
`<base>_<timestamp>_M<n>.npz` / `.spc` per detector, in the folder of the shared **Output**
box. Which of the three are written is a checkbox each; the choice is locked while a
measurement that uses it runs.

## .sdt (BH format)

Written by `pymmcore_bh_tcspc.sdt`, following the vendor's `SPC_data_file_structure.h`
(SPCM 9.66 and newer, file revision 15). The DLL's own `SPC_save_data_to_sdtfile` is not
used: the manual states it refuses FIFO modes and it is limited to data that fits the module
memory.

**Image acquisition**: the layout SPCM uses for its own FIFO-image files. Per module a
description block (measurement mode 13 = FIFO_IMAGE, image size, time bins, module and
discriminator settings read from the module, frames accumulated, SYNC / CFD / TAC / ADC rate
range) and a `FIFO_DATA | IMG_BLOCK` data block with 16-bit counts (clipped at 65535, the
panel says how many), deflate-compressed like SPCM's files. For SPCM 9.82 the file also
carries a setup section cloned from an SPCM file of this instrument
(`config/spcm_setup_fifo_image.bin`, parameters patched to the measurement) and 512-byte
description blocks, as SPCM's own files have; without them SPCM 9.82 warned and showed
nothing. An `.sdt` data block may hold at most 2 GiB uncompressed, so 2048 x 2048 x 256 is
the largest 256-bin image (4096 x 4096 fits with 64 bins).

**Point measurement**: the arrival-time histogram of every detector in the layout SPCM uses
for a FIFO measurement (setup section cloned from `config/spcm_setup_fifo.bin`, mode 11, a
decay block with 32-bit counts per module).

The files read with the `sdtfile` package (M1 = block 0, M2 = block 1) and open in SPCM.

## .npz

A numpy archive per detector. Image: the full `(Y, X, T)` cube and the acquisition metadata.
Point: histogram, intensity trace, park position, FCS curve (`fcs_lag_s`, `fcs_G`,
`fcs_pairs`, `fcs_cross_G`) and metadata.

!!! todo
    List the exact array and metadata keys of the `.npz` files (`save_cube_npz`,
    `save_point_npz`).

## .spc (raw FIFO events)

The BH format of one header word (`SPC_get_fifo_init_vars`: macro-time clock, routing bits,
marker flag) followed by the raw 32-bit FIFO words (photons and scan markers), written while
acquiring. These files open in SPCM ("Convert FIFO files") and in `SPC_init_phot_stream`.
`pymmcore_bh_tcspc.spc_file` decodes them in numpy (layout from
`SPC_data_file_structure.h`, pinned against the simulated DLL): 12-bit macro time, routing /
marker bits, reversed 12-bit micro time, MARK / GAP / MTOV / INVALID flags.

## _fcs.csv

`<base>_<timestamp>_fcs.csv` with the columns `lag_s, G_M1, G_M2, G_M1xM2` and metadata in
`#` lines, written by a point measurement with FCS.

## Scripts

### Correlating .spc files offline

```powershell
.venv\Scripts\python.exe scripts\correlate_spc.py point_..._M1.spc point_..._M2.spc --max-lag 10
```

writes `<stem>_fcs.csv` and plots the curves (matplotlib if installed, otherwise pyqtgraph;
`--png out.png`, `--no-plot`, `--channels N`, `--csv PATH`, `--no-cross`).

### Merging old per-detector .sdt files

Per-detector image files written before 2026-10-02 are converted into one SPCM-style file with

```powershell
.venv\Scripts\python.exe scripts\merge_sdt.py out.sdt run_M1.sdt run_M2.sdt
```

Files written by the current plugin do not need this.

### Smoke screenshot

```powershell
.venv\Scripts\python.exe scripts\smoke_screenshot.py out.png
```

opens napari with napari-micromanager and the control panel in simulation mode, polls for a
moment, saves a screenshot and exits.
