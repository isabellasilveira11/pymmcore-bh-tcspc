# Changelog

The repository had no changelog before the documentation site was added; this page starts
one. Dates refer to the notes in the code and README.

## Unreleased

- Documentation site (Zensical + mkdocstrings), GitHub Pages workflow, docs build check in CI.

## 0.0.1

Initial state of the plugin as imported into this repository.

- Live SYNC / CFD / TAC / ADC rates of every SPC module; DCC-100 outputs, overload and cooler
  indicators.
- GVD-120 scanner panel and `BH-Scanner` / `BH-Park` pymmcore-plus devices.
- Scan Sync In preview and Snap.
- FIFO / FIFO-image acquisition binned into `(Y, X, T)` cubes; `.sdt` output in SPCM 9.82's
  FIFO-image layout (one file for all detectors since 2026-10-02; `scripts/merge_sdt.py` for
  older per-detector files).
- Point measurement with the parked beam, live multi-tau auto- and cross-correlation, `.spc`
  and `_fcs.csv` output; `scripts/correlate_spc.py` for offline correlation.
- Control-panel window, remembered panel settings, session log.

!!! todo
    Reconstruct the earlier history (2pscopecontrol, pymmcore-bh-tcspc) if it matters, and
    tag releases from here on so the changelog can follow them.
