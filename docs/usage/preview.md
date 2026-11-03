# Preview (Scan Sync In)

The **Preview** button in the BH Scanner panel (next to Start scan / Stop scan) shows what an
image will look like before recording. It runs the scanner continuously, puts every SPC
module into Scan Sync In mode and, after each accumulation period, reads the module memory
and shows the intensity (sum over time bins) as one napari image layer per module (`BH M1`,
`BH M2`, ...), updated in place. **Stop scan** ends it. The SPC session is opened on demand
through the rates panel; detector outputs are never enabled automatically.

## Preview settings

- **Preview frame size** (default 256 x 256) is independent of the frame size in the BH
  Scanner panel, which is what FIFO imaging uses. While a preview runs, the preview size is
  pushed to the scanner; when it stops, the scanner's own frame size and zoom are restored and
  its scan curve reloaded.
- **Time bins**: the ADC resolution, default 16. With more than one bin the module memory
  holds a decay per pixel, and after every cycle the cube summed over all pixels is shown as
  the arrival-time histogram in the BH Live panel (one line per module), with the photons per
  cycle as the intensity trace. `1 bin` is a pure intensity preview with the fastest readout
  and no timing information. The module accepts 1, 4, 16, 64, 256, 1024 or 4096 bins (32 is
  not a valid ADC resolution), and frame size x bins must fit the SPC-150's 4M-word scan
  memory: 256 x 256 with up to 64 bins, 512 x 512 with 16, 128 x 128 with 256.
  256 x 256 x 256 (16M words) is beyond the module memory in Scan Sync In, in SPCM as well;
  use the TCSPC data collection (FIFO imaging) for that.
- **Update every**: `COLLECT_TIME` of one cycle. The hardware rounds it up to whole scanner
  frames, so keep it just below the frame time shown in the panel for one frame per update.
  The defaults are SPCM's preview settings for a 256 x 256 frame: 0.27 s collection time
  (one 0.339 s frame per cycle) and **Restart every** 0.27 s, i.e. every displayed frame is
  fresh like SPCM's Repeat mode; set "Restart every" to 0 to accumulate instead. Dead-time
  compensation is off in the scan modes, as in SPCM, so the cycle time does not stretch with
  the count rate.
- **Pixel clock / polarity**: external pixel clock from the GVD and all clocks active low by
  default, matching the GVD defaults. Change them here if the image is shifted or empty.
- Preview settings changed while a preview runs take effect immediately, as the scanner
  settings do. Frame size, time bins, pixel clock and polarity restart the preview with the
  new values; the two times apply from the next cycle.
- **Reset** clears the counts; **Restart every** clears them automatically at a chosen period
  (0 = keep accumulating).
- **Auto contrast** rescales the layer to 0 .. image maximum after every update unless you
  changed the contrast limits by hand since the last rescale.

## How a cycle runs

The preview accumulates the way SPCM's on-line display does ("Collection Time, many Cycles,
Accumulate, Display each Cycle" in the SPCM handbook): the modules run accumulation cycles of
"Update every" seconds back to back, the memory is read after each cycle (only once the module
has disarmed; the SPC-150 does not deliver usable memory contents while a measurement runs)
and the next cycle starts without clearing it. A cycle takes the collection time rounded up to
whole scanner frames plus up to one frame of waiting for the next frame clock, so at
512 x 512 the display cannot update faster than every 2-3 s whatever "Update every" says;
use 256 x 256 or smaller for a fast preview.

**Snap** takes a single frame (arm, accumulate, read; a Scan In measurement starts at the
next frame clock and ends at a frame boundary, so a snap takes at least one scanner frame).
The status line reports which scan clocks (pixel / line / frame) the SPC sees; if the module
arms but never starts measuring, the acquisition times out with that information.

## Sequencer

The SPC sequencer is left **disabled** for Scan In on SPC-15x modules, as the vendor example
(`use_spcm.c`) does. With it enabled the module records into alternating memory banks ("Scan
Sync In, Continuous Flow Imaging" in the SPCM handbook); an open-ended preview then shows only
the first fraction of a frame, frozen, because page 0 is never written again.

## From a script

The acquisition logic is Qt-free in `pymmcore_bh_tcspc.scan_sync`
([`ScanSyncAcquisition`](../api/index.md#pymmcore_bh_tcspc.scan_sync)) so it can be reused by
an MDA engine.

!!! todo
    Add a screenshot of a preview with the layer controls and the live histogram, and an
    example `ScanSyncAcquisition` snippet for scripts.
