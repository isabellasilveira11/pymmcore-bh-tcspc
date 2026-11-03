# Point measurement and FCS

The **Point measurement** tab (next to TCSPC data collection) records every photon from one
spot over time, with the beam parked: no image, no scan, and with **FCS** checked it
correlates the photon stream while measuring (`pymmcore_bh_tcspc.point_fifo`,
`pymmcore_bh_tcspc.fcs`).

## Running a point measurement

1. Connect the scanner and park the beam in the BH Scanner panel: **Park at X/Y**, **Park at
   center**, or `scanner.park_at_pixel(x, y)` from the console. The tab's *Beam* line shows
   "parked at X = ..., Y = ..." (red "NOT parked" otherwise).
2. Set the **Exposure** (the module's collection time) and the **Histogram bins** (the ADC
   resolution of the photon stream, as in data collection), pick the output folder, and press
   **Start**. The SPC modules are connected through the rates panel if needed, as Acquire
   does; detector outputs are never enabled automatically.

The scanner is **not** started or stopped by this measurement (Acquire in the data-collection
tab always runs the scanner, whatever its Format setting: it is an imaging acquisition and
would un-park the beam). Start is refused while the beam is not parked unless *only with the
beam parked* is unchecked (then it measures wherever the mirrors are, e.g. with the scanner
disconnected).

Every module runs in plain FIFO mode (`ROUT_OUT`, no markers) with `STOP_ON_TIME` and
`COLLECT_TIME` = the exposure, so the module ends the measurement itself; if it has not done
so after the exposure plus a grace period it is stopped from software and the data is kept,
with a warning. **Stop** ends the measurement early and keeps the data, **Abort** drops it.
The BH Live panel shows the intensity trace and the arrival-time histogram while measuring;
the status line reports photons and counts/s per detector, the park position, the files and
how the measurement ended.

Point measurement, image acquisition and preview lock each other out; Stop scan during a
point measurement ends it with the data kept and leaves the beam parked.

!!! warning
    The point measurement has only been tested with the simulated DLLs so far.

## External trigger

With a start trigger the modules arm and wait for a TTL edge on their trigger input; with
several modules the first one is the trigger-bus master and the others slaves, so all start
on the same edge and their macro times agree. `master_clock` additionally puts every module
on the first one's macro-time clock. While the modules report `SPC_WAIT_TRG` nothing times
out until the trigger timeout.

!!! todo
    The trigger options of `PointConfig` (`trigger`, `master_clock`, `trigger_timeout_s`)
    are not all exposed in the panel yet. Document which are, once they are.

## Output

By default one `<base>_<timestamp>.sdt` holding the arrival-time histogram of every detector
in the layout SPCM uses for a FIFO measurement (a setup section cloned from SPCM's FIFO file,
mode 11, and a decay block with 32-bit counts per module; reads with `sdtfile`). Optionally,
per module, a raw `.spc` (BH format, the photon stream for the correlator; opens in SPCM's
"Convert FIFO files") and / or an `.npz` with the histogram, the trace, the park position and
the metadata. See [data files](data-files.md).

## FCS

With **FCS** checked (default) the photon macro times of every detector go through a
streaming multi-tau correlator: 16 channels per octave from the 25 ns macro-time tick to the
*to lag* value, default 10 s; symmetric normalization, `G(tau) - 1`; together with the
M1 x M2 cross-correlation. The curves update in the third plot of the BH Live panel about
once a second while measuring (the interval grows if the correlation cannot keep up; the
status line says so) and are saved as `<base>_<timestamp>_fcs.csv`
(`lag_s, G_M1, G_M2, G_M1xM2`, metadata in `#` lines) and inside the `.npz` (`fcs_lag_s`,
`fcs_G`, `fcs_pairs`, `fcs_cross_G`).

The correlator is exact under chunking (a live curve equals the curve of the whole stream)
and is checked on synthetic streams: Poisson photons give `G ~ 0`, a blinking two-state
stream returns its analytic correlation time. The estimator follows Schaetzel's multi-tau
scheme with symmetric normalization and Wahl et al. 2003 (Opt. Express 11, 3583) for the
photon-time evaluation; see the module docstring of
[`pymmcore_bh_tcspc.fcs`](../api/index.md#pymmcore_bh_tcspc.fcs).

Saved `.spc` files are correlated offline with `scripts\correlate_spc.py`; see
[data files](data-files.md#correlating-spc-files-offline).
