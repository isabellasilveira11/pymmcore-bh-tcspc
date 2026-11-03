from ._control import BHControlPanel, BHControlPanelLauncher, open_control_panel
from ._fifo import BHFifoWidget
from ._live import BHLivePanel, live_bus
from ._micromanager import add_micromanager_dock, micromanager_dock_name, pin_micromanager_dock_at_top
from ._point import BHPointWidget
from ._preview import PreviewPanel
from ._rates import BHRatesWidget
from ._scanner import BHScannerWidget

BHDataCollectionWidget = BHFifoWidget  # display name: "TCSPC data collection"

__all__ = [
    "BHControlPanel",
    "BHControlPanelLauncher",
    "BHDataCollectionWidget",
    "BHFifoWidget",
    "BHLivePanel",
    "BHPointWidget",
    "BHRatesWidget",
    "BHScannerWidget",
    "PreviewPanel",
    "add_micromanager_dock",
    "live_bus",
    "micromanager_dock_name",
    "open_control_panel",
    "pin_micromanager_dock_at_top",
]
