# Live panel

The **BH Live** panel (right column of the control panel) shows, for every module, an
intensity trace, the arrival-time histogram of all photons regardless of position and, during
a point measurement with FCS, the correlation curves. Any acquisition that extracts photons
(TCSPC data collection, the point measurement, the preview with more than one time bin)
publishes small aggregated snapshots on a shared bus; the panel plots the latest ones, one
curve per SPC module, updated about twice a second.

## Plots

- **Intensity trace**: photons per bin, or counts/s, over the last N seconds. The trace bin
  setting is used by the next acquisition.
- **Arrival-time histogram**: with the acquisition's number of time bins; linear or log
  scale.
- **FCS**: `G(tau) - 1` per module and the M1 x M2 cross-correlation on a log lag axis,
  while a point measurement with FCS runs.

## Settings

| Setting | Effect |
|---------|--------|
| Window (s) | length of the intensity trace |
| Trace bin (s) | bin width of the trace; applied to the next acquisition |
| Log histogram | log scale for the arrival-time histogram |
| Rate units | counts/s instead of photons per bin |
| Show FCS | third plot visible |

They are [remembered](settings-and-logs.md) under the `live` section.

!!! todo
    Add a screenshot of the live panel during a point measurement with FCS, and describe
    the colors (M1 green, M2 blue, matching the napari layer colormaps).
