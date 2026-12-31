"""ESA WorldCover v200 (2021) cropland mask for the two pilot talukas only.

Usage (from backend/):
    python -m app.tools.worldcover_mask

Downloads only the two 3x3 deg tiles that cover the pilot talukas (N18E072 for
taluka A, N18E075 for taluka B) from the public ESA WorldCover S3 bucket into
backend/.cache/worldcover/ (cached; not re-downloaded). Reads class 40
(Cropland) at the 3x3 (30 m) sample points around each test point and over the
1 ha plot square. Writes backend/data/worldcover_cropland_pilot.json.

Licence: CC BY 4.0 (ESA WorldCover project 2021; contains modified Copernicus
Sentinel data 2021 processed by ESA WorldCover consortium).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import numpy as np

from app.adapters.http import cache_root
from app.tools.s2_baseline_build import PLOTS, plot_geometry, retry_call

WORLDCOVER_VERSION = "v200"
WORLDCOVER_YEAR = 2021
BASE_URL = "https://esa-worldcover.s3.eu-central-1.amazonaws.com"
CROPLAND_CLASS = 40
ATTRIBUTION = (
    "© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) "
    "processed by ESA WorldCover consortium"
)
LICENCE = "CC BY 4.0 (Creative Commons Attribution 4.0 International)"

TILES = {
    "taluka_A_43QDA": "N18E072",
    "taluka_B_43QEA": "N18E075",
}
OUT_PATH = Path(__file__).resolve().parents[2] / "data" / "worldcover_cropland_pilot.json"


def tile_url(tile: str) -> str:
    return f"{BASE_URL}/{WORLDCOVER_VERSION}/{WORLDCOVER_YEAR}/map/ESA_WorldCover_10m_{WORLDCOVER_YEAR}_{WORLDCOVER_VERSION}_{tile}_Map.tif"


def tile_path(tile: str) -> Path:
    d = cache_root() / "worldcover" / WORLDCOVER_VERSION / str(WORLDCOVER_YEAR)
    d.mkdir(parents=True, exist_ok=True)
    return d / f"ESA_WorldCover_10m_{WORLDCOVER_YEAR}_{WORLDCOVER_VERSION}_{tile}_Map.tif"


def download_tile(tile: str, stats: dict | None = None) -> dict:
    path = tile_path(tile)
    url = tile_url(tile)
    if path.exists() and path.stat().st_size > 1_000_000:
        return {"tile": tile, "url": url, "path": str(path), "bytes": path.stat().st_size, "cached": True}
    tmp = path.with_suffix(".tmp")
    expected = {}

    def one_attempt():
        with httpx.stream("GET", url, timeout=120.0, follow_redirects=True) as r:
            if r.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
            r.raise_for_status()
            expected["len"] = int(r.headers.get("content-length") or 0)
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes(1024 * 1024):
                    f.write(chunk)

    retry_call(one_attempt, attempts=3, backoff=2.0, stats=stats)
    if expected.get("len") and tmp.stat().st_size != expected["len"]:
        tmp.unlink(missing_ok=True)
        raise IOError(f"size mismatch for {tile}: {tmp.stat().st_size if tmp.exists() else 0} != {expected['len']}")
    tmp.replace(path)
    return {"tile": tile, "url": url, "path": str(path), "bytes": path.stat().st_size, "cached": False}


def _sample_3x3(ds, lon: float, lat: float) -> list[list[int]]:
    """3x3 WorldCover classes at UTM offsets {-10, 0, +10} m around the point."""
    from rasterio.warp import transform as warp_transform

    xs, ys = warp_transform("EPSG:4326", "EPSG:32643", [lon], [lat])
    x0, y0 = xs[0], ys[0]
    grid = []
    for dy in (10.0, 0.0, -10.0):  # north to south (rows)
        row = []
        for dx in (-10.0, 0.0, 10.0):
            wx, wy = warp_transform("EPSG:32643", "EPSG:4326", [x0 + dx], [y0 + dy])
            r, c = ds.index(wx[0], wy[0])
            val = int(ds.read(1, window=((r, r + 1), (c, c + 1)), boundless=True, fill_value=0)[0, 0])
            row.append(val)
        grid.append(row)
    return grid


def _fractions_1ha(ds, lon: float, lat: float) -> tuple[float, dict]:
    from rasterio.windows import from_bounds

    geom = plot_geometry(lon, lat)
    ring = geom["coordinates"][0]
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    win = from_bounds(min(xs), min(ys), max(xs), max(ys), ds.transform)
    r0 = max(0, int(round(win.row_off)))
    c0 = max(0, int(round(win.col_off)))
    r1 = min(ds.height, r0 + max(1, int(round(win.height))))
    c1 = min(ds.width, c0 + max(1, int(round(win.width))))
    arr = ds.read(1, window=((r0, r1), (c0, c1)))
    vals, counts = np.unique(arr, return_counts=True)
    total = int(arr.size)
    crop = int(counts[list(vals).index(CROPLAND_CLASS)]) if CROPLAND_CLASS in vals else 0
    return (float(crop) / total if total else 0.0), {str(int(v)): int(c) for v, c in zip(vals, counts)}


def build_mask() -> dict:
    import rasterio

    stats: dict = {}
    tiles = {}
    for taluka, tile in TILES.items():
        tiles[taluka] = download_tile(tile, stats)
        print(f"tile {tile}: {tiles[taluka]['bytes']} bytes cached={tiles[taluka]['cached']}", flush=True)

    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "dataset": "ESA WorldCover 10 m 2021 v200 (Map), class 40 Cropland",
        "resolution_m": 10,
        "year": WORLDCOVER_YEAR,
        "version": WORLDCOVER_VERSION,
        "licence": LICENCE,
        "attribution": ATTRIBUTION,
        "tiles": tiles,
        "download_bytes": sum(t["bytes"] for t in tiles.values()),
        "crop_fraction_rule": "class 40 == cropland; sample 3x3 at UTM offsets -10, 0, +10 m",
        "plots": {},
    }
    for taluka, points in PLOTS.items():
        tinfo = tiles[taluka]
        p = Path(tinfo["path"])
        with rasterio.open(p) as ds:
            for idx, (lon, lat) in enumerate(points):
                grid = _sample_3x3(ds, lon, lat)
                flat = [v for row in grid for v in row]
                n_crop = sum(1 for v in flat if v == CROPLAND_CLASS)
                frac_1ha, counts_1ha = _fractions_1ha(ds, lon, lat)
                key = f"{taluka}_plot{idx}"
                out["plots"][key] = {
                    "taluka": taluka,
                    "plot_index": idx,
                    "lon": lon,
                    "lat": lat,
                    "tile": TILES[taluka],
                    "class_grid_3x3": grid,
                    "crop_mask_3x3": [v == CROPLAND_CLASS for v in flat],
                    "crop_pixels_3x3": n_crop,
                    "crop_fraction_3x3": round(n_crop / len(flat), 3),
                    "crop_fraction_1ha": round(frac_1ha, 3),
                    "class_counts_1ha": counts_1ha,
                }
    OUT_PATH.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def load_crop_masks() -> dict[str, np.ndarray]:
    """3x3 boolean cropland masks per plot key (empty if the mask file is missing)."""
    if not OUT_PATH.exists():
        return {}
    try:
        data = json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for key, rec in (data.get("plots") or {}).items():
        mask = rec.get("crop_mask_3x3")
        if mask and len(mask) == 9:
            out[key] = np.array(mask, dtype=bool).reshape(3, 3)
    return out


def main():
    out = build_mask()
    print(f"download bytes total: {out['download_bytes']} ({out['download_bytes'] / 1e6:.1f} MB)")
    for k, v in out["plots"].items():
        print(
            f"  {k}: crop 3x3={v['crop_pixels_3x3']}/9 ({v['crop_fraction_3x3']}), 1 ha={v['crop_fraction_1ha']} classes={v['class_counts_1ha']}"
        )
    print(f"Output: {OUT_PATH}")


if __name__ == "__main__":
    main()
