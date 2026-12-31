#!/usr/bin/env python3
"""Pilot diagnostic: fraction of baseline cropland pixels below NDVI 0.3.

Question: for each taluka and each year, what fraction of baseline cropland
pixels in the claim window (kharif 06-15..09-12) fall below the crop-presence
threshold 0.3 (a PILOT DEFAULT, not calibrated)?

Method: same baseline inputs as app/tools/s2_baseline_build.py:
- 5 pilot plots per taluka, 1 ha square geometry, central 3x3 (30 m) block;
- ESA WorldCover 2021 v200 class 40 cropland mask per 3x3 pixel;
- Sentinel-2 c1 scenes in 06-15..09-12, processing baseline >= 5.00;
- clear SCL pixels (not in cloud/shadow/nodata/saturated classes), clear
  fraction of the 3x3 block >= 0.50, and clear cropland pixels with valid
  red/nir reflectance.
Each clear cropland pixel from each scene is one observation. Fraction =
pixels with NDVI < 0.3 / all clear cropland pixel observations, pooled over
the 5 plots per taluka/year.

Offline default prints the last recorded result from
docs/diagnostics/stage0_results.json. --compute uses the local COG window
cache (with TTL ignored) or network for missing windows.

Run from the repo root:
  python scripts/diagnostics/crop_threshold_fraction.py
  python scripts/diagnostics/crop_threshold_fraction.py --compute
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

RECORDED = ROOT / "docs" / "diagnostics" / "stage0_results.json"
THRESHOLD = 0.3
YEARS = [2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025]


def compute() -> dict:
    import numpy as np
    from app.adapters.sentinel2_cog import Sentinel2CogAdapter
    from app.adapters.sentinel2_live import baseline_has_offset
    from app.deps import settings
    from app.tools.s2_baseline_build import (
        MIN_CLEAR_FRACTION_3X3,
        PLOTS,
        _baseline_ok,
        _window_for_year,
        clear_scl_mask,
        neighbourhood_slices,
        plot_geometry,
    )
    from app.tools.worldcover_mask import load_crop_masks
    from rasterio.warp import Resampling, reproject

    # Read the cached baseline COG windows even though their original TTL passed.
    settings.CACHE_TTL_SECONDS = 10**9
    settings.STAC_CACHE_TTL_SECONDS = 10**9
    adapter = Sentinel2CogAdapter()
    crop_masks = load_crop_masks()
    out: dict = {
        "threshold": THRESHOLD,
        "threshold_source": "PILOT DEFAULT crop-presence threshold (not calibrated)",
        "window": "06-15 to 09-12",
        "unit": "fraction of clear cropland 3x3 pixels (per scene, pooled over 5 plots)",
        "talukas": {},
    }
    t0 = time.time()
    for taluka, points in PLOTS.items():
        tal_out: dict = {}
        for y in YEARS:
            start, end = _window_for_year(y)
            total = 0
            below = 0
            scenes_used = 0
            plot_scenes = 0
            for idx, (lon, lat) in enumerate(points):
                geom = plot_geometry(lon, lat)
                crop_mask = crop_masks.get(f"{taluka}_plot{idx}")
                if crop_mask is None or not crop_mask.any():
                    continue
                items = adapter.search_items(geom, start, end)
                items = [it for it in items if adapter.has_cog_assets(it)]
                items.sort(key=lambda it: float((it.get("properties") or {}).get("eo:cloud_cover") or 100.0))
                for it in items:
                    props = it.get("properties") or {}
                    ver = str(props.get("s2:processing_baseline") or props.get("processing:version") or "")
                    if not _baseline_ok(ver):
                        continue
                    try:
                        scl_w = adapter._read_window(it, "scl", geom)
                        red_w = adapter._read_window(it, "red", geom)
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
                            continue
                        if float(sub_clear.sum()) / float(sub_clear.size) < MIN_CLEAR_FRACTION_3X3:
                            continue
                        nir_w = adapter._read_window(it, "nir", geom)
                        nir = np.asarray(nir_w["arr"])
                        if red.shape != nir.shape:
                            continue
                        b04 = red[rs, cs].astype(np.float64)
                        b08 = nir[rs, cs].astype(np.float64)
                        ok = sub_clear & (b04 > 0) & (b08 > 0) & crop_mask
                        if not ok.any():
                            continue
                        offset = -1000.0 if baseline_has_offset(ver) else 0.0
                        r = (b04[ok] + offset) / 10000.0
                        n = (b08[ok] + offset) / 10000.0
                        denom = n + r
                        good = denom != 0
                        if not good.any():
                            continue
                        ndvi = (n[good] - r[good]) / denom[good]
                        total += int(ndvi.size)
                        below += int((ndvi < THRESHOLD).sum())
                        scenes_used += 1
                    except Exception:
                        continue
                plot_scenes += scenes_used
            tal_out[str(y)] = {
                "clear_cropland_pixels": total,
                "below_threshold_pixels": below,
                "fraction_below": round(below / total, 4) if total else None,
                "clear_cropland_scene_windows": scenes_used,
            }
        out["talukas"][taluka] = tal_out
    out["seconds"] = round(time.time() - t0, 1)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--compute", action="store_true")
    args = ap.parse_args()
    if not args.compute:
        if RECORDED.exists():
            data = json.loads(RECORDED.read_text(encoding="utf-8"))
            print(json.dumps(data.get("crop_threshold_fraction", {}), indent=2))
            return 0
        print("offline: run with --compute to read baseline COG windows")
        return 0
    out = compute()
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
