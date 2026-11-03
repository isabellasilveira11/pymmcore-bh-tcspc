# Safety

!!! danger "Read before connecting hardware"
    The plugin has no hardware interlocks of its own. It can switch detector supplies and HV
    on, run the scanner and leave the beam parked on one spot. The authors accept no
    liability for damage to detectors, TCSPC modules, the detector controller, the scanner or
    anything connected to them.

## Detector protection (DCC-100)

- **Outputs are off after every connect.** `DCC_init` leaves them disabled and the plugin
  re-sends "off". Nothing is powered until you press **Enable outputs** in the rates panel.
- **Nothing enables the outputs automatically.** Not the preview, not an acquisition, not a
  restored setting. Only the button does.
- **Disconnect, closing the panel and closing napari switch the outputs off** before the
  session ends.
- **Overload**: the DCC hardware switches the affected HV off on an overload and latches
  it. The rates panel shows the overload and cooler current-limit indicators with every rate
  poll. Reduce the light level before pressing **Clear overload**; **Enable outputs** also
  clears the latch.
- **No forced takeover.** A DCC card that reports itself "in use" is not reclaimed with
  `force_use`: on the instrument that left both detectors unpowered while the outputs read
  "on", and the cooled detector stayed dark until a power cycle.

!!! todo
    State the gain / HV limits stored in the DCC EEPROM for the detectors on the instrument,
    and the ambient light conditions under which outputs may be enabled.

## Laser

The plugin does not control the laser. The GVD-120's laser outputs (`lasers_active`,
`l1_power`, `l2_power` in `gvd120.ini`) are applied by the DLL at init and never changed by
the plugin.

!!! todo
    Confirm whether the GVD laser outputs are wired to anything on the instrument, and
    document the shutter / blanking procedure expected before a preview or scan starts.

## Beam parking

A point measurement keeps the beam parked on one spot for the whole exposure. The plugin does
not limit exposure time or power. Starting is refused while the beam is not parked unless
*only with the beam parked* is unchecked.

## TCSPC modules (SPC-150)

- **Disconnect asks for confirmation** (default No) and stops any running preview or
  acquisition first. Closing the DLL while a module was measuring left a module not counting
  at all, in SPCM too, until the hardware was power-cycled.
- `SPC_init` **locks the cards**. Close SPCM before connecting, and Disconnect before using
  SPCM. Modules "in use" by another process are reported, never taken over with
  `force_use`: doing so while SPCM ran left the cards unusable for both.
- The module memory limit (4M words) and the valid ADC resolutions are enforced in the UI and
  by the DLL; an invalid combination is refused, not silently clipped.

## Data

- An exposure is never thrown away by a timeout: if the ending frame marker does not arrive,
  the modules are stopped and what was collected is saved with a warning.
- **Abort** drops the data of the running measurement; **Stop** / **Stop scan** keep it.
- `.sdt` image files clip counts at 65535 per pixel and time bin; the panel reports how many
  were clipped. Use the `.npz` (uint32) if that matters.
- Before every start the FIFO is read and discarded and after every stop it is drained, so a
  run cannot contain photons from the previous one.

## Irreversible or hard-to-undo actions

| Action | Consequence |
|--------|-------------|
| Enable outputs with the room lit | detector overload; HV switched off by the DCC until cleared; possible detector damage |
| Disconnect under a running measurement (confirmed) | historically a dead module until power cycle; the plugin now stops the modules first |
| Abort | the running measurement's data is lost |
| Forced takeover of "in use" cards | not done by the plugin; left the hardware unusable on the instrument |
| Closing napari | releases all hardware, disconnects, offers to overwrite `panel_settings.json` |
