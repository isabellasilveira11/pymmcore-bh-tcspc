"""Small shared helpers for the BH panels."""

from __future__ import annotations

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

def confirm(parent, title: str, text: str) -> bool:
    """Yes/No question dialog, default No. ``PYMMCORE_BH_NO_SAVE_PROMPT=1`` (scripts) answers Yes."""
    import os

    if os.environ.get("PYMMCORE_BH_NO_SAVE_PROMPT"):
        return True
    from qtpy.QtWidgets import QMessageBox

    answer = QMessageBox.question(
        parent,
        title,
        text,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


__all__ = [
    "confirm",
    "LAYER_COLORMAPS",
    "StatusLabel",
    "contrast_set_by_user",
    "resume_auto_contrast",
    "update_image_layer",
    "wrap_in_scroll_area",
]

# napari colormap a detector layer starts with (the owner's choice; the BH Live traces use the
# same green / blue). Other layer names fall back to gray. Only applied when the layer is
# created, so a colormap picked in the layer controls stays for the rest of the session.
LAYER_COLORMAPS = {"BH M1": "green", "BH M2": "bop blue"}
DEFAULT_COLORMAP = "gray"

# layer.metadata keys: the contrast limits this module set last, and the flag that the user
# changed them since (auto contrast then leaves the layer alone, see update_image_layer)
_AUTO_LIMITS_KEY = "bh_auto_contrast_limits"
_MANUAL_KEY = "bh_contrast_set_by_user"


def update_image_layer(viewer, name: str, img, auto_contrast: bool = True):
    """Show ``img`` in the napari layer called ``name``, creating it if needed.

    One layer per detector is shared by every acquisition type (preview and
    data collection both write to "BH M1", "BH M2", ...), so the layer is
    looked up by name in the viewer rather than remembered per panel.
    A new layer gets its colormap from :data:`LAYER_COLORMAPS` and the inline
    histogram of napari's layer controls switched on.

    ``auto_contrast`` rescales the layer to 0 .. image maximum after the
    update - **unless the user has changed the contrast limits by hand**
    since the last rescale (detected by comparing the layer's limits with
    the ones set here last; see :func:`contrast_set_by_user`). The manual
    setting then stays until :func:`resume_auto_contrast`. Before this the
    preview overwrote a hand-set contrast on every frame (owner, 10-15).
    Returns the layer, or None without a viewer.
    """
    if viewer is None:
        return None
    layer = next((ly for ly in viewer.layers if getattr(ly, "name", None) == name), None)
    if layer is None:
        layer = viewer.add_image(img, name=name, colormap=LAYER_COLORMAPS.get(name, DEFAULT_COLORMAP), blending="additive")
        _enable_histogram(layer)
        _set_auto_contrast(layer, img)
        return layer
    manual = contrast_set_by_user(layer)  # before the data changes (napari may rescale on new data)
    layer.data = img
    if auto_contrast and not manual:
        _set_auto_contrast(layer, img)
    return layer


def _metadata(layer) -> dict | None:
    meta = getattr(layer, "metadata", None)
    return meta if isinstance(meta, dict) else None


def _set_auto_contrast(layer, img) -> None:
    hi = float(img.max())
    layer.contrast_limits = (0.0, hi if hi > 0 else 1.0)
    meta = _metadata(layer)
    if meta is not None:
        # what napari kept (it may clamp), so a later comparison is exact
        meta[_AUTO_LIMITS_KEY] = tuple(float(v) for v in layer.contrast_limits)


def contrast_set_by_user(layer) -> bool:
    """True once the layer's contrast limits differ from the last ones set by auto contrast.

    Sticky: the flag stays in ``layer.metadata`` until
    :func:`resume_auto_contrast`. A layer without ``metadata`` (test stubs)
    is never considered hand-set.
    """
    meta = _metadata(layer)
    if meta is None:
        return False
    if meta.get(_MANUAL_KEY):
        return True
    last = meta.get(_AUTO_LIMITS_KEY)
    if last is None:
        return False
    current = tuple(float(v) for v in layer.contrast_limits)
    if current != tuple(last):
        meta[_MANUAL_KEY] = True
        return True
    return False


def resume_auto_contrast(viewer, names=None) -> list[str]:
    """Forget the hand-set contrast of the BH layers (``names``, default all "BH ..." layers).

    The next update with ``auto_contrast`` rescales them again. Returns the
    names that had been hand-set.
    """
    if viewer is None:
        return []
    resumed = []
    for layer in viewer.layers:
        name = getattr(layer, "name", "")
        if names is not None and name not in names:
            continue
        if names is None and not str(name).startswith("BH "):
            continue
        meta = _metadata(layer)
        if meta is not None and meta.pop(_MANUAL_KEY, False):
            # no baseline either: the hand-set limits must not read as "changed again" next time
            meta.pop(_AUTO_LIMITS_KEY, None)
            resumed.append(name)
    return resumed


def _enable_histogram(layer) -> None:
    """Show the layer's histogram in napari's layer controls (napari >= 0.9).

    ``Image.histogram`` is napari's lazily created ``HistogramModel``; the
    layer controls watch its ``enabled`` flag and unfold the histogram below
    the contrast-limits slider when it is set (the same as the histogram
    button there). Older napari versions and the stub layers in the tests
    have no such attribute, so this is best-effort.
    """
    try:
        layer.histogram.enabled = True
    except Exception:
        pass


STATUS_LINES = 3


class StatusLabel(QLabel):
    """Word-wrapping status label with a fixed height of ``lines`` text lines.

    A plain wrapped QLabel grows and shrinks with its text, which shifts every
    control above it while the user is trying to click. This one never
    changes height; text beyond the visible lines is clipped and the full
    text is available as a tooltip.
    """

    def __init__(self, text: str = "", lines: int = STATUS_LINES, parent: QWidget | None = None):
        super().__init__(text, parent)
        self._lines = max(1, int(lines))
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._apply_height()

    def _apply_height(self) -> None:
        fm = self.fontMetrics()
        m = self.contentsMargins()
        h = self._lines * fm.lineSpacing() + m.top() + m.bottom() + 2
        self.setFixedHeight(h)

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self.setToolTip(text)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (event.Type.FontChange, event.Type.StyleChange):
            self._apply_height()


def wrap_in_scroll_area(host: QWidget, content: QWidget, min_height: int = 160) -> QScrollArea:
    """Put ``content`` inside a vertical scroll area filling ``host``.

    Dock widgets stacked by napari otherwise demand their full natural height
    from the main window (Qt warns "Unable to set geometry ..." when that is
    taller than the screen). A scroll area keeps the minimum height small and
    lets the user scroll instead.
    """
    outer = QVBoxLayout(host)
    outer.setContentsMargins(0, 0, 0, 0)
    area = QScrollArea(host)
    area.setWidgetResizable(True)
    area.setFrameShape(QScrollArea.Shape.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    area.setMinimumHeight(min_height)
    area.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
    area.setWidget(content)
    outer.addWidget(area)
    return area
