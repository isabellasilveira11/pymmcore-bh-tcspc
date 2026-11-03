# Configuration

The plugin reads four kinds of configuration:

| What | Where | Read by |
|------|-------|---------|
| Vendor ini files (`spcm.ini`, `dcc100.ini`, `gvd120.ini` and their `_sim` variants) | `config/` in the repository, or any path typed into a panel | the BH DLLs at `SPC_init` / `DCC_init` / `GVD_init`; the plugin only passes the path |
| Per-module SPC overrides (`<ini name>_modules.ini`) | next to the ini in use | the plugin, after every `SPC_init` |
| Remembered panel settings (`panel_settings.json`) | `%APPDATA%\pymmcore_bh_tcspc\` | the plugin, when a panel is created |
| Environment variables | process environment | the plugin |

Simulation variants exist for all three ini files so the whole plugin can be developed on a
PC without the cards: `spcm_sim150.ini` is `spcm.ini` with `simulation = 150`,
`dcc100_sim.ini` and `gvd120_sim.ini` likewise. The `hw` / `sim` buttons in the rates panel
set both `spcm.ini` and `dcc100.ini`; the scanner panel has its own pair.

## spcm.ini

The SPC initialization file is handed to `SPC_init` unchanged (encoded as `mbcs`). The file
in `config/` was copied from the 2pscopecontrol repository and matches SPCM's system
parameters on the development instrument. The DLL applies the single `[spc_module]` section
to every module.

Keys the plugin relies on from the ini (it never writes them):

| Key | Meaning | Value in `config/spcm.ini` |
|-----|---------|---------------------------|
| `[spc_base] simulation` | 0 = hardware, 150 = simulate SPC-150 modules | `0` (`150` in `spcm_sim150.ini`) |
| `[spc_base] pci_bus_no`, `pci_card_no` | which cards to initialize (-1 = all) | `-1` |
| `cfd_limit_low`, `cfd_limit_high`, `cfd_zc_level`, `cfd_holdoff` | CFD discriminator | instrument values |
| `sync_zc_level`, `sync_freq_div`, `sync_holdoff`, `sync_threshold` | SYNC input | instrument values |
| `tac_range`, `tac_gain`, `tac_offset`, `tac_limit_low`, `tac_limit_high` | TAC window | instrument values (M2's `tac_offset` differs, see below) |
| `dither_range` | TAC dithering to smooth the ADC comb | `128` (what SPCM used on this system) |
| `rate_count_time` | rate integration time | `1.0`; the rates panel overrides it to match its polling interval |
| `macro_time_clk`, `master_clock` | FIFO macro-time clock | `0`; the point measurement may set `MASTER_CLOCK` |
| `dead_time_comp` | dead-time compensation | `1` in the ini; the scan modes switch it off, as SPCM does |

Keys the acquisitions overwrite at start (their ini values do not matter): `mode`,
`collect_time`, `stop_on_time`, `stop_on_ovfl`, `adc_resolution`, `scan_size_x/y`,
`scan_rout_x/y`, `scan_polarity`, `pixel_clock`, `pixel_time`, `line_compression`,
`ext_pixclk_div`, `scan_borders`, `img_size_x/y`, `img_rout_x/y`, `routing_mode`,
`trigger`, `master_clock`, `macro_time_clk`.

!!! todo
    Go through the remaining `spcm.ini` keys (`mem_bank`, `count_incr`, `adc_zoom`,
    `add_select`, `tac_enable_hold`, `repeat_time`) and state whether the plugin depends on
    their values.

## spcm_modules.ini

The DLL gives every SPC module the same `[spc_module]` values, while SPCM keeps a parameter
set per module. Differences go into the file named `<ini name>_modules.ini` next to whichever
ini is in use (`spcm.ini` -> `spcm_modules.ini`, `spcm_sim150.ini` -> `spcm_sim150_modules.ini`).
One section per module, named by **serial number** (preferred: it follows the card, not the
slot) or by `M1`, `M2`, ...; the keys are the parameter names of `spcm.ini`, every value must
be a number:

```ini
;   Per-module SPC parameters, applied after SPC_init on top of spcm.ini

[3F0707]              ; M2, by serial number
tac_offset = 5.10     ; SPCM runs M2 at 5.10 % and M1 at 5.88 %

[M1]                  ; or by label
cfd_zc_level = -9.83
```

They are applied every time the modules are initialized. After **Connect** the rates
panel's status line shows M1's settings in full and, for every other module, the values that
differ, read back from the module ("M2: TAC offset 5.10%"). A section that matches no active
module, an unknown parameter name, a non-numeric value or a value the DLL refuses is named
there too; the connect goes ahead regardless. Parameters an acquisition sets itself (mode,
collection time, ADC resolution, scan and image sizes, trigger) are overwritten when it
starts, so the file is meant for the detector channel: CFD, SYNC, TAC.

## dcc100.ini

Handed to `DCC_init`. `[dcc_base] simulation` selects hardware (0) or simulation; one
`[dcc_moduleN]` section per card with `active = 1`. The plugin applies these values at
**Enable outputs** by re-sending the whole parameter set; it never changes them:

| Key | Meaning |
|-----|---------|
| `c1_p5V`, `c1_m5V`, `c1_p12V` | connector 1 supplies on / off |
| `c1_gain_HV` | connector 1 gain / HV in % of the EEPROM limit |
| `c2_p5V`, `c2_m5V`, `c2_p12V`, `c2_digout` | connector 2 (unused on the instrument) |
| `c3_p5V`, `c3_m5V`, `c3_p12V` | connector 3 supplies |
| `c3_cooling`, `c3_coolVolt`, `c3_coolCurr` | connector 3 cooler on / off, voltage, current limit |
| `c3_gain_HV` | connector 3 gain / HV |

## gvd120.ini

Handed to `GVD_init`. `[gvd_base] simulation` and one `[gvd_moduleN]` section per card.
The scanner panel and the Micro-Manager devices write `frame_size`, `zoom_factor`,
`offset_x`, `offset_y`, `park_offs_x`, `park_offs_y`, `scan_type`, `scan_rate`, `line_time`,
`limit_scan`, `frame_counter`; the image acquisition writes `limit_scan` and `scan_trigger`.
The remaining keys are applied once at init and left alone: `lasers_active`, `multiplex`,
`scan_polarity`, `l1_power`, `l2_power`, `rect_zoom_x`, `rect_zoom_y`, `park_center`,
`dcs_ctrl`.

!!! todo
    State the `dcs_ctrl` word and the laser-related keys that are correct for the
    instrument, and whether `scan_polarity` must match the SPC's `scan_polarity`.

## Remembered panel settings (panel_settings.json)

When the napari window is closed, a dialog asks whether to save the current values of all BH
panels. The file is `%APPDATA%\pymmcore_bh_tcspc\panel_settings.json` (an older install's file
in the `pymmcore_bh_plugin` folder, the name before the repository rename, is read if the
new one does not exist). It is a JSON object with one
section per panel; a missing key keeps the panel's default. Annotated example:

```json
{
  "rates": {
    "spcm_ini": "C:\\...\\config\\spcm.ini",    // path shown in the rates panel
    "dcc_ini": "C:\\...\\config\\dcc100.ini",
    "interval_ms": 500                           // rate polling interval: 1000, 500, 250 or 100
  },
  "scanner": {
    "ini_file": "C:\\...\\config\\gvd120.ini",
    "offset_x": 0.0, "offset_y": 0.0,            // % of the full scan range
    "zoom": 1.0,
    "frame_size": 512,                           // pixels, power of two 16 .. 4096
    "scan_type": 0,                              // 0 = frame, 1 = single line
    "scan_rate": 0,                              // 0 = auto (fastest), 1 = use line_time
    "line_time": 0.001,                          // s
    "limit_scan": 0,                             // 0 continuous, 1 N frames, 2 N frames on trigger
    "frame_count": 1,
    "park_x": 0.0, "park_y": 0.0                 // park position, %
  },
  "preview": {
    "frame_size": 256,
    "time_bins_bits": 4,                         // ADC resolution in bits (16 bins)
    "collect_s": 0.27,                           // "Update every"
    "restart_s": 0.27,                           // "Restart every" (0 = accumulate)
    "external_pixel_clock": true,
    "pol_pixel": false, "pol_line": false, "pol_frame": false,   // true = active high
    "auto_contrast": true
  },
  "fifo": {
    "format": "fifo_image",                      // or "fifo"
    "time_bins": 256,
    "frames": 10,
    "exposure_mode": "frames",                   // or "time"
    "exposure_s": 15.0,
    "trigger": 0,                                // 0 none, 1 EXT falling, 2 EXT rising
    "trigger_scanner": false,                    // "scanner waits too"
    "pixel_markers": true,                       // false = macro time / pixel time
    "pol_pixel": false, "pol_line": false, "pol_frame": false
  },
  "point": {
    "exposure_s": 10.0,
    "hist_bins": 256,
    "require_parked": true,                      // "only with the beam parked"
    "fcs": true,
    "fcs_max_lag_s": 10.0
  },
  "live": {
    "window_s": 30.0,                            // trace length
    "trace_bin_s": 0.1,
    "log_hist": false,
    "rate_units": false,                         // counts/s instead of photons per bin
    "show_fcs": true
  },
  "output": {                                    // the shared Output box of the control panel
    "folder": "C:\\Users\\me\\Documents\\bh_tcspc",
    "base_name": "bh",
    "save_sdt": true, "save_npz": false, "save_spc": false
  },
  "control_panel": {
    "geometry": [100, 100, 1600, 900],           // x, y, width, height of the window
    "columns": [500, 600, 500],                  // splitter sizes
    "left_rows": [300, 600],
    "left_tab": 0                                // 0 image measurement, 1 point measurement
  }
}
```

A panel used on its own (as a napari dock) keeps the `output` keys inside its own section
(`fifo` or `point`) instead of the shared `output` section. The scanner panel sends its
restored scan settings to the GVD when you connect, so the zoom from last time is in force
again.

## Environment variables

| Variable | Effect | Default |
|----------|--------|---------|
| `PYMMCORE_BH_DLL_DIR` | folder holding `spcm64.dll`, `dcc64.dll`, `gvd64.dll` | the `BH_with_DLL` vendor layout, then the system search path |
| `PYMMCORE_BH_LOG_FILE` | path of the session log | `%APPDATA%\pymmcore_bh_tcspc\session.log` |
| `PYMMCORE_BH_SETTINGS_FILE` | path of the remembered panel settings | `%APPDATA%\pymmcore_bh_tcspc\panel_settings.json` |
| `PYMMCORE_BH_NO_SAVE_PROMPT` | set to `1` to skip the "save settings?" dialog and answer Yes to the Disconnect confirmations (scripts, tests) | unset |
| `APPDATA` | base folder for the two files above (home directory if unset) | set by Windows |
| `NAPARI_CONFIG` | napari's own settings file; the test suite points it at a temporary file | unset |
| `PYDEVD_DISABLE_FILE_VALIDATION` | set by the launch script to silence a debugger warning | - |
