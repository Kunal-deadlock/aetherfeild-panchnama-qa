"""Tests for the Sentinel-2 COG and Statistical adapters (no network)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from app.adapters.sentinel2_cog import Sentinel2CogAdapter
from app.adapters.sentinel2_statistical import (
    Sentinel2StatsAdapter,
    StatisticalApiDisabled,
    parse_statistical_response,
)
from app.deps import settings

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def test_statistical_parse_fixture():
    payload = json.loads((FIXTURES / "cdse_statistical_ndvi_sample.json").read_text(encoding="utf-8"))
    parsed = parse_statistical_response(payload)
    assert round(parsed["ndvi"], 4) == 0.525
    assert round(parsed["cloud_fraction"], 4) == 0.1111
    assert parsed["valid_pixels"] == 160
    assert parsed["intervals"] == 2
    assert parsed["used"] == "ndvi"
    assert parsed["cloud_free"] is True


def test_statistical_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "S2_STATS_ENABLED", False)
    adapter = Sentinel2StatsAdapter()
    res = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 15), date(2026, 7, 15)
    )
    prov = res.provenance or {}
    assert prov.get("sample") == "SYNTHETIC / OFFLINE SAMPLE"
    assert "StatisticalApiDisabled" in str(prov.get("live_fallback_reason", ""))
    # direct check
    with pytest.raises(StatisticalApiDisabled):
        Sentinel2StatsAdapter._require_enabled()


def test_statistical_route_not_default():
    # statistical route is selectable but never the default
    assert settings.S2_LIVE_ROUTE == "cog"


def test_cog_adapter_falls_back_on_no_network(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(settings, "ADAPTER_MODE", "live")
    monkeypatch.setattr(settings, "S2_LIVE_ROUTE", "cog")
    monkeypatch.setattr(settings, "S2_COG_STAC_URL", "http://127.0.0.1:1")  # unreachable

    adapter = Sentinel2CogAdapter()
    # replace http client with one that always fails
    from app.adapters.http import CachedHttpClient

    adapter.http = CachedHttpClient(
        cache_dir=tmp_path / "cache" / "http",
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
        min_interval_seconds=0,
        max_retries=0,
    )
    res = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 15), date(2026, 7, 15)
    )
    prov = res.provenance or {}
    assert prov.get("sample") == "SYNTHETIC / OFFLINE SAMPLE"
    assert "live_fallback_reason" in prov


def test_cog_validity_guard_rejects_invalid_ndvi_point():
    import numpy as np

    adapter = Sentinel2CogAdapter()
    item = {"id": "t", "properties": {"s2:processing_baseline": "05.09", "datetime": "2023-10-26T00:00:00Z"}}
    geometry = {"type": "Point", "coordinates": [74.6, 18.55]}
    # red DN 554 -> reflectance -0.0446 with offset -> NDVI ~1.45 (invalid)
    red = {"arr": np.array([[554]]), "transform": None, "crs": None}
    nir = {"arr": np.array([[2953]]), "transform": None, "crs": None}
    scl = {"arr": np.array([[4]]), "transform": None, "crs": None}
    with pytest.raises(ValueError, match="invalid reflectance or NDVI range"):
        adapter._analyse(item, geometry, red, nir, scl)


def test_cog_validity_guard_accepts_valid_ndvi_point():
    import numpy as np

    adapter = Sentinel2CogAdapter()
    item = {"id": "t", "properties": {"s2:processing_baseline": "05.09", "datetime": "2023-10-26T00:00:00Z"}}
    geometry = {"type": "Point", "coordinates": [74.6, 18.55]}
    red = {"arr": np.array([[1554]]), "transform": None, "crs": None}
    nir = {"arr": np.array([[3953]]), "transform": None, "crs": None}
    scl = {"arr": np.array([[4]]), "transform": None, "crs": None}
    res = adapter._analyse(item, geometry, red, nir, scl)
    assert -1.0 <= res.value <= 1.0


def _write_baseline(tmp_path, baseline=0.42):
    path = tmp_path / "s2_baseline_c1.json"
    path.write_text(
        json.dumps(
            {
                "collection": "sentinel-2-c1-l2a",
                "talukas": {
                    "taluka_A_43QDA": {
                        "bbox": [74.45, 18.40, 74.75, 18.70],
                        "baseline_ndvi": baseline,
                        "n_years": 5,
                        "valid_years": [2018, 2019, 2020, 2023, 2025],
                        "label": "BASELINE REAL (5 years, c1, limited)",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def test_cog_baseline_for_returns_real_only_inside_pilot_taluka(tmp_path):
    adapter = Sentinel2CogAdapter(baseline_path=_write_baseline(tmp_path))
    found = adapter.baseline_for({"type": "Point", "coordinates": [74.6, 18.55]})
    assert found is not None
    value, info = found
    assert value == 0.42
    assert info["baseline_label"] == "BASELINE REAL (5 years, c1, limited)"
    assert info["baseline_level"] == "taluka"
    assert info["baseline_n_years"] == 5
    # Outside the pilot talukas: no real baseline
    assert adapter.baseline_for({"type": "Point", "coordinates": [77.0, 19.0]}) is None
    # Without geometry the synthetic value is still returned (no real pick)
    assert adapter.compute_baseline_ndvi() == 0.55


def test_cog_baseline_for_missing_file_returns_none(tmp_path):
    adapter = Sentinel2CogAdapter(baseline_path=tmp_path / "missing.json")
    assert adapter.baseline_for({"type": "Point", "coordinates": [74.6, 18.55]}) is None
    assert adapter.compute_baseline_ndvi() == 0.55


def test_cog_has_no_global_real_baseline():
    # Real baseline is per taluka (lookup by geometry), not a global constant.
    assert Sentinel2CogAdapter().has_real_baseline is False


def test_cog_read_window_polygon_returns_pixels_inside_bbox(tmp_path):
    """Regression: polygon window read used rasterio.transform.from_bounds
    instead of rasterio.windows.from_bounds and raised TypeError on every
    polygon geometry. Local synthetic GeoTIFF, no network."""
    rasterio = pytest.importorskip("rasterio")
    from rasterio.transform import from_origin

    tif = tmp_path / "scl_synthetic.tif"
    transform = from_origin(74.0, 19.0, 0.001, 0.001)  # 1000x1000 px in EPSG:4326
    with rasterio.open(
        tif,
        "w",
        driver="GTiff",
        height=1000,
        width=1000,
        count=1,
        dtype="uint8",
        crs="EPSG:4326",
        transform=transform,
    ) as ds:
        ds.write(__import__("numpy").full((1, 1000, 1000), 4, dtype="uint8"))

    item = {"id": "SYNTHETIC_TILE", "assets": {"scl": {"href": str(tif)}}}
    adapter = Sentinel2CogAdapter(cache_dir=tmp_path / "cache")
    poly = {
        "type": "Polygon",
        "coordinates": [
            [
                [74.500, 18.505],
                [74.505, 18.505],
                [74.505, 18.500],
                [74.500, 18.500],
                [74.500, 18.505],
            ]
        ],
    }
    win = adapter._read_window(item, "scl", poly)
    arr = win["arr"]
    assert arr.ndim == 2
    assert 4 <= arr.shape[0] <= 7 and 4 <= arr.shape[1] <= 7
    assert int(arr.min()) == 4 and int(arr.max()) == 4


def test_cog_baseline_for_passes_spread_and_crop_flag(tmp_path):
    path = tmp_path / "baseline.json"
    path.write_text(
        json.dumps(
            {
                "collection": "sentinel-2-c1-l2a",
                "talukas": {
                    "taluka_B_43QEA": {
                        "bbox": [75.05, 18.40, 75.35, 18.70],
                        "baseline_ndvi": 0.345,
                        "n_years": 6,
                        "valid_years": [2018, 2019, 2020, 2021, 2023, 2025],
                        "baseline_sd": 0.1377,
                        "baseline_iqr": 0.1786,
                        "crop_masked": True,
                        "label": "BASELINE REAL (6 years, c1, limited, cropland-only, not crop-specific)",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    adapter = Sentinel2CogAdapter(baseline_path=path)
    found = adapter.baseline_for({"type": "Point", "coordinates": [75.2, 18.55]})
    assert found is not None
    value, info = found
    assert value == 0.345
    assert info["baseline_spread"] == 0.1377
    assert info["baseline_iqr"] == 0.1786
    assert info["baseline_crop_masked"] is True
    assert "cropland-only, not crop-specific" in info["baseline_label"]
    assert "interannual SD 0.1377" in info["baseline_limitations"]


def _write_doy_baseline(tmp_path, years_extra=None):
    taluka = {
        "bbox": [74.45, 18.40, 74.75, 18.70],
        "baseline_ndvi": 0.50,
        "n_years": 4,
        "valid_years": [2019, 2020, 2021, 2023],
        "baseline_sd": 0.20,
        "baseline_iqr": 0.25,
        "crop_masked": True,
        "label": "BASELINE REAL (4 years, c1, limited, cropland-only, not crop-specific)",
        "years": {
            "2019": {"status": "retained", "dates": ["2019-06-20", "2019-09-01"], "per_scene_ndvi": [0.10, 0.30]},
            "2020": {"status": "retained", "dates": ["2020-06-20", "2020-09-05"], "per_scene_ndvi": [0.20, 0.40]},
            "2021": {"status": "retained", "dates": ["2021-06-20", "2021-09-05"], "per_scene_ndvi": [0.30, 0.50]},
            "2023": {"status": "retained", "dates": ["2023-09-06"], "per_scene_ndvi": [0.60]},
        },
    }
    if years_extra is not None:
        taluka["years"] = years_extra
    path = tmp_path / "doy_baseline.json"
    path.write_text(
        json.dumps(
            {
                "collection": "sentinel-2-c1-l2a",
                "talukas": {"taluka_A_43QDA": taluka},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_cog_baseline_for_matches_scene_doy_window(tmp_path):
    from datetime import date

    adapter = Sentinel2CogAdapter(baseline_path=_write_doy_baseline(tmp_path))
    # NDVI scene 2026-09-05 (DOY 248) +/- 15 days -> 2019..2023 Sep observations:
    # 0.30, 0.40, 0.50, 0.60 -> median 0.45
    value, info = adapter.baseline_for({"type": "Point", "coordinates": [74.6, 18.55]}, date(2026, 9, 5))
    assert value == pytest.approx(0.45)
    assert info["baseline_window_match"] is True
    assert info["baseline_window_fallback"] is False
    assert info["baseline_window_years"] == 4
    assert info["baseline_window_obs"] == 4
    assert info["baseline_reference_date"] == "2026-09-05"
    assert info["baseline_reference_basis"] == "ndvi_scene_acquisition_date"
    assert info["baseline_reference_doy"] == 248
    assert info["baseline_window"] == "scene DOY 248 +/- 15 days"
    # Claim-date fallback uses the claim DOY (2026-09-09 = DOY 252), labelled.
    vc, ic = adapter.baseline_for(
        {"type": "Point", "coordinates": [74.6, 18.55]},
        date(2026, 9, 9),
        reference_basis="claim_date_fallback",
    )
    assert vc == pytest.approx(0.45)
    assert ic["baseline_reference_basis"] == "claim_date_fallback"
    assert ic["baseline_window"] == "claim DOY 252 +/- 15 days"
    # June scene (DOY 171) +/- 15 excludes September: 2019 0.10, 2020 0.20, 2021 0.30
    # -> median 0.20 (2023 has no June observation -> 3 years, still matched)
    v2, i2 = adapter.baseline_for({"type": "Point", "coordinates": [74.6, 18.55]}, date(2026, 6, 20))
    assert v2 == pytest.approx(0.20)
    assert i2["baseline_window_years"] == 3
    assert i2["baseline_window"] == "scene DOY 171 +/- 15 days"
    # Without a reference date: whole-season baseline unchanged
    v3, i3 = adapter.baseline_for({"type": "Point", "coordinates": [74.6, 18.55]})
    assert v3 == pytest.approx(0.50)
    assert i3["baseline_window"] is None
    assert i3["baseline_reference_date"] is None


def test_cog_baseline_for_doy_window_too_few_years_falls_back(tmp_path):
    from datetime import date

    years = {
        "2019": {"status": "retained", "dates": ["2019-06-20"], "per_scene_ndvi": [0.10]},
        "2020": {"status": "retained", "dates": ["2020-06-20"], "per_scene_ndvi": [0.20]},
        "2021": {"status": "retained", "dates": ["2021-09-05"], "per_scene_ndvi": [0.50]},
        "2023": {"status": "retained", "dates": ["2023-09-06"], "per_scene_ndvi": [0.60]},
    }
    adapter = Sentinel2CogAdapter(baseline_path=_write_doy_baseline(tmp_path, years_extra=years))
    # Scene 2026-06-20 window has only 2 years (< 3): fall back to whole-season 0.50
    value, info = adapter.baseline_for({"type": "Point", "coordinates": [74.6, 18.55]}, date(2026, 6, 20))
    assert value == pytest.approx(0.50)
    assert info["baseline_window_match"] is False
    assert info["baseline_window_fallback"] is True
    assert info["baseline_reference_basis"] == "ndvi_scene_acquisition_date"
    assert info["baseline_spread"] == 0.20
    assert "scene DOY +/- 15-day window" in info["baseline_window_reason"]
    assert "whole-season baseline used" in info["baseline_window_reason"]
    assert "whole-season fallback" in info["baseline_limitations"]


def test_cog_pick_scene_never_uses_scene_after_claim_date():
    from datetime import date

    def item(i, dt, cloud=1.0):
        return {
            "id": i,
            "properties": {"datetime": dt, "eo:cloud_cover": cloud},
            "assets": {
                "red": {"href": "https://x/red.tif"},
                "nir": {"href": "https://x/nir.tif"},
                "scl": {"href": "https://x/scl.tif"},
            },
        }

    items = [
        item("after", "2026-09-12T05:00:00Z", cloud=0.0),
        item("before", "2026-09-07T05:00:00Z", cloud=1.0),
        item("far_before", "2026-08-28T05:00:00Z", cloud=5.0),
    ]
    picked = Sentinel2CogAdapter.pick_scene(items, end=date(2026, 9, 9))
    assert picked["id"] == "before"  # after-claim scene is excluded
    assert Sentinel2CogAdapter.pick_scene(items[:1] + items[2:], end=date(2026, 9, 9))["id"] == "far_before"
    # on the claim date itself is allowed
    assert Sentinel2CogAdapter.pick_scene(items, end=date(2026, 9, 12))["id"] == "after"


def _fixture_items(rows):
    return [
        {
            "id": r["id"],
            "properties": {
                "datetime": r["datetime"],
                "eo:cloud_cover": r["cloud_cover"],
            },
            "assets": {k: {"href": f"https://x/{k}.tif"} for k in ("red", "nir", "scl")},
        }
        for r in rows
    ]


def test_cog_latest_clear_selects_2026_09_05_for_a02_a03_a09(tmp_path, monkeypatch):
    fixture = json.loads((FIXTURES / "s2_latest_clear_a02_a03_a09.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(settings, "S2_SCENE_PICKER", "latest_clear")
    adapter = Sentinel2CogAdapter(cache_dir=tmp_path / "cache", baseline_path=tmp_path / "none.json")
    for name, info in fixture["plots"].items():
        rows = info["candidates"]
        by_id = {r["id"]: r["scl_clear_fraction"] for r in rows}
        monkeypatch.setattr(
            adapter,
            "_scl_clear_fraction",
            lambda item, geom, _m=by_id: _m[item["id"]],
        )
        sel = adapter.select_scene_for_plot(
            _fixture_items(rows),
            info["geometry"],
            date.fromisoformat(fixture["window_start"]),
            date.fromisoformat(fixture["claim_date"]),
        )
        assert sel is not None
        assert sel["item"]["id"] == "S2B_T43QDA_20260905T053806_L2A", name
        assert str(sel["item"]["properties"]["datetime"])[:10] == "2026-09-05"
        assert sel["clear_scene_found"] is True
        assert sel["considered"] == 1  # newest scene already clear at the plot
        assert sel["available"] == 7
        assert sel["clear_fraction"] == 1.0


def test_cog_latest_clear_candidate_cap_is_documented_and_enforced(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "S2_SCENE_PICKER", "latest_clear")
    monkeypatch.setattr(settings, "S2_MAX_CANDIDATE_SCENES", 8)
    adapter = Sentinel2CogAdapter(cache_dir=tmp_path / "cache", baseline_path=tmp_path / "none.json")
    end = date(2026, 9, 9)
    start = date(2026, 8, 10)
    rows = [
        {
            "id": f"S{i}",
            "datetime": f"2026-09-{9 - i:02d}T05:00:00Z",
            "cloud_cover": 50.0,
            # only the 9th (oldest) candidate is clear; the cap stops at 8
            "scl_clear_fraction": 1.0 if i == 8 else 0.0,
        }
        for i in range(9)
    ]
    items = _fixture_items(rows)
    by_id = {r["id"]: r["scl_clear_fraction"] for r in rows}
    monkeypatch.setattr(adapter, "_scl_clear_fraction", lambda item, geom, _m=by_id: _m[item["id"]])
    sel = adapter.select_scene_for_plot(items, {"type": "Point", "coordinates": [74.6, 18.55]}, start, end)
    assert sel is not None
    assert sel["considered"] == 8
    assert sel["available"] == 9
    assert sel["capped"] is True
    assert sel["clear_scene_found"] is False
    assert sel["item"]["id"] == "S0"  # newest candidate returned as context only


def test_cog_latest_clear_skips_wrong_tile_at_boundary(tmp_path, monkeypatch):
    """B-01 case: STAC returns 43QDA and 43QEA items around 75.0 E."""
    monkeypatch.setattr(settings, "S2_SCENE_PICKER", "latest_clear")
    adapter = Sentinel2CogAdapter(cache_dir=tmp_path / "cache", baseline_path=tmp_path / "none.json")
    items = [
        {
            "id": "wrong_tile_newest",
            "bbox": [74.0, 18.0, 75.0, 19.0],
            "properties": {"datetime": "2026-09-05T05:00:00Z", "eo:cloud_cover": 1.0},
            "assets": {k: {"href": "https://x/a.tif"} for k in ("red", "nir", "scl")},
        },
        {
            "id": "right_tile",
            "bbox": [75.0, 18.0, 76.0, 19.0],
            "properties": {"datetime": "2026-09-05T05:00:00Z", "eo:cloud_cover": 50.0},
            "assets": {k: {"href": "https://x/b.tif"} for k in ("red", "nir", "scl")},
        },
    ]

    def fake_scl(item, geom):
        if item["id"] == "wrong_tile_newest":
            raise ValueError("plot outside Sentinel-2 tile")
        return 1.0

    monkeypatch.setattr(adapter, "_scl_clear_fraction", fake_scl)
    geom = {"type": "Point", "coordinates": [75.10, 18.50]}
    sel = adapter.select_scene_for_plot(items, geom, date(2026, 8, 10), date(2026, 9, 9))
    assert sel is not None
    assert sel["item"]["id"] == "right_tile"
    assert sel["available"] == 1  # wrong-tile item filtered out for this plot
    assert sel["clear_scene_found"] is True


def test_cog_least_cloudy_flag_keeps_old_picker(tmp_path, monkeypatch):
    adapter = Sentinel2CogAdapter(cache_dir=tmp_path / "cache", baseline_path=tmp_path / "none.json")
    rows = [
        {"id": "new_clear", "datetime": "2026-09-05T05:00:00Z", "cloud_cover": 54.57, "scl_clear_fraction": 1.0},
        {"id": "old_less_cloudy", "datetime": "2026-08-31T05:00:00Z", "cloud_cover": 10.0, "scl_clear_fraction": 1.0},
    ]
    items = _fixture_items(rows)
    geom = {"type": "Point", "coordinates": [74.6, 18.55]}
    by_id = {r["id"]: r["scl_clear_fraction"] for r in rows}
    monkeypatch.setattr(adapter, "_scl_clear_fraction", lambda item, g, _m=by_id: _m[item["id"]])
    monkeypatch.setattr(settings, "S2_SCENE_PICKER", "latest_clear")
    new_sel = adapter.select_scene_for_plot(items, geom, date(2026, 8, 10), date(2026, 9, 9))
    assert new_sel["item"]["id"] == "new_clear"
    monkeypatch.setattr(settings, "S2_SCENE_PICKER", "least_cloudy")
    old_sel = adapter.select_scene_for_plot(items, geom, date(2026, 8, 10), date(2026, 9, 9))
    assert old_sel["item"]["id"] == "old_less_cloudy"
    assert old_sel["picker"] == "least_cloudy"
