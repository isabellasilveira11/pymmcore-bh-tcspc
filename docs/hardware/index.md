# Supported hardware

The plugin was developed and tested on one instrument: two SPC-150 modules, one DCC-100 and
one GVD-120 in the same PC, driven through BH's 64-bit DLLs. Everything else in the table
is inferred from the vendor headers and has not been exercised.

## Hardware matrix

| Device | Micro-Manager adapter | Tested firmware / driver | Status | Known issues |
|--------|-----------------------|--------------------------|--------|--------------|
| [SPC-150](spc-150.md) (x2) | none; `spcm64.dll` via `ctypes` | SPCM DLL 5.0.0 headers; SPCM 9.82 file layout | tested | Sequencer must stay off in Scan In. Closing the DLL under a running measurement left a module dead until power cycle. SPCM cannot use the cards while the plugin is connected. |
| [DCC-100](dcc-100.md) | none; `dcc64.dll` via `ctypes` | see todo | tested | Card reports "in use" after `DCC_close` in the same process; the DLL is unloaded on Disconnect to work around it. Forced takeover left detectors unpowered. |
| [GVD-120](gvd-120.md) | pure-Python `BH-Scanner` and `BH-Park` devices (pymmcore-plus `UniMMCore`) | see todo | tested | Pixel to park-offset mapping not verified against a real image. Simulated scanner never reports the end of a sequence. |
| Other SPC-15x / SPC-16x modules | as above | not tested | untested | The code paths follow the SPC-15x branches of the vendor headers. |
| GVD-140 | as above | not tested | untested | Recognized by the module enumeration only. |
| DPC-230, SPC-130, SPC-830, SPC-930 | - | - | unsupported | Different parameter sets and modes; not handled. |

!!! todo
    Fill in the tested firmware (FPGA) versions of the SPC-150 and GVD-120 (`SPC_get_version`
    / `GVD_get_version` report them; the session log prints them after Connect), the DCC-100
    serial / revision, and the installed BH driver package version.

## How the pieces connect

- The **GVD-120** scans the beam and emits pixel, line and frame clocks. These go to the
  **SPC-150** scan-clock inputs, which is what both the Scan Sync In preview and the
  FIFO-image acquisition rely on.
- The **DCC-100** powers the detectors (supplies, HV / gain, cooler on connector 3). The plugin
  never switches its outputs on by itself.
- With two SPC modules, M1 is the trigger-bus master and M2 the slave, so an external start
  trigger reaches both.

!!! todo
    Add a cabling diagram (which GVD outputs feed which SPC inputs, where the external
    trigger enters, which DCC connectors drive which detector).

## What the DLLs lock

`SPC_init` locks every SPC module it initializes. BH's own SPCM software cannot use the cards
while the plugin is connected, and vice versa. **Disconnect** in the rates panel releases the
SPC and DCC cards; **Disconnect** in the scanner panel releases the GVD, so SPCM can be used
while napari stays open.
