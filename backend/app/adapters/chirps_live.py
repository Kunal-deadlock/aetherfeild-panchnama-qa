"""CHIRPS v3 live adapter — rainfall from range reads on cloud-optimised files.

Official docs read before writing this adapter (2026-12-25):
- https://data.chc.ucsb.edu/products/CHIRPS/v3.0/README-CHIRPSv3.0.txt
- https://data.chc.ucsb.edu/products/CHIRPS/v3.0/daily/readme.txt
- https://chc.ucsb.edu/data/chirps3 and https://wiki.chc.ucsb.edu/CHIRPS3_FAQ
- Directory listings verified on 2026-12-25:
    final pentad COG : <base>/pentads/global/cogs/chirps-v3.0.YYYY.MM.P.cog
    prelim pentad TIF: <base>/prelim/pentads/global/tifs/chirps-v3.0.YYYY.MM.P.tif
    final daily rnl  : <base>/daily/final/rnl/cogs/YYYY/chirps-v3.0.rnl.YYYY.MM.DD.cog
    prelim daily sat : <base>/daily/prelim/sat/YYYY/chirps-v3.0.prelim.YYYY.MM.DD.tif
  Global grid: EPSG:4326, 0.05 deg, float32, mm; COG blocks 512 x 512.

What CHIRPS v3 is (from the official readme/FAQ):
- CHIRPS v3 is calculated at pentad and monthly steps from station + CHIRP
  satellite estimates. Pentads: 6 per month; P1-P5 are 5 days each (1-5, 6-10,
  11-15, 16-20, 21-25), P6 is day 26 to month end. CHC recommends pentadal or
  monthly totals where the science allows.
- Daily values are NOT independent: they take the CHIRPS pentad total and
  split it across the days using ERA5 ("rnl", 1981-present) or IMERG Late V07
  ("sat", 1998-present). Both sum to the same pentad total.
- Final products are produced once a month (about the third week of the next
  month). Preliminary pentads are available about 2 days after pentad end
  (only as .tif, not COG). Preliminary daily is IMERG-based ("sat") only.
  Final daily rnl has no preliminary version.

Adapter strategy for a window [start, end]:
- Full pentad inside the window -> final pentad COG (range read), else
  preliminary pentad TIF (full download, labelled PRELIMINARY).
- Partial pentad at a window edge -> final daily rnl COG for each day in the
  window; if that day's final daily file is not published yet -> preliminary
  daily sat TIF (full download, labelled PRELIMINARY).
- No window-length cap: a 90-day kharif window is 16-18 pentad files plus at
  most a few daily files, not 90 daily files.
- Range reads: COG files are opened with GDAL /vsicurl; only the header and
  the 512 x 512 block(s) that cover the plot are fetched (about 0.3-0.6 MB
  per file instead of 18-23 MB).

Caching / rate limit:
- Observation windows: clipped plot windows are cached as .npz (key: component
  + bbox, TTL CACHE_TTL_SECONDS), so a second run reads no network.
- Climatology normal: cached on disk per 0.05-degree pixel (or per pixel set
  for a polygon), with NO TTL. The cache key includes the product version
  (v3.0), the normal period (1991-2020), the calendar window, the excluded
  claim year and the pixel. A normal never expires because past precipitation
  does not change.
- Taluka block reads: compute_normal_batch() reads ONE bounding block per file
  for all plots (instead of one read per plot per file).
- Modest parallelism: normal block reads use at most 4 worker threads
  (CHIRPS_NORMAL_MAX_WORKERS, capped at 4). Remote reads keep the minimum
  interval HTTP_MIN_INTERVAL_SECONDS (fair use); GDAL retries timeouts/5xx
  (GDAL_HTTP_MAX_RETRY, GDAL_HTTP_RETRY_DELAY). GDAL handling of HTTP 429 /
  Retry-After is unverified.

Preliminary data: any preliminary component sets provenance
data_status = "preliminary" (or "mixed"), lists preliminary_parts, and adds
"PRELIMINARY CHIRPS data" to the note.

Fallback: on any failure the offline CHIRPS stub result is returned with the
"SYNTHETIC / OFFLINE SAMPLE" label and a short reason (no claim details).
"""

from __future__ import annotations

import calendar
import hashlib
import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from app.deps import settings

from .base import BaseAdapter, RasterRef, StatResult
from .chirps import ChirpsAdapter
from .geo import geometry_bounds, point_xy, to_crs
from .http import CachedHttpClient, cache_root

try:  # pragma: no cover - GIS wheels may be absent
    import rasterio  # type: ignore
    from rasterio.features import geometry_mask  # type: ignore
    from rasterio.transform import Affine  # type: ignore
    from rasterio.windows import Window, from_bounds  # type: ignore

    HAS_RASTERIO = True
except Exception:  # pragma: no cover
    rasterio = None  # type: ignore
    HAS_RASTERIO = False


class ChirpsSourceNotFound(RuntimeError):
    """No final or preliminary CHIRPS file exists for a needed pentad/day."""


class ChirpsNoDataError(RuntimeError):
    """A CHIRPS file exists but the plot contains nodata/fill pixels.

    CHIRPS v3 GeoTIFFs store fill as -9999.0 and do NOT set the GDAL nodata tag
    (ds.nodata is None). Negative rainfall is impossible, so negative values,
    -9999.0 and non-finite values are all treated as nodata. A nodata or
    missing part must never count as 0 mm.
    """


CHIRPS_FILL = -9999.0

# Product version + grid constants for the per-pixel normal cache key.
CHIRPS_PRODUCT_VERSION = "v3.0"
CHIRPS_RES_DEG = 0.05
CHIRPS_ORIGIN_LON = -180.0
CHIRPS_ORIGIN_LAT = 60.0
NORMAL_CACHE_VERSION = "chirps-normal-v1"
NORMAL_MAX_WORKERS_CAP = 4
# Pad (in 0.05-degree pixels) around the bounding block so grid-edge rounding
# differences between the canonical grid and a GeoTIFF transform cannot clip a
# needed pixel.
PIXEL_PAD = 2


def chirps_pixel(lon: float, lat: float) -> tuple[int, int]:
    """Canonical 0.05-degree CHIRPS pixel (row, col) for a lon/lat point."""
    col = int(math.floor((lon - CHIRPS_ORIGIN_LON) / CHIRPS_RES_DEG + 1e-6))
    row = int(math.floor((CHIRPS_ORIGIN_LAT - lat) / CHIRPS_RES_DEG + 1e-6))
    return row, col


def _pixel_bounds(rows: list[int], cols: list[int]) -> tuple[float, float, float, float]:
    """(west, south, east, north) of a block of canonical CHIRPS pixels."""
    west = CHIRPS_ORIGIN_LON + min(cols) * CHIRPS_RES_DEG
    east = CHIRPS_ORIGIN_LON + (max(cols) + 1) * CHIRPS_RES_DEG
    north = CHIRPS_ORIGIN_LAT - min(rows) * CHIRPS_RES_DEG
    south = CHIRPS_ORIGIN_LAT - (max(rows) + 1) * CHIRPS_RES_DEG
    return west, south, east, north


def _canonical_center(lon: float, lat: float) -> tuple[float, float]:
    """Centre of the canonical 0.05-degree CHIRPS pixel that contains a point.

    CHIRPS is a fixed global grid (origin -180, 60; 0.05 deg). Sampling a Point
    at the pixel centre makes the value independent of floating-point rounding
    at exact pixel edges (e.g. a claim at 74.60 E) and keeps it equal to the
    pixel used by the climatology normal cache key.
    """
    row, col = chirps_pixel(lon, lat)
    lon_c = CHIRPS_ORIGIN_LON + (col + 0.5) * CHIRPS_RES_DEG
    lat_c = CHIRPS_ORIGIN_LAT - (row + 0.5) * CHIRPS_RES_DEG
    return lon_c, lat_c


def _grid_index(transform: Affine, x: float, y: float) -> tuple[int, int]:
    """Raster row/col for x/y; snaps floating noise at exact pixel edges."""
    col_f = (x - transform.c) / transform.a
    row_f = (y - transform.f) / transform.e
    col = int(round(col_f)) if abs(col_f - round(col_f)) < 1e-6 else int(math.floor(col_f))
    row = int(round(row_f)) if abs(row_f - round(row_f)) < 1e-6 else int(math.floor(row_f))
    return row, col


def _geometry_pixels(geom_wgs84: dict) -> tuple[tuple[int, int], ...]:
    """Canonical CHIRPS pixels touched by a Point or Polygon (cache key only)."""
    if geom_wgs84.get("type") == "Point":
        lon, lat = point_xy(geom_wgs84)
        return (chirps_pixel(lon, lat),)
    minx, miny, maxx, maxy = geometry_bounds(geom_wgs84)
    r0, c0 = chirps_pixel(minx, maxy)
    r1, c1 = chirps_pixel(maxx, miny)
    r0, r1 = min(r0, r1), max(r0, r1)
    c0, c1 = min(c0, c1), max(c0, c1)
    height, width = r1 - r0 + 1, c1 - c0 + 1
    transform_block = Affine(
        CHIRPS_RES_DEG,
        0.0,
        CHIRPS_ORIGIN_LON + c0 * CHIRPS_RES_DEG,
        0.0,
        -CHIRPS_RES_DEG,
        CHIRPS_ORIGIN_LAT - r0 * CHIRPS_RES_DEG,
    )
    mask = geometry_mask(
        [geom_wgs84],
        out_shape=(height, width),
        transform=transform_block,
        invert=True,
        all_touched=True,
    )
    pixels = [(r0 + int(r), c0 + int(c)) for r, c in zip(*np.nonzero(mask))]
    if not pixels:
        raise ValueError("no CHIRPS pixels inside plot polygon")
    return tuple(pixels)


@dataclass(frozen=True)
class _Component:
    kind: str  # "pentad" | "daily"
    start: date
    end: date
    code: str  # "2026.07.4" (pentad) or "2026-07-15" (daily)
    year: int = 0
    month: int = 0
    pentad: int = 0


def pentad_of(day: date) -> tuple[int, int, int]:
    """CHIRPS pentad containing ``day``: 6 pentads per month, P6 = 26..month end."""
    return day.year, day.month, min((day.day - 1) // 5 + 1, 6)


def pentad_bounds(year: int, month: int, pentad: int) -> tuple[date, date]:
    last = calendar.monthrange(year, month)[1]
    if pentad >= 6:
        first_day, last_day = 26, last
    else:
        first_day, last_day = 5 * pentad - 4, 5 * pentad
    return date(year, month, first_day), date(year, month, last_day)


def plan_components(start: date, end: date) -> list[_Component]:
    """Split [start, end] into full pentads and single days for partial pentads."""
    if end < start:
        start, end = end, start
    components: list[_Component] = []
    day = start
    while day <= end:
        year, month, pentad = pentad_of(day)
        p_start, p_end = pentad_bounds(year, month, pentad)
        first_in = max(start, p_start)
        last_in = min(end, p_end)
        if first_in == p_start and last_in == p_end:
            components.append(_Component("pentad", p_start, p_end, f"{year}.{month:02d}.{pentad}", year, month, pentad))
        else:
            cur = first_in
            while cur <= last_in:
                components.append(_Component("daily", cur, cur, cur.isoformat(), cur.year, cur.month, 0))
                cur += timedelta(days=1)
        day = p_end + timedelta(days=1)
    return components


class ChirpsLiveAdapter(BaseAdapter):
    live = True

    def __init__(
        self,
        http_client: CachedHttpClient | None = None,
        base_url: str | None = None,
        cache_dir: Path | str | None = None,
        sleep=time.sleep,
    ):
        super().__init__("CHIRPS v3", "chirps-v3-daily-rnl")
        self.base_url = (base_url or settings.CHIRPS_BASE_URL).rstrip("/")
        if cache_dir is not None:
            self.cache_dir = Path(cache_dir)
        elif http_client is not None:
            self.cache_dir = http_client.cache_dir
        else:
            self.cache_dir = cache_root() / "chirps_v3"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._sleep = sleep
        self._last_remote: float | None = None
        self._throttle_lock = threading.Lock()
        self.normal_workers = max(1, min(NORMAL_MAX_WORKERS_CAP, int(settings.CHIRPS_NORMAL_MAX_WORKERS)))

    # ------------------------------------------------------------------ URLs
    def pentad_candidates(self, year: int, month: int, pentad: int) -> list[tuple[str, str, str]]:
        """(data_status, product label, url): final COG first, then preliminary TIF."""
        code = f"{year}.{month:02d}.{pentad}"
        return [
            ("final", "pentad final", f"{self.base_url}/pentads/global/cogs/chirps-v3.0.{code}.cog"),
            ("preliminary", "pentad preliminary", f"{self.base_url}/prelim/pentads/global/tifs/chirps-v3.0.{code}.tif"),
        ]

    def daily_candidates(self, day: date) -> list[tuple[str, str, str]]:
        """(data_status, product label, url): final daily rnl COG, then preliminary daily sat TIF."""
        ymd = f"{day.year}.{day.month:02d}.{day.day:02d}"
        return [
            ("final", "daily rnl final", f"{self.base_url}/daily/final/rnl/cogs/{day.year}/chirps-v3.0.rnl.{ymd}.cog"),
            (
                "preliminary",
                "daily prelim sat",
                f"{self.base_url}/daily/prelim/sat/{day.year}/chirps-v3.0.prelim.{ymd}.tif",
            ),
        ]

    # -------------------------------------------------------------- GDAL setup
    @contextmanager
    def _gdal_env(self):
        if HAS_RASTERIO:
            with rasterio.Env(
                GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
                CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".cog,.tif",
                CPL_VSIL_CURL_CACHE_SIZE=64 * 1024 * 1024,
                VSI_CACHE="TRUE",
                GDAL_HTTP_TIMEOUT=str(int(settings.HTTP_TIMEOUT_SECONDS)),
                GDAL_HTTP_MAX_RETRY=str(int(settings.HTTP_MAX_RETRIES)),
                GDAL_HTTP_RETRY_DELAY=str(max(1, int(settings.HTTP_BACKOFF_SECONDS))),
            ):
                yield
        else:
            yield

    def _throttle_remote(self) -> None:
        """Space remote reads by HTTP_MIN_INTERVAL_SECONDS (thread-safe; fair use)."""
        interval = float(settings.HTTP_MIN_INTERVAL_SECONDS)
        with self._throttle_lock:
            if self._last_remote is not None and interval > 0:
                wait = interval - (time.monotonic() - self._last_remote)
                if wait > 0:
                    self._sleep(wait)
            self._last_remote = time.monotonic()

    # ---------------------------------------------------------------- reading
    def _read_window(self, url: str, geometry: dict) -> tuple[np.ndarray, Affine, str]:
        """Read only the plot window from one CHIRPS raster (range read if remote)."""
        if not HAS_RASTERIO:
            raise RuntimeError("rasterio is required for the live CHIRPS adapter")
        remote = url.startswith("http")
        if not remote and not Path(url).is_file():
            raise ChirpsSourceNotFound(f"missing CHIRPS file: {Path(url).name}")
        source = f"/vsicurl/{url}" if remote else url
        if remote:
            self._throttle_remote()
        try:
            with self._gdal_env():
                with rasterio.open(source) as ds:
                    geo = to_crs(geometry, ds.crs)
                    if geo.get("type") == "Point":
                        x, y = point_xy(geo)
                        x, y = _canonical_center(x, y)
                        row, col = _grid_index(ds.transform, x, y)
                        if not (0 <= row < ds.height and 0 <= col < ds.width):
                            raise ValueError("plot point outside CHIRPS raster")
                        win = Window(col, row, 1, 1)
                    else:
                        minx, miny, maxx, maxy = geometry_bounds(geo)
                        pad_x = abs(ds.transform.a) * 2
                        pad_y = abs(ds.transform.e) * 2
                        raw = from_bounds(minx - pad_x, miny - pad_y, maxx + pad_x, maxy + pad_y, ds.transform)
                        col0 = max(0, int(round(raw.col_off)))
                        row0 = max(0, int(round(raw.row_off)))
                        col1 = min(ds.width, int(round(raw.col_off + raw.width)))
                        row1 = min(ds.height, int(round(raw.row_off + raw.height)))
                        if col1 <= col0 or row1 <= row0:
                            raise ValueError("plot polygon outside CHIRPS raster")
                        win = Window(col0, row0, col1 - col0, row1 - row0)
                    arr = ds.read(1, window=win).astype(np.float32)
                    # CHIRPS fill is -9999.0 without a nodata tag; negative rain is invalid
                    invalid = ~np.isfinite(arr) | (arr < 0.0) | (arr == CHIRPS_FILL)
                    if ds.nodata is not None:
                        invalid |= arr == ds.nodata
                    arr[invalid] = np.nan
                    transform = ds.window_transform(win)
                    crs = str(ds.crs)
                return arr, transform, crs
        except ChirpsSourceNotFound:
            raise
        except rasterio.errors.RasterioIOError as exc:
            text = str(exc).lower()
            if remote and ("404" in text or "does not exist" in text or "not found" in text):
                raise ChirpsSourceNotFound(f"missing CHIRPS file: {url.rsplit('/', 1)[-1]}") from exc
            raise

    def _read_block(self, url: str, bounds: tuple[float, float, float, float]) -> tuple[np.ndarray, Affine, str]:
        """Range-read one bounding block (west, south, east, north) from a CHIRPS raster."""
        if not HAS_RASTERIO:
            raise RuntimeError("rasterio is required for the live CHIRPS adapter")
        remote = url.startswith("http")
        if not remote and not Path(url).is_file():
            raise ChirpsSourceNotFound(f"missing CHIRPS file: {Path(url).name}")
        source = f"/vsicurl/{url}" if remote else url
        if remote:
            self._throttle_remote()
        west, south, east, north = bounds
        try:
            with self._gdal_env():
                with rasterio.open(source) as ds:
                    raw = from_bounds(west, south, east, north, ds.transform)
                    col0 = max(0, int(math.floor(raw.col_off + 1e-6)))
                    row0 = max(0, int(math.floor(raw.row_off + 1e-6)))
                    col1 = min(ds.width, int(math.ceil(raw.col_off + raw.width - 1e-6)))
                    row1 = min(ds.height, int(math.ceil(raw.row_off + raw.height - 1e-6)))
                    if col1 <= col0 or row1 <= row0:
                        raise ValueError("block outside CHIRPS raster")
                    win = Window(col0, row0, col1 - col0, row1 - row0)
                    arr = ds.read(1, window=win).astype(np.float32)
                    invalid = ~np.isfinite(arr) | (arr < 0.0) | (arr == CHIRPS_FILL)
                    if ds.nodata is not None:
                        invalid |= arr == ds.nodata
                    arr[invalid] = np.nan
                    return arr, ds.window_transform(win), str(ds.crs)
        except ChirpsSourceNotFound:
            raise
        except rasterio.errors.RasterioIOError as exc:
            text = str(exc).lower()
            if remote and ("404" in text or "does not exist" in text or "not found" in text):
                raise ChirpsSourceNotFound(f"missing CHIRPS file: {url.rsplit('/', 1)[-1]}") from exc
            raise

    def _read_component(self, comp: _Component, geometry: dict) -> dict[str, Any]:
        """Read one component, using the .npz window cache when fresh."""
        bbox = geometry_bounds(geometry)
        # v2: cache entries from before the nodata fix are not reused
        key = f"chirps:v2:{comp.kind}:{comp.code}:{bbox[0]:.4f},{bbox[1]:.4f},{bbox[2]:.4f},{bbox[3]:.4f}"
        win_dir = self.cache_dir / "windows"
        win_dir.mkdir(parents=True, exist_ok=True)
        npz_path = win_dir / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:40] + ".npz")
        ttl = float(settings.CACHE_TTL_SECONDS)
        if npz_path.exists() and npz_path.stat().st_mtime > time.time() - ttl:
            try:
                with np.load(npz_path, allow_pickle=False) as data:
                    t = data["transform"]
                    return {
                        "arr": data["arr"].astype(np.float32),
                        "transform": Affine(
                            float(t[0]),
                            float(t[1]),
                            float(t[2]),
                            float(t[3]),
                            float(t[4]),
                            float(t[5]),
                        ),
                        "crs": str(data["crs"]),
                        "url": str(data["url"]),
                        "data_status": str(data["data_status"]),
                        "product": str(data["product"]),
                    }
            except Exception:
                pass  # corrupt cache entry -> re-read

        candidates = (
            self.pentad_candidates(comp.year, comp.month, comp.pentad)
            if comp.kind == "pentad"
            else self.daily_candidates(comp.start)
        )
        for data_status, product, url in candidates:
            try:
                arr, transform, crs = self._read_window(url, geometry)
            except ChirpsSourceNotFound:
                continue
            np.savez(
                npz_path,
                arr=arr,
                transform=np.array([transform.a, transform.b, transform.c, transform.d, transform.e, transform.f]),
                crs=crs,
                url=url,
                data_status=data_status,
                product=product,
            )
            return {
                "arr": arr,
                "transform": transform,
                "crs": crs,
                "url": url,
                "data_status": data_status,
                "product": product,
            }
        raise ChirpsSourceNotFound(f"no CHIRPS file for {comp.code} (final or preliminary)")

    def fetch(self, geometry: dict, start: date, end: date) -> RasterRef:
        components = plan_components(start, end)
        parts = [self._read_component(comp, geometry) for comp in components]
        meta_parts = [
            {
                "product": part["product"],
                "period": f"{comp.start.isoformat()} to {comp.end.isoformat()}"
                if comp.start != comp.end
                else comp.start.isoformat(),
                "data_status": part["data_status"],
                "url": part["url"],
            }
            for comp, part in zip(components, parts)
        ]
        return RasterRef(
            source=self.source_name,
            collection=self.collection,
            acquisition_start=start,
            acquisition_end=end,
            array=None,
            offline=False,
            metadata={"components": components, "parts": parts, "provenance_parts": meta_parts},
        )

    @staticmethod
    def _component_value(geometry: dict, part: dict) -> float:
        """Rainfall (mm) for one component at the plot: pixel value or plot-pixel mean.

        Raises ChirpsNoDataError if the plot contains any nodata/fill pixel.
        Never returns 0 for missing/nodata data.
        """
        arr = np.asarray(part["arr"], dtype=np.float64)
        if arr.size == 0:
            raise ChirpsNoDataError("empty CHIRPS window")
        if geometry.get("type") == "Point":
            x, y = point_xy(geometry)
            x, y = _canonical_center(x, y)
            row, col = _grid_index(part["transform"], x, y)
            if not (0 <= row < arr.shape[0] and 0 <= col < arr.shape[1]):
                raise ChirpsNoDataError("plot pixel outside CHIRPS window")
            val = float(arr[row, col])
            if not np.isfinite(val):
                raise ChirpsNoDataError("nodata at plot pixel")
            return val
        mask = geometry_mask(
            [geometry],
            out_shape=arr.shape,
            transform=part["transform"],
            invert=True,
            all_touched=True,
        )
        if not mask.any():
            raise ValueError("no CHIRPS pixels inside plot polygon")
        vals = arr[mask]
        bad = int((~np.isfinite(vals)).sum())
        if bad:
            raise ChirpsNoDataError(f"nodata in plot polygon pixels ({bad} of {vals.size})")
        return float(vals.mean())

    def _collect(self, geometry: dict, start: date, end: date) -> tuple[float, RasterRef]:
        ref = self.fetch(geometry, start, end)
        parts = ref.metadata["parts"]
        if not parts:
            raise ChirpsNoDataError("no CHIRPS components")
        geo = to_crs(geometry, parts[0]["crs"])
        total = 0.0
        for part in parts:
            val = self._component_value(geo, part)
            if not np.isfinite(val):
                raise ChirpsNoDataError("non-finite CHIRPS component value")
            total += val
        return round(total, 3), ref

    def _live_provenance(self, start: date, end: date, parts: list[dict]) -> dict:
        statuses = {p["data_status"] for p in parts}
        if statuses == {"final"}:
            data_status = "final"
        elif statuses == {"preliminary"}:
            data_status = "preliminary"
        else:
            data_status = "mixed"
        prov = self._provenance(
            version="v3.0",
            acquisition_window=f"{start.isoformat()} to {end.isoformat()}",
            adapter="chirps-live",
            offline=False,
        )
        prov.update(
            {
                "dataset": (
                    "CHIRPS v3.0 — pentad totals for full pentads, daily rnl for partial edge pentads "
                    "(range reads on COGs)"
                ),
                "unit": "mm",
                "days": (end - start).days + 1,
                "components": [
                    {"product": p["product"], "period": p["period"], "data_status": p["data_status"]} for p in parts
                ],
                "data_status": data_status,
                "preliminary_parts": [p["period"] for p in parts if p["data_status"] == "preliminary"],
                "licence": "CC BY 4.0 (Climate Hazards Center, UCSB)",
            }
        )
        return prov

    def compute_statistic(self, geometry: dict, start: date, end: date) -> StatResult:
        try:
            value, ref = self._collect(geometry, start, end)
            parts = ref.metadata["provenance_parts"]
            prov = self._live_provenance(start, end, parts)
            if not np.isfinite(value):
                raise ChirpsNoDataError("non-finite CHIRPS total")
            note = (
                f"accumulated rainfall over {prov['days']} day(s) from {len(parts)} CHIRPS component(s); "
                "context/cause only; not used in evidence_stress_index"
            )
            if prov["data_status"] != "final":
                note += "; PRELIMINARY CHIRPS data used — replace when final is published"
            quality = "good" if prov["data_status"] == "final" else "marginal"
            return StatResult(value=value, provenance=prov, quality=quality, note=note)
        except Exception as exc:
            return self._fallback(geometry, start, end, exc)

    def compute_normal(self, geometry: dict, start: date, end: date) -> tuple[float, dict]:
        """CHIRPS v3 climatology normal for one plot (cached per 0.05-degree pixel).

        Built from CHIRPS v3 itself (same pentad/daily COG range reads), so the
        rainfall anomaly never compares absolute mm of different products.
        The claim year is skipped if it falls inside the normal period.
        Missing/nodata years are skipped and listed in baseline_missing_years;
        fewer than CHIRPS_NORMAL_MIN_YEARS valid years raises ValueError (no
        normal is returned, and a gap is never counted as 0 mm).
        """
        return self.compute_normal_batch([geometry], start, end)[0]

    # ------------------------------------------------------- normal disk cache
    def _normal_key(self, pixel_spec: str, start: date, end: date, first: int, last: int) -> str:
        """Cache key: product version + normal period + calendar window + pixel.

        No TTL is used for normal entries. The claim year is part of the key
        only when it falls inside the normal period (it is then excluded).
        """
        excl = start.year if first <= start.year <= last else "-"
        window = f"{start.month:02d}-{start.day:02d}..{end.month:02d}-{end.day:02d}"
        return f"{NORMAL_CACHE_VERSION}:{CHIRPS_PRODUCT_VERSION}:{first}-{last}:{window}:excl={excl}:{pixel_spec}"

    def _normal_cache_path(self, key: str) -> Path:
        normals_dir = self.cache_dir / "normals"
        normals_dir.mkdir(parents=True, exist_ok=True)
        return normals_dir / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:40] + ".json")

    def _normal_cache_read(self, key: str) -> dict[str, Any] | None:
        path = self._normal_cache_path(key)
        if not path.is_file():
            return None
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(entry, dict) or entry.get("key") != key:
            return None
        if "normal" not in entry or "years" not in entry:
            return None
        return entry

    def _normal_cache_write(self, key: str, entry: dict[str, Any]) -> None:
        path = self._normal_cache_path(key)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(entry, sort_keys=True), encoding="utf-8")
        tmp.replace(path)

    def _normal_prov(self, start: date, end: date, entry: dict[str, Any], cache_status: str) -> dict:
        prov = self._live_provenance(start, end, [])
        prov.pop("components", None)
        prov.pop("days", None)
        prov.pop("preliminary_parts", None)
        prov.pop("data_status", None)
        prov.update(
            {
                "baseline_source": "CHIRPS v3",
                "baseline_period": entry["period"],
                "baseline_years": entry["years"],
                "baseline_years_count": len(entry["years"]),
                "baseline_missing_years": entry["missing_years"],
                "baseline_method": (
                    "mean of same calendar window over the CHIRPS v3 normal period "
                    "(pentad/daily COG range reads; one bounding block per file; "
                    "per-pixel disk cache with no TTL)"
                ),
                "baseline_data_status": entry["data_status"],
                "normal_cache": cache_status,
            }
        )
        return prov

    def compute_normal_batch(self, geometries: list[dict], start: date, end: date) -> list[tuple[float, dict]]:
        """CHIRPS v3 climatology normal for several plots (e.g. one taluka).

        - Normal cached on disk per 0.05-degree pixel / pixel set, no TTL; key
          includes product version (v3.0) and normal period.
        - All uncached plots are served by ONE bounding block read per file
          (not one read per plot per file).
        - At most 4 parallel range reads (CHIRPS_NORMAL_MAX_WORKERS, capped at
          4), each still spaced by HTTP_MIN_INTERVAL_SECONDS.
        """
        if not geometries:
            return []
        if end < start:
            start, end = end, start
        first = min(settings.CHIRPS_NORMAL_START_YEAR, settings.CHIRPS_NORMAL_END_YEAR)
        last = max(settings.CHIRPS_NORMAL_START_YEAR, settings.CHIRPS_NORMAL_END_YEAR)
        minimum = max(1, int(settings.CHIRPS_NORMAL_MIN_YEARS))
        period_label = f"{first}-{last}"

        targets: list[dict[str, Any]] = []
        for geometry in geometries:
            geo_wgs84 = to_crs(geometry, "EPSG:4326")
            pixels = _geometry_pixels(geo_wgs84)
            if len(pixels) == 1:
                spec = "r{}c{}".format(*pixels[0])
            else:
                joined = ",".join(f"{r}:{c}" for r, c in pixels)
                spec = "px" + hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
            targets.append(
                {
                    "geom": geo_wgs84,
                    "pixels": pixels,
                    "key": self._normal_key(spec, start, end, first, last),
                }
            )

        results: list[tuple[float, dict] | None] = [None] * len(targets)
        missing: list[int] = []
        for i, target in enumerate(targets):
            entry = self._normal_cache_read(target["key"])
            if entry is not None:
                results[i] = (float(entry["normal"]), self._normal_prov(start, end, entry, "hit"))
            else:
                missing.append(i)
        if not missing:
            return results  # type: ignore[return-value]

        # Years in the normal period, minus the claim year; Feb 29 windows are
        # missing in non-leap years (listed, never counted as 0 mm).
        years: list[int] = []
        leap_skip: list[int] = []
        year_components: dict[int, list[_Component]] = {}
        for year in range(first, last + 1):
            if year == start.year:
                continue
            try:
                s = start.replace(year=year)
                e = end.replace(year=year)
            except ValueError:
                leap_skip.append(year)
                continue
            years.append(year)
            year_components[year] = plan_components(s, e)

        tasks: list[tuple[int, _Component]] = [(year, comp) for year in years for comp in year_components[year]]

        # One block read per file: bounding block of all uncached plot pixels.
        miss_targets = [targets[i] for i in missing]
        rows = [r for t in miss_targets for r, _ in t["pixels"]]
        cols = [c for t in miss_targets for _, c in t["pixels"]]
        west, south, east, north = _pixel_bounds(rows, cols)
        pad = PIXEL_PAD * CHIRPS_RES_DEG
        bounds = (west - pad, south - pad, east + pad, north + pad)

        def fetch(task: tuple[int, _Component]) -> dict[str, Any] | None:
            year, comp = task
            candidates = (
                self.pentad_candidates(year, comp.month, comp.pentad)
                if comp.kind == "pentad"
                else self.daily_candidates(comp.start)
            )
            for data_status, product, url in candidates:
                try:
                    arr, transform, crs = self._read_block(url, bounds)
                except ChirpsSourceNotFound:
                    continue
                return {
                    "arr": arr,
                    "transform": transform,
                    "crs": crs,
                    "url": url,
                    "data_status": data_status,
                    "product": product,
                }
            return None

        workers = max(1, min(NORMAL_MAX_WORKERS_CAP, int(self.normal_workers)))
        if workers <= 1 or len(tasks) <= 1:
            fetched = [(task, fetch(task)) for task in tasks]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fetched = list(zip(tasks, pool.map(fetch, tasks)))

        sums: dict[int, dict[int, float]] = {i: {y: 0.0 for y in years} for i in missing}
        bad: dict[int, set[int]] = {i: set(leap_skip) for i in missing}
        statuses: dict[int, set[str]] = {i: set() for i in missing}
        geo_cache: dict[tuple[int, str], dict] = {}
        for (year, _comp), part in fetched:
            if part is None:
                for i in missing:
                    bad[i].add(year)
                continue
            crs = part["crs"]
            for i in missing:
                cache_key = (i, crs)
                geo = geo_cache.get(cache_key)
                if geo is None:
                    geo = to_crs(targets[i]["geom"], crs)
                    geo_cache[cache_key] = geo
                try:
                    val = self._component_value(geo, part)
                except ChirpsNoDataError:
                    bad[i].add(year)
                    continue
                if not np.isfinite(val):
                    bad[i].add(year)
                    continue
                sums[i][year] += float(val)
                statuses[i].add(part["data_status"])

        for i in missing:
            values: list[float] = []
            used_years: list[int] = []
            missing_years: list[int] = []
            for year in range(first, last + 1):
                if year == start.year:
                    continue
                if year not in years or year in bad[i]:
                    missing_years.append(year)
                    continue
                values.append(sums[i][year])
                used_years.append(year)
            if len(values) < minimum:
                raise ValueError(
                    f"CHIRPS normal needs at least {minimum} valid years in {first}-{last}; got {len(values)}"
                )
            st = statuses[i]
            data_status = "final" if st == {"final"} else ("preliminary" if st == {"preliminary"} else "mixed")
            entry = {
                "key": targets[i]["key"],
                "normal": round(float(np.mean(values)), 3),
                "years": used_years,
                "missing_years": missing_years,
                "data_status": data_status,
                "period": period_label,
                "product_version": CHIRPS_PRODUCT_VERSION,
                "window": f"{start.isoformat()}..{end.isoformat()}",
                "fetched_at": time.time(),
            }
            self._normal_cache_write(targets[i]["key"], entry)
            results[i] = (float(entry["normal"]), self._normal_prov(start, end, entry, "miss"))
        return results  # type: ignore[return-value]

    # -------------------------------------------------------------- fallbacks
    def offline_sample(self) -> RasterRef:
        return ChirpsAdapter().offline_sample()

    def offline_sample_array(self) -> Any:
        return ChirpsAdapter().offline_sample_array()

    @staticmethod
    def _safe_reason(exc: Exception) -> str:
        status = getattr(exc, "status_code", None)
        name = type(exc).__name__
        return f"{name} HTTP {status}" if status else name

    def _fallback(self, geometry: dict, start: date, end: date, exc: Exception) -> StatResult:
        reason = self._safe_reason(exc)
        stub = ChirpsAdapter()
        res = stub.compute_statistic(geometry, start, end)
        prov = dict(res.provenance)
        prov["live_fallback_reason"] = reason
        note = (res.note or "") + f"; live CHIRPS v3 fetch failed ({reason}); using SYNTHETIC / OFFLINE SAMPLE fallback"
        return StatResult(value=res.value, provenance=prov, quality="poor", note=note)
