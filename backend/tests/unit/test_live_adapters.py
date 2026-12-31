"""Tests for live adapters + HTTP helper. No test uses the network.

- CHIRPS v3: local COG fixtures under tmp_path (base_url = local directory).
- Sentinel-2 L2A: httpx.MockTransport + recorded STAC item fixture + small
  synthetic JP2 rasters written to tmp_path.
- HTTP helper: httpx.MockTransport (429/Retry-After, cache hit, throttle).
"""

from __future__ import annotations

import json
import shutil
import time
from datetime import date
from pathlib import Path

import httpx
import numpy as np
import pytest
import rasterio
from app.adapters import get_adapter
from app.adapters.chirps import ChirpsAdapter
from app.adapters.chirps_live import ChirpsLiveAdapter
from app.adapters.http import CachedHttpClient, HttpError, RateLimitError
from app.adapters.sentinel1 import Sentinel1Adapter
from app.adapters.sentinel1_cog import Sentinel1CogAdapter
from app.adapters.sentinel2 import Sentinel2Adapter
from app.adapters.sentinel2_cog import Sentinel2CogAdapter
from app.adapters.sentinel2_live import Sentinel2LiveAdapter, baseline_has_offset
from app.adapters.sentinel2_statistical import Sentinel2StatsAdapter
from app.deps import settings
from rasterio.shutil import copy as rio_copy
from rasterio.transform import from_origin
from rasterio.warp import transform as warp_transform

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


# --------------------------------------------------------------------------- helpers
def _write_raster(path: Path, arr, *, cog: bool = True) -> Path:
    """Write a small 20x20 raster (0.05 deg grid, 74-75 E / 18-19 N) at ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.asarray(arr, dtype=np.float32)
    tmp = path.with_name(path.name + ".tmp.tif")
    with rasterio.open(
        tmp,
        "w",
        driver="GTiff",
        width=arr.shape[1],
        height=arr.shape[0],
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(74.0, 19.0, 0.05, 0.05),
    ) as dst:
        dst.write(arr, 1)
    if cog:
        rio_copy(tmp, path, driver="COG")
        tmp.unlink()
    else:
        tmp.replace(path)
    return path


def _pentad_path(base: Path, year: int, month: int, pentad: int, *, final: bool = True) -> Path:
    code = f"{year}.{month:02d}.{pentad}"
    if final:
        return base / "pentads" / "global" / "cogs" / f"chirps-v3.0.{code}.cog"
    return base / "prelim" / "pentads" / "global" / "tifs" / f"chirps-v3.0.{code}.tif"


def _daily_path(base: Path, day: date, *, final: bool = True) -> Path:
    if final:
        return base / "daily" / "final" / "rnl" / "cogs" / str(day.year) / f"chirps-v3.0.rnl.{day:%Y.%m.%d}.cog"
    return base / "daily" / "prelim" / "sat" / str(day.year) / f"chirps-v3.0.prelim.{day:%Y.%m.%d}.tif"


def _write_chirps_cog(base: Path, day: date, arr) -> Path:
    """Write a small final daily rnl COG at the real CHIRPS v3 URL path."""
    return _write_raster(_daily_path(base, day, final=True), arr, cog=True)


def _chirps_adapter(tmp_path: Path, base: Path) -> ChirpsLiveAdapter:
    return ChirpsLiveAdapter(base_url=str(base), http_client=_chirps_client(tmp_path), sleep=lambda _s: None)


def _chirps_client(tmp_path: Path) -> CachedHttpClient:
    return CachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0,
        max_retries=0,
        sleep=lambda _s: None,
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
    )


def _recorded_items() -> dict:
    return json.loads((FIXTURES / "cdse_stac_s2_search_solapur_2026-07.json").read_text(encoding="utf-8"))


def _make_item(item_id="TEST_ITEM", cloud=12.5, version="05.12", dt="2026-07-14T05:32:41Z"):
    assets = {}
    for key in ("B04_10m", "B08_10m", "SCL_20m"):
        assets[key] = {
            "href": f"s3://eodata/{item_id}/{key}.jp2",
            "alternate": {
                "https": {
                    "href": (
                        f"https://download.dataspace.copernicus.eu/odata/v1/Products({item_id})/Nodes({key}.jp2)/$value"
                    )
                }
            },
        }
    return {
        "type": "Feature",
        "id": item_id,
        "properties": {
            "datetime": dt,
            "platform": "sentinel-2a",
            "eo:cloud_cover": cloud,
            "processing:version": version,
        },
        "assets": assets,
    }


def _s2_utm_origin():
    xs, ys = warp_transform("EPSG:4326", "EPSG:32643", [74.5], [18.5])
    return xs[0], ys[0]


def _write_s2_rasters(tmp_path: Path, red_dn=2500, nir_dn=5500, scl=None, size=40):
    """Write B04/B08 (10 m, 40 px = 400 m) and SCL (20 m, 20 px) JP2 around Solapur."""
    cx, cy = _s2_utm_origin()
    x0, y_top = cx - size * 10 / 2, cy + size * 10 / 2
    b04 = np.full((size, size), red_dn, dtype=np.uint16)
    b08 = np.full((size, size), nir_dn, dtype=np.uint16)
    half = size // 2
    # NOTE: written as uint16; JP2OpenJPEG round-trips a single-band uint8 array
    # incorrectly in this GDAL build (fixture quirk only; the adapter casts to float32).
    scl_arr = np.full((half, half), 4, dtype=np.uint16) if scl is None else np.asarray(scl, dtype=np.uint16)
    out = tmp_path / "s2"
    out.mkdir(parents=True, exist_ok=True)
    for name, arr, res in (("B04_10m.jp2", b04, 10), ("B08_10m.jp2", b08, 10), ("SCL_20m.jp2", scl_arr, 20)):
        with rasterio.open(
            out / name,
            "w",
            driver="JP2OpenJPEG",
            width=arr.shape[1],
            height=arr.shape[0],
            count=1,
            dtype=str(arr.dtype),
            crs="EPSG:32643",
            transform=from_origin(x0, y_top, res, res),
            QUALITY=100,
            REVERSIBLE="YES",  # lossless: default JP2 is lossy and shifts DN/SCL values
        ) as dst:
            dst.write(arr, 1)
    return out, (x0, y_top)


def _s2_http(tmp_path: Path, s2_files: dict[str, Path], search_payload: dict, cache_dir: Path | None = None):
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append((request.method, url))
        if "identity.dataspace.copernicus.eu" in url:
            return httpx.Response(200, json={"access_token": "TEST-TOKEN-NOT-REAL", "expires_in": 600})
        if url.endswith("/search"):
            return httpx.Response(200, json=search_payload)
        for key, path in s2_files.items():
            if key in url:
                return httpx.Response(200, content=path.read_bytes())
        return httpx.Response(404)

    client = CachedHttpClient(
        cache_dir=cache_dir or (tmp_path / "cache"),
        transport=httpx.MockTransport(handler),
        sleep=lambda _s: None,
        min_interval_seconds=0,
        max_retries=1,
        backoff_seconds=0,
    )
    return client, calls


@pytest.fixture
def cdse_test_creds(monkeypatch):
    """Fake .env values for tests (never real credentials)."""
    monkeypatch.setattr(settings, "CDSE_USERNAME", "test-user-not-real")
    monkeypatch.setattr(settings, "CDSE_PASSWORD", "test-pass-not-real")
    monkeypatch.setattr(settings, "CDSE_CLIENT_ID", "cdse-public")


# =========================================================================== HTTP
def test_http_retries_429_and_honours_retry_after(tmp_path):
    sleeps: list[float] = []
    seen = {"n": 0}

    def handler(request):
        seen["n"] += 1
        if seen["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json={"ok": True})

    client = CachedHttpClient(
        cache_dir=tmp_path,
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,
        min_interval_seconds=0,
        max_retries=3,
        backoff_seconds=0.1,
    )
    assert client.get_json("https://example.test/data", cache_key="k1") == {"ok": True}
    assert seen["n"] == 2
    assert sleeps == [2.0]


def test_http_rate_limit_error_after_retries(tmp_path):
    sleeps: list[float] = []
    seen = {"n": 0}

    def handler(request):
        seen["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "0"})

    client = CachedHttpClient(
        cache_dir=tmp_path,
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,
        min_interval_seconds=0,
        max_retries=2,
        backoff_seconds=0.1,
    )
    with pytest.raises(RateLimitError) as excinfo:
        client.get_json("https://example.test/data", cache_key="k2")
    assert excinfo.value.status_code == 429
    assert seen["n"] == 3


def test_http_404_raises_without_retry(tmp_path):
    seen = {"n": 0}

    def handler(request):
        seen["n"] += 1
        return httpx.Response(404)

    client = CachedHttpClient(
        cache_dir=tmp_path,
        transport=httpx.MockTransport(handler),
        sleep=lambda _s: None,
        min_interval_seconds=0,
        max_retries=3,
        backoff_seconds=0.1,
    )
    with pytest.raises(HttpError) as excinfo:
        client.get_json("https://example.test/missing", cache_key="k3")
    assert excinfo.value.status_code == 404
    assert seen["n"] == 1


def test_http_caches_json_and_refetches_after_ttl(tmp_path):
    seen = {"n": 0}

    def handler(request):
        seen["n"] += 1
        return httpx.Response(200, json={"n": seen["n"]})

    client = CachedHttpClient(
        cache_dir=tmp_path,
        transport=httpx.MockTransport(handler),
        sleep=lambda _s: None,
        min_interval_seconds=0,
        max_retries=0,
    )
    assert client.get_json("https://example.test/x", cache_key="k4", ttl_seconds=3600)["n"] == 1
    assert client.get_json("https://example.test/x", cache_key="k4", ttl_seconds=3600)["n"] == 1
    assert seen["n"] == 1
    # age the cache entry beyond TTL
    body, meta = client._paths("k4", ".json")
    info = json.loads(meta.read_text(encoding="utf-8"))
    info["fetched_at"] = 0
    meta.write_text(json.dumps(info), encoding="utf-8")
    assert client.get_json("https://example.test/x", cache_key="k4", ttl_seconds=3600)["n"] == 2
    assert seen["n"] == 2


def test_http_throttles_requests_per_host(tmp_path):
    sleeps: list[float] = []

    def handler(request):
        return httpx.Response(200, json={"ok": True})

    client = CachedHttpClient(
        cache_dir=tmp_path,
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,
        min_interval_seconds=0.5,
        max_retries=0,
    )
    client.get_json("https://example.test/a", cache_key="a")
    client.get_json("https://example.test/b", cache_key="b")
    assert len(sleeps) == 1
    assert sleeps[0] > 0.4


def test_http_get_file_headers_callable_only_on_cache_miss(tmp_path):
    seen = {"n": 0, "headers": 0}

    def handler(request):
        seen["n"] += 1
        assert request.headers.get("authorization") == "Bearer TOKEN"
        return httpx.Response(200, content=b"bytes-1")

    def headers():
        seen["headers"] += 1
        return {"Authorization": "Bearer TOKEN"}

    client = CachedHttpClient(
        cache_dir=tmp_path,
        transport=httpx.MockTransport(handler),
        sleep=lambda _s: None,
        min_interval_seconds=0,
        max_retries=0,
    )
    p1 = client.get_file("https://example.test/f.jp2", headers=headers, cache_key="f1", suffix=".jp2")
    p2 = client.get_file("https://example.test/f.jp2", headers=headers, cache_key="f1", suffix=".jp2")
    assert p1 == p2 and p1.read_bytes() == b"bytes-1"
    assert seen == {"n": 1, "headers": 1}


# ========================================================================= CHIRPS v3
def test_chirps_plan_components_uses_pentads_and_edge_days():
    from app.adapters.chirps_live import pentad_bounds, pentad_of, plan_components

    assert pentad_of(date(2026, 7, 15)) == (2026, 7, 3)
    assert pentad_of(date(2026, 7, 16)) == (2026, 7, 4)
    assert pentad_of(date(2026, 7, 26)) == (2026, 7, 6)
    assert pentad_bounds(2026, 7, 3) == (date(2026, 7, 11), date(2026, 7, 15))
    assert pentad_bounds(2026, 2, 6) == (date(2026, 2, 26), date(2026, 2, 28))
    assert pentad_bounds(2024, 2, 6) == (date(2024, 2, 26), date(2024, 2, 29))

    # 90-day kharif window: 17 full pentads + 3 edge days (no cap, no 90 files)
    comps = plan_components(date(2026, 6, 15), date(2026, 9, 12))
    assert sum((c.end - c.start).days + 1 for c in comps) == 90
    assert len(comps) == 20  # 17 pentads + 3 daily edge days (Jun 15, Sep 11, Sep 12)
    assert [c.kind for c in comps[:2]] == ["daily", "pentad"]
    assert [c.kind for c in comps[-2:]] == ["daily", "daily"]
    assert all(c.kind == "pentad" for c in comps[1:-2])
    assert all(c.code for c in comps)

    # pentad-aligned 10-day window -> 2 pentads only
    aligned = plan_components(date(2026, 7, 6), date(2026, 7, 15))
    assert [c.code for c in aligned] == ["2026.07.2", "2026.07.3"]
    assert all(c.kind == "pentad" for c in aligned)

    # a single day -> one daily component (no cap, no error)
    one = plan_components(date(2026, 7, 15), date(2026, 7, 15))
    assert len(one) == 1 and one[0].kind == "daily" and one[0].code == "2026-07-15"

    # a very long window (1 year) is allowed: pentads keep the file count low
    year = plan_components(date(2026, 1, 1), date(2026, 12, 31))
    assert sum((c.end - c.start).days + 1 for c in year) == 365
    assert len(year) <= 73  # 72 pentads + at most 1 edge day


def test_chirps_live_pentad_aligned_window_sums_pentads_known_answer(tmp_path):
    base = tmp_path / "chirps"
    _write_raster(_pentad_path(base, 2026, 7, 2), np.full((20, 20), 10.0))
    _write_raster(_pentad_path(base, 2026, 7, 3), np.full((20, 20), 5.0))
    adapter = _chirps_adapter(tmp_path, base)
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}

    stat = adapter.compute_statistic(geom, date(2026, 7, 6), date(2026, 7, 15))
    assert stat.value == 15.0
    assert stat.quality == "good"
    prov = stat.provenance
    assert prov["source"] == "CHIRPS v3"
    assert prov["adapter"] == "chirps-live"
    assert prov["acquisition_window"] == "2026-07-06 to 2026-07-15"
    assert prov["days"] == 10
    assert prov["data_status"] == "final"
    assert prov["preliminary_parts"] == []
    assert [c["product"] for c in prov["components"]] == ["pentad final", "pentad final"]
    assert [c["period"] for c in prov["components"]] == ["2026-07-06 to 2026-07-10", "2026-07-11 to 2026-07-15"]
    assert "sample" not in prov  # real adapter output is not labelled SYNTHETIC


def test_chirps_live_partial_pentad_edges_use_daily_rnl(tmp_path):
    base = tmp_path / "chirps"
    _write_chirps_cog(base, date(2026, 7, 14), np.full((20, 20), 3.0))
    _write_chirps_cog(base, date(2026, 7, 15), np.full((20, 20), 2.0))
    _write_chirps_cog(base, date(2026, 7, 16), np.full((20, 20), 1.0))
    adapter = _chirps_adapter(tmp_path, base)
    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 14), date(2026, 7, 16)
    )
    assert stat.value == 6.0
    assert stat.provenance["days"] == 3
    assert [c["product"] for c in stat.provenance["components"]] == ["daily rnl final"] * 3
    assert stat.provenance["data_status"] == "final"


def test_chirps_live_polygon_uses_only_pixels_inside_plot(tmp_path):
    base = tmp_path / "chirps"
    grid = np.full((20, 20), 100.0, dtype=np.float32)
    grid[:, 9] = 2.0  # lon 74.45-74.50
    grid[:, 10] = 4.0  # lon 74.50-74.55
    _write_chirps_cog(base, date(2026, 7, 15), grid)
    adapter = _chirps_adapter(tmp_path, base)
    geom = {
        "type": "Polygon",
        "coordinates": [[[74.46, 18.46], [74.54, 18.46], [74.54, 18.54], [74.46, 18.54], [74.46, 18.46]]],
    }
    stat = adapter.compute_statistic(geom, date(2026, 7, 15), date(2026, 7, 15))
    # 2x2 pixels inside the polygon: cols 9 (2 mm) and 10 (4 mm) -> mean 3 mm
    assert stat.value == 3.0
    assert "sample" not in stat.provenance


def test_chirps_live_no_window_cap_long_window_sums_pentads(tmp_path):
    """The old 10-day cap is gone: an 11+ day window is served from pentad files."""
    base = tmp_path / "chirps"
    total = 0.0
    for pentad in range(1, 7):
        _write_raster(_pentad_path(base, 2026, 7, pentad), np.full((20, 20), float(pentad)))
    # 2026-07-01 .. 2026-07-31: six full pentads, 31 days
    adapter = _chirps_adapter(tmp_path, base)
    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 1), date(2026, 7, 31)
    )
    total = float(sum(range(1, 7)))
    assert stat.value == total
    assert stat.provenance["days"] == 31
    assert len(stat.provenance["components"]) == 6
    assert stat.provenance["data_status"] == "final"


def test_chirps_live_preliminary_pentad_is_labelled(tmp_path):
    base = tmp_path / "chirps"
    # final pentad COG does not exist yet; only the preliminary TIF is published
    _write_raster(_pentad_path(base, 2026, 7, 4, final=False), np.full((20, 20), 12.0), cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 16), date(2026, 7, 20)
    )
    assert stat.value == 12.0
    prov = stat.provenance
    assert prov["data_status"] == "preliminary"
    assert prov["preliminary_parts"] == ["2026-07-16 to 2026-07-20"]
    assert prov["components"][0]["product"] == "pentad preliminary"
    assert "PRELIMINARY CHIRPS data" in stat.note
    assert stat.quality == "marginal"  # preliminary data is not final quality
    assert "sample" not in prov


def test_chirps_live_mixed_final_and_preliminary_daily_is_labelled(tmp_path):
    base = tmp_path / "chirps"
    _write_chirps_cog(base, date(2026, 7, 14), np.full((20, 20), 3.0))
    _write_chirps_cog(base, date(2026, 7, 15), np.full((20, 20), 2.0))
    # final daily rnl for 07-16 not published yet -> preliminary daily sat (IMERG) TIF
    _write_raster(_daily_path(base, date(2026, 7, 16), final=False), np.full((20, 20), 1.0), cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 14), date(2026, 7, 16)
    )
    assert stat.value == 6.0
    prov = stat.provenance
    assert prov["data_status"] == "mixed"
    assert prov["preliminary_parts"] == ["2026-07-16"]
    assert [c["product"] for c in prov["components"]] == ["daily rnl final", "daily rnl final", "daily prelim sat"]
    assert "PRELIMINARY CHIRPS data" in stat.note
    assert stat.quality == "marginal"


def test_chirps_live_nodata_fill_without_nodata_tag_never_counts_as_zero(tmp_path):
    """CHIRPS fill is -9999.0 with ds.nodata = None: point on fill -> fallback, not 0 or -9999."""
    base = tmp_path / "chirps"
    fill = _write_raster(_pentad_path(base, 2026, 7, 2), np.full((20, 20), -9999.0))
    with rasterio.open(fill) as ds:
        assert ds.nodata is None  # the real CHIRPS files do not declare nodata
    adapter = _chirps_adapter(tmp_path, base)
    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 6), date(2026, 7, 10)
    )
    assert stat.value == 80.0  # labelled offline stub, never 0.0 or -9999.0
    assert stat.provenance["sample"] == "SYNTHETIC / OFFLINE SAMPLE"
    assert stat.provenance["live_fallback_reason"] == "ChirpsNoDataError"
    assert "SYNTHETIC / OFFLINE SAMPLE fallback" in stat.note


def test_chirps_live_nodata_in_one_pentad_never_counts_as_zero(tmp_path):
    """One nodata pentad must not be skipped (the window total must not be the other pentad only)."""
    base = tmp_path / "chirps"
    _write_raster(_pentad_path(base, 2026, 7, 2), np.full((20, 20), 10.0))
    _write_raster(_pentad_path(base, 2026, 7, 3), np.full((20, 20), -9999.0))
    adapter = _chirps_adapter(tmp_path, base)
    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 6), date(2026, 7, 15)
    )
    assert stat.value == 80.0  # not 10.0 (skipped pentad) and not 0.0
    assert stat.provenance["live_fallback_reason"] == "ChirpsNoDataError"
    assert "sample" in stat.provenance


def test_chirps_live_negative_values_treated_as_nodata(tmp_path):
    base = tmp_path / "chirps"
    _write_raster(_pentad_path(base, 2026, 7, 2), np.full((20, 20), -1.0))
    adapter = _chirps_adapter(tmp_path, base)
    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 6), date(2026, 7, 10)
    )
    assert stat.value == 80.0
    assert stat.provenance["live_fallback_reason"] == "ChirpsNoDataError"


def test_chirps_live_polygon_ignores_nodata_outside_plot(tmp_path):
    """Fill pixels outside the plot polygon are masked before the mean; inside pixels are valid."""
    base = tmp_path / "chirps"
    grid = np.full((20, 20), -9999.0, dtype=np.float32)
    grid[:, 9] = 2.0
    grid[:, 10] = 4.0
    _write_raster(_pentad_path(base, 2026, 7, 2), grid)
    adapter = _chirps_adapter(tmp_path, base)
    geom = {
        "type": "Polygon",
        "coordinates": [[[74.46, 18.46], [74.54, 18.46], [74.54, 18.54], [74.46, 18.54], [74.46, 18.46]]],
    }
    stat = adapter.compute_statistic(geom, date(2026, 7, 6), date(2026, 7, 10))
    assert stat.value == 3.0
    assert "sample" not in stat.provenance


def test_chirps_live_polygon_nodata_inside_plot_falls_back(tmp_path):
    """A fill pixel inside the plot polygon must not be averaged into the result."""
    base = tmp_path / "chirps"
    grid = np.full((20, 20), 5.0, dtype=np.float32)
    grid[9, 9] = -9999.0  # inside polygon 74.46-74.54 E, 18.46-18.54 N
    _write_raster(_pentad_path(base, 2026, 7, 2), grid)
    adapter = _chirps_adapter(tmp_path, base)
    geom = {
        "type": "Polygon",
        "coordinates": [[[74.46, 18.46], [74.54, 18.46], [74.54, 18.54], [74.46, 18.54], [74.46, 18.46]]],
    }
    stat = adapter.compute_statistic(geom, date(2026, 7, 6), date(2026, 7, 10))
    assert stat.value == 80.0  # fallback stub, not a mean with -9999
    assert stat.provenance["live_fallback_reason"] == "ChirpsNoDataError"
    assert stat.provenance["sample"] == "SYNTHETIC / OFFLINE SAMPLE"


def test_chirps_live_missing_all_sources_falls_back_to_offline_stub(tmp_path):
    adapter = ChirpsLiveAdapter(base_url=str(tmp_path / "empty"), http_client=_chirps_client(tmp_path))
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    stat = adapter.compute_statistic(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert stat.value == 80.0  # offline stub: 4x4 x 5 mm
    assert stat.provenance["sample"] == "SYNTHETIC / OFFLINE SAMPLE"
    assert stat.provenance["live_fallback_reason"] == "ChirpsSourceNotFound"
    assert "SYNTHETIC / OFFLINE SAMPLE fallback" in stat.note
    assert stat.quality == "poor"
    # reason must not leak the geometry or a file path
    assert "74.5" not in stat.provenance["live_fallback_reason"]
    assert "empty" not in stat.provenance["live_fallback_reason"]


def test_chirps_live_window_cache_avoids_rereading_cog(tmp_path):
    base = tmp_path / "chirps"
    _write_raster(_pentad_path(base, 2026, 7, 2), np.full((20, 20), 7.0))
    adapter = _chirps_adapter(tmp_path, base)
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    first = adapter.compute_statistic(geom, date(2026, 7, 6), date(2026, 7, 10))
    assert first.value == 7.0
    # remove the source file: the cached clipped window (.npz) is still valid within TTL
    _pentad_path(base, 2026, 7, 2).unlink()
    second = adapter.compute_statistic(geom, date(2026, 7, 6), date(2026, 7, 10))
    assert second.value == 7.0
    assert second.provenance == first.provenance


def test_chirps_live_compute_normal_uses_30_year_1991_2020_period(tmp_path):
    from app.deps import settings

    assert settings.CHIRPS_NORMAL_START_YEAR == 1991
    assert settings.CHIRPS_NORMAL_END_YEAR == 2020
    base = tmp_path / "chirps"
    for year in range(1991, 2021):
        _write_raster(_daily_path(base, date(year, 7, 15)), np.full((20, 20), float(year - 1990)), cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    normal, prov = adapter.compute_normal(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert normal == 15.5  # mean of 1..30
    assert prov["baseline_source"] == "CHIRPS v3"
    assert prov["baseline_period"] == "1991-2020"
    assert prov["baseline_years"] == list(range(1991, 2021))
    assert prov["baseline_years_count"] == 30
    assert prov["baseline_missing_years"] == []
    assert prov["baseline_data_status"] == "final"
    assert "sample" not in prov


def test_chirps_live_compute_normal_missing_and_nodata_years_not_zero(tmp_path):
    base = tmp_path / "chirps"
    for year in range(1991, 2021):
        if year == 2003:
            continue  # missing file: must not count as 0 mm
        arr = np.full((20, 20), -9999.0) if year == 2004 else np.full((20, 20), 10.0)
        _write_raster(_daily_path(base, date(year, 7, 15)), arr, cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    normal, prov = adapter.compute_normal(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert normal == 10.0  # missing 2003 and nodata 2004 are skipped, not 0 mm
    assert prov["baseline_years_count"] == 28
    assert prov["baseline_missing_years"] == [2003, 2004]


def test_chirps_live_compute_normal_needs_min_years(tmp_path):
    base = tmp_path / "chirps"
    for year in range(2010, 2021):  # only 11 of the 30 normal years
        _write_raster(_daily_path(base, date(year, 7, 15)), np.full((20, 20), 10.0), cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    with pytest.raises(ValueError, match="at least 20 valid years"):
        adapter.compute_normal(geom, date(2026, 7, 15), date(2026, 7, 15))


def test_chirps_live_compute_normal_excludes_claim_year(tmp_path, monkeypatch):
    from app.deps import settings

    monkeypatch.setattr(settings, "CHIRPS_NORMAL_START_YEAR", 2000)
    monkeypatch.setattr(settings, "CHIRPS_NORMAL_END_YEAR", 2004)
    monkeypatch.setattr(settings, "CHIRPS_NORMAL_MIN_YEARS", 3)
    base = tmp_path / "chirps"
    for year, value in {2000: 10.0, 2001: 10.0, 2002: 100.0, 2003: 10.0, 2004: 10.0}.items():
        _write_raster(_daily_path(base, date(year, 7, 15)), np.full((20, 20), value), cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    normal, prov = adapter.compute_normal(geom, date(2002, 7, 15), date(2002, 7, 15))
    assert normal == 10.0  # claim year 2002 (100 mm) excluded
    assert prov["baseline_years"] == [2000, 2001, 2003, 2004]
    assert prov["baseline_period"] == "2000-2004"


def test_chirps_live_compute_normal_window_uses_pentads(tmp_path, monkeypatch):
    from app.deps import settings

    monkeypatch.setattr(settings, "CHIRPS_NORMAL_START_YEAR", 2000)
    monkeypatch.setattr(settings, "CHIRPS_NORMAL_END_YEAR", 2002)
    monkeypatch.setattr(settings, "CHIRPS_NORMAL_MIN_YEARS", 3)
    base = tmp_path / "chirps"
    for year in range(2000, 2003):
        for pentad in range(1, 7):
            _write_raster(_pentad_path(base, year, 7, pentad), np.full((20, 20), 5.0), cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    normal, prov = adapter.compute_normal(geom, date(2026, 7, 1), date(2026, 7, 31))
    assert normal == 30.0  # 6 pentads x 5 mm per year, mean over 3 years
    assert prov["baseline_years"] == [2000, 2001, 2002]
    assert prov["baseline_data_status"] == "final"


def test_chirps_normal_cache_no_ttl_per_pixel_key_has_version_and_period(tmp_path, monkeypatch):
    """Normal cache: per 0.05-degree pixel, no TTL, key has product version + period."""
    from app.deps import settings

    base = tmp_path / "chirps"
    for year in range(1991, 2021):
        _write_raster(_daily_path(base, date(year, 7, 15)), np.full((20, 20), 10.0), cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    first, prov1 = adapter.compute_normal(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert first == 10.0
    assert prov1["normal_cache"] == "miss"
    cache_files = list((adapter.cache_dir / "normals").glob("*.json"))
    assert len(cache_files) == 1
    entry = json.loads(cache_files[0].read_text(encoding="utf-8"))
    assert entry["product_version"] == "v3.0"
    assert entry["period"] == "1991-2020"
    assert "chirps-normal-v1:v3.0:1991-2020:07-15..07-15" in entry["key"]
    # make the file look old (10 days) and delete every source raster:
    # a normal never expires and never needs a re-read
    old = time.time() - 10 * 86400
    import os

    os.utime(cache_files[0], (old, old))
    for year in range(1991, 2021):
        _daily_path(base, date(year, 7, 15)).unlink()
    second, prov2 = adapter.compute_normal(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert second == 10.0
    assert prov2["normal_cache"] == "hit"
    assert prov2["baseline_years"] == prov1["baseline_years"]
    # key changes with the product version and with the normal period
    key_a = adapter._normal_key("r830c5090", date(2026, 7, 15), date(2026, 7, 15), 1991, 2020)
    key_b = adapter._normal_key("r830c5090", date(2026, 7, 15), date(2026, 7, 15), 1992, 2020)
    key_c = adapter._normal_key("r831c5090", date(2026, 7, 15), date(2026, 7, 15), 1991, 2020)
    assert len({key_a, key_b, key_c}) == 3
    monkeypatch.setattr(settings, "CHIRPS_NORMAL_START_YEAR", 1992)
    with pytest.raises(ValueError, match="at least 20 valid years"):
        adapter.compute_normal(geom, date(2026, 7, 15), date(2026, 7, 15))


def test_chirps_normal_per_pixel_cache_two_points(tmp_path):
    base = tmp_path / "chirps"
    grid = np.zeros((20, 20), dtype=np.float32)
    for col in range(20):
        grid[:, col] = float(col)
    for year in range(1991, 2021):
        _write_raster(_daily_path(base, date(year, 7, 15)), grid, cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    p1 = {"type": "Point", "coordinates": [74.5, 18.5]}  # test col 10
    p2 = {"type": "Point", "coordinates": [74.6, 18.5]}  # test col 12
    n1, prov1 = adapter.compute_normal(p1, date(2026, 7, 15), date(2026, 7, 15))
    assert n1 == 10.0 and prov1["normal_cache"] == "miss"
    n1_hit, prov1_hit = adapter.compute_normal(p1, date(2026, 7, 15), date(2026, 7, 15))
    assert n1_hit == 10.0 and prov1_hit["normal_cache"] == "hit"
    n2, prov2 = adapter.compute_normal(p2, date(2026, 7, 15), date(2026, 7, 15))
    assert n2 == 12.0 and prov2["normal_cache"] == "miss"
    assert len(list((adapter.cache_dir / "normals").glob("*.json"))) == 2
    for year in range(1991, 2021):
        _daily_path(base, date(year, 7, 15)).unlink()
    n2_hit, prov2_hit = adapter.compute_normal(p2, date(2026, 7, 15), date(2026, 7, 15))
    assert n2_hit == 12.0 and prov2_hit["normal_cache"] == "hit"


def test_chirps_normal_taluka_reads_one_block_per_file(tmp_path):
    """20 plots in one taluka: one block read per file (30), not 20 x 30 reads."""
    base = tmp_path / "chirps"
    grid = np.zeros((20, 20), dtype=np.float32)
    for col in range(20):
        grid[:, col] = float(col)
    for year in range(1991, 2021):
        _write_raster(_daily_path(base, date(year, 7, 15)), grid, cog=False)
    adapter = _chirps_adapter(tmp_path, base)
    calls: list[str] = []
    original = adapter._read_block

    def counting_read_block(url, bounds):
        calls.append(url)
        return original(url, bounds)

    adapter._read_block = counting_read_block  # type: ignore[method-assign]
    points = [{"type": "Point", "coordinates": [74.45 + 0.025 * i, 18.4 + 0.02 * (i % 5)]} for i in range(20)]
    results = adapter.compute_normal_batch(points, date(2026, 7, 15), date(2026, 7, 15))
    assert len(results) == 20
    assert len(calls) == 30  # one block per daily file (30 years), not 600
    assert len(set(calls)) == 30
    from app.adapters.chirps_live import _grid_index

    transform = from_origin(74.0, 19.0, 0.05, 0.05)
    for geom, (normal, prov) in zip(points, results):
        _r, c = _grid_index(transform, *geom["coordinates"])
        assert normal == pytest.approx(float(c))
        assert prov["normal_cache"] == "miss"
        assert prov["baseline_period"] == "1991-2020"
        assert prov["baseline_years_count"] == 30
    # second run for the same 20 plots: all hit, zero file reads
    calls.clear()
    again = adapter.compute_normal_batch(points, date(2026, 7, 15), date(2026, 7, 15))
    assert len(calls) == 0
    assert all(prov["normal_cache"] == "hit" for _n, prov in again)
    assert [round(n, 3) for n, _p in again] == [round(n, 3) for n, _p in results]


def test_chirps_normal_parallel_workers_capped_at_4(tmp_path, monkeypatch):
    from app.deps import settings

    monkeypatch.setattr(settings, "CHIRPS_NORMAL_MAX_WORKERS", 16)
    adapter = _chirps_adapter(tmp_path, tmp_path / "chirps")
    assert adapter.normal_workers == 4
    monkeypatch.setattr(settings, "CHIRPS_NORMAL_MAX_WORKERS", 0)
    adapter = _chirps_adapter(tmp_path, tmp_path / "chirps")
    assert adapter.normal_workers == 1


def test_chirps_live_reads_recorded_real_chirps_window(tmp_path):
    """Recorded real CHIRPS v3 GeoTIFF window for 2026-07-15 (0.0 mm in this area)."""
    fixture = FIXTURES / "chirps_v3_rnl_2026-07-15_solapur_window.tif"
    base = tmp_path / "chirps"
    target = base / "daily" / "final" / "rnl" / "cogs" / "2026" / "chirps-v3.0.rnl.2026.07.15.cog"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(fixture, target)
    adapter = ChirpsLiveAdapter(base_url=str(base), http_client=_chirps_client(tmp_path))
    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 15), date(2026, 7, 15)
    )
    assert stat.value == 0.0
    assert stat.quality == "good"
    assert stat.provenance["source"] == "CHIRPS v3"
    assert stat.provenance["acquisition_window"] == "2026-07-15 to 2026-07-15"
    assert "sample" not in stat.provenance


# ==================================================================== Sentinel-2 L2A
def test_baseline_has_offset():
    assert baseline_has_offset("05.12") is True
    assert baseline_has_offset("04.00") is True
    assert baseline_has_offset("4.0") is True
    assert baseline_has_offset("03.01") is False
    with pytest.raises(ValueError):
        baseline_has_offset("")
    with pytest.raises(ValueError):
        baseline_has_offset("N0512")


def test_s2_pick_scene_uses_recorded_stac_fixture():
    items = _recorded_items()["features"]
    assert len(items) == 2
    picked = Sentinel2LiveAdapter.pick_scene(items)
    lowest = min(items, key=lambda it: it["properties"]["eo:cloud_cover"])
    assert picked["id"] == lowest["id"]
    # missing eo:cloud_cover is treated as 100 % (worst)
    a = _make_item("A", cloud=None)
    a["properties"]["eo:cloud_cover"] = None
    b = _make_item("B", cloud=99.0)
    assert Sentinel2LiveAdapter.pick_scene([a, b])["id"] == "B"
    assert Sentinel2LiveAdapter.pick_scene([]) is None


def test_s2_live_search_request_body_and_cache(tmp_path, cdse_test_creds):
    payload = _recorded_items()
    client, calls = _s2_http(tmp_path, {}, payload)
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if str(request.url).endswith("/search"):
            seen_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=payload)
        return httpx.Response(404)

    adapter = Sentinel2LiveAdapter(
        http_client=CachedHttpClient(
            cache_dir=tmp_path / "cache",
            transport=httpx.MockTransport(handler),
            sleep=lambda _s: None,
            min_interval_seconds=0,
            max_retries=0,
        )
    )
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    items = adapter.search_items(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert len(items) == 2
    body = seen_bodies[0]
    assert body["collections"] == ["sentinel-2-l2a"]
    assert body["bbox"] == [74.5, 18.5, 74.5, 18.5]
    # default S2_SEARCH_PAD_DAYS = 5
    assert body["datetime"] == "2026-07-10T00:00:00Z/2026-07-20T23:59:59Z"
    # second call is served from the disk cache
    adapter.search_items(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert len(seen_bodies) == 1


def test_s2_live_point_ndvi_baseline_05_and_token_used_once(tmp_path, cdse_test_creds):
    files, _ = _write_s2_rasters(tmp_path, red_dn=2500, nir_dn=5500)
    s2_files = {name: files / name for name in ("B04_10m.jp2", "B08_10m.jp2", "SCL_20m.jp2")}
    payload = {"type": "FeatureCollection", "features": [_make_item(version="05.12")]}
    client, calls = _s2_http(tmp_path, s2_files, payload)
    adapter = Sentinel2LiveAdapter(http_client=client)

    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 15), date(2026, 7, 15)
    )
    # baseline >= 04.00: SR = (DN - 1000) / 10000 -> red 0.15, NIR 0.45 -> NDVI 0.5
    assert stat.value == pytest.approx(0.5, abs=1e-3)
    assert stat.quality == "good"
    prov = stat.provenance
    assert prov["source"] == "Sentinel-2 L2A"
    assert prov["adapter"] == "sentinel2-live"
    assert prov["acquisition_date"] == "2026-07-14"
    assert prov["acquisition_window"] == "2026-07-14T05:32:41Z"
    assert prov["item_id"] == "TEST_ITEM"
    assert prov["version"] == "processing baseline 05.12"
    assert "sample" not in prov
    assert stat.note.startswith("cloud_fraction=0.000; item=TEST_ITEM")
    # 1 token + 1 STAC search + 3 assets; token requested only once
    token_calls = [c for c in calls if "identity.dataspace.copernicus.eu" in c[1]]
    assert len(token_calls) == 1
    assert len(calls) == 5


def test_s2_live_baseline_03_uses_no_offset(tmp_path, cdse_test_creds):
    files, _ = _write_s2_rasters(tmp_path, red_dn=1500, nir_dn=4500)
    s2_files = {name: files / name for name in ("B04_10m.jp2", "B08_10m.jp2", "SCL_20m.jp2")}
    payload = {"type": "FeatureCollection", "features": [_make_item(version="03.01")]}
    client, _ = _s2_http(tmp_path, s2_files, payload)
    adapter = Sentinel2LiveAdapter(http_client=client)
    stat = adapter.compute_statistic(
        {"type": "Point", "coordinates": [74.5, 18.5]}, date(2026, 7, 15), date(2026, 7, 15)
    )
    # baseline < 04.00: SR = DN / 10000 -> red 0.15, NIR 0.45 -> NDVI 0.5
    assert stat.value == pytest.approx(0.5, abs=1e-3)
    assert stat.provenance["version"] == "processing baseline 03.01"


def test_s2_live_second_run_is_fully_cached_no_network(tmp_path, cdse_test_creds):
    files, _ = _write_s2_rasters(tmp_path)
    s2_files = {name: files / name for name in ("B04_10m.jp2", "B08_10m.jp2", "SCL_20m.jp2")}
    payload = {"type": "FeatureCollection", "features": [_make_item()]}
    cache_dir = tmp_path / "shared-cache"
    client, calls = _s2_http(tmp_path, s2_files, payload, cache_dir=cache_dir)
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    first = Sentinel2LiveAdapter(http_client=client).compute_statistic(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert first.value == pytest.approx(0.5, abs=1e-3)
    n_first = len(calls)
    assert n_first == 5

    def no_network(request):
        raise AssertionError("network must not be called on a cache hit")

    fresh = Sentinel2LiveAdapter(
        http_client=CachedHttpClient(
            cache_dir=cache_dir,
            transport=httpx.MockTransport(no_network),
            sleep=lambda _s: None,
            min_interval_seconds=0,
            max_retries=0,
        )
    )
    second = fresh.compute_statistic(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert second.value == pytest.approx(0.5, abs=1e-3)
    assert second.provenance["adapter"] == "sentinel2-live"
    assert len(calls) == n_first


def test_s2_live_polygon_cloud_fraction_from_scl_and_cloud_mask(tmp_path, cdse_test_creds):
    scl = np.full((20, 20), 4, dtype=np.uint16)  # vegetation
    scl[0:10, 0:10] = 9  # 25 % of the scene: cloud, high probability
    files, (x0, y_top) = _write_s2_rasters(tmp_path, scl=scl)
    s2_files = {name: files / name for name in ("B04_10m.jp2", "B08_10m.jp2", "SCL_20m.jp2")}
    payload = {"type": "FeatureCollection", "features": [_make_item()]}
    client, _ = _s2_http(tmp_path, s2_files, payload)
    adapter = Sentinel2LiveAdapter(http_client=client)

    # Polygon inset 20 m from the 400 m raster edge, converted to lon/lat
    ring_utm = [(x0 + 20, y_top - 380), (x0 + 380, y_top - 380), (x0 + 380, y_top - 20), (x0 + 20, y_top - 20)]
    lons, lats = warp_transform("EPSG:32643", "EPSG:4326", [p[0] for p in ring_utm], [p[1] for p in ring_utm])
    ring = [[float(lo), float(la)] for lo, la in zip(lons, lats)]
    ring.append(ring[0])
    geom = {"type": "Polygon", "coordinates": [ring]}

    stat = adapter.compute_statistic(geom, date(2026, 7, 15), date(2026, 7, 15))
    cf = float(stat.note.split("cloud_fraction=")[1].split(";")[0])
    assert cf == pytest.approx(0.25, abs=0.03)
    assert stat.value == pytest.approx(0.5, abs=1e-3)
    assert stat.quality == "marginal"  # 0.2 < cloud_fraction <= 0.5
    assert "sample" not in stat.provenance


def test_s2_live_fully_cloudy_polygon_returns_poor_real_provenance(tmp_path, cdse_test_creds):
    scl = np.full((20, 20), 9, dtype=np.uint16)
    files, (x0, y_top) = _write_s2_rasters(tmp_path, scl=scl)
    s2_files = {name: files / name for name in ("B04_10m.jp2", "B08_10m.jp2", "SCL_20m.jp2")}
    payload = {"type": "FeatureCollection", "features": [_make_item()]}
    client, _ = _s2_http(tmp_path, s2_files, payload)
    ring_utm = [(x0 + 20, y_top - 380), (x0 + 380, y_top - 380), (x0 + 380, y_top - 20), (x0 + 20, y_top - 20)]
    lons, lats = warp_transform("EPSG:32643", "EPSG:4326", [p[0] for p in ring_utm], [p[1] for p in ring_utm])
    ring = [[float(lo), float(la)] for lo, la in zip(lons, lats)]
    ring.append(ring[0])
    stat = Sentinel2LiveAdapter(http_client=client).compute_statistic(
        {"type": "Polygon", "coordinates": [ring]}, date(2026, 7, 15), date(2026, 7, 15)
    )
    assert stat.quality == "poor"
    assert "cloud_fraction=1.000" in stat.note
    assert "no cloud-free pixels" in stat.note
    assert stat.provenance["adapter"] == "sentinel2-live"
    assert "sample" not in stat.provenance
    assert stat.value == pytest.approx(0.5, abs=1e-3)


def test_s2_live_without_credentials_falls_back_without_network(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CDSE_USERNAME", "")
    monkeypatch.setattr(settings, "CDSE_PASSWORD", "")

    def no_network(request):
        raise AssertionError("no network call allowed without credentials")

    adapter = Sentinel2LiveAdapter(
        http_client=CachedHttpClient(
            cache_dir=tmp_path / "cache",
            transport=httpx.MockTransport(no_network),
            sleep=lambda _s: None,
            min_interval_seconds=0,
            max_retries=0,
        )
    )
    geom = {"type": "Point", "coordinates": [74.5, 18.5]}
    stat = adapter.compute_statistic(geom, date(2026, 7, 15), date(2026, 7, 15))
    stub = Sentinel2Adapter().compute_statistic(geom, date(2026, 7, 15), date(2026, 7, 15))
    assert stat.value == stub.value
    assert stat.provenance["sample"] == "SYNTHETIC / OFFLINE SAMPLE"
    assert stat.provenance["live_fallback_reason"] == "RuntimeError"
    assert "cloud_fraction=" in stat.note
    assert "SYNTHETIC / OFFLINE SAMPLE fallback" in stat.note


# ===================================================================== registry
# ============================================================ live_check_s2 tool
def test_live_check_s2_missing_credentials_no_network(tmp_path, monkeypatch, capsys):
    from app.tools import live_check_s2

    monkeypatch.setattr(settings, "CDSE_USERNAME", "")
    monkeypatch.setattr(settings, "CDSE_PASSWORD", "")

    def no_network(request):
        raise AssertionError("no network without credentials")

    client = CachedHttpClient(
        cache_dir=tmp_path / "cache",
        transport=httpx.MockTransport(no_network),
        sleep=lambda _s: None,
        min_interval_seconds=0,
        max_retries=0,
    )
    result = live_check_s2.run_live_check(18.5, 74.5, date(2026, 7, 15), client=client)
    assert result["ok"] is False
    assert result["failed_step"] == "credentials"
    rc = live_check_s2.main(["--json"])
    assert rc == 2
    out = capsys.readouterr().out
    assert "missing CDSE_USERNAME or CDSE_PASSWORD" in out


def test_live_check_s2_mocked_flow_downloads_one_asset_no_secrets(tmp_path, cdse_test_creds):
    from app.tools import live_check_s2

    files, _ = _write_s2_rasters(tmp_path)
    s2_files = {name: files / name for name in ("B04_10m.jp2", "B08_10m.jp2", "SCL_20m.jp2")}
    payload = {"type": "FeatureCollection", "features": [_make_item()]}
    cache = tmp_path / "lc-cache"
    client, calls = _s2_http(tmp_path, s2_files, payload, cache_dir=cache)

    result = live_check_s2.run_live_check(
        18.5, 74.5, date(2026, 7, 15), asset="SCL_20m", full=True, cache_dir=cache, client=client
    )
    assert result["ok"] is True
    assert result["steps"]["stac_search"]["items"] == 1
    assert result["steps"]["scene"]["item_id"] == "TEST_ITEM"
    assert result["steps"]["token"]["ok"] is True
    dl = result["steps"]["download"]
    assert dl["asset"] == "SCL_20m"
    assert dl["bytes"] == s2_files["SCL_20m.jp2"].stat().st_size
    assert dl["from_cache"] is False
    assert dl["raster"]["shape"] == [20, 20] and dl["raster"]["dtype"] == "uint16"
    assert result["steps"]["full_stat"]["ndvi"] == pytest.approx(0.5, abs=1e-3)

    blob = json.dumps(result, default=str)
    text = live_check_s2._format_text(result)
    for secret in ("TEST-TOKEN-NOT-REAL", "test-pass-not-real", "test-user-not-real"):
        assert secret not in blob and secret not in text

    # second run: the asset download is not repeated (served from the disk cache)
    asset_calls_before = [c for c in calls if "SCL_20m.jp2" in c[1]]
    again = live_check_s2.run_live_check(18.5, 74.5, date(2026, 7, 15), asset="SCL_20m", cache_dir=cache, client=client)
    assert again["ok"] is True
    assert again["steps"]["download"]["from_cache"] is True
    asset_calls_after = [c for c in calls if "SCL_20m.jp2" in c[1]]
    assert len(asset_calls_before) == 1 and asset_calls_after == asset_calls_before


def test_adapter_mode_selects_live_or_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(settings, "ADAPTER_MODE", "offline")
    assert isinstance(get_adapter("chirps"), ChirpsAdapter)
    assert isinstance(get_adapter("sentinel2"), Sentinel2Adapter)
    assert isinstance(get_adapter("sentinel1"), Sentinel1Adapter)

    monkeypatch.setattr(settings, "ADAPTER_MODE", "live")
    assert isinstance(get_adapter("chirps"), ChirpsLiveAdapter)
    # default live route is cog (no account, no client credential)
    assert isinstance(get_adapter("sentinel2"), Sentinel2CogAdapter)
    # route selection by config
    monkeypatch.setattr(settings, "S2_LIVE_ROUTE", "odata")
    assert isinstance(get_adapter("sentinel2"), Sentinel2LiveAdapter)
    monkeypatch.setattr(settings, "S2_LIVE_ROUTE", "statistical")
    assert isinstance(get_adapter("sentinel2"), Sentinel2StatsAdapter)
    monkeypatch.setattr(settings, "S2_LIVE_ROUTE", "cog")
    assert isinstance(get_adapter("sentinel2"), Sentinel2CogAdapter)
    # Sentinel-1 has a live adapter (pilot talukas only; falls back to the stub)
    assert isinstance(get_adapter("sentinel1"), Sentinel1CogAdapter)
    assert get_adapter("sentinel1").live is True
    # sources without a live adapter stay on the offline stub
    assert not hasattr(get_adapter("era5"), "live")
    assert not hasattr(get_adapter("nisar"), "live")
