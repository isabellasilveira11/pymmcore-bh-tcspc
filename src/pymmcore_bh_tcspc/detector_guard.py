"""Background watchdog that switches the detector off when it is in danger.

Started by :meth:`DCC.enable_outputs` whenever an output goes on and stopped when
all outputs are off, so it protects bench scripts and the GUI alike. Every
``period_s`` it checks:

* the DCC overload latch of every module with outputs enabled;
* the detector count rate (CFD / CH1-3, the largest of the open SPC modules)
  against ``max_rate``.

Either one calls :meth:`DCC.emergency_off` (gain 0, outputs off) and stops the
watchdog; the reason is kept in ``DCC.last_trip`` for the GUI to show.

Rates come from ``SPC.last_rates``, which every rate poller (the rates panel,
point and imaging acquisitions) refreshes. ``SPC_read_rates`` restarts the DLL's
integration, so the guard only reads the card itself when nobody else has for
``STALE_S`` seconds. With no SPC session open the rate check is skipped and only
the overload latch is watched.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

from ._log import log

_log = log.getChild("guard")

__all__ = ["DetectorGuard"]


class DetectorGuard:
    STALE_S = 1.5  # read the rates ourselves when the shared value is older than this

    def __init__(
        self,
        dcc,
        max_rate: float = 5e6,
        period_s: float = 0.2,
        rate_source: Callable[[], float | None] | None = None,
    ):
        self.dcc = dcc
        self.max_rate = float(max_rate)
        self.period_s = float(period_s)
        self._rate_source = rate_source
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.checks = 0
        self.last_rate: float | None = None

    # ------------------------------------------------------------------ #
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="DetectorGuard", daemon=True)
        self._thread.start()
        _log.info("detector guard started (overload latch, rate limit %.3g /s, every %.2f s)",
                  self.max_rate, self.period_s)

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2.0)
        if t is not None:
            _log.info("detector guard stopped")
        self._thread = None

    # ------------------------------------------------------------------ #
    def _run(self) -> None:
        while not self._stop.wait(self.period_s):
            try:
                reason = self.check()
            except Exception as e:  # a failing read is itself a reason to stop
                reason = f"guard could not read the hardware: {e}"
            if reason:
                self._stop.set()
                self.dcc.emergency_off(reason)
                return

    def check(self) -> str | None:
        """One round of checks; returns the trip reason or ``None``."""
        self.checks += 1
        for m in self.dcc.active_modules:
            if not self.dcc.outputs_enabled(m.index):
                continue
            ovl = self.dcc.overload_state(m.index)
            if ovl:
                where = ", ".join(n for b, n in ((1, "connector 1"), (2, "connector 3")) if ovl & b) or f"0x{ovl:02x}"
                return f"{m.label} overload ({where})"
        rate = self.detector_rate()
        self.last_rate = rate
        if rate is not None and rate > self.max_rate:
            return f"detector rate {rate:.3g} /s above the {self.max_rate:.3g} /s limit"
        return None

    def detector_rate(self) -> float | None:
        if self._rate_source is not None:
            return self._rate_source()
        from .spc import SPC

        spc = SPC._instance
        if spc is None or not getattr(spc, "is_open", False):
            return None
        now = time.monotonic()
        best = None
        for m in spc.active_modules:
            entry = spc.last_rates.get(m.index)
            if entry is None or now - entry[0] > self.STALE_S:
                try:
                    if spc.read_rates(m.index) is not None:
                        entry = spc.last_rates.get(m.index)
                except Exception:
                    pass
            if entry is None or now - entry[0] > 2 * self.STALE_S + 1.0:
                continue
            r = entry[1]
            val = max(r.cfd, r.tac, r.adc)
            best = val if best is None else max(best, val)
        return best
