"""pymmcore-plus (UniMMCore) devices exposing the GVD-120 scanner to Micro-Manager.

Two pure-Python devices share one :class:`~pymmcore_bh_tcspc.gvd.GVD` session:

* :class:`GVDScannerDevice` - a generic device whose properties are the scan
  parameters (offset, zoom, frame size, timing, frame limit) plus read-only
  timing computed by the DLL. Properties are applied to the hardware
  immediately; the scan curve is (re)loaded lazily before a scan starts.
* :class:`GVDParkStageDevice` - an XY stage whose "position" is the beam
  park position in % of the full scan range. This lets napari-micromanager's
  stage widget and MDA position lists drive point measurements.

Load them with::

    core = UniMMCore()
    core.loadPyDevice("BH-Scanner", GVDScannerDevice())
    core.loadPyDevice("BH-Park", GVDParkStageDevice())
    core.initializeAllDevices()
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pymmcore_plus.experimental.unicore import GenericDevice, XYStageDevice, pymm_property

from ..gvd import FRAME_SIZES, GVD, GVDParam, decode_frame_size

if TYPE_CHECKING:
    from ..gvd import ScanInfo

__all__ = ["GVDParkStageDevice", "GVDScannerDevice"]


class _GVDBacked:
    """Mixin: resolve the GVD session and module index at initialize time."""

    def __init__(self, gvd: GVD | None = None, module: int | None = None) -> None:
        self._gvd = gvd if gvd is not None else GVD.instance()
        self._requested_module = module
        self._mod = -1

    def _open(self) -> None:
        mods = self._gvd.open()
        if self._requested_module is None:
            self._mod = mods[0].index
        elif any(m.index == self._requested_module for m in mods):
            self._mod = self._requested_module
        else:
            raise RuntimeError(f"GVD module {self._requested_module} is not active")

    @property
    def gvd(self) -> GVD:
        return self._gvd

    @property
    def module(self) -> int:
        return self._mod


class GVDScannerDevice(_GVDBacked, GenericDevice):
    """Scan-area and timing parameters of the GVD-120 as Micro-Manager properties."""

    def __init__(self, gvd: GVD | None = None, module: int | None = None) -> None:
        _GVDBacked.__init__(self, gvd, module)
        GenericDevice.__init__(self)

    def initialize(self) -> None:
        self._open()

    def shutdown(self) -> None:
        # The session is shared with the widgets; nothing to release here.
        pass

    def description(self) -> str:
        return "Becker & Hickl GVD-120 scanner (offset / zoom / frame size / timing)"

    def busy(self) -> bool:
        return False

    # ------------------------------------------------------------------ #
    # scan area
    # ------------------------------------------------------------------ #
    @pymm_property(limits=(-100.0, 100.0))
    def offset_x(self) -> float:
        """Offset of the scanned area center from the full-range center, X (%)."""
        return self._gvd.get_parameter(self._mod, GVDParam.OFFSET_X)

    @offset_x.setter
    def offset_x(self, value: float) -> None:
        self._gvd.set_parameter(self._mod, GVDParam.OFFSET_X, value)

    @pymm_property(limits=(-100.0, 100.0))
    def offset_y(self) -> float:
        """Offset of the scanned area center from the full-range center, Y (%)."""
        return self._gvd.get_parameter(self._mod, GVDParam.OFFSET_Y)

    @offset_y.setter
    def offset_y(self, value: float) -> None:
        self._gvd.set_parameter(self._mod, GVDParam.OFFSET_Y, value)

    @pymm_property(limits=(1.0, 1024.0))
    def zoom(self) -> float:
        """Zoom factor (full scan amplitude / zoom). The DLL clamps it by frame size."""
        return self._gvd.get_parameter(self._mod, GVDParam.ZOOM_FACTOR)

    @zoom.setter
    def zoom(self, value: float) -> None:
        self._gvd.set_parameter(self._mod, GVDParam.ZOOM_FACTOR, value)

    @pymm_property(allowed_values=list(FRAME_SIZES))
    def frame_size(self) -> int:
        """Square frame size in pixels (16 .. 4096, powers of two)."""
        return self._gvd.get_frame_size(self._mod)[0]

    @frame_size.setter
    def frame_size(self, value: int) -> None:
        self._gvd.set_frame_size(self._mod, int(value))

    # ------------------------------------------------------------------ #
    # timing / mode
    # ------------------------------------------------------------------ #
    @pymm_property(allowed_values=["Frame", "Line"])
    def scan_type(self) -> str:
        """Scan a full frame or a single line."""
        return "Line" if int(self._gvd.get_parameter(self._mod, GVDParam.SCAN_TYPE)) & 0x1 else "Frame"

    @scan_type.setter
    def scan_type(self, value: str) -> None:
        cur = int(self._gvd.get_parameter(self._mod, GVDParam.SCAN_TYPE)) & ~0x1
        self._gvd.set_parameter(self._mod, GVDParam.SCAN_TYPE, cur | (1 if value == "Line" else 0))

    @pymm_property(allowed_values=["Auto", "LineTime"])
    def scan_rate(self) -> str:
        """Auto = fastest possible; LineTime = use the line_time property."""
        return "LineTime" if int(self._gvd.get_parameter(self._mod, GVDParam.SCAN_RATE)) else "Auto"

    @scan_rate.setter
    def scan_rate(self, value: str) -> None:
        self._gvd.set_parameter(self._mod, GVDParam.SCAN_RATE, 1 if value == "LineTime" else 0)

    @pymm_property(limits=(1e-5, 10.0))
    def line_time(self) -> float:
        """Line time in seconds (used when scan_rate == LineTime)."""
        return self._gvd.get_parameter(self._mod, GVDParam.LINE_TIME)

    @line_time.setter
    def line_time(self, value: float) -> None:
        self._gvd.set_parameter(self._mod, GVDParam.LINE_TIME, value)

    @pymm_property(allowed_values=["Continuous", "Frames", "FramesTriggered"])
    def limit_scan(self) -> str:
        """Continuous scanning, a fixed number of frames, or repeated on trigger."""
        return ("Continuous", "Frames", "FramesTriggered")[int(self._gvd.get_parameter(self._mod, GVDParam.LIMIT_SCAN))]

    @limit_scan.setter
    def limit_scan(self, value: str) -> None:
        idx = ("Continuous", "Frames", "FramesTriggered").index(value)
        self._gvd.set_parameter(self._mod, GVDParam.LIMIT_SCAN, idx)

    @pymm_property(limits=(1, 65535))
    def frame_count(self) -> int:
        """Number of frames to scan when limit_scan != Continuous."""
        return int(self._gvd.get_parameter(self._mod, GVDParam.FRAME_COUNTER))

    @frame_count.setter
    def frame_count(self, value: int) -> None:
        self._gvd.set_parameter(self._mod, GVDParam.FRAME_COUNTER, int(value))

    # ------------------------------------------------------------------ #
    # read-only timing from the DLL
    # ------------------------------------------------------------------ #
    def _info(self) -> ScanInfo:
        return self._gvd.scan_info(self._mod)

    @pymm_property(is_read_only=True)
    def pixel_time_s(self) -> float:
        """Pixel dwell time (s) for the loaded scan curve."""
        return float(self._info().pixel_time)

    @pymm_property(is_read_only=True)
    def frame_time_s(self) -> float:
        """Frame time (s) for the loaded scan curve."""
        return float(self._info().frame_time)

    @pymm_property(is_read_only=True)
    def scan_curve_valid(self) -> str:
        """Whether the scan curve in the module matches the current parameters."""
        return "Yes" if self._info().scan_valid else "No"

    # ------------------------------------------------------------------ #
    # actions (not properties)
    # ------------------------------------------------------------------ #
    def prepare(self) -> ScanInfo:
        return self._gvd.prepare_scan_curve(self._mod)

    def start_scan(self) -> None:
        if not self._info().scan_valid:
            self.prepare()
        self._gvd.start_scan(self._mod)

    def stop_scan(self) -> None:
        self._gvd.stop_scan(self._mod)
        self._gvd.state(self._mod, clear_flags=True)

    def scanning(self) -> bool:
        st = self._gvd.state(self._mod)
        return st.running or st.scanning


class GVDParkStageDevice(_GVDBacked, XYStageDevice):
    """Beam park position as an XY stage. Units are % of the full scan range, not um."""

    def __init__(self, gvd: GVD | None = None, module: int | None = None) -> None:
        _GVDBacked.__init__(self, gvd, module)
        XYStageDevice.__init__(self)

    def initialize(self) -> None:
        self._open()

    def shutdown(self) -> None:
        pass

    def description(self) -> str:
        return "Becker & Hickl GVD-120 beam park position (% of full scan range)"

    def busy(self) -> bool:
        return False

    def get_position_um(self) -> tuple[float, float]:
        return (
            self._gvd.get_parameter(self._mod, GVDParam.PARK_OFFS_X),
            self._gvd.get_parameter(self._mod, GVDParam.PARK_OFFS_Y),
        )

    def set_position_um(self, x: float, y: float) -> None:
        """Park the beam at (x, y) %."""
        self._gvd.park_beam(self._mod, x, y)

    def home(self) -> None:
        """Park at the center of the current scan area."""
        self._gvd.park_center(self._mod)

    def stop(self) -> None:
        """Release the beam (unpark)."""
        self._gvd.unpark(self._mod)

    def set_origin_x(self) -> None:
        raise NotImplementedError("Park offsets are absolute (% of scan range); origin cannot be moved")

    def set_origin_y(self) -> None:
        raise NotImplementedError("Park offsets are absolute (% of scan range); origin cannot be moved")

    @pymm_property(is_read_only=True)
    def parked(self) -> str:
        """Whether the beam is currently parked."""
        return "Yes" if self._gvd.state(self._mod).parked else "No"

    @pymm_property(is_read_only=True)
    def frame_size(self) -> int:
        """Current square frame size (pixels), handy for pixel <-> % conversion."""
        return decode_frame_size(int(self._gvd.get_parameter(self._mod, GVDParam.FRAME_SIZE)))[0]
