"""Sentinel-2 L2A live adapter — NDVI + SCL cloud fraction via Copernicus STAC.

Official docs read before writing this adapter (2026-12-25):
- STAC API: https://documentation.dataspace.copernicus.eu/APIs/STAC.html
  endpoint https://stac.dataspace.copernicus.eu/v1 , collection sentinel-2-l2a
- Download API (OData): https://documentation.dataspace.copernicus.eu/APIs/OData.html
  assets have `alternate.https.href`; download needs a Bearer token
- Token: https://documentation.dataspace.copernicus.eu/APIs/Token.html
  password grant, client_id=cdse-public, username/password from .env only
  (token lifetimes unverified)
- L2A bands and SCL codes:
  https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Data/S2L2A.html
- Reflectance offset for processing baseline >= 04.00:
  https://sentiwiki.copernicus.eu/web/s2-products
  SR = (DN + BOA_ADD_OFFSET) / QUANTIFICATION_VALUE = (DN - 1000) / 10000
  older baselines (< 04.00): DN / 10000. DN=0 means NO_DATA.

Band choice: B04_10m (red), B08_10m (NIR), SCL_20m (scene classification).
NDVI = (NIR - Red) / (NIR + Red), median over cloud-free plot pixels.
cloud_fraction = cloudy plot pixels / all plot pixels, using SCL classes
SCL_CLOUD_CLASSES (3 cloud shadow, 8 medium, 9 high, 10 cirrus), nearest-
resampled to the 10 m grid.

Unverified: live download/token path (no CDSE credentials available at build
time); verified only with mocked HTTP + recorded STAC item fixture.

Fallback: on any failure the offline Sentinel-2 stub result is returned with
the "SYNTHETIC / OFFLINE SAMPLE" label and a short reason (no claim details).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from app.deps import settings

from .base import BaseAdapter, RasterRef, StatResult
from .geo import geometry_bounds, point_xy, to_crs
from .http import CachedHttpClient, cache_root
from .sentinel2 import SCL_CLOUD_CLASSES, Sentinel2Adapter

try:  # pragma: no cover - GIS wheels may be absent
    import rasterio  # type: ignore
    from rasterio.features import geometry_mask  # type: ignore
    from rasterio.warp import Resampling, reproject  # type: ignore
    from rasterio.windows import Window, from_bounds  # type: ignore

    HAS_RASTERIO = True
except Exception:  # pragma: no cover
    rasterio = None  # type: ignore
    HAS_RASTERIO = False


SCL_NODATA = {0}  # no data
SCL_SATURATED = {1}
CLEAR_CLASSES = {2, 4, 5, 6, 11}  # dark area, vegetation, bare soil, water, snow/ice
BANDS = ("B04_10m", "B08_10m", "SCL_20m")


def baseline_has_offset(version: str) -> bool:
    """True when processing baseline >= 04.00 (BOA_ADD_OFFSET = -1000)."""
    match = re.match(r"^\s*(\d+)\.(\d+)", str(version or ""))
    if not match:
        raise ValueError("missing or invalid processing:version")
    major, minor = int(match.group(1)), int(match.group(2))
    return (major, minor) >= (4, 0)


class Sentinel2LiveAdapter(BaseAdapter):
    live = True

    def __init__(self, http_client: CachedHttpClient | None = None):
        super().__init__("Sentinel-2 L2A", "sentinel-2-l2a")
        self.http = http_client or CachedHttpClient(cache_dir=cache_root() / "sentinel2")
        self._token: str | None = None
        self._token_expiry: float = 0.0

    # ------------------------------------------------------------------ auth
    @staticmethod
    def _require_credentials() -> None:
        if not (settings.CDSE_USERNAME and settings.CDSE_PASSWORD):
            raise RuntimeError("CDSE credentials not configured in .env")

    def _access_token(self) -> str:
        self._require_credentials()
        if self._token and time.time() < self._token_expiry:
            return self._token
        payload = self.http.post_form(
            settings.CDSE_TOKEN_URL,
            data={
                "grant_type": "password",
                "client_id": settings.CDSE_CLIENT_ID,
                "username": settings.CDSE_USERNAME,
                "password": settings.CDSE_PASSWORD,
            },
        )
        token = payload.get("access_token")
        if not token:
            raise RuntimeError("CDSE token response has no access_token")
        expires = float(payload.get("expires_in", 600))
        self._token = token
        self._token_expiry = time.time() + max(30.0, expires - 30.0)
        return token

    # -------------------------------------------------------------- STAC query
    def search_items(self, geometry: dict, start: date, end: date) -> list[dict]:
        bbox = geometry_bounds(geometry)
        pad = timedelta(days=settings.S2_SEARCH_PAD_DAYS)
        s = (start - pad).isoformat()
        e = (end + pad).isoformat()
        body = {
            "collections": ["sentinel-2-l2a"],
            "bbox": [round(v, 4) for v in bbox],
            "datetime": f"{s}T00:00:00Z/{e}T23:59:59Z",
            "limit": 50,
        }
        url = f"{settings.CDSE_STAC_URL.rstrip('/')}/search"
        cache_key = "stac-search:" + hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
        data = self.http.post_json(
            url,
            json_body=body,
            cache_key=cache_key,
            ttl_seconds=settings.STAC_CACHE_TTL_SECONDS,
        )
        return list((data or {}).get("features") or [])

    @staticmethod
    def pick_scene(items: list[dict]) -> dict | None:
        """Least cloudy scene; ties broken by earliest datetime."""
        if not items:
            return None

        def key(item: dict):
            props = item.get("properties") or {}
            cc = props.get("eo:cloud_cover")
            try:
                cc = float(cc)
            except (TypeError, ValueError):
                cc = 100.0
            return (cc, str(props.get("datetime") or ""))

        return sorted(items, key=key)[0]

    # ---------------------------------------------------------------- assets
    @staticmethod
    def _asset_href(item: dict, key: str) -> str:
        asset = (item.get("assets") or {}).get(key)
        if not asset:
            raise ValueError(f"STAC item has no asset {key}")
        alternate = (asset.get("alternate") or {}).get("https") or {}
        href = alternate.get("href") or asset.get("href")
        if not href or not str(href).startswith("http"):
            raise ValueError(f"STAC asset {key} has no https download URL")
        return str(href)

    def _asset_file(self, item: dict, key: str) -> Path:
        href = self._asset_href(item, key)
        suffix = ".jp2" if href.lower().split("?")[0].endswith(".jp2") else ".bin"
        item_id = str(item.get("id", "unknown"))
        token_headers = lambda: {"Authorization": f"Bearer {self._access_token()}"}  # noqa: E731
        return self.http.get_file(
            href,
            headers=token_headers,
            cache_key=f"s2-asset:{item_id}:{key}",
            ttl_seconds=settings.CACHE_TTL_SECONDS,
            suffix=suffix,
        )

    # ----------------------------------------------------------------- fetch
    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        self._require_credentials()
        items = self.search_items(geometry, start, end)
        item = self.pick_scene(items)
        if item is None:
            raise ValueError("no Sentinel-2 L2A scene in window")
        assets = {key: self._asset_file(item, key) for key in BANDS}
        return RasterRef(
            source=self.source_name,
            collection=self.collection,
            acquisition_start=start,
            acquisition_end=end,
            array=None,
            offline=False,
            metadata={"item": item, "assets": assets},
        )

    # --------------------------------------------------------------- analysis
    @staticmethod
    def _window(ds, minx: float, miny: float, maxx: float, maxy: float) -> Window:
        raw = from_bounds(minx, miny, maxx, maxy, ds.transform)
        col0 = max(0, int(round(raw.col_off)))
        row0 = max(0, int(round(raw.row_off)))
        col1 = min(ds.width, int(round(raw.col_off + raw.width)))
        row1 = min(ds.height, int(round(raw.row_off + raw.height)))
        if col1 <= col0 or row1 <= row0:
            raise ValueError("plot outside Sentinel-2 tile")
        return Window(col0, row0, col1 - col0, row1 - row0)

    def _analyse(self, item: dict, assets: dict[str, Path], geometry: dict) -> StatResult:
        props = item.get("properties") or {}
        version = str(props.get("processing:version") or "")
        offset = -1000.0 if baseline_has_offset(version) else 0.0
        scale = 10000.0

        with (
            rasterio.open(assets["B04_10m"]) as r_ds,
            rasterio.open(assets["B08_10m"]) as n_ds,
            rasterio.open(assets["SCL_20m"]) as s_ds,
        ):
            geo = to_crs(geometry, r_ds.crs)
            if geo.get("type") == "Point":
                x, y = point_xy(geo)
                b04 = float(next(r_ds.sample([(x, y)]))[0])
                b08 = float(next(n_ds.sample([(x, y)]))[0])
                scl = float(next(s_ds.sample([(x, y)]))[0])
                if b04 <= 0 or b08 <= 0:
                    raise ValueError("no data at plot point")
                cloudy = int(scl) in SCL_CLOUD_CLASSES
                cloud_fraction = 1.0 if cloudy else 0.0
                red = (b04 + offset) / scale
                nir = (b08 + offset) / scale
                denom = nir + red
                if denom == 0:
                    raise ValueError("zero reflectance denominator")
                ndvi = float((nir - red) / denom)
                valid_pixels = 1
                note_extra = ""
                if cloudy or int(scl) in SCL_NODATA:
                    note_extra = "; point pixel is cloud/no-data"
            else:
                minx, miny, maxx, maxy = geometry_bounds(geo)
                win = self._window(r_ds, minx, miny, maxx, maxy)
                win_t = r_ds.window_transform(win)
                b04_arr = r_ds.read(1, window=win).astype(np.float64)
                b08_arr = n_ds.read(1, window=win).astype(np.float64)
                if b08_arr.shape != b04_arr.shape:
                    raise ValueError("B04_10m and B08_10m grids differ")
                scl_win = self._window(s_ds, minx, miny, maxx, maxy)
                scl_t = s_ds.window_transform(scl_win)
                scl_arr = s_ds.read(1, window=scl_win).astype(np.float32)

                in_plot = geometry_mask(
                    [geo],
                    out_shape=b04_arr.shape,
                    transform=win_t,
                    invert=True,
                    all_touched=True,
                )
                if not in_plot.any():
                    raise ValueError("no Sentinel-2 pixels inside plot polygon")

                # Nearest-resample SCL classes onto the 10 m plot window grid
                scl_on_10m = np.full(b04_arr.shape, np.nan, dtype=np.float32)
                reproject(
                    source=scl_arr,
                    destination=scl_on_10m,
                    src_transform=scl_t,
                    src_crs=s_ds.crs,
                    dst_transform=win_t,
                    dst_crs=r_ds.crs,
                    resampling=Resampling.nearest,
                    src_nodata=np.nan,
                    dst_nodata=np.nan,
                )
                cloudy_mask = np.isin(scl_on_10m, list(SCL_CLOUD_CLASSES))
                total = int(in_plot.sum())
                cloud_fraction = float((cloudy_mask & in_plot).sum()) / total if total else 1.0

                band_ok = (b04_arr > 0) & (b08_arr > 0)
                clear = in_plot & band_ok & np.isfinite(scl_on_10m) & (~cloudy_mask)
                clear &= ~np.isin(scl_on_10m, list(SCL_NODATA | SCL_SATURATED))
                used = clear
                note_extra = ""
                if not used.any():
                    # Fully cloudy/nodata plot: still return real scene provenance,
                    # compute NDVI on all valid-band pixels, and mark quality poor.
                    used = in_plot & band_ok & ~np.isin(scl_on_10m, list(SCL_NODATA))
                    note_extra = "; no cloud-free pixels"
                    if not used.any():
                        raise ValueError("no valid Sentinel-2 pixels in plot")
                red = (b04_arr[used] + offset) / scale
                nir = (b08_arr[used] + offset) / scale
                denom = nir + red
                ok = denom != 0
                if not ok.any():
                    raise ValueError("zero reflectance denominator")
                ndvi_vals = (nir[ok] - red[ok]) / denom[ok]
                ndvi = float(np.median(ndvi_vals))
                valid_pixels = int(ndvi_vals.size)

        quality = "good" if cloud_fraction <= 0.2 else ("marginal" if cloud_fraction <= 0.5 else "poor")
        self._last_cloud_fraction = cloud_fraction
        prov = self._live_provenance(item)
        note = f"cloud_fraction={cloud_fraction:.3f}; item={item.get('id')}; valid_pixels={valid_pixels}{note_extra}"
        return StatResult(value=round(ndvi, 4), provenance=prov, quality=quality, note=note)

    def _live_provenance(self, item: dict) -> dict:
        props = item.get("properties") or {}
        dt = str(props.get("datetime") or "")
        prov = self._provenance(
            version=f"processing baseline {props.get('processing:version', 'unknown')}",
            acquisition_window=dt,
            adapter="sentinel2-live",
            offline=False,
        )
        prov.update(
            {
                "dataset": "Sentinel-2 L2A (B04_10m red, B08_10m NIR, SCL_20m cloud mask)",
                "clear_fraction": round(1.0 - float(self._last_cloud_fraction or 0.0), 4),
                "item_id": item.get("id"),
                "platform": props.get("platform"),
                "acquisition_date": dt[:10] if dt else None,
                "scene_cloud_cover_pct": props.get("eo:cloud_cover"),
                "unit": "NDVI (unitless)",
                "licence": "Copernicus free and open data (attribution required)",
                "stac_url": (f"{settings.CDSE_STAC_URL.rstrip('/')}/collections/sentinel-2-l2a/items/{item.get('id')}"),
            }
        )
        return prov

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        try:
            self._require_credentials()  # fail before any network call when .env has no creds
            if not HAS_RASTERIO:
                raise RuntimeError("rasterio is required for the live Sentinel-2 adapter")
            ref = self.fetch(geometry, start, end)
            meta = ref.metadata or {}
            return self._analyse(meta["item"], meta["assets"], geometry)
        except Exception as exc:
            return self._fallback(geometry, start, end, exc)

    @staticmethod
    def _safe_reason(exc: Exception) -> str:
        status = getattr(exc, "status_code", None)
        name = type(exc).__name__
        return f"{name} HTTP {status}" if status else name

    def _fallback(self, geometry: dict, start: date, end: date, exc: Exception) -> StatResult:
        reason = self._safe_reason(exc)
        stub = Sentinel2Adapter()
        res = stub.compute_statistic(geometry, start, end)
        prov = dict(res.provenance)
        prov["live_fallback_reason"] = reason
        note = (
            res.note or ""
        ) + f"; live Sentinel-2 fetch failed ({reason}); using SYNTHETIC / OFFLINE SAMPLE fallback"
        return StatResult(value=res.value, provenance=prov, quality="poor", note=note)

    def compute_baseline_ndvi(self) -> float:
        """No live NDVI climatology yet: offline baseline raster (labelled in main.py)."""
        return Sentinel2Adapter().compute_baseline_ndvi()

    def offline_sample(self) -> RasterRef:
        return Sentinel2Adapter().offline_sample()

    def offline_sample_array(self) -> Any:
        return Sentinel2Adapter().offline_sample_array()
