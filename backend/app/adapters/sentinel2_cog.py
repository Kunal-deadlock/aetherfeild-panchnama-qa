"""Sentinel-2 L2A live adapter — COG range reads via Earth Search (no account).

Route: search the free Earth Search STAC API (Element 84, on AWS Open Data) and
read ONLY the plot window from the Sentinel-2 L2A Cloud-Optimized GeoTIFFs
(``red`` = B04 10 m, ``nir`` = B08 10 m, ``scl`` = SCL 20 m) in the public
``sentinel-cogs`` bucket. GDAL/rasterio fetches the COG header (16 KiB) plus
only the 1024x1024 internal tiles that intersect the plot window. No account,
no OAuth client and no API key are needed. No byte quota is published for this
public dataset; normal politeness limits apply.

Official / primary sources (checked 2026-12-26):
- Earth Search docs: https://github.com/Element84/earth-search
- Sentinel-2 L2A collection (assets red/nir/scl are COGs):
  https://earth-search.aws.element84.com/v1/collections/sentinel-2-l2a
- AWS Open Data registry: https://registry.opendata.aws/sentinel-2-l2a-cogs/
- Licence: Copernicus Sentinel data, free and open (attribution required);
  Sentinel Data Legal Notice: https://sentinel.esa.int/documents/247904/690755/Sentinel_Data_Legal_Notice
- Processing baseline offset: SR = (DN - 1000) / 10000 for baseline >= 04.00,
  else DN / 10000 (Earth Search property ``s2:processing_baseline``).
- Some Earth Search items (about 0.5%, created 2026-08-17..19) have JP2 assets
  only: https://github.com/Element84/earth-search/issues/79 . Such items are
  skipped by ``pick_scene``.

Cache: each plot window is saved as an ``.npz`` file (array, transform, CRS;
key = item id + asset + hash of geometry, TTL ``CACHE_TTL_SECONDS``), so a
second run makes no network call. STAC searches use ``CachedHttpClient``.

On any failure the offline Sentinel-2 stub is returned, labelled
SYNTHETIC / OFFLINE SAMPLE with a short reason (no claim details).
"""

from __future__ import annotations

import hashlib
import json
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
from .sentinel2_live import SCL_NODATA, SCL_SATURATED, baseline_has_offset

try:  # pragma: no cover - GIS wheels may be absent
    import rasterio  # type: ignore
    from affine import Affine  # type: ignore
    from rasterio.crs import CRS  # type: ignore
    from rasterio.features import geometry_mask  # type: ignore
    from rasterio.warp import Resampling, reproject  # type: ignore
    from rasterio.windows import Window, from_bounds  # type: ignore

    HAS_RASTERIO = True
except Exception:  # pragma: no cover
    rasterio = None  # type: ignore
    HAS_RASTERIO = False

COG_ASSETS = ("red", "nir", "scl")

# Real multi-year NDVI baseline built by app.tools.s2_baseline_build (taluka level,
# two pilot talukas only). Absent file -> no real baseline (SYNTHETIC marker stays).
BASELINE_PATH = Path(__file__).resolve().parents[2] / "data" / "s2_baseline_c1.json"


class Sentinel2CogAdapter(BaseAdapter):
    live = True
    has_real_baseline = False

    def __init__(
        self,
        http_client: CachedHttpClient | None = None,
        cache_dir: Path | str | None = None,
        baseline_path: Path | str | None = None,
    ):
        super().__init__("Sentinel-2 L2A", "sentinel-2-l2a")
        self.cache_dir = Path(cache_dir) if cache_dir is not None else (cache_root() / "sentinel2_cog")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.http = http_client or CachedHttpClient(cache_dir=self.cache_dir / "http")
        self.cache_hits = 0
        self.cache_misses = 0
        self.baseline_path = Path(baseline_path) if baseline_path is not None else BASELINE_PATH
        self._baseline_mem: tuple[float, dict] | None = None

    # -------------------------------------------------------------- STAC query
    def _search_bbox(self, bbox: list[float], start: date, end: date) -> list[dict]:
        pad = timedelta(days=settings.S2_SEARCH_PAD_DAYS)
        s = (start - pad).isoformat()
        e = (end + pad).isoformat()
        # Earth Search rejects a degenerate (zero-area) bbox (e.g. a single
        # point). Expand point bboxes by a small epsilon so the search works.
        b = [float(v) for v in bbox]
        if b[2] - b[0] < 1e-6:
            b[0] -= 0.01
            b[2] += 0.01
        if b[3] - b[1] < 1e-6:
            b[1] -= 0.01
            b[3] += 0.01
        body = {
            "collections": [settings.S2_COG_COLLECTION],
            "bbox": [round(v, 4) for v in b],
            "datetime": f"{s}T00:00:00Z/{e}T23:59:59Z",
            "limit": 200,
        }
        url = f"{settings.S2_COG_STAC_URL.rstrip('/')}/search"
        cache_key = "es-stac-search:" + hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
        data = self.http.post_json(
            url,
            json_body=body,
            cache_key=cache_key,
            ttl_seconds=settings.STAC_CACHE_TTL_SECONDS,
        )
        return list((data or {}).get("features") or [])

    def search_items(self, geometry: dict, start: date, end: date) -> list[dict]:
        return self._search_bbox(list(geometry_bounds(geometry)), start, end)

    @staticmethod
    def _cog_href(item: dict, key: str) -> str:
        asset = (item.get("assets") or {}).get(key) or {}
        href = str(asset.get("href") or "")
        path = href.lower().split("?")[0]
        if not href or not path.endswith((".tif", ".tiff")):
            raise ValueError(f"STAC item has no COG asset {key}")
        return href

    @classmethod
    def has_cog_assets(cls, item: dict) -> bool:
        try:
            for key in COG_ASSETS:
                cls._cog_href(item, key)
        except ValueError:
            return False
        return True

    @staticmethod
    def filter_on_or_before(items: list[dict], end: date) -> list[dict]:
        """Keep only items whose acquisition date is on or before ``end``.

        Rule: a scene dated after the claim date is NEVER used.
        """
        out: list[dict] = []
        for it in items:
            dt = str((it.get("properties") or {}).get("datetime") or "")[:10]
            if dt and dt <= end.isoformat():
                out.append(it)
        return out

    @classmethod
    def pick_scene(cls, items: list[dict], end: date | None = None) -> dict | None:
        """Least cloudy item that has red/nir/scl COG assets; earliest tie-break.

        When ``end`` is given, items dated after ``end`` are filtered out first.
        """
        if end is not None:
            items = cls.filter_on_or_before(items, end)
        usable = [it for it in items if cls.has_cog_assets(it)]
        if not usable:
            return None

        def key(item: dict):
            props = item.get("properties") or {}
            try:
                cc = float(props.get("eo:cloud_cover"))
            except (TypeError, ValueError):
                cc = 100.0
            return (cc, str(props.get("datetime") or ""))

        return sorted(usable, key=key)[0]

    # ------------------------------------------------- Stage 0 scene picker
    @staticmethod
    def _item_date(item: dict) -> date | None:
        raw = str((item.get("properties") or {}).get("datetime") or "")[:10]
        try:
            return date.fromisoformat(raw) if raw else None
        except ValueError:
            return None

    @staticmethod
    def _item_may_cover(item: dict, geometry: dict) -> bool:
        """False when the item bbox clearly excludes the plot geometry.

        A STAC search near an MGRS tile boundary can return items for both
        neighbouring tiles (for example 43QDA and 43QEA around 75.0 E).
        Items without a bbox are kept and checked when the window is read.
        """
        bbox = item.get("bbox")
        if not bbox or len(bbox) < 4:
            return True
        gb = geometry_bounds(geometry)
        return not (
            float(bbox[2]) < gb[0] or float(bbox[0]) > gb[2] or float(bbox[3]) < gb[1] or float(bbox[1]) > gb[3]
        )

    @classmethod
    def candidates_newest_first(cls, items: list[dict], start: date, end: date) -> list[dict]:
        """Usable items inside [start, end], newest first (never after end)."""
        out: list[tuple[date, str, dict]] = []
        for it in items:
            d = cls._item_date(it)
            if d is None or d < start or d > end:
                continue
            if not cls.has_cog_assets(it):
                continue
            dt = str((it.get("properties") or {}).get("datetime") or "")
            out.append((d, dt, it))
        out.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [it for _, _, it in out]

    def _scl_clear_fraction(self, item: dict, geometry: dict) -> float:
        """Plot-level clear pixel fraction read from the SCL window only."""
        scl = self._read_window(item, "scl", geometry)
        arr = np.asarray(scl["arr"])
        if arr.ndim == 0:
            arr = arr.reshape(1, 1)
        geo = to_crs(geometry, scl["crs"])
        bad_classes = list(SCL_CLOUD_CLASSES) + list(SCL_NODATA) + list(SCL_SATURATED)
        if geo.get("type") == "Point":
            v = int(arr.reshape(-1)[0])
            return 0.0 if v in bad_classes else 1.0
        mask = geometry_mask(
            [geo],
            out_shape=arr.shape,
            transform=scl["transform"],
            invert=True,
            all_touched=True,
        )
        total = int(mask.sum())
        if not total:
            return 0.0
        clear = mask & ~np.isin(arr, bad_classes)
        return float(clear.sum()) / float(total)

    def select_scene_for_plot(
        self,
        items: list[dict],
        geometry: dict,
        start: date,
        end: date,
    ) -> dict[str, Any] | None:
        """Pick one scene for a plot (Stage 0 latest-clear or old least-cloudy).

        latest_clear: candidates are scenes on or before the claim date inside
        [claim_date - lookback, claim_date], newest first, capped at
        S2_MAX_CANDIDATE_SCENES (default 8). Read the plot SCL window and take
        the first scene whose plot clear fraction >= NDVI_MIN_CLEAR_FRACTION.
        If none is clear, the newest candidate is returned as context only
        (clear_scene_found=False) so NDVI validity rejects it; no synthetic
        fallback is used for a real but cloudy window.
        least_cloudy: old picker (config comparison only).
        """
        mode = str(getattr(settings, "S2_SCENE_PICKER", "latest_clear"))
        if mode == "least_cloudy":
            item = self.pick_scene(items, end=end)
            if item is None:
                return None
            return {
                "item": item,
                "picker": mode,
                "considered": 1,
                "available": 1,
                "capped": False,
                "clear_fraction": None,
                "clear_scene_found": True,
            }
        all_candidates = [
            it for it in self.candidates_newest_first(items, start, end) if self._item_may_cover(it, geometry)
        ]
        cap = max(1, int(getattr(settings, "S2_MAX_CANDIDATE_SCENES", 8)))
        candidates = all_candidates[:cap]
        if not candidates:
            return None
        min_clear = float(settings.NDVI_MIN_CLEAR_FRACTION)
        first_item = candidates[0]
        first_clear = 0.0
        tried = 0
        for item in candidates:
            try:
                clear = self._scl_clear_fraction(item, geometry)
            except ValueError as exc:
                # A polygon can touch two MGRS tiles; skip a scene whose tile
                # does not contain the plot pixels.
                if "outside Sentinel-2 tile" in str(exc):
                    continue
                raise
            tried += 1
            if tried == 1:
                first_item = item
                first_clear = clear
            if clear >= min_clear:
                return {
                    "item": item,
                    "picker": mode,
                    "considered": tried,
                    "available": len(all_candidates),
                    "capped": len(all_candidates) > cap,
                    "clear_fraction": round(clear, 4),
                    "clear_scene_found": True,
                }
        if tried == 0:
            return None
        # No clear candidate in the cap: newest scene is shown as context only.
        return {
            "item": first_item,
            "picker": mode,
            "considered": tried,
            "available": len(all_candidates),
            "capped": len(all_candidates) > cap,
            "clear_fraction": round(first_clear, 4),
            "clear_scene_found": False,
        }

    # ----------------------------------------------------------- window cache
    @staticmethod
    def _window_key(item_id: str, asset_key: str, geometry: dict) -> str:
        canon = json.dumps(geometry, sort_keys=True, separators=(",", ":"))
        geom_hash = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:32]
        return f"cog-window-v1:{item_id}:{asset_key}:{geom_hash}"

    def _window_path(self, key: str) -> Path:
        return self.cache_dir / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".npz")

    def _cache_load(self, key: str) -> dict | None:
        path = self._window_path(key)
        if not path.exists():
            return None
        try:
            with np.load(path, allow_pickle=False) as data:
                fetched_at = float(data["fetched_at"])
                ttl = float(settings.CACHE_TTL_SECONDS)
                if ttl > 0 and (time.time() - fetched_at) > ttl:
                    return None
                transform = tuple(float(v) for v in data["transform"])
                crs_wkt = str(data["crs"])
                arr = np.array(data["arr"])
            if not HAS_RASTERIO:  # pragma: no cover
                return None
            return {"arr": arr, "transform": Affine(*transform), "crs": CRS.from_wkt(crs_wkt)}
        except Exception:
            return None

    def _cache_save(self, key: str, arr: np.ndarray, transform, crs) -> None:
        path = self._window_path(key)
        tmp = path.with_name(path.name + ".tmp.npz")
        try:
            np.savez(
                tmp,
                arr=arr,
                transform=np.array(list(transform)[:6], dtype=np.float64),
                crs=np.array(str(crs.to_wkt())),
                fetched_at=np.array(time.time(), dtype=np.float64),
            )
            tmp.replace(path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    # -------------------------------------------------------------- window read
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

    def _read_window(self, item: dict, asset_key: str, geometry: dict) -> dict:
        item_id = str(item.get("id") or "unknown")
        key = self._window_key(item_id, asset_key, geometry)
        cached = self._cache_load(key)
        if cached is not None:
            self.cache_hits += 1
            return cached
        self.cache_misses += 1
        href = self._cog_href(item, asset_key)
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MULTIRANGE="YES"):
            with rasterio.open(href) as ds:
                geo = to_crs(geometry, ds.crs)
                if geo.get("type") == "Point":
                    x, y = point_xy(geo)
                    row, col = ds.index(x, y)
                    if not (0 <= row < ds.height and 0 <= col < ds.width):
                        raise ValueError("plot outside Sentinel-2 tile")
                    win = Window(col, row, 1, 1)
                else:
                    minx, miny, maxx, maxy = geometry_bounds(geo)
                    win = self._window(ds, minx, miny, maxx, maxy)
                arr = ds.read(1, window=win)
                transform = ds.window_transform(win)
                crs = ds.crs
        self._cache_save(key, arr, transform, crs)
        return {"arr": arr, "transform": transform, "crs": crs}

    # --------------------------------------------------------------- analysis
    def _analyse(self, item: dict, geometry: dict, red: dict, nir: dict, scl: dict) -> StatResult:
        props = item.get("properties") or {}
        version = str(props.get("s2:processing_baseline") or props.get("processing:version") or "")
        offset = -1000.0 if baseline_has_offset(version) else 0.0
        scale = 10000.0

        b04_arr = np.asarray(red["arr"]).astype(np.float64)
        b08_arr = np.asarray(nir["arr"]).astype(np.float64)
        if b04_arr.shape != b08_arr.shape:
            raise ValueError("red and nir window grids differ")
        scl_arr_raw = np.asarray(scl["arr"])
        geo = to_crs(geometry, red["crs"])

        if geo.get("type") == "Point":
            b04 = float(b04_arr.reshape(-1)[0])
            b08 = float(b08_arr.reshape(-1)[0])
            scl_value = int(scl_arr_raw.reshape(-1)[0])
            if b04 <= 0 or b08 <= 0:
                raise ValueError("no data at plot point")
            cloudy = scl_value in SCL_CLOUD_CLASSES
            cloud_fraction = 1.0 if cloudy else 0.0
            r = (b04 + offset) / scale
            n = (b08 + offset) / scale
            denom = n + r
            if denom == 0:
                raise ValueError("zero reflectance denominator")
            ndvi = float((n - r) / denom)
            valid_pixels = 1
            if not (-0.1 <= r <= 1.5) or not (-0.1 <= n <= 1.5) or not (-1.0 <= ndvi <= 1.0):
                raise ValueError("invalid reflectance or NDVI range (point)")
            note_extra = ""
            if cloudy or scl_value in SCL_NODATA:
                note_extra = "; point pixel is cloud/no-data"
        else:
            win_t = red["transform"]
            in_plot = geometry_mask(
                [geo],
                out_shape=b04_arr.shape,
                transform=win_t,
                invert=True,
                all_touched=True,
            )
            if not in_plot.any():
                raise ValueError("no Sentinel-2 pixels inside plot polygon")
            scl_arr = scl_arr_raw.astype(np.float32)
            scl_on_10m = np.full(b04_arr.shape, np.nan, dtype=np.float32)
            reproject(
                source=scl_arr,
                destination=scl_on_10m,
                src_transform=scl["transform"],
                src_crs=scl["crs"],
                dst_transform=win_t,
                dst_crs=red["crs"],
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
                used = in_plot & band_ok & ~np.isin(scl_on_10m, list(SCL_NODATA))
                note_extra = "; no cloud-free pixels"
                if not used.any():
                    raise ValueError("no valid Sentinel-2 pixels in plot")
            r = (b04_arr[used] + offset) / scale
            n = (b08_arr[used] + offset) / scale
            denom = n + r
            ok = denom != 0
            if not ok.any():
                raise ValueError("zero reflectance denominator")
            ndvi_vals = (n[ok] - r[ok]) / denom[ok]
            ndvi = float(np.median(ndvi_vals))
            valid_pixels = int(ndvi_vals.size)
            r_med = float(np.median(r))
            n_med = float(np.median(n))
            if not (-0.1 <= r_med <= 1.5) or not (-0.1 <= n_med <= 1.5) or not (-1.0 <= ndvi <= 1.0):
                raise ValueError("invalid reflectance or NDVI range (polygon)")

        quality = "good" if cloud_fraction <= 0.2 else ("marginal" if cloud_fraction <= 0.5 else "poor")
        dt = str(props.get("datetime") or "")
        prov = self._provenance(
            version=f"processing baseline {version}",
            acquisition_window=dt,
            adapter="sentinel2-cog",
            offline=False,
        )
        prov.update(
            {
                "dataset": "Sentinel-2 L2A COGs (red B04 10 m, nir B08 10 m, scl SCL 20 m)",
                "clear_fraction": round(1.0 - cloud_fraction, 4),
                "item_id": item.get("id"),
                "platform": props.get("platform"),
                "acquisition_date": dt[:10] if dt else None,
                "scene_cloud_cover_pct": props.get("eo:cloud_cover"),
                "unit": "NDVI (unitless)",
                "licence": "Copernicus Sentinel data, free and open (attribution required)",
                "route": "earth-search-cog",
                "stac_url": (
                    f"{settings.S2_COG_STAC_URL.rstrip('/')}/collections/"
                    f"{settings.S2_COG_COLLECTION}/items/{item.get('id')}"
                ),
            }
        )
        note = f"cloud_fraction={cloud_fraction:.3f}; item={item.get('id')}; valid_pixels={valid_pixels}{note_extra}"
        return StatResult(value=round(ndvi, 4), provenance=prov, quality=quality, note=note)

    # ----------------------------------------------------------------- fetch
    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        items = self.search_items(geometry, start, end)
        item = self.pick_scene(items)
        if item is None:
            raise ValueError("no Sentinel-2 L2A COG scene in window")
        windows = {key: self._read_window(item, key, geometry) for key in COG_ASSETS}
        return RasterRef(
            source=self.source_name,
            collection=self.collection,
            acquisition_start=start,
            acquisition_end=end,
            array=None,
            offline=False,
            metadata={"item": item, "windows": windows},
        )

    def _annotate_selection(
        self,
        res: StatResult,
        selection: dict[str, Any],
        item: dict,
        end: date,
    ) -> StatResult:
        prov = res.provenance
        prov["scene_picker"] = selection.get("picker")
        prov["candidate_scenes_available"] = selection.get("available")
        prov["candidate_scenes_considered"] = selection.get("considered")
        prov["candidate_scene_cap"] = int(getattr(settings, "S2_MAX_CANDIDATE_SCENES", 8))
        prov["candidates_capped"] = bool(selection.get("capped"))
        prov["selection_clear_fraction"] = selection.get("clear_fraction")
        prov["clear_scene_found"] = bool(selection.get("clear_scene_found", True))
        acq = self._item_date(item)
        if acq is not None:
            age = (end - acq).days
            prov["scene_age_days"] = age
            res.note = (res.note or "") + f"; scene_age_days={age}"
        if not selection.get("clear_scene_found", True):
            res.note = (res.note or "") + (
                "; no scene with plot clear fraction >= "
                f"{settings.NDVI_MIN_CLEAR_FRACTION:.2f} in the last "
                f"{settings.S2_CLAIM_LOOKBACK_DAYS} days; newest scene shown as context only"
            )
        return res

    def _compute_for_item(self, item: dict, geometry: dict, start: date, end: date) -> StatResult:
        if not HAS_RASTERIO:
            raise RuntimeError("rasterio is required for the live Sentinel-2 COG adapter")
        red = self._read_window(item, "red", geometry)
        nir = self._read_window(item, "nir", geometry)
        scl = self._read_window(item, "scl", geometry)
        return self._analyse(item, geometry, red, nir, scl)

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        self.cache_hits = 0
        self.cache_misses = 0
        try:
            if not HAS_RASTERIO:
                raise RuntimeError("rasterio is required for the live Sentinel-2 COG adapter")
            items = self.search_items(geometry, start, end)
            # Rule: no scene dated after the requested end (claim) date is used.
            selection = self.select_scene_for_plot(items, geometry, start, end)
            if selection is None:
                raise ValueError("no Sentinel-2 L2A COG scene on or before the end date")
            item = selection["item"]
            res = self._compute_for_item(item, geometry, start, end)
            return self._annotate_selection(res, selection, item, end)
        except Exception as exc:  # noqa: BLE001
            return self._fallback(geometry, start, end, exc)

    def compute_many(self, geometries: list[dict], start: date, end: date) -> list[StatResult]:
        """One STAC search, then a per-plot scene choice (taluka block).

        Stage 0: each plot iterates candidates newest-first and reads only its
        own SCL (then red/nir) windows; windows are cached.
        """
        self.cache_hits = 0
        self.cache_misses = 0
        if not geometries:
            return []
        boxes = [geometry_bounds(g) for g in geometries]
        bbox = [
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        ]
        try:
            items = self._search_bbox(bbox, start, end)
        except Exception as exc:  # noqa: BLE001
            return [self._fallback(g, start, end, exc) for g in geometries]
        results: list[StatResult] = []
        for geom in geometries:
            try:
                selection = self.select_scene_for_plot(items, geom, start, end)
                if selection is None:
                    raise ValueError("no Sentinel-2 L2A COG scene on or before the end date")
                item = selection["item"]
                res = self._compute_for_item(item, geom, start, end)
                results.append(self._annotate_selection(res, selection, item, end))
            except Exception as exc:  # noqa: BLE001
                results.append(self._fallback(geom, start, end, exc))
        return results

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
        ) + f"; live Sentinel-2 COG fetch failed ({reason}); using SYNTHETIC / OFFLINE SAMPLE fallback"
        return StatResult(value=res.value, provenance=prov, quality="poor", note=note)

    def _load_baseline_file(self) -> dict | None:
        try:
            st = self.baseline_path.stat()
        except OSError:
            return None
        if self._baseline_mem is not None and self._baseline_mem[0] == st.st_mtime:
            return self._baseline_mem[1]
        try:
            data = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        self._baseline_mem = (st.st_mtime, data)
        return data

    @staticmethod
    def _doy_distance(a: int, b: int) -> int:
        d = abs(a - b)
        return min(d, 366 - d)

    @classmethod
    def doy_window_baseline(
        cls,
        info: dict,
        reference_date: date,
        reference_basis: str = "ndvi_scene_acquisition_date",
    ) -> dict:
        """Baseline built from the same day-of-year window (+/- half window).

        The reference date is the NDVI scene acquisition date, not the claim
        date; the caller sends the claim date only as ``claim_date_fallback``
        when no real scene date exists. For each retained year, keep the pooled
        clear observations whose DOY is within +/-
        S2_BASELINE_DOY_HALF_WINDOW_DAYS of the reference DOY; the year value
        is their median. The window baseline is the median of those year values
        (same method as the whole-season baseline), with its own SD. If fewer
        than S2_BASELINE_MIN_DOY_YEARS retained years have an observation in
        the window, matched=False and the caller falls back to the whole-season
        baseline, disclosed in provenance.
        """
        half = max(0, int(settings.S2_BASELINE_DOY_HALF_WINDOW_DAYS))
        doy = reference_date.timetuple().tm_yday
        basis_label = "claim" if reference_basis == "claim_date_fallback" else "scene"
        year_medians: list[float] = []
        years_used: list[int] = []
        obs_by_year: dict[str, int] = {}
        for y in info.get("retained_years") or info.get("valid_years") or []:
            rec = (info.get("years") or {}).get(str(y)) or {}
            dates = rec.get("dates") or []
            vals = rec.get("per_scene_ndvi") or []
            sel: list[float] = []
            for d, v in zip(dates, vals):
                try:
                    dt = date.fromisoformat(str(d)[:10])
                    val = float(v)
                except (TypeError, ValueError):
                    continue
                if cls._doy_distance(dt.timetuple().tm_yday, doy) <= half:
                    sel.append(val)
            if sel:
                year_medians.append(float(np.median(sel)))
                years_used.append(int(y))
                obs_by_year[str(y)] = len(sel)
        min_years = max(1, int(settings.S2_BASELINE_MIN_DOY_YEARS))
        total_obs = sum(obs_by_year.values())
        out: dict[str, Any] = {
            "reference_doy": doy,
            "reference_basis": reference_basis,
            "half_window_days": half,
            "window_label": f"{basis_label} DOY {doy} +/- {half} days",
            "n_years": len(year_medians),
            "years": years_used,
            "obs": total_obs,
            "obs_by_year": obs_by_year,
            "matched": len(year_medians) >= min_years,
        }
        if out["matched"]:
            arr = np.array(year_medians, dtype=np.float64)
            out["baseline"] = round(float(np.median(arr)), 4)
            out["spread"] = round(float(np.std(arr, ddof=1)), 4) if len(arr) > 1 else 0.0
            out["iqr"] = round(float(np.percentile(arr, 75) - np.percentile(arr, 25)), 4)
        else:
            out["reason"] = (
                f"only {len(year_medians)} retained year(s) have clear observations in the "
                f"{basis_label} DOY +/- {half}-day window (< {min_years}); whole-season baseline used"
            )
        return out

    def baseline_for(
        self,
        geometry: dict,
        reference_date: date | None = None,
        reference_basis: str = "ndvi_scene_acquisition_date",
    ) -> tuple[float, dict] | None:
        """Real taluka-level NDVI baseline for the two pilot talukas, else None.

        Only pilot taluka bboxes in data/s2_baseline_c1.json have a real baseline.
        The value is a taluka-level normal (5 plots pooled per season, c1, 90-day
        kharif window), not a per-plot normal; callers must label it as limited.

        When ``reference_date`` is given, the baseline is rebuilt from the same
        day-of-year window (+/- S2_BASELINE_DOY_HALF_WINDOW_DAYS, default 15)
        using the retained per-scene observations already in the baseline file
        (no network, no rebuild). The reference date must be the NDVI scene
        acquisition date (``reference_basis='ndvi_scene_acquisition_date'``);
        the claim date is passed only as ``claim_date_fallback`` when no real
        scene date exists. If too few years have observations in that window,
        the whole-season baseline is used and the fallback is labelled.
        """
        data = self._load_baseline_file()
        if not data:
            return None
        try:
            minx, miny, maxx, maxy = geometry_bounds(geometry)
            x, y = (minx + maxx) / 2.0, (miny + maxy) / 2.0
        except Exception:
            return None
        for taluka, info in (data.get("talukas") or {}).items():
            base = info.get("baseline_ndvi")
            bbox = info.get("bbox")
            if base is None or not bbox or len(bbox) < 4:
                continue
            if bbox[0] <= x <= bbox[2] and bbox[1] <= y <= bbox[3]:
                label = info.get("label") or f"BASELINE REAL ({info.get('n_years')} years, c1, limited)"
                crop = bool(info.get("crop_masked"))
                spread = info.get("baseline_sd")
                iqr = info.get("baseline_iqr")
                n_years = info.get("n_years")
                years_used = info.get("valid_years")
                window_prov: dict[str, Any] = {
                    "baseline_window": None,
                    "baseline_window_match": None,
                    "baseline_window_years": None,
                    "baseline_window_obs": None,
                    "baseline_window_fallback": False,
                    "baseline_reference_date": None,
                    "baseline_reference_basis": None,
                    "baseline_reference_doy": None,
                }
                window_text = "whole-season (06-15..09-12) median"
                if reference_date is not None and info.get("years"):
                    win = self.doy_window_baseline(info, reference_date, reference_basis)
                    window_prov["baseline_reference_date"] = reference_date.isoformat()
                    window_prov["baseline_reference_basis"] = reference_basis
                    window_prov["baseline_reference_doy"] = win["reference_doy"]
                    window_prov["baseline_window"] = win["window_label"]
                    window_prov["baseline_window_years"] = win["n_years"]
                    window_prov["baseline_window_obs"] = win["obs"]
                    window_prov["baseline_window_match"] = bool(win["matched"])
                    if win["matched"]:
                        base = win["baseline"]
                        spread = win["spread"]
                        iqr = win["iqr"]
                        n_years = win["n_years"]
                        years_used = win["years"]
                        window_text = f"same DOY +/- {win['half_window_days']} days median"
                    else:
                        window_prov["baseline_window_fallback"] = True
                        window_prov["baseline_window_reason"] = win["reason"]
                        window_text = "whole-season fallback (too few years in DOY window)"
                return float(base), {
                    "baseline_label": label,
                    "baseline_level": "taluka",
                    "baseline_taluka": taluka,
                    "baseline_n_years": n_years,
                    "baseline_years": years_used,
                    "baseline_collection": data.get("collection"),
                    "baseline_spread": spread,
                    "baseline_iqr": iqr,
                    "baseline_crop_masked": crop,
                    **window_prov,
                    "baseline_source": (
                        "Sentinel-2 c1 COG cloud-masked median NDVI, "
                        f"{n_years} retained seasons, pooled clear 3x3 (30 m) "
                        f"pixel-block observations of 5 test plots, {window_text} "
                        "(taluka-level normal, limited"
                        + (", cropland-only (ESA WorldCover v200 2021 class 40), not crop-specific)" if crop else ")")
                    ),
                    "baseline_limitations": (
                        "taluka-level normal (not per-plot); kharif 06-15..09-12 window only; "
                        "3x3 block with >=50% clear pixels; >=4 distinct clear scene dates/year; "
                        "2017 and 2022 have no c1 kharif scenes; "
                        f"interannual SD {spread} — anomaly must exceed it to count as loss; "
                        "DOY-matched baseline window is +/- "
                        f"{settings.S2_BASELINE_DOY_HALF_WINDOW_DAYS} days around the NDVI scene acquisition date "
                        "(claim date used only when no real scene date exists; basis "
                        f"{window_prov['baseline_reference_basis'] or 'n/a'})"
                        + ("; cropland-only mask (WorldCover 2021), not crop-specific" if crop else "")
                        + (
                            "; whole-season fallback used (too few years in DOY window)"
                            if window_prov["baseline_window_fallback"]
                            else ""
                        )
                    ),
                }
        return None

    def compute_baseline_ndvi(self) -> float:
        """Without geometry: no real baseline is picked; returns the offline value.

        Use baseline_for(geometry) to get the real taluka-level baseline.
        """
        return Sentinel2Adapter().compute_baseline_ndvi()

    def offline_sample(self) -> RasterRef:
        return Sentinel2Adapter().offline_sample()

    def offline_sample_array(self) -> Any:
        return Sentinel2Adapter().offline_sample_array()
