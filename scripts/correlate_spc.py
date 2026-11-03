"""Correlate the photon stream of point .spc files: G(tau) - 1 per file and M1 x M2.

    .venv\\Scripts\\python.exe scripts\\correlate_spc.py point_M1.spc [point_M2.spc] [options]

Options:
    --max-lag S        longest lag in seconds (default 10)
    --channels N       channels per octave (default 16)
    --csv PATH         where to write the table (default: next to the first file, <stem>_fcs.csv)
    --no-cross         skip the cross-correlation of two files
    --png PATH         save the plot (matplotlib) instead of showing it
    --no-plot          only write the .csv and print a summary

The .spc files are the ones the point measurement writes (header word + raw
32-bit FIFO words, decoded by ``pymmcore_bh_tcspc.spc_file``); SPCM's own
FIFO files have the same layout. The plot uses matplotlib when it is
installed, otherwise a pyqtgraph window.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

from pymmcore_bh_tcspc.fcs import FCSCurve, MultiTauCorrelator, save_fcs_csv
from pymmcore_bh_tcspc.spc_file import read_spc


def correlate_files(
    paths: list[Path], max_lag_s: float = 10.0, channels: int = 16, cross: bool = True
) -> tuple[list[FCSCurve], list[str]]:
    """Autocorrelation per file (label = the M<n> in the file name, else the stem) and the cross of the first two."""
    curves: list[FCSCurve] = []
    notes: list[str] = []
    streams: list[tuple[str, np.ndarray, float]] = []
    for p in paths:
        f = read_spc(p)
        label = next((part for part in p.stem.split("_") if len(part) >= 2 and part[0] == "M" and part[1:].isdigit()), p.stem)
        t = f.times
        tick = f.header.tick_s
        notes.append(
            f"{p.name}: {f.words.size} words, {t.size} photons, {f.entries.size - f.photons.size} markers / invalid, "
            f"{f.overflow_entries} overflow counters, tick {tick * 1e9:.4g} ns, span {(t[-1] - t[0]) * tick if t.size else 0:.4g} s"
        )
        c = MultiTauCorrelator(tick, channels, max_lag_s, labels=(label,))
        c.add(t)
        curves.append(c.result(label=label))
        streams.append((label, t, tick))
    if cross and len(streams) >= 2:
        (la, ta, tick_a), (lb, tb, tick_b) = streams[0], streams[1]
        if tick_a == tick_b:
            c = MultiTauCorrelator(tick_a, channels, max_lag_s, n_streams=2, labels=(la, lb))
            c.add(ta, stream=0)
            c.add(tb, stream=1)
            cur = c.result(label=f"{la}x{lb}")
            cur.extra["modules"] = (0, 1)
            curves.append(cur)
        else:
            notes.append(f"no cross-correlation: macro-time ticks differ ({tick_a} s vs {tick_b} s)")
    return curves, notes


def plot_curves(curves: list[FCSCurve], png: Path | None, title: str) -> None:
    try:
        import matplotlib

        if png is not None:
            matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        fig, ax = plt.subplots(figsize=(7, 4.5))
        for c in curves:
            ok = np.isfinite(c.G)
            ax.semilogx(c.lag_s[ok], c.G[ok], label=c.label, lw=1, ls="--" if "x" in c.label else "-")
        ax.set_xlabel("lag (s)")
        ax.set_ylabel("G(tau) - 1")
        ax.set_title(title)
        ax.grid(True, which="both", alpha=0.3)
        ax.legend()
        fig.tight_layout()
        if png is not None:
            fig.savefig(png, dpi=120)
            print(f"plot saved to {png}")
        else:
            plt.show()
        return
    except ImportError:
        pass
    import pyqtgraph as pg
    from qtpy.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)
    pg.setConfigOptions(antialias=False)
    w = pg.PlotWidget(title=title)
    w.setLogMode(x=True, y=False)
    w.setLabel("bottom", "lag", units="s")
    w.setLabel("left", "G(tau) - 1")
    w.showGrid(x=True, y=True, alpha=0.3)
    w.addLegend()
    colors = ("#4fc34f", "#5a86ff", "#c8c8c8", "#e0574d")
    for i, c in enumerate(curves):
        w.plot(c.lag_s, c.G, name=c.label, pen=pg.mkPen(colors[i % len(colors)], width=1), connect="finite")
    if png is not None:
        from pyqtgraph.exporters import ImageExporter

        w.resize(900, 560)
        w.show()
        app.processEvents()
        ImageExporter(w.plotItem).export(str(png))
        print(f"plot saved to {png}")
        w.close()
    else:
        w.resize(900, 560)
        w.show()
        app.exec()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", type=Path, help=".spc file(s): M1 [M2]")
    ap.add_argument("--max-lag", type=float, default=10.0)
    ap.add_argument("--channels", type=int, default=16)
    ap.add_argument("--csv", type=Path, default=None)
    ap.add_argument("--no-cross", action="store_true")
    ap.add_argument("--png", type=Path, default=None)
    ap.add_argument("--no-plot", action="store_true")
    args = ap.parse_args(argv)
    for p in args.files:
        if not p.exists():
            print(f"{p}: not found")
            return 1
    curves, notes = correlate_files(args.files, args.max_lag, args.channels, cross=not args.no_cross)
    for line in notes:
        print(line)
    for c in curves:
        ok = np.isfinite(c.G)
        first = c.G[ok][:1]
        print(
            f"{c.label}: {int(ok.sum())} of {c.G.size} lags defined, photons {'/'.join(str(n) for n in c.photons)}, "
            f"duration {c.duration_s:.4g} s" + (f", G(first lag) - 1 = {first[0]:.4g}" if first.size else "")
        )
    out = args.csv or args.files[0].with_name(args.files[0].stem + "_fcs.csv")
    same = [c for c in curves if c.lag_s.shape == curves[0].lag_s.shape and np.allclose(c.lag_s, curves[0].lag_s)]
    save_fcs_csv(out, same, comments=[f"from {', '.join(p.name for p in args.files)}"] + notes)
    print(f"wrote {out} ({len(same)} curve(s))")
    if not args.no_plot:
        plot_curves(curves, args.png, ", ".join(p.name for p in args.files))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
