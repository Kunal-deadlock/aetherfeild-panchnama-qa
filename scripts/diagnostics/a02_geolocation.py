#!/usr/bin/env python3
"""A-02 geolocation and WorldCover 3x3 diagnostic.

Offline by default: uses the recorded Sentinel-1 GCP grid, the recorded 5x5
DN window fixture and the cached ESA WorldCover tile. Network use is only
behind --live (Planetary Computer STAC + COG header GCP read).

Run from the repo root:
  python scripts/diagnostics/a02_geolocation.py
  python scripts/diagnostics/a02_geolocation.py --live
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.adapters.sentinel1_cog import lonlat_to_pixel  # noqa: E402
from rasterio.transform import GroundControlPoint  # noqa: E402

FIX = ROOT / "backend" / "tests" / "fixtures"
WORLDCOVER = (
    ROOT / "backend" / ".cache" / "worldcover" / "v200" / "2021" / "ESA_WorldCover_10m_2021_v200_N18E072_Map.tif"
)
A02 = (74.60, 18.55)
RECORDED_POINT = (74.50, 18.50)


def _gcps() -> list[GroundControlPoint]:
    raw = json.loads((FIX / "s1_gcps.json").read_text(encoding="utf-8"))
    return [GroundControlPoint(row=r, col=c, x=x, y=y, z=z) for r, c, x, y, z in raw]


def worldcover_a02() -> dict:
    if not WORLDCOVER.exists():
        return {"available": False, "reason": "WorldCover tile not cached; run python -m app.tools.worldcover_mask"}
    import rasterio
    from rasterio.windows import Window

    with rasterio.open(WORLDCOVER) as ds:
        from rasterio.warp import transform as warp_transform

        xs, ys = warp_transform("EPSG:4326", ds.crs, [A02[0]], [A02[1]])
        row, col = ds.index(xs[0], ys[0])
        grid = []
        for dr in (-1, 0, 1):
            line = []
            for dc in (-1, 0, 1):
                win = Window(col + dc, row + dr, 1, 1)
                line.append(int(ds.read(1, window=win)[0, 0]))
            grid.append(line)
        half = 5  # 10x10 px at 10 m = 1 ha
        arr = ds.read(1, window=Window(col - half, row - half, 2 * half, 2 * half))
        crop = float((arr == 40).sum()) / float(arr.size)
    flat = [v for line in grid for v in line]
    return {
        "available": True,
        "tile": "N18E072",
        "row": int(row),
        "col": int(col),
        "class_grid_3x3": grid,
        "crop_fraction_3x3": round(sum(1 for v in flat if v == 40) / len(flat), 4),
        "crop_fraction_1ha": round(crop, 4),
        "crop_class": 40,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="read live PC COG header GCPs")
    args = ap.parse_args()

    gcps = _gcps()
    a02_px = lonlat_to_pixel(gcps, *A02)
    rec_px = lonlat_to_pixel(gcps, *RECORDED_POINT)
    win = json.loads((FIX / "s1_plot_window_dn.json").read_text(encoding="utf-8"))
    out = {
        "mode": "live" if args.live else "offline",
        "gcp_count": len(gcps),
        "A02_lonlat": A02,
        "A02_predicted_row_col": [round(a02_px[0], 3), round(a02_px[1], 3)],
        "recorded_74_5_18_5_predicted_row_col": [round(rec_px[0], 3), round(rec_px[1], 3)],
        "recorded_74_5_18_5_dn_window_row_col": [win["vv"]["row"], win["vv"]["col"]],
        "recorded_point_error_px": round(
            ((rec_px[0] - win["vv"]["row"]) ** 2 + (rec_px[1] - win["vv"]["col"]) ** 2) ** 0.5, 3
        ),
        "worldcover_A02": worldcover_a02(),
    }
    if args.live:
        from datetime import date

        import rasterio
        from app.adapters import sentinel1_cog as s1

        adapter = s1.Sentinel1CogAdapter()
        items = adapter.search_items({"type": "Point", "coordinates": list(A02)}, date(2026, 9, 1), date(2026, 9, 2))
        items = [it for it in items if adapter.usable_item(it)]
        if items:
            href = (items[0].get("assets") or {}).get("vv", {}).get("href")
            token = adapter.sas_token()
            with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
                with rasterio.open(adapter._signed(href, token)) as ds:
                    gcps_live = list(ds.gcps[0] or [])
            out["live"] = {
                "item_id": items[0].get("id"),
                "gcp_count": len(gcps_live),
                "A02_predicted_row_col": [round(v, 3) for v in lonlat_to_pixel(gcps_live, *A02)] if gcps_live else None,
            }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
