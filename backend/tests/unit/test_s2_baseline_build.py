"""Tests for the baseline build tool (no network): retries, missing years, 3x3 clear test."""

from __future__ import annotations

import numpy as np
import pytest
from app.adapters.http import HttpError
from app.tools import s2_baseline_build as B


# --------------------------------------------------------------------- retry
def test_retry_call_retries_with_exponential_backoff_then_succeeds():
    sleeps = []
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] < 3:
            raise HttpError("HTTP 503", 503)
        return "ok"

    stats = {}
    result, used = B.retry_call(fn, attempts=3, backoff=2.0, sleep=sleeps.append, stats=stats)
    assert result == "ok"
    assert used == 3
    assert sleeps == [2.0, 4.0]
    assert stats["retries"] == 2


def test_retry_call_honours_retry_after_and_caps_wait():
    class Err(HttpError):
        def __init__(self, ra):
            super().__init__("429", 429)
            self.retry_after = ra

    sleeps = []
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] == 1:
            raise Err(7)
        if calls["n"] == 2:
            raise Err(9999)
        return "ok"

    result, _ = B.retry_call(fn, attempts=3, backoff=1.0, max_wait=60.0, sleep=sleeps.append)
    assert result == "ok"
    assert sleeps == [7.0, 60.0]


def test_retry_call_does_not_retry_deterministic_value_error():
    sleeps = []
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise ValueError("plot outside Sentinel-2 tile")

    with pytest.raises(ValueError):
        B.retry_call(fn, attempts=3, sleep=sleeps.append, no_retry_if=B._is_deterministic)
    assert calls["n"] == 1
    assert sleeps == []


def test_retry_call_raises_after_all_attempts():
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise HttpError("HTTP 500", 500)

    with pytest.raises(HttpError):
        B.retry_call(fn, attempts=2, sleep=lambda _: None)
    assert calls["n"] == 2


# ------------------------------------------------------------- 3x3 clear test
class _WindowAdapter:
    def __init__(self, scl, red, nir):
        self.arrays = {"scl": scl, "red": red, "nir": nir}

    def _read_window(self, item, asset, geom):
        return {"arr": self.arrays[asset], "transform": None, "crs": None}


def _fake_reproject_same_grid(monkeypatch):
    """Skip real reprojection: SCL is already on the 10 m grid in these tests."""
    import rasterio.warp as rw

    def fake_reproject(source, destination, **kwargs):
        destination[...] = source

    monkeypatch.setattr(rw, "reproject", fake_reproject)


def _arrays(clear_pattern):
    """10x10 arrays; clear_pattern is 3x3 booleans for the central block."""
    scl = np.full((10, 10), 9, dtype=np.uint8)  # cloud everywhere else
    red = np.full((10, 10), 2500, dtype=np.uint16)  # 0.15 reflectance (c1)
    nir = np.full((10, 10), 6500, dtype=np.uint16)  # 0.55
    rs, cs = B.neighbourhood_slices((10, 10))
    sub = np.zeros((3, 3), dtype=bool)
    sub[clear_pattern] = True
    scl[rs, cs] = np.where(sub, 4, 9)  # 4 = vegetation
    return scl, red, nir


def _item(baseline="05.09"):
    return {"id": "TEST_SCENE", "properties": {"s2:processing_baseline": baseline, "datetime": "2023-08-01T05:30:00Z"}}


def test_3x3_below_half_clear_returns_none(monkeypatch):
    pytest.importorskip("rasterio")
    _fake_reproject_same_grid(monkeypatch)
    pattern = np.zeros((3, 3), dtype=bool)
    pattern[0, 0] = pattern[0, 1] = pattern[1, 0] = pattern[2, 2] = True  # 4 of 9
    a = _WindowAdapter(*_arrays(pattern))
    assert B.analyse_scene_3x3(a, _item(), {}) is None


def test_3x3_half_clear_uses_only_clear_pixels_and_offset(monkeypatch):
    pytest.importorskip("rasterio")
    _fake_reproject_same_grid(monkeypatch)
    pattern = np.zeros((3, 3), dtype=bool)
    pattern[0, 0] = pattern[0, 1] = pattern[1, 0] = pattern[2, 2] = pattern[1, 1] = True  # 5 of 9
    scl, red, nir = _arrays(pattern)
    rs, cs = B.neighbourhood_slices((10, 10))
    # One clear pixel with a different NDVI; a cloudy pixel with junk must be ignored.
    red[rs, cs][0, 0], nir[rs, cs][0, 0] = 2000, 8000  # r=.1 n=.7 ndvi=.75
    red[rs, cs][2, 0], nir[rs, cs][2, 0] = 9900, 9900  # not in the 5 clear pixels
    a = _WindowAdapter(scl, red, nir)
    res = B.analyse_scene_3x3(a, _item(), {})
    assert res is not None
    assert res["clear_pixels"] == 5
    assert res["clear_fraction"] == pytest.approx(5 / 9, abs=0.01)
    # baseline 05.09 -> offset -1000: r=0.15, n=0.55 -> ndvi=0.5714 for 4 pixels; .75 for one
    expected = float(np.median([0.5714, 0.5714, 0.5714, 0.5714, 0.75]))
    assert res["ndvi"] == pytest.approx(expected, abs=1e-3)


def test_3x3_invalid_ndvi_raises_value_error(monkeypatch):
    pytest.importorskip("rasterio")
    _fake_reproject_same_grid(monkeypatch)
    pattern = np.ones((3, 3), dtype=bool)
    scl, red, nir = _arrays(pattern)
    # red DN 500 -> r=-0.05, nir DN 1200 -> n=+0.02: ndvi = 0.07 / -0.03 = -2.33 (< -1)
    red[:] = 500
    nir[:] = 1200
    a = _WindowAdapter(scl, red, nir)
    with pytest.raises(ValueError, match="invalid reflectance"):
        B.analyse_scene_3x3(a, _item(), {})


# ------------------------------------------------------- build_plot / missing
class _FakeAdapter:
    cache_misses = 0

    def __init__(self, items=None, search_error=None):
        self.items = items or []
        self.search_error = search_error
        self.searches = 0

    def search_items(self, geom, s, e):
        self.searches += 1
        if self.search_error:
            raise self.search_error
        return self.items

    @staticmethod
    def has_cog_assets(item):
        return True


def _scene(item_id, dt, platform="sentinel-2a", cloud=10.0, baseline="05.09"):
    return {
        "id": item_id,
        "properties": {
            "datetime": dt,
            "platform": platform,
            "eo:cloud_cover": cloud,
            "s2:processing_baseline": baseline,
        },
    }


def test_build_plot_search_failure_is_missing_not_excluded(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(B, "YEARS", [2023])
    adapter = _FakeAdapter(search_error=HttpError("HTTP 404", 404))
    stats = {}
    run = B.build_plot("taluka_A_43QDA", 0, 74.5, 18.5, adapter, force=True, sleep=lambda _: None, retry_stats=stats)
    info = run["years"]["2023"]
    assert info["status"] == "missing"
    assert "search failed after retries" in info["reason"]
    assert run["missing_years"] == [2023]
    assert run["excluded_years"] == []
    assert run["retained_years"] == []
    assert stats["retries"] == B.RETRY_ATTEMPTS - 1
    assert adapter.searches == B.RETRY_ATTEMPTS


def test_build_plot_scene_read_failure_after_retries_marks_year_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(B, "YEARS", [2023])
    items = [_scene("S1", "2023-07-01T05:30:00Z"), _scene("S2", "2023-07-11T05:30:00Z")]
    adapter = _FakeAdapter(items=items)
    attempts = {"n": 0}

    def flaky(adapter_, item, geom, crop_mask=None):
        attempts["n"] += 1
        if item["id"] == "S1" and attempts["n"] == 1:
            raise RuntimeError("transient read")  # retried once, then OK
        if item["id"] == "S2":
            raise RuntimeError("still broken")
        return {"ndvi": 0.4, "clear_fraction": 1.0, "clear_pixels": 9}

    monkeypatch.setattr(B, "analyse_scene_3x3", flaky)
    run = B.build_plot("taluka_A_43QDA", 0, 74.5, 18.5, adapter, force=True, sleep=lambda _: None)
    info = run["years"]["2023"]
    assert info["status"] == "missing"
    assert info["failed_scene"]["item"] == "S2"
    assert run["missing_years"] == [2023]
    assert run["excluded_years"] == []


def test_build_plot_requires_four_distinct_dates_not_observations(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(B, "YEARS", [2023])
    # 5 clear scenes but only 3 distinct dates -> excluded
    items = [
        _scene("S1", "2023-07-01T05:30:00Z"),
        _scene("S2", "2023-07-01T05:30:00Z"),
        _scene("S3", "2023-07-11T05:30:00Z"),
        _scene("S4", "2023-07-21T05:30:00Z"),
        _scene("S5", "2023-07-21T05:30:00Z"),
    ]
    adapter = _FakeAdapter(items=items)
    monkeypatch.setattr(
        B, "analyse_scene_3x3", lambda a, it, g, crop_mask=None: {"ndvi": 0.4, "clear_fraction": 1.0, "clear_pixels": 9}
    )
    run = B.build_plot("taluka_A_43QDA", 0, 74.5, 18.5, adapter, force=True, sleep=lambda _: None)
    info = run["years"]["2023"]
    assert info["clear_scenes"] == 5
    assert info["n_clear_dates"] == 3
    assert info["status"] == "excluded"
    assert "distinct clear dates" in info["reason"]
    assert run["excluded_years"] == [2023]
    assert run["missing_years"] == []

    # 4 distinct dates -> retained
    items.append(_scene("S6", "2023-08-01T05:30:00Z"))
    run2 = B.build_plot("taluka_A_43QDA", 0, 74.5, 18.5, _FakeAdapter(items=items), force=True, sleep=lambda _: None)
    assert run2["years"]["2023"]["status"] == "retained"
    assert run2["retained_years"] == [2023]


def test_build_plot_skips_not_covering_scene_without_failing_year(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(B, "YEARS", [2023])
    items = [
        _scene("OTHER_TILE", "2023-07-01T05:30:00Z"),
        _scene("S1", "2023-07-11T05:30:00Z"),
        _scene("S2", "2023-07-21T05:30:00Z"),
        _scene("S3", "2023-08-01T05:30:00Z"),
        _scene("S4", "2023-08-11T05:30:00Z"),
    ]
    adapter = _FakeAdapter(items=items)

    def fake(a, it, g, crop_mask=None):
        if it["id"] == "OTHER_TILE":
            raise ValueError("plot outside Sentinel-2 tile")
        return {"ndvi": 0.3, "clear_fraction": 0.6, "clear_pixels": 5}

    monkeypatch.setattr(B, "analyse_scene_3x3", fake)
    run = B.build_plot("taluka_A_43QDA", 0, 75.1, 18.5, adapter, force=True, sleep=lambda _: None)
    info = run["years"]["2023"]
    assert info["status"] == "retained"
    assert info["not_covering_scenes"] == 1
    assert info["scenes_read"] == 5


# ------------------------------------------------------------ build_taluka
def _plot_run(year_infos):
    return {"years": year_infos}


def test_build_taluka_missing_year_is_never_pooled_and_excluded_separate():
    points = [(0, 0)] * 5
    runs = {}
    for i in range(5):
        years = {}
        for y in B.YEARS:
            if y == 2023:
                if i == 4:
                    years[str(y)] = {"status": "missing", "reason": "scene read failed after retries"}
                else:
                    years[str(y)] = {
                        "status": "retained",
                        "per_scene_ndvi": [0.5],
                        "dates": ["2023-07-01"],
                        "platforms": ["sentinel-2a"],
                    }
            elif y == 2018:
                # few dates -> excluded for the taluka
                years[str(y)] = {
                    "status": "excluded",
                    "per_scene_ndvi": [0.4],
                    "dates": [f"2018-07-0{i + 1}"],
                    "platforms": ["sentinel-2a"],
                }
            else:
                years[str(y)] = {"status": "excluded", "per_scene_ndvi": [], "dates": [], "platforms": []}
        runs[f"taluka_A_43QDA_plot{i}"] = _plot_run(years)

    out = B.build_taluka("taluka_A_43QDA", points, runs)
    assert out["years"]["2023"]["status"] == "missing"
    assert out["years"]["2023"]["missing_plots"] == [4]
    assert "per_scene_ndvi" not in out["years"]["2023"]  # never pooled
    assert 2023 in out["missing_years"]
    assert 2023 not in out["excluded_years"]
    assert out["baseline_ndvi"] is None
    assert out["label"] is None


def test_build_taluka_distinct_dates_platform_split_and_baseline():
    points = [(0, 0)] * 5
    # Two retained years: 2019 (4 distinct dates, S2A+S2B) and 2023 (4 dates, S2C),
    # plus one excluded year (3 dates).
    yr19 = [
        (["2019-06-20", "2019-07-10", "2019-08-05"], ["sentinel-2a", "sentinel-2a", "sentinel-2b"], [0.2, 0.3, 0.4]),
        (["2019-09-01"], ["sentinel-2b"], [0.5]),
    ]
    yr23 = [
        (["2023-06-20", "2023-07-10"], ["sentinel-2c", "sentinel-2c"], [0.6, 0.7]),
        (["2023-08-05", "2023-09-01"], ["sentinel-2c", "sentinel-2a"], [0.8, 0.9]),
    ]
    yr18 = [
        (["2018-07-01", "2018-07-11"], ["sentinel-2a", "sentinel-2a"], [0.1, 0.2]),
        (["2018-08-01"], ["sentinel-2b"], [0.3]),
    ]
    data = {2019: yr19, 2023: yr23, 2018: yr18}
    runs = {}
    for i in range(5):
        years = {}
        for y in B.YEARS:
            if y in data:
                if i == 0:
                    ds, ps, vs = zip(*data[y])
                    dates = [d for grp in ds for d in grp]
                    plats = [p for grp in ps for p in grp]
                    vals = [v for grp in vs for v in grp]
                    years[str(y)] = {"status": "retained", "per_scene_ndvi": vals, "dates": dates, "platforms": plats}
                else:
                    years[str(y)] = {"status": "excluded", "per_scene_ndvi": [], "dates": [], "platforms": []}
            else:
                years[str(y)] = {"status": "excluded", "per_scene_ndvi": [], "dates": [], "platforms": []}
        runs[f"taluka_A_43QDA_plot{i}"] = _plot_run(years)

    out = B.build_taluka("taluka_A_43QDA", points, runs)
    y19 = out["years"]["2019"]
    assert y19["status"] == "retained"
    assert y19["n_distinct_dates"] == 4
    assert y19["platform_dates"] == {"sentinel-2a": 2, "sentinel-2b": 2}
    assert y19["year_median_ndvi"] == pytest.approx(0.35, abs=1e-3)  # median of 0.2..0.5
    y18 = out["years"]["2018"]
    assert y18["status"] == "excluded"
    assert y18["n_distinct_dates"] == 3
    y23 = out["years"]["2023"]
    assert y23["platform_dates"] == {"sentinel-2a": 1, "sentinel-2c": 3}
    assert y23["year_median_ndvi"] == pytest.approx(0.75, abs=1e-3)
    assert out["n_years"] == 2
    assert out["baseline_ndvi"] is None  # only 2 valid years (<3)


def test_build_taluka_three_valid_years_produces_baseline_and_label():
    points = [(0, 0)] * 5
    runs = {}
    for i in range(5):
        years = {}
        for y in B.YEARS:
            if y in (2018, 2019, 2020):
                years[str(y)] = {
                    "status": "retained",
                    "per_scene_ndvi": [0.2, 0.4, 0.6, 0.8],
                    "dates": [f"{y}-06-20", f"{y}-07-10", f"{y}-08-05", f"{y}-09-01"],
                    "platforms": ["sentinel-2a", "sentinel-2b", "sentinel-2a", "sentinel-2a"] if i == 0 else [],
                }
                if i != 0:
                    years[str(y)] = {"status": "excluded", "per_scene_ndvi": [], "dates": [], "platforms": []}
            else:
                years[str(y)] = {"status": "excluded", "per_scene_ndvi": [], "dates": [], "platforms": []}
        runs[f"taluka_A_43QDA_plot{i}"] = _plot_run(years)
    out = B.build_taluka("taluka_A_43QDA", points, runs)
    assert out["n_years"] == 3
    assert out["baseline_ndvi"] == pytest.approx(0.5, abs=1e-3)
    assert out["label"] == "BASELINE REAL (3 years, c1, limited)"


# ------------------------------------------------- cropland mask + spread stats
def test_3x3_crop_mask_restricts_ndvi_to_clear_cropland_pixels(monkeypatch):
    pytest.importorskip("rasterio")
    _fake_reproject_same_grid(monkeypatch)
    pattern = np.ones((3, 3), dtype=bool)  # 3x3 all clear
    scl, red, nir = _arrays(pattern)
    r0, c0 = B.neighbourhood_slices((10, 10))[0].start, B.neighbourhood_slices((10, 10))[1].start
    # three cropland pixels with distinct NDVI; the other six are non-crop junk
    red[r0 + 0, c0 + 0], nir[r0 + 0, c0 + 0] = 2000, 8000  # ndvi 0.75
    red[r0 + 0, c0 + 1], nir[r0 + 0, c0 + 1] = 2500, 6500  # ndvi 0.5714
    red[r0 + 0, c0 + 2], nir[r0 + 0, c0 + 2] = 4500, 5500  # ndvi 0.1818
    red[r0 + 1, c0 + 0], nir[r0 + 1, c0 + 0] = 4900, 5000  # non-crop; would be ~ -0.9
    crop_mask = np.zeros((3, 3), dtype=bool)
    crop_mask[0, 0] = crop_mask[0, 1] = crop_mask[0, 2] = True
    a = _WindowAdapter(scl, red, nir)
    res = B.analyse_scene_3x3(a, _item(), {}, crop_mask=crop_mask)
    assert res is not None
    assert res["ndvi_pixels"] == 3
    assert res["ndvi"] == pytest.approx(0.5714, abs=1e-3)  # median of the 3 crop pixels


def test_3x3_crop_mask_with_no_clear_crop_pixel_returns_none(monkeypatch):
    pytest.importorskip("rasterio")
    _fake_reproject_same_grid(monkeypatch)
    pattern = np.ones((3, 3), dtype=bool)
    scl, red, nir = _arrays(pattern)
    crop_mask = np.zeros((3, 3), dtype=bool)  # no cropland in the block
    res = B.analyse_scene_3x3(_WindowAdapter(scl, red, nir), _item(), {}, crop_mask=crop_mask)
    assert res is None


def test_3x3_crop_mask_wrong_shape_raises(monkeypatch):
    pytest.importorskip("rasterio")
    _fake_reproject_same_grid(monkeypatch)
    pattern = np.ones((3, 3), dtype=bool)
    scl, red, nir = _arrays(pattern)
    with pytest.raises(ValueError, match="crop mask shape"):
        B.analyse_scene_3x3(_WindowAdapter(scl, red, nir), _item(), {}, crop_mask=np.ones((2, 2), dtype=bool))


def test_baseline_statistics_spread_and_leave_one_out():
    stats = B.baseline_statistics([0.2, 0.4, 0.6, 0.8])
    assert stats["baseline_median"] == pytest.approx(0.5)
    assert stats["baseline_min"] == 0.2 and stats["baseline_max"] == 0.8
    assert stats["baseline_sd"] == pytest.approx(float(np.std([0.2, 0.4, 0.6, 0.8], ddof=1)), abs=1e-3)
    assert stats["baseline_iqr"] == pytest.approx(0.3)
    # leave-one-out medians of [0.2,0.4,0.6,0.8]: 0.6, 0.5, 0.5, 0.4
    assert stats["baseline_loo_min"] == pytest.approx(0.4)
    assert stats["baseline_loo_max"] == pytest.approx(0.6)
    assert B.baseline_statistics([]) == {}


def _three_year_runs():
    points = [(0, 0)] * 5
    runs = {}
    for i in range(5):
        years = {}
        for y in B.YEARS:
            if y in (2018, 2019, 2020) and i == 0:
                years[str(y)] = {
                    "status": "retained",
                    "per_scene_ndvi": [0.2, 0.4, 0.6, 0.8],
                    "dates": [f"{y}-06-20", f"{y}-07-10", f"{y}-08-05", f"{y}-09-01"],
                    "platforms": ["sentinel-2a"] * 4,
                }
            else:
                years[str(y)] = {"status": "excluded", "per_scene_ndvi": [], "dates": [], "platforms": []}
        runs[f"taluka_A_43QDA_plot{i}"] = {"years": years}
    return points, runs


def test_build_taluka_crop_masked_label_keeps_limited():
    points, runs = _three_year_runs()
    out = B.build_taluka("taluka_A_43QDA", points, runs, crop_masked=True)
    assert out["crop_masked"] is True
    assert out["label"] == "BASELINE REAL (3 years, c1, limited, cropland-only, not crop-specific)"
    assert out["baseline_sd"] == pytest.approx(0.0)  # identical year medians
    plain = B.build_taluka("taluka_A_43QDA", points, runs)
    assert plain["label"] == "BASELINE REAL (3 years, c1, limited)"
    assert plain["crop_masked"] is False
