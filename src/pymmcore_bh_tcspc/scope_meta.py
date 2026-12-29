"""Scope state recorded in every saved point / image ``.npz`` (and in the session log).

The TCSPC package does not know the rest of the microscope (excitation power,
filters, ...). A launcher registers *providers*: functions returning a flat
dict of numbers / strings, e.g. ``{"hwp_angle_deg": 66.0, "power_mW_est": 29.5}``.
When a point or image result is made, :func:`snapshot` calls them all and the
values go into the ``.npz`` as ``scope_<key>``, into the ``Contents`` line of the
``.sdt`` info section, and into the session log (flim-gui adds the PowerHWP
angle and the power estimated from the HWP calibration, 2026-12-29).

Providers must be fast and must not touch hardware from the acquisition
thread: return cached values. A provider that raises is logged and skipped;
it never stops a save.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from typing import Any

__all__ = ["add_provider", "remove_provider", "snapshot", "npz_fields", "as_text"]

logger = logging.getLogger("pymmcore_bh_tcspc.acq")
_providers: list[Callable[[], dict[str, Any]]] = []


def add_provider(fn: Callable[[], dict[str, Any]]) -> None:
    if fn not in _providers:
        _providers.append(fn)


def remove_provider(fn: Callable[[], dict[str, Any]]) -> None:
    if fn in _providers:
        _providers.remove(fn)


def _clean(v: Any) -> float | int | str | bool:
    if isinstance(v, (bool, int, str)):
        return v
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return f


def snapshot() -> dict[str, float | int | str | bool]:
    """Values of all providers now (later providers win on a repeated key)."""
    out: dict[str, float | int | str | bool] = {}
    for fn in list(_providers):
        try:
            got = fn() or {}
        except Exception:  # noqa: BLE001
            logger.exception("scope metadata provider %r failed", fn)
            continue
        for k, v in got.items():
            out[str(k)] = _clean(v)
    if out:
        logger.info("scope state: %s", as_text(out))
    return out


def as_text(scope: dict[str, Any] | None) -> str:
    """``hwp_angle_deg=66.000, power_mW_est=29.477`` (empty string for no values)."""
    return ", ".join(
        f"{k}={v:.3f}" if isinstance(v, float) and math.isfinite(v) else f"{k}={v}" for k, v in (scope or {}).items())


def npz_fields(scope: dict[str, Any] | None) -> dict[str, Any]:
    """``{"scope_<key>": value}`` for ``np.savez``."""
    return {f"scope_{k}": v for k, v in (scope or {}).items()}
