"""Detector image layers in a real napari viewer: colormap defaults and the inline histogram."""

from __future__ import annotations

import numpy as np
import pytest

from pymmcore_bh_tcspc.widgets._common import LAYER_COLORMAPS, update_image_layer


@pytest.mark.parametrize("name,colormap", [("BH M1", "green"), ("BH M2", "bop blue"), ("BH M3", "gray")])
def test_new_layer_defaults(make_napari_viewer, name, colormap):
    viewer = make_napari_viewer()
    img = np.arange(64, dtype=np.uint32).reshape(8, 8)
    layer = update_image_layer(viewer, name, img)
    assert layer.name == name
    assert layer.colormap.name == colormap
    assert layer.blending == "additive"
    assert layer.histogram.enabled  # napari >= 0.9: histogram unfolded in the layer controls
    assert len(layer.histogram.counts) == layer.histogram.bins


def test_update_keeps_user_choices(make_napari_viewer):
    """A second frame updates the data in place; colormap / histogram state is not reset."""
    viewer = make_napari_viewer()
    layer = update_image_layer(viewer, "BH M1", np.zeros((8, 8), dtype=np.uint32))
    layer.colormap = "magma"
    layer.histogram.enabled = False
    again = update_image_layer(viewer, "BH M1", np.full((8, 8), 5, dtype=np.uint32))
    assert again is layer and len(viewer.layers) == 1
    assert layer.colormap.name == "magma"
    assert not layer.histogram.enabled
    assert layer.contrast_limits == [0.0, 5.0]


def test_hand_set_contrast_is_kept_until_resumed(make_napari_viewer):
    """A real napari layer: limits changed by the user are not overwritten by auto contrast."""
    from pymmcore_bh_tcspc.widgets._common import contrast_set_by_user, resume_auto_contrast

    viewer = make_napari_viewer()
    layer = update_image_layer(viewer, "BH M1", np.arange(64, dtype=np.uint32).reshape(8, 8))
    assert layer.contrast_limits == [0.0, 63.0] and not contrast_set_by_user(layer)
    update_image_layer(viewer, "BH M1", np.full((8, 8), 10, dtype=np.uint32))
    assert layer.contrast_limits == [0.0, 10.0]  # still auto
    layer.contrast_limits = (2.0, 5.0)  # the slider
    update_image_layer(viewer, "BH M1", np.full((8, 8), 20, dtype=np.uint32))
    assert layer.contrast_limits == [2.0, 5.0] and contrast_set_by_user(layer)
    update_image_layer(viewer, "BH M1", np.full((8, 8), 30, dtype=np.uint32), auto_contrast=False)
    assert layer.contrast_limits == [2.0, 5.0]
    assert resume_auto_contrast(viewer) == ["BH M1"]
    update_image_layer(viewer, "BH M1", np.full((8, 8), 40, dtype=np.uint32))
    assert layer.contrast_limits == [0.0, 40.0] and not contrast_set_by_user(layer)
    assert resume_auto_contrast(viewer) == []


def test_colormap_names_exist():
    from napari.utils.colormaps import AVAILABLE_COLORMAPS

    assert set(LAYER_COLORMAPS.values()) <= set(AVAILABLE_COLORMAPS)
