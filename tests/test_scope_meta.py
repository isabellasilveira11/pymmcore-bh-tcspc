"""Scope metadata providers: values land in point / image results and their .npz files."""

from __future__ import annotations

import logging

import numpy as np
import pytest

from pymmcore_bh_tcspc import scope_meta
from pymmcore_bh_tcspc.fifo_imaging import FifoImage, FifoImagingConfig, save_cube_npz
from pymmcore_bh_tcspc.point_fifo import PointConfig, PointResult, save_point_npz


@pytest.fixture
def provider():
    state = {"hwp_angle_deg": 66.0, "power_mW_est": 29.477, "calibration": "power_x.json"}
    fn = lambda: dict(state)  # noqa: E731
    scope_meta.add_provider(fn)
    yield state
    scope_meta.remove_provider(fn)


def _point_result() -> PointResult:
    return PointResult(
        hist={0: np.arange(8, dtype=np.uint32)}, trace={0: np.zeros(4, np.uint32)}, trace_bin_s={0: 1e-3},
        photons={0: 28}, overruns={0: 0}, fifo_overflow=False, elapsed_s=1.0, config=PointConfig(exposure_s=1.0),
    )


def test_snapshot_without_providers_is_empty():
    assert scope_meta.snapshot() == {}
    assert _point_result().scope == {}


def test_point_npz_has_scope_fields(tmp_path, provider, caplog):
    with caplog.at_level(logging.INFO, logger="pymmcore_bh_tcspc.acq"):
        res = _point_result()
    assert res.scope == {"hwp_angle_deg": 66.0, "power_mW_est": 29.477, "calibration": "power_x.json"}
    assert "scope state: hwp_angle_deg=66.000, power_mW_est=29.477" in caplog.text
    provider["hwp_angle_deg"] = 40.0  # a later move does not change a result already made
    save_point_npz(tmp_path / "p.npz", res, 0)
    with np.load(tmp_path / "p.npz") as z:
        assert float(z["scope_hwp_angle_deg"]) == 66.0
        assert float(z["scope_power_mW_est"]) == pytest.approx(29.477)
        assert str(z["scope_calibration"]) == "power_x.json"


def test_image_npz_has_scope_fields(tmp_path, provider):
    img = FifoImage(
        cubes={0: np.zeros((2, 2, 4), np.uint32)}, intensity={0: np.zeros((2, 2), np.uint32)}, frames={0: 1},
        photons={0: 0}, photons_total={0: 0}, fifo_overflow=False, elapsed_s=1.0,
        config=FifoImagingConfig(size_x=2, size_y=2, time_bins=4),
    )
    save_cube_npz(tmp_path / "i.npz", img, 0)
    with np.load(tmp_path / "i.npz") as z:
        assert float(z["scope_hwp_angle_deg"]) == 66.0


def test_failing_provider_is_skipped(provider, caplog):
    def broken():
        raise RuntimeError("no core")

    scope_meta.add_provider(broken)
    try:
        assert scope_meta.snapshot()["hwp_angle_deg"] == 66.0
    finally:
        scope_meta.remove_provider(broken)
    assert "provider" in caplog.text


def test_as_text():
    assert scope_meta.as_text({"a": 1.23456, "b": "x", "c": float("nan")}) == "a=1.235, b=x, c=nan"
    assert scope_meta.as_text(None) == ""
