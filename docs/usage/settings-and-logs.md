# Remembered settings and session log

## Remembered panel settings

When the napari window is closed, a dialog asks whether to save the current values of all BH
panels (ini paths, scanner offsets / zoom / frame size and timing, park position, preview and
FIFO settings, output folder, ...) and the control panel's window position / size and column
widths. Saved values are restored into the panels the next time they open; the scanner panel
also sends its restored scan settings to the GVD when you connect, so the zoom you had last
time is in force again.

The file is `%APPDATA%\pymmcore_bh_tcspc\panel_settings.json` (`PYMMCORE_BH_SETTINGS_FILE`
overrides the path; `PYMMCORE_BH_NO_SAVE_PROMPT=1` disables the dialog for scripts). Every key
is listed in [configuration](../configuration.md#remembered-panel-settings-panel_settingsjson).

Closing napari also closes every registered BH panel for real, which stops the worker threads
and releases the hardware. napari only hides dock widgets, and a worker thread still running
when Qt tears the widgets down aborts the process before the `atexit` hooks can release the
SPC modules, so the plugin hooks the main window's close event to do this itself.

## Session log

Everything the plugin sends to the three DLLs (init / close, every parameter write with the
value the DLL applied, measurement start / stop with the return code, rate reads, scan start /
stop, park, DCC outputs) and every status line of the panels is written with a timestamp to
`%APPDATA%\pymmcore_bh_tcspc\session.log` (`PYMMCORE_BH_LOG_FILE` overrides the path; 20 MB per
file, three old files kept). When a module stops counting or an acquisition ends oddly, the
lines before it show what was sent to the hardware and when. The rates panel's status line
names the file after Connect.

Loggers: `pymmcore_bh_tcspc.spc` / `.dcc` / `.gvd` for DLL calls, `pymmcore_bh_tcspc.panel` for
what the user did, `.acq` for acquisitions and previews. A launcher can route its own logger
into the same file with `pymmcore_bh_tcspc._log.attach(logger)`.

Example lines:

```
2026-10-14 12:42:03.118 INFO pymmcore_bh_tcspc.spc: SPC_init C:\...\config\spcm.ini
2026-10-14 12:42:03.611 INFO pymmcore_bh_tcspc.spc: SPC_init -> 0
2026-10-14 12:42:03.640 INFO pymmcore_bh_tcspc.spc: SPC_set_parameter M2 TAC_OFFSET = 5.1 -> 5.1
2026-10-14 12:42:09.002 INFO pymmcore_bh_tcspc.dcc: DCC_enable_outputs DCC1 ON
```

!!! todo
    Paste a real excerpt from an acquisition (start, frame markers, stop) so the log format
    can be matched against the troubleshooting page.
