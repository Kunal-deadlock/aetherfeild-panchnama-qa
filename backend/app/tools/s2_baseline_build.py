"""Build a real NDVI baseline (c1) for the two pilot talukas.

Usage (from backend/):
    python -m app.tools.s2_baseline_build [--force]

Method (taluka level, 3x3 pixel block):
- Plot geometry = 1 ha square (100 m x 100 m, 10x10 px at 10 m) around the
  test point. The clear test uses the central 3x3 pixel block (30 m x 30 m).
- A scene is clear for a plot when at least 50 % of the 3x3 pixels are not in
  the SCL cloud/shadow/no-data classes {0, 1, 3, 8, 9, 10}. NDVI is the median
  of the clear pixels in the 3x3 block.
- A year is retained for a taluka when it has at least 4 DISTINCT clear scene
  dates across the 5 pooled plots; the year value is the median of the pooled
  clear observations. Baseline = median of the retained year values (>= 3).
- Failed STAC searches or scene reads are retried with backoff. A year that
  still fails is "missing": never "excluded", never pooled.

Resumable: per-plot intermediate results are cached under
data/s2_baseline_c1_runs/ (not committed). Final output:
data/s2_baseline_c1.json.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any, Callable

import numpy as np

from app.adapters.chirps_live import ChirpsLiveAdapter
from app.adapters.sentinel2 import SCL_CLOUD_CLASSES
from app.adapters.sentinel2_cog import Sentinel2CogAdapter
from app.adapters.sentinel2_live import SCL_NODATA, SCL_SATURATED, baseline_has_offset
from app.deps import settings

WINDOW_START_MMDD = (6, 15)
WINDOW_END_MMDD = (9, 12)
MIN_CLEAR_DATES = 4  # distinct clear scene dates per year (taluka pooled)
MIN_VALID_YEARS = 3
MIN_CLEAR_FRACTION_3X3 = 0.5  # >= 5 of 9 pixels clear
MAX_SCENES_READ_PER_YEAR = 30  # safety cap; every scene in the window is considered
WINDOW_HALF_M = 50.0  # plot square half side (1 ha), same window as the taluka B diagnostic
NEIGHBOURHOOD = 3  # 3x3 pixels at 10 m = 30 m x 30 m

RETRY_ATTEMPTS = 3  # outer retries on top of the HTTP client's own retries
RETRY_BACKOFF_SECONDS = 2.0
RETRY_MAX_WAIT_SECONDS = 60.0
BUILD_WORKERS = 6  # parallel scene window reads (independent COG range reads)

MASKED_SCL = frozenset(SCL_CLOUD_CLASSES) | frozenset(SCL_NODATA) | frozenset(SCL_SATURATED)

PLOTS = {
    "taluka_A_43QDA": [
        (74.50, 18.50),
        (74.60, 18.55),
        (74.70, 18.60),
        (74.55, 18.65),
        (74.65, 18.45),
    ],
    "taluka_B_43QEA": [
        (75.10, 18.50),
        (75.20, 18.55),
        (75.30, 18.60),
        (75.15, 18.65),
        (75.25, 18.45),
    ],
}

YEARS = [y for y in range(2018, 2026) if y != 2022]

RUNS_DIR = Path(__file__).resolve().parents[2] / "data" / "s2_baseline_c1_runs"
OUT_PATH = Path(__file__).resolve().parents[2] / "data" / "s2_baseline_c1.json"

RasterioError: tuple[type[BaseException], ...] = ()
try:  # pragma: no cover - GIS wheels
    from rasterio.errors import RasterioError as _RasterioError  # type: ignore

    RasterioError = (_RasterioError,)
except Exception:  # pragma: no cover
    pass


# --------------------------------------------------------------------- retry
def retry_call(
    fn: Callable[[], Any],
    *,
    attempts: int = RETRY_ATTEMPTS,
    backoff: float = RETRY_BACKOFF_SECONDS,
    max_wait: float = RETRY_MAX_WAIT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    retry_on: tuple[type[Exception], ...] = (Exception,),
    no_retry_if: Callable[[Exception], bool] | None = None,
    stats: dict | None = None,
) -> tuple[Any, int]:
    """Call fn; retry transient failures with exponential backoff.

    Honours ``retry_after`` (seconds) on an exception when present.
    Returns (result, attempts_used). Re-raises the last error.
    """
    attempts = max(1, int(attempts))
    last: BaseException | None = None
    for i in range(attempts):
        try:
            return fn(), i + 1
        except Exception as exc:
            retryable = isinstance(exc, retry_on) and not (no_retry_if and no_retry_if(exc))
            if not retryable or i + 1 >= attempts:
                if stats is not None and isinstance(exc, retry_on):
                    stats["failed"] = stats.get("failed", 0) + 1
                raise
            last = exc
            if stats is not None:
                stats["retries"] = stats.get("retries", 0) + 1
                stats["recovered"] = stats.get("recovered", 0) + 1
            wait = backoff * (2**i)
            ra = getattr(exc, "retry_after", None)
            if ra is None:
                resp = getattr(exc, "response", None)
                try:
                    ra = float(resp.headers.get("Retry-After")) if resp is not None else None
                except Exception:
                    ra = None
            if ra is not None:
                try:
                    wait = float(ra)
                except Exception:
                    pass
            sleep(max(0.0, min(wait, max_wait)))
    raise last if last else RuntimeError("retry_call failed")  # pragma: no cover


def _is_deterministic(exc: BaseException) -> bool:
    """ValueError from our own checks (outside tile, bad data) -> do not retry."""
    return isinstance(exc, ValueError)


# ----------------------------------------------------------------- geometry
def plot_geometry(lon: float, lat: float) -> dict:
    """1 ha square (100 m x 100 m) in WGS84 around the point."""
    dlat = WINDOW_HALF_M / 111320.0
    dlon = WINDOW_HALF_M / (111320.0 * math.cos(math.radians(lat)))
    ring = [
        [lon - dlon, lat - dlat],
        [lon + dlon, lat - dlat],
        [lon + dlon, lat + dlat],
        [lon - dlon, lat + dlat],
        [lon - dlon, lat - dlat],
    ]
    return {"type": "Polygon", "coordinates": [ring]}


def neighbourhood_slices(shape: tuple[int, int]) -> tuple[slice, slice]:
    r0 = max(0, shape[0] // 2 - NEIGHBOURHOOD // 2)
    c0 = max(0, shape[1] // 2 - NEIGHBOURHOOD // 2)
    return slice(r0, r0 + NEIGHBOURHOOD), slice(c0, c0 + NEIGHBOURHOOD)


def clear_scl_mask(scl: np.ndarray) -> np.ndarray:
    return np.isfinite(scl) & ~np.isin(scl, list(MASKED_SCL))


def _geom(lon, lat):
    return {"type": "Point", "coordinates": [lon, lat]}


def _window_for_year(y):
    return date(y, *WINDOW_START_MMDD), date(y, *WINDOW_END_MMDD)


def _run_path(taluka, idx):
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    return RUNS_DIR / f"{taluka}_plot{idx}.json"


def _load_run(path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def _save_run(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)


def _scene_platform(item):
    return str((item.get("properties") or {}).get("platform") or "")


def _baseline_ok(version):
    try:
        parts = version.split(".")
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
        return (major + minor / 100.0) >= 5.00
    except Exception:
        return False


# ------------------------------------------------------------ scene analysis
def analyse_scene_3x3(adapter, item: dict, geom: dict, crop_mask=None) -> dict | None:
    """Clear test on the central 3x3 (10 m) block around the plot point.

    When ``crop_mask`` (3x3 boolean, WorldCover class 40) is given, NDVI uses
    only clear AND cropland pixels; None if no clear cropland pixel remains.
    Returns None when the 3x3 block has < 50 % clear pixels. Otherwise returns
    {"ndvi": float, "clear_fraction": float}. Raises ValueError for
    deterministic data problems (outside tile, invalid reflectance/NDVI).
    """
    from rasterio.warp import Resampling, reproject  # local import: GIS wheels

    props = item.get("properties") or {}
    version = str(props.get("s2:processing_baseline") or props.get("processing:version") or "")
    offset = -1000.0 if baseline_has_offset(version) else 0.0
    scl_w = adapter._read_window(item, "scl", geom)
    red_w = adapter._read_window(item, "red", geom)
    red = np.asarray(red_w["arr"])
    scl_arr = np.asarray(scl_w["arr"]).astype(np.float32)
    dst = np.full(red.shape, np.nan, dtype=np.float32)
    reproject(
        source=scl_arr,
        destination=dst,
        src_transform=scl_w["transform"],
        src_crs=scl_w["crs"],
        dst_transform=red_w["transform"],
        dst_crs=red_w["crs"],
        resampling=Resampling.nearest,
        src_nodata=np.nan,
        dst_nodata=np.nan,
    )
    cm = clear_scl_mask(dst)
    rs, cs = neighbourhood_slices(red.shape)
    sub_clear = cm[rs, cs]
    if sub_clear.size == 0:
        raise ValueError("empty 3x3 neighbourhood")
    frac = float(sub_clear.sum()) / float(sub_clear.size)
    if frac < MIN_CLEAR_FRACTION_3X3:
        return None
    # Read NIR only when the 3x3 block is >= 50 % clear (saves cold reads).
    nir_w = adapter._read_window(item, "nir", geom)
    nir = np.asarray(nir_w["arr"])
    if red.shape != nir.shape:
        raise ValueError("red and nir window grids differ")
    b04 = red[rs, cs].astype(np.float64)
    b08 = nir[rs, cs].astype(np.float64)
    ok = sub_clear & (b04 > 0) & (b08 > 0)
    if crop_mask is not None:
        cm3 = np.asarray(crop_mask, dtype=bool)
        if cm3.shape != ok.shape:
            raise ValueError("crop mask shape does not match 3x3 block")
        ok = ok & cm3
        if not ok.any():
            return None  # no clear cropland pixel in the 3x3 block
    if not ok.any():
        raise ValueError("no valid red/nir pixel in 3x3 block")
    r = (b04[ok] + offset) / 10000.0
    n = (b08[ok] + offset) / 10000.0
    denom = n + r
    good = denom != 0
    if not good.any():
        raise ValueError("zero reflectance denominator")
    ndvi = float(np.median((n[good] - r[good]) / denom[good]))
    r_med = float(np.median(r))
    n_med = float(np.median(n))
    if not (-0.1 <= r_med <= 1.5) or not (-0.1 <= n_med <= 1.5) or not (-1.0 <= ndvi <= 1.0):
        raise ValueError("invalid reflectance or NDVI range (3x3)")
    out = {"ndvi": round(ndvi, 4), "clear_fraction": round(frac, 3), "clear_pixels": int(sub_clear.sum())}
    if crop_mask is not None:
        out["ndvi_pixels"] = int(ok.sum())
    return out


# --------------------------------------------------------------- build plot
def build_plot(taluka, idx, lon, lat, adapter, force=False, sleep=time.sleep, retry_stats=None, crop_mask=None):
    geom = plot_geometry(lon, lat)
    path = _run_path(taluka, idx)
    run = _load_run(path) if not force else None
    if run is None:
        run = {
            "taluka": taluka,
            "plot_index": idx,
            "lon": lon,
            "lat": lat,
            "years": {},
            "retained_years": [],
            "excluded_years": [],
            "missing_years": [],
            "time_s": 0.0,
            "platforms": {},
            "same_date_checks": [],
            "clear_test": "3x3 (10 m) block, >=50% clear pixels",
        }
    t0 = time.time()
    misses_before = adapter.cache_misses
    stats = retry_stats if retry_stats is not None else {}

    for y in YEARS:
        if str(y) in run["years"]:
            continue
        s, e = _window_for_year(y)
        try:
            items, _ = retry_call(
                lambda: adapter.search_items(geom, s, e),
                sleep=sleep,
                stats=stats,
                no_retry_if=_is_deterministic,
            )
        except Exception as exc:
            run["years"][str(y)] = {
                "status": "missing",
                "reason": f"search failed after retries: {type(exc).__name__}",
            }
            run["missing_years"].append(y)
            continue
        # Consider EVERY scene in the window: scene-level cloud cover is a whole-
        # tile value and does not tell whether the plot pixels are clear.
        scenes = [it for it in items if adapter.has_cog_assets(it)]
        scenes.sort(key=lambda it: float((it.get("properties") or {}).get("eo:cloud_cover") or 100.0))
        ndvis, plats, dates, fracs, clouds = [], [], [], [], []
        to_read = []
        for it in scenes:
            if len(to_read) >= MAX_SCENES_READ_PER_YEAR:
                break
            props = it.get("properties") or {}
            ver = str(props.get("s2:processing_baseline") or props.get("processing:version") or "")
            if not _baseline_ok(ver):
                continue
            to_read.append(it)
        scenes_read = len(to_read)
        not_covering = 0
        failed_scene = None

        def one(it):
            try:
                res, _ = retry_call(
                    lambda: analyse_scene_3x3(adapter, it, geom, crop_mask),
                    sleep=sleep,
                    stats=stats,
                    no_retry_if=_is_deterministic,
                )
                return ("ok", it, res, None)
            except ValueError as exc:
                return ("value_error", it, None, exc)
            except Exception as exc:
                return ("error", it, None, exc)

        if BUILD_WORKERS > 1 and len(to_read) > 1:
            with ThreadPoolExecutor(max_workers=BUILD_WORKERS) as pool:
                results = list(pool.map(one, to_read))
        else:
            results = [one(it) for it in to_read]
        for kind, it, res, exc in results:
            props = it.get("properties") or {}
            if kind == "value_error":
                if "outside Sentinel-2 tile" in str(exc):
                    not_covering += 1
                # other ValueError = deterministic bad data for this scene: skip
                continue
            if kind == "error":
                if failed_scene is None:
                    failed_scene = {
                        "item": it.get("id"),
                        "error": f"{type(exc).__name__}: {str(exc)[:120]}",
                    }
                continue
            if res is None:
                continue
            ndvis.append(float(res["ndvi"]))
            fracs.append(float(res["clear_fraction"]))
            plats.append(_scene_platform(it))
            dates.append(str(props.get("datetime") or "")[:10])
            clouds.append(float(props.get("eo:cloud_cover") or 0.0))

        if failed_scene is not None:
            run["years"][str(y)] = {
                "status": "missing",
                "reason": f"scene read failed after retries: {failed_scene['item']} ({failed_scene['error']})",
                "failed_scene": failed_scene,
                "scenes_read": scenes_read,
                "clear_scenes": len(ndvis),
                "clear_dates": sorted(set(dates)),
            }
            run["missing_years"].append(y)
            continue

        distinct_dates = sorted(set(dates))
        scene_fields = {
            "clear_scenes": len(ndvis),
            "clear_dates": distinct_dates,
            "n_clear_dates": len(distinct_dates),
            "total_scenes": len(items),
            "scenes_read": scenes_read,
            "not_covering_scenes": not_covering,
            "per_scene_ndvi": [round(v, 4) for v in ndvis],
            "per_scene_clear_fraction": fracs,
            "per_scene_cloud": clouds,
            "platforms": plats,
            "dates": dates,
        }
        if len(distinct_dates) < MIN_CLEAR_DATES:
            run["years"][str(y)] = {
                "status": "excluded",
                "reason": f"only {len(distinct_dates)} distinct clear dates (<{MIN_CLEAR_DATES})",
                **scene_fields,
            }
            run["excluded_years"].append(y)
            continue
        year_median = float(np.median(ndvis))
        run["years"][str(y)] = {
            "status": "retained",
            "year_median_ndvi": round(year_median, 4),
            **scene_fields,
        }
        run["retained_years"].append(y)
        for p in plats:
            run["platforms"][p] = run["platforms"].get(p, 0) + 1

    # same-date multi-sensor check
    date_platforms = {}
    for y, info in run["years"].items():
        for d, p in zip(info.get("dates", []), info.get("platforms", [])):
            date_platforms.setdefault(d, set()).add(p)
    run["same_date_checks"] = [{"date": d, "platforms": sorted(ps)} for d, ps in date_platforms.items() if len(ps) > 1]

    run["excluded_years"] = sorted(set(run.get("excluded_years") or []))
    run["missing_years"] = sorted(set(run.get("missing_years") or []))
    run["time_s"] = round(time.time() - t0, 1)
    run["cache_misses_delta"] = adapter.cache_misses - misses_before
    _save_run(path, run)
    return run


# -------------------------------------------------------------- build taluka
def _platform_date_split(dates: list[str], platforms: list[str]) -> dict[str, int]:
    """Count DISTINCT scene dates per platform (a date with two platforms counts in both)."""
    by_date: dict[str, set[str]] = {}
    for d, p in zip(dates, platforms):
        by_date.setdefault(d, set()).add(p)
    split: dict[str, int] = {}
    for ps in by_date.values():
        for p in ps:
            if p:
                split[p] = split.get(p, 0) + 1
    return dict(sorted(split.items()))


def baseline_statistics(retained_values: list[float]) -> dict:
    """Interannual spread of the retained year medians and leave-one-year-out range."""
    vals = [float(v) for v in retained_values]
    if not vals:
        return {}
    arr = np.array(vals, dtype=np.float64)
    loo = (
        [float(np.median([m for j, m in enumerate(vals) if j != i])) for i in range(len(vals))]
        if len(vals) > 1
        else vals
    )
    out = {
        "year_medians": [round(v, 4) for v in vals],
        "baseline_median": round(float(np.median(vals)), 4),
        "baseline_sd": round(float(np.std(arr, ddof=1)), 4) if len(vals) > 1 else 0.0,
        "baseline_iqr": round(float(np.percentile(arr, 75) - np.percentile(arr, 25)), 4),
        "baseline_min": round(float(arr.min()), 4),
        "baseline_max": round(float(arr.max()), 4),
    }
    if loo:
        out["baseline_loo_min"] = round(min(loo), 4)
        out["baseline_loo_max"] = round(max(loo), 4)
    return out


def build_taluka(taluka, points, all_runs, crop_masked: bool = False):
    """Pool the clear 3x3 scene NDVIs of all plots in the taluka.

    A year is:
    - missing: any plot-year is missing (failed after retries); never pooled;
    - excluded: complete data, but fewer than 4 distinct clear scene dates;
    - retained: >= 4 distinct clear scene dates; value = median of the pooled
      clear observations; platform split counts distinct dates per sensor.
    """
    years = {}
    for y in YEARS:
        infos = []
        for idx in range(len(points)):
            info = ((all_runs.get(f"{taluka}_plot{idx}") or {}).get("years") or {}).get(str(y))
            infos.append(info or {"status": "missing", "reason": "no result"})
        missing_plots = [i for i, inf in enumerate(infos) if inf.get("status") == "missing"]
        if missing_plots:
            years[str(y)] = {
                "status": "missing",
                "reason": f"plot-years missing: {missing_plots}",
                "missing_plots": missing_plots,
                "total_plots": len(points),
            }
            continue
        vals, plats, dates, plot_ids = [], [], [], []
        for idx, info in enumerate(infos):
            sv = info.get("per_scene_ndvi") or []
            if not sv:
                continue
            plot_ids.append(idx)
            for v, d, p in zip(sv, info.get("dates") or [], info.get("platforms") or []):
                vals.append(float(v))
                dates.append(d)
                plats.append(p)
        distinct_dates = sorted(set(d for d in dates if d))
        rec = {
            "clear_observations": len(vals),
            "distinct_clear_dates": distinct_dates,
            "n_distinct_dates": len(distinct_dates),
            "platform_dates": _platform_date_split(dates, plats),
            "total_plots": len(points),
            "plots_with_clear_scenes": plot_ids,
        }
        if len(distinct_dates) < MIN_CLEAR_DATES:
            rec.update(
                {
                    "status": "excluded",
                    "reason": f"only {len(distinct_dates)} distinct clear scene dates (<{MIN_CLEAR_DATES})",
                }
            )
            years[str(y)] = rec
            continue
        rec.update(
            {
                "status": "retained",
                "year_median_ndvi": round(float(np.median(vals)), 4),
                "per_scene_ndvi": [round(v, 4) for v in vals],
                "dates": dates,
                "platforms": plats,
            }
        )
        years[str(y)] = rec

    retained = [y for y in YEARS if years[str(y)]["status"] == "retained"]
    excluded = [y for y in YEARS if years[str(y)]["status"] == "excluded"]
    missing = [y for y in YEARS if years[str(y)]["status"] == "missing"]
    retained_medians = [years[str(y)]["year_median_ndvi"] for y in retained]
    out = {
        "taluka": taluka,
        "level": "taluka",
        "bbox": _taluka_bbox(points),
        "clear_test": "3x3 10 m pixel block (30 m), >=50% clear pixels, >=4 distinct clear dates/year",
        "years": years,
        "retained_years": retained,
        "excluded_years": excluded,
        "missing_years": missing,
        "n_years": len(retained_medians),
        "valid_years": retained,
    }
    stats = baseline_statistics(retained_medians)
    out.update(stats)
    out["crop_masked"] = bool(crop_masked)
    if len(retained_medians) >= MIN_VALID_YEARS:
        out["baseline_ndvi"] = round(float(np.median(retained_medians)), 4)
        label = f"BASELINE REAL ({len(retained)} years, c1, limited"
        if crop_masked:
            label += ", cropland-only, not crop-specific"
        out["label"] = label + ")"
    else:
        out["baseline_ndvi"] = None
        out["label"] = None
        out["failure"] = f"only {len(retained_medians)} valid years (<{MIN_VALID_YEARS})"
    return out


def _taluka_bbox(points):
    lons = [p[0] for p in points]
    lats = [p[1] for p in points]
    pad = 0.05
    return [
        round(min(lons) - pad, 4),
        round(min(lats) - pad, 4),
        round(max(lons) + pad, 4),
        round(max(lats) + pad, 4),
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    settings.S2_COG_COLLECTION = "sentinel-2-c1-l2a"
    # Build-only: reuse plot windows cached by earlier build runs (default TTL 1 day).
    settings.CACHE_TTL_SECONDS = max(int(settings.CACHE_TTL_SECONDS), 30 * 86400)
    adapter = Sentinel2CogAdapter()
    chirps = ChirpsLiveAdapter()
    retry_stats = {"retries": 0, "recovered": 0, "failed": 0}

    taluka_centers = {
        "taluka_A_43QDA": (74.60, 18.55),
        "taluka_B_43QEA": (75.20, 18.55),
    }
    chirps_normals = {}
    for t, (lon, lat) in taluka_centers.items():
        geom = _geom(lon, lat)
        s, e = _window_for_year(2026)  # any year window for normal
        try:
            normal, prov = chirps.compute_normal(geom, s, e)
            chirps_normals[t] = (normal, prov)
        except Exception as exc:
            chirps_normals[t] = (None, {"error": str(type(exc).__name__)})

    from app.tools.worldcover_mask import load_crop_masks  # local import: avoids a module cycle

    crop_masks = load_crop_masks()
    crop_info = None
    if crop_masks:
        try:
            wc = json.loads(
                (Path(__file__).resolve().parents[2] / "data" / "worldcover_cropland_pilot.json").read_text(
                    encoding="utf-8"
                )
            )
            crop_info = {
                "dataset": wc.get("dataset"),
                "licence": wc.get("licence"),
                "attribution": wc.get("attribution"),
                "tiles": wc.get("tiles"),
            }
        except Exception:
            crop_info = {"dataset": "ESA WorldCover 10 m 2021 v200 class 40"}
    print(f"Crop mask loaded for {len(crop_masks)} plots (WorldCover v200 class 40)", flush=True)

    all_runs = {}
    for taluka, points in PLOTS.items():
        for idx, (lon, lat) in enumerate(points):
            print(f"Building {taluka} plot {idx} ({lon},{lat})...", flush=True)
            key = f"{taluka}_plot{idx}"
            run = build_plot(
                taluka, idx, lon, lat, adapter, force=args.force, retry_stats=retry_stats, crop_mask=crop_masks.get(key)
            )
            run["crop_masked"] = key in crop_masks
            all_runs[key] = run
            print(
                f"  -> retained={run.get('retained_years')} excluded={run.get('excluded_years')} "
                f"missing={run.get('missing_years')} time={run.get('time_s')}s",
                flush=True,
            )

    talukas = {}
    for taluka, points in PLOTS.items():
        talukas[taluka] = build_taluka(taluka, points, all_runs, crop_masked=bool(crop_masks))
        print(
            f"Taluka {taluka}: baseline={talukas[taluka].get('baseline_ndvi')} "
            f"n_years={talukas[taluka].get('n_years')} retained={talukas[taluka].get('retained_years')} "
            f"excluded={talukas[taluka].get('excluded_years')} missing={talukas[taluka].get('missing_years')}",
            flush=True,
        )

    # CHIRPS season rainfall anomaly per year, split by retained / excluded / missing.
    bias_report = {}
    for taluka, (lon, lat) in taluka_centers.items():
        geom = _geom(lon, lat)
        normal, prov = chirps_normals[taluka]
        year_totals = {}
        for y in YEARS:
            s, e = _window_for_year(y)
            try:
                stat = chirps.compute_statistic(geom, s, e)
                year_totals[y] = stat.value
            except Exception:
                year_totals[y] = None
        info = talukas[taluka]
        sets = {
            "retained": set(info.get("retained_years") or []),
            "excluded": set(info.get("excluded_years") or []),
            "missing": set(info.get("missing_years") or []),
        }
        groups: dict[str, list] = {"retained": [], "excluded": [], "missing": []}
        for y in YEARS:
            tot = year_totals.get(y)
            if tot is None or normal is None or normal == 0:
                continue
            anom = (tot - normal) / normal
            for name, ys in sets.items():
                if y in ys:
                    groups[name].append((y, tot, anom))
        missing_anoms = [a for _, _, a in groups["missing"]]
        bias_report[taluka] = {
            "normal_mm": normal,
            "normal_prov": prov,
            "year_totals": year_totals,
            "retained_anomalies": groups["retained"],
            "excluded_anomalies": groups["excluded"],
            "missing_anomalies": groups["missing"],
            "retained_mean_anom": (
                float(np.mean([a for _, _, a in groups["retained"]])) if groups["retained"] else None
            ),
            "excluded_mean_anom": (
                float(np.mean([a for _, _, a in groups["excluded"]])) if groups["excluded"] else None
            ),
            "missing_mean_anom": (float(np.mean(missing_anoms)) if missing_anoms else None),
        }

    total_time = sum(r.get("time_s", 0) for r in all_runs.values())
    total_misses = sum(r.get("cache_misses_delta", 0) for r in all_runs.values())

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "collection": settings.S2_COG_COLLECTION,
        "window": "06-15 to 09-12 (crop-stage, same as claim)",
        "clear_test": "3x3 10 m pixel block (30 m) around the point, >=50% clear pixels; SCL masked {0,1,3,8,9,10}",
        "min_clear_dates_per_year": MIN_CLEAR_DATES,
        "min_valid_years": MIN_VALID_YEARS,
        "years_considered": YEARS,
        "baseline_level": "taluka (pooled clear 3x3 observations of 5 plots; >=4 distinct clear scene dates/year)",
        "crop_mask": crop_info,
        "crop_masked": bool(crop_masks),
        "anomaly_spread_rule": "anomaly must exceed the baseline interannual SD (baseline_sd) to count as loss evidence",
        "retry": {"attempts": RETRY_ATTEMPTS, "backoff_s": RETRY_BACKOFF_SECONDS, **retry_stats},
        "plots": all_runs,
        "talukas": talukas,
        "bias_report": bias_report,
        "totals": {
            "plots": len(all_runs),
            "cache_misses_total": total_misses,
            "time_s": round(total_time, 1),
        },
    }

    OUT_PATH.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print("\n=== BUILD COMPLETE ===")
    print(f"Plots: {len(all_runs)}, cache misses (window reads): {total_misses}, retries: {retry_stats}")
    for t, r in talukas.items():
        print(
            f"  TALUKA {t}: baseline={r.get('baseline_ndvi')} n_years={r.get('n_years')} "
            f"label={r.get('label')} retained={r.get('retained_years')} "
            f"excluded={r.get('excluded_years')} missing={r.get('missing_years')}"
        )
    for t, b in bias_report.items():
        print(
            f"  {t}: normal={b['normal_mm']} retained_anom={b['retained_anomalies']} "
            f"excluded_anom={b['excluded_anomalies']} missing_anom={b['missing_anomalies']}"
        )
    print(f"Output: {OUT_PATH}")


if __name__ == "__main__":
    main()
