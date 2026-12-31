"""Tests for the WorldCover v200 cropland mask tool (local synthetic raster, no network)."""

from __future__ import annotations

import json

import pytest
from app.tools import worldcover_mask as W


def test_load_crop_masks_reads_3x3_boolean(tmp_path, monkeypatch):
    p = tmp_path / "wc.json"
    p.write_text(
        json.dumps(
            {
                "plots": {
                    "taluka_A_43QDA_plot0": {"crop_mask_3x3": [1, 1, 0, 0, 1, 0, 0, 0, 1]},
                    "taluka_A_43QDA_plot1": {"crop_mask_3x3": [0] * 9},
                    "taluka_A_43QDA_plot2": {"crop_mask_3x3": [1, 1]},  # wrong length -> ignored
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(W, "OUT_PATH", p)
    masks = W.load_crop_masks()
    assert set(masks) == {"taluka_A_43QDA_plot0", "taluka_A_43QDA_plot1"}
    assert masks["taluka_A_43QDA_plot0"].shape == (3, 3)
    assert bool(masks["taluka_A_43QDA_plot0"][0, 0]) is True
    assert bool(masks["taluka_A_43QDA_plot0"][0, 2]) is False
    assert bool(masks["taluka_A_43QDA_plot0"][2, 2]) is True
    assert not masks["taluka_A_43QDA_plot1"].any()


def test_load_crop_masks_missing_file_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "OUT_PATH", tmp_path / "missing.json")
    assert W.load_crop_masks() == {}


def _synthetic_worldcover(path, value):
    rasterio = pytest.importorskip("rasterio")
    import numpy as np
    from rasterio.transform import from_origin

    transform = from_origin(74.0, 19.0, 0.001, 0.001)  # 0.001 deg ~ 100 m px (coarse, covers 74-75 E, 18-19 N)
    with rasterio.open(
        path, "w", driver="GTiff", height=1000, width=1000, count=1, dtype="uint8", crs="EPSG:4326", transform=transform
    ) as ds:
        ds.write(np.full((1, 1000, 1000), value, dtype="uint8"))


def test_sample_3x3_and_1ha_fraction_cropland(tmp_path):
    rasterio = pytest.importorskip("rasterio")
    p = tmp_path / "wc_crop.tif"
    _synthetic_worldcover(p, W.CROPLAND_CLASS)
    with rasterio.open(p) as ds:
        grid = W._sample_3x3(ds, 74.6, 18.55)
        assert grid == [[40, 40, 40]] * 3
        frac, counts = W._fractions_1ha(ds, 74.6, 18.55)
        assert frac == 1.0
        assert counts == {"40": counts["40"]}

    p2 = tmp_path / "wc_other.tif"
    _synthetic_worldcover(p2, 30)  # grassland, not cropland
    with rasterio.open(p2) as ds:
        grid2 = W._sample_3x3(ds, 74.6, 18.55)
        assert all(v == 30 for row in grid2 for v in row)
        frac2, _ = W._fractions_1ha(ds, 74.6, 18.55)
        assert frac2 == 0.0
