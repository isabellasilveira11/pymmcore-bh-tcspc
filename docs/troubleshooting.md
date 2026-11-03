# Troubleshooting

Organized by symptom. The [session log](usage/settings-and-logs.md#session-log) at
`%APPDATA%\pymmcore_bh_tcspc\session.log` is the first thing to open: it shows every DLL call
with its return code and every status line, in order.

## Connect fails

**"Could not load spcm64.dll" (or dcc64 / gvd64).**
The DLLs are not in `C:\Program Files (x86)\BH_with_DLL` and not on the system path. Set
`PYMMCORE_BH_DLL_DIR` to the folder containing all three, and make sure Python is 64-bit.

**"no active modules ... locked by another application".**
SPCM, or a crashed program, holds the SPC cards. Close SPCM and connect again; if the lock
is left over from a crashed program, restart the PC. The plugin does not take the cards over
by force.

**"No SPC module detected at all".**
Driver / PCI problem, or the DLL is still locked. Check the cards in BH's own SPCM first.

**DCC-100 "in use" after a Disconnect / Connect cycle.**
Known DLL behavior: after `DCC_close` the card stays "in use" for every later init in the
same process. The plugin unloads `dcc64.dll` on Disconnect to work around it and retries the
init a few times. If it persists, wait a few seconds and Connect again, close SPCM, or restart
napari. Never reclaim the card by force; see [DCC-100](hardware/dcc-100.md).

**"SPC session already open with a different ini file".**
Disconnect before switching between `spcm.ini` and `spcm_sim150.ini`.

**"[section] matches no active module" in the status line.**
A section of `spcm_modules.ini` names a serial number or label that is not among the active
modules. The connect went ahead; fix the section name. The status line lists the known
labels and serials.

## Detectors

**SYNC present but zero CFD counts with outputs "on".**
The DCC overload latch is set: the HV stays off after an overload whatever
`DCC_enable_outputs` says. Reduce the light, press **Clear overload** (or Enable outputs
again).

**Outputs "on" but detectors unpowered, cooler not at its current limit.**
Seen when `DCC_enable_outputs` was called without re-sending the parameters, and after a
forced takeover of an "in use" card. The plugin now re-sends the whole parameter set on
Enable. If it happened after a forced takeover, only a hardware power cycle cured it.

**Cooler current-limit indicator lit.**
Normal operation for a cooled detector; it is not an error.

## Preview and images

**Preview image is empty or shifted.**
The SPC does not see the scan clocks, or the polarity is wrong. The status line after a snap
reports which clocks (pixel / line / frame) the module sees. Check the pixel clock source
(external from the GVD) and the three polarities in the preview settings; the GVD defaults are
active low.

**Preview shows the first fraction of a frame, frozen.**
The SPC sequencer is enabled in Scan In on an SPC-15x module (continuous-flow mode writes
alternating banks and page 0 is never written again). The plugin leaves it disabled; if you
changed `use_sequencer`, switch it off.

**"frame size x bins does not fit the module memory".**
Scan Sync In is limited to 4M words: 256 x 256 with up to 64 bins, 512 x 512 with 16,
128 x 128 with 256. Use fewer bins, a smaller preview frame, or FIFO imaging.

**Preview updates every 2-3 s whatever "Update every" says.**
A cycle is the collection time rounded up to whole scanner frames plus up to one frame of
waiting for the next frame clock; at 512 x 512 that is 2-3 s. Use 256 x 256 or smaller.

**Module arms but never starts measuring; acquisition times out.**
No frame clock reaches the SPC. The timeout message lists the clocks the module saw. Check
the GVD is scanning (scanner panel state) and the clock cabling.

**Acquisition ended with a different number of frames per detector, or an unfinished frame.**
Reported in the status line; the data is kept. Usually one module missed a frame marker.
Check the FIFO usage / overflow report in the same status line and reduce the count rate or
the exposure.

**Counts clipped at 65535 in the .sdt.**
16-bit counts in the file, as SPCM writes them. The status line says how many pixels were
clipped. Enable the `.npz` output for the full uint32 cube.

**A regular comb in the arrival-time histogram.**
ADC differential nonlinearity; make sure `dither_range = 128` is in `spcm.ini`.

**M2's decay sits 0.5 ns later than in SPCM.**
Different TAC offsets per module in SPCM. Put M2's value in `spcm_modules.ini`.

## Point measurement and FCS

**Start refused: "NOT parked".**
Park the beam in the scanner panel first (Park at X/Y, Park at center, or `park_at_pixel`),
or uncheck *only with the beam parked*.

**"correlation cannot keep up" in the status line.**
Above roughly 1E6 counts/s the live correlator falls behind and lengthens its update
interval. The `.spc` keeps every photon; correlate offline with `scripts\correlate_spc.py`.

**Module did not stop by itself after the exposure.**
It is stopped from software after a grace period and the data is kept; the stop note says so.
Check `STOP_ON_TIME` / `COLLECT_TIME` in the log.

## Files

**SPCM 9.82 warns "created in a newer software" or shows nothing.**
The file lacks the setup section or has 2048-byte description blocks. Current files carry a
cloned setup section (`config/spcm_setup_fifo_image.bin` / `spcm_setup_fifo.bin`) and
512-byte blocks; re-save with the current plugin or report the SPCM version.

**`sdtfile` refuses an old per-detector file ("'SPC DLL Data File' not supported").**
Files written before 2026-10-02. Convert with `scripts\merge_sdt.py out.sdt run_M1.sdt run_M2.sdt`.

## napari and the panels

**napari dies with exit code 0xC0000005 on start, about three starts in four.**
napari-micromanager re-docks itself to the top during its first show with fresh napari
settings. Start through `scripts\launch_napari.py` or call `add_micromanager_dock(viewer)`
instead of `add_plugin_dock_widget`, which pins the dock area before the widget is created.

**The control panel is behind napari / not in Alt+Tab.**
It should be its own top-level window. If it opened as a floating dock, open it from
**Plugins > BH Control Panel**, which replaces the dock with the window.

**Settings were not restored.**
The dialog at napari close was answered No, or `PYMMCORE_BH_NO_SAVE_PROMPT` was set. Check
`%APPDATA%\pymmcore_bh_tcspc\panel_settings.json` (or the path in `PYMMCORE_BH_SETTINGS_FILE`).

**"frozen modules" warning from debugpy in the console.**
Harmless; the launch script sets `PYDEVD_DISABLE_FILE_VALIDATION=1` to silence it.

!!! todo
    Add the symptoms seen on the instrument that are not covered here, with the matching
    session-log excerpt for each.
