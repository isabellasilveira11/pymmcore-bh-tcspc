# TCSPC data collection (FIFO imaging)

**BH TCSPC Data Collection** (the *Image measurement* tab of the control panel) records a
FLIM image: every SPC module runs in FIFO or FIFO-image mode, the scanner's pixel, line and
frame clocks arrive as markers in the photon stream, and photons are binned in software into
a `(Y, X, T)` cube per module (`pymmcore_bh_tcspc.fifo_imaging`).

## Before you start

There is no connect step in this panel. Frame size, zoom and offset are the BH Scanner
panel's (the scanner must be connected there; the panel shows its current frame and follows
changes); the scanner runs continuously during the exposure. **Acquire** connects the SPC
modules if they are not connected yet, through the rates panel's Connect, so the rate display
keeps running during the acquisition and the DCC is connected too. Detector outputs are never
enabled automatically.

## Settings

- **Format**: *FIFO image* (`FIFO_32M`, the module's FIFO imaging mode) or *FIFO* (plain
  `ROUT_OUT` with markers 0-3 recorded through `ROUTING_MODE`, the mode the old FCS engine
  used). The event stream and the binning are the same.
- **Time bins** (default 256, up to 4096 = the full 12-bit micro time) scale the micro time.
  The module's ADC resolution is set from the chosen number of bins, as SPCM does (256 bins =
  8 bits). Cubes above 1 GiB as uint32 are kept as uint16 (saturating at 65535, reported); the
  panel shows the size.
- **Exposure**: *Frames* = N whole frames, or *Time* = the number of whole frames that covers
  the time (15 s at 0.679 s per frame = 23 frames, which is also what SPCM records). Every
  detector gets the same whole frames, so the image is evenly exposed.
- **Start trigger**: *none* (start on Acquire), *EXT - rising* (`TRIGGER` = active high) or
  *EXT - falling* (active low). With two modules M1 is the trigger-bus master and M2 the
  slave, so both start on one pulse. The acquisition does not time out while the modules
  report `SPC_WAIT_TRG`. *scanner waits too* also sets the GVD `SCAN_TRIGGER` (FPGA > B0; the
  pulse must reach the scanner's trigger input as well).
- **Pixel assignment**: pixel-clock markers (default) or macro time within the line divided
  by the pixel time.
- **Clock polarity**: pixel, line and frame, active low by default.
- **Output** (shared box): folder, base name, which of `.sdt` / `.npz` / `.spc` to write.

## While acquiring

- The intensity layers `BH M1`, `BH M2` (the same layers the preview uses: one per detector)
  update while acquiring; FIFO usage and overflow are reported.
- The [BH Live](live-panel.md) panel shows, per module, the intensity trace and the
  arrival-time histogram of all photons regardless of position, updated twice a second.
- Preview and acquisition cannot run at the same time: Start scan, Preview and Snap are off
  while an acquisition runs, Acquire is off while a preview runs.
- **Stop scan** during an acquisition ends it after the frame in progress and saves what was
  collected; **Abort** drops it.

## How it stops

Stopping follows the manual for FIFO-image mode, per module: `SPC_stop_measurement` once when
the last wanted frame has begun, again after the frame marker that ends it. Photons of frames
beyond the last wanted one are ignored. The module's collection timer is not used in
FIFO-image mode (in plain FIFO mode *Time* is `COLLECT_TIME` and stops wherever the scan is).
The status line reports the frames in the image and warns if a detector ended with a
different number or with an unfinished frame.

Before every start the FIFO is read and discarded; the number of stale words is reported.
After the stop the FIFO is drained completely, so photons from a previous run cannot appear
in the next one.

An exposure is never thrown away: if the frame marker that should end it does not arrive
within a few frame times, or the overall timeout is hit, the modules are stopped anyway and
the data collected so far is saved, with a warning and the module state bits in the status
line.

## Output files

One `<base>_<timestamp>.sdt` holding all detectors, as SPCM saves it, optionally an `.npz`
with the full cube and metadata per module, and a raw `.spc` per module. With the `.spc`
option the DLL's stream keeps its buffers; finished buffers are copied out and freed while
acquiring, the last one at the end, and RAM use grows by up to one 16 MB stream buffer per
module. Details in [data files](data-files.md).

## Simulation

The simulated DLLs emit photons without markers and the simulated scanner never reports the
end of a sequence, so in simulation the acquisition ends on elapsed time with an empty image;
the binning logic is covered by tests with synthetic streams.

## From a script

The engine is Qt-free: [`FifoImagingAcquisition`](../api/index.md#pymmcore_bh_tcspc.fifo_imaging)
with a `FifoImagingConfig`.

!!! todo
    Add a minimal script example that runs `FifoImagingAcquisition` without the panel and
    writes the `.sdt`.
