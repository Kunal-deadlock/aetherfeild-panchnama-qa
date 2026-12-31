#!/usr/bin/env python3
"""Diagnostic only: read Planetary Computer sentinel-1-rtc for three TEST plots.

Plots: TEST-A-02 (74.60, 18.55), TEST-A-01 (74.50, 18.50), TEST-A-07
(74.65, 18.45). No integration into adapters or scoring.

Live (--live) does catalogue lookup + a few COG range reads (VV only):
- item metadata: units and processing (terrain-corrected gamma naught, Catalyst
  RTC from Sentinel-1 GRD Level-1; linear power, dB = 10*log10).
- plot 5x5 median gamma0 (linear and dB).
- water-body edge offsets against the same independent references used before:
  ESA WorldCover 2021 class 80 water (all 3 plots) and the OpenStreetMap Ghod
  river polygon way 290519928 (A-02 window).
- bytes and seconds measured from the GDAL curl log (Content-Length of range
  responses) and wall clock.

Offline default prints the last recorded result from docs/diagnostics/stage0_results.json.

Run from the repo root:
  python scripts/diagnostics/rtc_plot_check.py
  python scripts/diagnostics/rtc_plot_check.py --live
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

RECORDED = ROOT / "docs" / "diagnostics" / "stage0_results.json"
WORLDCOVER = (
    ROOT / "backend" / ".cache" / "worldcover" / "v200" / "2021" / "ESA_WorldCover_10m_2021_v200_N18E072_Map.tif"
)
STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
ITEM_ID = "S1D_IW_GRDH_1SDV_20260901T005430_20260901T005455_004377_008165_rtc"
SAS_URL = "https://planetarycomputer.microsoft.com/api/sas/v1/token/sentinel1euwestrtc/sentinel1-grd-rtc"
OSM_WAY = 290519928
PLOTS = {
    "TEST-A-02": {"lon": 74.60, "lat": 18.55, "half_px": 384},
    "TEST-A-01": {"lon": 74.50, "lat": 18.50, "half_px": 256},
    "TEST-A-07": {"lon": 74.65, "lat": 18.45, "half_px": 256},
}
DARK_DB_THRESHOLDS = (-14.0, -15.0, -16.0)


def _http_json(url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "AetherField-diagnostics/0.1",
        },
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _osm_ghod_polygon() -> list[tuple[float, float]]:
    query = f"[out:json][timeout:25];way({OSM_WAY});out geom;"
    req = urllib.request.Request(
        "https://overpass-api.de/api/interpreter",
        data=urllib.parse.urlencode({"data": query}).encode("utf-8"),
        headers={"User-Agent": "AetherField-diagnostics/0.1"},
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    el = (data.get("elements") or [{}])[0]
    return [(p["lon"], p["lat"]) for p in el.get("geometry") or []]


def _measure_read(url: str, lon: float, lat: float, half: int) -> dict:
    """Open the signed COG, read a VV window, count range bytes + seconds."""
    import rasterio
    from rasterio.warp import transform as warp_transform
    from rasterio.windows import Window

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".curl.log")
    tmp.close()
    saved_fd = os.dup(2)
    t0 = time.time()
    try:
        with open(tmp.name, "w", encoding="utf-8", errors="replace") as fh:
            os.dup2(fh.fileno(), 2)
            with rasterio.Env(
                GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
                CPL_CURL_VERBOSE="YES",
            ):
                with rasterio.open(url) as ds:
                    x, y = warp_transform("EPSG:4326", ds.crs, [lon], [lat])
                    row, col = ds.index(x[0], y[0])
                    win = Window(col - half, row - half, 2 * half, 2 * half)
                    arr = ds.read(1, window=win).astype("float64")
                    transform = ds.window_transform(win)
                    crs = ds.crs
                    meta = {
                        "width": ds.width,
                        "height": ds.height,
                        "crs": str(ds.crs),
                        "transform": list(ds.transform)[:6],
                        "dtype": str(ds.dtypes[0]),
                        "nodata": ds.nodata,
                        "block_shapes": [list(b) for b in ds.block_shapes],
                    }
    finally:
        os.dup2(saved_fd, 2)
        os.close(saved_fd)
    elapsed = time.time() - t0
    log = Path(tmp.name).read_text(encoding="utf-8", errors="replace")
    try:
        os.unlink(tmp.name)
    except OSError:
        pass
    lengths = re.findall(r"< HTTP/1\.1 206[^\n]*\n(?:< [^\n]*\n)*?< Content-Length: (\d+)", log)
    ranges = re.findall(r"Range: bytes=(\d+)-(\d+)", log)
    total_bytes = sum(int(v) for v in lengths)
    valid = np.isfinite(arr) & (arr > 0) & (arr != -32768)
    db = np.full(arr.shape, np.nan)
    db[valid] = 10.0 * np.log10(arr[valid])
    return {
        "window": [int(win.row_off), int(win.col_off), int(win.height), int(win.width)],
        "plot_rowcol": [int(row), int(col)],
        "meta": meta,
        "arr": arr,
        "db": db,
        "valid": valid,
        "transform": transform,
        "crs": crs,
        "bytes": int(total_bytes),
        "range_requests": len(ranges),
        "seconds": round(elapsed, 2),
    }


def _best_shift(ref: np.ndarray, obs: np.ndarray, max_shift: int = 8) -> dict:
    best = {"dr": 0, "dc": 0, "f1": -1.0, "intersection": 0, "ref_px": int(ref.sum()), "obs_px": int(obs.sum())}
    h, w = ref.shape
    for dr in range(-max_shift, max_shift + 1):
        for dc in range(-max_shift, max_shift + 1):
            shifted = np.zeros_like(ref)
            rs = slice(max(0, dr), min(h, h + dr))
            cs = slice(max(0, dc), min(w, w + dc))
            rd = slice(max(0, -dr), min(h, h - dr))
            cd = slice(max(0, -dc), min(w, w - dc))
            shifted[rs, cs] = ref[rd, cd]
            inter = int((shifted & obs).sum())
            denom = int(shifted.sum()) + int(obs.sum())
            f1 = (2.0 * inter / denom) if denom else 0.0
            if f1 > best["f1"]:
                best = {
                    "dr": dr,
                    "dc": dc,
                    "f1": round(f1, 3),
                    "intersection": inter,
                    "ref_px": int(shifted.sum()),
                    "obs_px": int(obs.sum()),
                }
    px = float((best["dr"] ** 2 + best["dc"] ** 2) ** 0.5)
    best["shift_px"] = round(px, 2)
    best["shift_m"] = round(px * 10.0, 1)
    return best


def _worldcover_mask(transform, crs, shape) -> np.ndarray | None:
    if not WORLDCOVER.exists():
        return None
    # Read a padded WorldCover block around the window centre, then warp to the
    # RTC grid. (transform is the RTC window transform, so its origin is the
    # window corner, not the full-scene origin.)
    import rasterio
    from rasterio.warp import Resampling, reproject
    from rasterio.warp import transform as warp_transform

    with rasterio.open(WORLDCOVER) as wc:
        cx = transform.c + (shape[1] / 2.0) * transform.a
        cy = transform.f + (shape[0] / 2.0) * transform.e
        x, y = warp_transform(crs, wc.crs, [cx], [cy])
        wr, wcol = wc.index(x[0], y[0])
        pad = max(16, int(max(shape) * 0.65))
        win = rasterio.windows.Window(wcol - pad, wr - pad, 2 * pad, 2 * pad)
        src = wc.read(1, window=win)
        src_transform = wc.window_transform(win)
        dst = np.zeros(shape, dtype="uint8")
        reproject(
            source=src,
            destination=dst,
            src_transform=src_transform,
            src_crs=wc.crs,
            dst_transform=transform,
            dst_crs=crs,
            resampling=Resampling.nearest,
        )
    return dst == 80


def _osm_mask(poly: list[tuple[float, float]], transform, crs, shape) -> np.ndarray:
    from rasterio.features import geometry_mask
    from rasterio.warp import transform as warp_transform

    lons = [p[0] for p in poly]
    lats = [p[1] for p in poly]
    xs, ys = warp_transform("EPSG:4326", crs, lons, lats)
    geom = {"type": "Polygon", "coordinates": [[(x, y) for x, y in zip(xs, ys)]]}
    return geometry_mask([geom], out_shape=shape, transform=transform, invert=True, all_touched=True)


def _run_live() -> dict:
    item = _http_json(f"{STAC}/collections/sentinel-1-rtc/items/{ITEM_ID}")
    collection = _http_json(f"{STAC}/collections/sentinel-1-rtc")
    token = _http_json(SAS_URL)["token"]
    vv = item["assets"]["vv"]
    url = vv["href"] + "?" + token
    poly = _osm_ghod_polygon()
    out = {
        "recorded": time.strftime("%Y-%m-%d"),
        "mode": "live",
        "item": {
            "id": ITEM_ID,
            "collection": "sentinel-1-rtc",
            "collection_title": collection.get("title"),
            "processing": (
                "Radiometrically Terrain Corrected (RTC) product derived from ESA "
                "Sentinel-1 GRD Level-1; RTC processing by Catalyst; item asset "
                f"description: {vv.get('description')}"
            ),
            "backscatter_units": (
                "linear gamma naught (terrain-corrected backscatter power), float32; dB = 10*log10(value)"
            ),
            "product_type": (item.get("properties") or {}).get("sar:product_type"),
            "processing_level": (item.get("properties") or {}).get("s1:processing_level"),
            "proj_code": (item.get("properties") or {}).get("proj:code"),
            "pixel_spacing_m": (item.get("properties") or {}).get("sar:pixel_spacing_range"),
            "asset_data_type": ((vv.get("raster:bands") or [{}])[0]).get("data_type"),
            "asset_nodata": ((vv.get("raster:bands") or [{}])[0]).get("nodata"),
            "asset_spatial_resolution_m": ((vv.get("raster:bands") or [{}])[0]).get("spatial_resolution"),
        },
        "plots": {},
    }
    for name, info in PLOTS.items():
        res = _measure_read(url, info["lon"], info["lat"], info["half_px"])
        row, col = res.pop("plot_rowcol")
        arr = res.pop("arr")
        db = res.pop("db")
        res.pop("valid", None)
        half = info["half_px"]
        center = db[half - 2 : half + 3, half - 2 : half + 3]
        center_lin = arr[half - 2 : half + 3, half - 2 : half + 3][np.isfinite(center)]
        center_db = center[np.isfinite(center)]
        entry = {
            "lon_lat": [info["lon"], info["lat"]],
            "window": res["window"],
            "props": res["meta"],
            "bytes": res["bytes"],
            "range_requests": res["range_requests"],
            "seconds": res["seconds"],
            "gamma0_5x5": {
                "linear_min": round(float(center_lin.min()), 4),
                "linear_max": round(float(center_lin.max()), 4),
                "linear_median": round(float(np.median(center_lin)), 4),
                "db_min": round(float(center_db.min()), 2),
                "db_max": round(float(center_db.max()), 2),
                "db_median": round(float(np.median(center_db)), 2),
            },
            "offsets": {},
        }
        shape = db.shape
        wc = _worldcover_mask(res["transform"], res["crs"], shape)
        for thr in DARK_DB_THRESHOLDS:
            obs = db <= thr
            rec: dict = {"threshold_db": thr, "obs_dark_px": int(np.nansum(obs))}
            if wc is not None:
                rec["vs_worldcover_water"] = _best_shift(wc, obs)
            if name == "TEST-A-02":
                try:
                    geo = _osm_mask(poly, res["transform"], res["crs"], shape)
                    rec["vs_osm_ghod_water"] = _best_shift(geo, obs)
                    if wc is not None:
                        rec["osm_vs_worldcover"] = _best_shift(geo, wc)
                except Exception as exc:  # noqa: BLE001
                    rec["vs_osm_ghod_water"] = {"error": type(exc).__name__}
            entry["offsets"][str(thr)] = rec
        out["plots"][name] = entry
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    args = ap.parse_args()
    if not args.live:
        if RECORDED.exists():
            data = json.loads(RECORDED.read_text(encoding="utf-8"))
            print(json.dumps(data.get("rtc_plot_check", {}), indent=2))
            return 0
        print("offline: run with --live to read sentinel-1-rtc and OSM")
        return 0
    out = _run_live()
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
