# Count rates and detectors

The **BH Rates** panel owns the SPC session and the DCC-100 session. Every other panel that
needs the modules (preview, data collection, point measurement) connects through it, so the
rate display keeps running during an acquisition.

## Connecting the SPC modules

Pick the ini files (the `hw` / `sim` buttons set both `spcm.ini` and `dcc100.ini`), press
**Connect**, and one bar-graph panel per active SPC module (M1, M2, ...) appears, styled
after SPCM's rate display: four vertical log-scale bars (10 .. 1e8 counts/s) for SYNC, CFD,
TAC and ADC with the numeric value underneath. The update interval (1 s, 0.5 s, 0.25 s or
0.1 s) sets the DLL's rate integration time (`RATE_COUNT_TIME`). In simulation the DLL
simulates all 32 slots; the panel restricts it to two modules, like the real system.

After connecting, the status line lists the SPC's CFD, SYNC, TAC and dither settings read back
from the module, for comparison with SPCM's system parameters, and what
[`spcm_modules.ini`](../configuration.md#spcm_modulesini) applied. The SYNC state (no SYNC,
SYNC OK, SYNC overload) is shown per module.

## DCC-100 row

The **DCC-100** row connects the detector controller alongside the SPC modules; a failure
there is reported but does not block the rates.

- **Outputs are always off after connecting.**
- **Enable outputs** switches the detector supplies, HV / gain and cooler on for all DCC
  modules; the status line then lists the supplies, gain / HV and cooler values the module
  reports. Enabling also clears the DCC's overload latch, which otherwise keeps the detector
  HV off after an overload even though the outputs are "on".
- **Clear overload** clears the latch on its own, once the light level is reduced.
- Overload and cooler current-limit states are polled with the rates and shown as
  indicators, as in SPCM's DCC panel. The cooler reaching its current limit is normal
  operation. On an overload the DCC hardware itself switches the affected HV off, and the
  status line says so.
- The panel never switches the outputs off by itself, except on Disconnect.

## Disconnecting

**Disconnect** (or closing the panel) switches the outputs off and releases the SPC and DCC
cards, so BH's SPCM software can use them while napari stays open. The scanner panel's own
Disconnect releases the GVD. Both Disconnect buttons ask for confirmation first (default No).
A running preview or acquisition is stopped before the SPC session is closed, because closing
it under a running measurement once left a module dead until a power cycle. Disconnect also
unloads the DCC DLL from the process and Connect loads it again (see
[DCC-100](../hardware/dcc-100.md)).

## Status line and log

Every status line of the panel is also written to the
[session log](settings-and-logs.md#session-log); the status line names the file after
Connect.

!!! todo
    Add a screenshot of the rates column with two modules connected and the DCC outputs
    enabled, and note the count rates considered normal on the instrument.
