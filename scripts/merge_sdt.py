"""Combine per-detector FIFO-image .sdt files into one file, the way SPCM saves them.

    .venv\\Scripts\\python.exe scripts\\merge_sdt.py out.sdt run_M1.sdt run_M2.sdt

Up to 2026-10-02 the plugin wrote one .sdt per detector, with an
identification line that the ``sdtfile`` package (and so pyTCSPC) refuses
("'SPC DLL Data File' not supported"). This rewrites such files as a single
.sdt with one data block per detector, in the order given, and the
identification framed the way SPCM writes it. Counts and the measurement
description of every input file are carried over unchanged; the inputs are
not modified. Files written by the current plugin do not need this.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from pymmcore_bh_tcspc.sdt import fifo_image_part, read_image_block, read_sdt, write_fifo_images_sdt


def part_from_file(path: Path) -> list[dict]:
    """One writer part per data block of ``path``, described by its own measurement block."""
    s = read_sdt(path)
    parts = []
    for block in s.blocks:
        m = s.meas_infos[int(block.header["meas_desc_block_no"])]
        cube = read_image_block(path, block, m)
        rates = {}
        for key in ("sync", "cfd", "tac", "adc"):
            lo, hi = float(m["StopInfo"][f"min_{key}_rate"]), float(m["StopInfo"][f"max_{key}_rate"])
            if lo >= 0 and hi >= 0:  # -1 = not recorded
                rates[key] = (lo, hi)
        parts.append(
            fifo_image_part(
                cube,
                m,
                module_index=int(m["FCSInfo"]["mod"]),
                mt_clock_0p1ns=int(m["FCSInfo"]["mt_resol"]),
                photons=int(m["FCSInfo"]["calc_photons"]),
                frames=int(m["HISTInfo"]["fida_points"]),
                lines=int(m["HISTInfo"]["filda_points"]),
                collect_time_s=float(m["col_t"]),
                end_time_s=float(m["FCSInfo"]["end_time"]),
                frame_time_s=float(m["HISTInfoExt"]["frame_time"]),
                line_time_s=float(m["HISTInfoExt"]["line_time"]),
                pixel_time_s=float(m["HISTInfoExt"]["pixel_time"]),
                first_frame_time_s=float(m["HISTInfoExt"]["first_frame_time"]),
                polarity=(int(m["polarity_l"]), int(m["polarity_f"]), int(m["polarity_p"])),
                pixel_markers=bool(int(m["pix_clk"])),
                scan_clocks=int(m["StopInfo"]["flags"]) & 0x7,
                overruns=int(m["FCSInfo"]["overruns"]),
                rates=rates or None,
            )
        )
    return parts


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    out, inputs = Path(argv[1]), [Path(a) for a in argv[2:]]
    if out.exists():
        print(f"{out} exists already; choose another name")
        return 1
    parts = [p for path in inputs for p in part_from_file(path)]
    first = parts[0]["meas"]
    try:  # keep the acquisition time of the first input
        when = datetime.strptime(
            first["date"].item().rstrip(b"\x00").decode() + " " + first["time"].item().rstrip(b"\x00").decode(),
            "%Y-%m-%d %H:%M:%S",
        )
    except ValueError:
        when = None
    write_fifo_images_sdt(out, parts, contents=f"Merged from {', '.join(p.name for p in inputs)}", when=when)
    print(f"wrote {out}: " + ", ".join(f"M{p['module_index'] + 1} {int(p['cube'].sum()):,} photons" for p in parts))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
