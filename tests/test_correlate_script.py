"""scripts/correlate_spc.py on synthetic point .spc files."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np

from pymmcore_bh_tcspc.fcs import correlate
from pymmcore_bh_tcspc.spc import PHOTON_DTYPE
from pymmcore_bh_tcspc.spc_file import encode_fifo_words

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "correlate_spc.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("correlate_spc", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _write_spc(path: Path, times: np.ndarray, header: int = 0xA00000FA) -> None:
    e = np.zeros(times.size, dtype=PHOTON_DTYPE)
    e["mtime"] = times
    e["micro_time"] = 1000
    path.write_bytes(np.array([header], dtype="<u4").tobytes() + encode_fifo_words(e).astype("<u4").tobytes())


def test_script_writes_csv_and_summary(tmp_path, capsys):
    rng = np.random.default_rng(21)
    t1 = np.cumsum(rng.integers(1, 2000, size=20000)).astype(np.int64)
    t2 = np.cumsum(rng.integers(1, 2000, size=20000)).astype(np.int64)
    p1, p2 = tmp_path / "spot_20261014_M1.spc", tmp_path / "spot_20261014_M2.spc"
    _write_spc(p1, t1)
    _write_spc(p2, t2)
    mod = _load_script()
    assert mod.main([str(p1), str(p2), "--max-lag", "0.05", "--no-plot"]) == 0
    out = capsys.readouterr().out
    assert "M1:" in out and "M2:" in out and "M1xM2:" in out and "wrote" in out
    csv = tmp_path / "spot_20261014_M1_fcs.csv"
    assert csv.exists()
    lines = csv.read_text().splitlines()
    header = next(line for line in lines if not line.startswith("#"))
    assert header == "lag_s,G_M1,G_M2,G_M1xM2"
    data = np.genfromtxt(csv, delimiter=",", comments="#", skip_header=lines.index(header) + 1)
    ref = correlate(t1, 25e-9, max_lag_s=0.05)
    np.testing.assert_allclose(data[:, 0], ref.lag_s, rtol=1e-6)
    np.testing.assert_allclose(data[:, 1], ref.G, rtol=1e-6, equal_nan=True)
    # one file, explicit csv path, no cross
    out_csv = tmp_path / "one.csv"
    assert mod.main([str(p1), "--csv", str(out_csv), "--no-plot", "--no-cross", "--max-lag", "0.01"]) == 0
    assert "lag_s,G_M1" in out_csv.read_text().splitlines()
    assert mod.main([str(tmp_path / "missing.spc"), "--no-plot"]) == 1


def test_script_plot_to_png(tmp_path, qtbot):
    """Without matplotlib the plot goes through pyqtgraph's exporter (a QApplication exists under pytest-qt)."""
    rng = np.random.default_rng(22)
    t = np.cumsum(rng.integers(1, 500, size=5000)).astype(np.int64)
    p = tmp_path / "x_M1.spc"
    _write_spc(p, t)
    mod = _load_script()
    png = tmp_path / "curve.png"
    assert mod.main([str(p), "--png", str(png), "--max-lag", "0.01", "--csv", str(tmp_path / "c.csv")]) == 0
    assert png.exists() and png.stat().st_size > 1000
