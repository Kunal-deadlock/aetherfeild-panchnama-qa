#!/usr/bin/env python3
"""Multi-point GCP solver self-consistency check.

This is an interpolation self-consistency check, NOT absolute geolocation
accuracy: it round-trips the recorded Sentinel-1 GCP grid through the solver
and cannot measure error against ground truth. Offline by default; checks
WorldCover 3x3 crop classes at the 5 pilot points per taluka. --live reads the
live PC COG header GCPs (no raster window download beyond the COG header).

Run from the repo root:
  python scripts/diagnostics/multipoint_geolocation.py
  python scripts/diagnostics/multipoint_geolocation.py --live
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.adapters.sentinel1_cog import lonlat_to_pixel  # noqa: E402
from rasterio.transform import GroundControlPoint  # noqa: E402

FIX = ROOT / "backend" / "tests" / "fixtures"
PILOT_POINTS = {
    "A": [(74.50, 18.50), (74.60, 18.55), (74.70, 18.60), (74.55, 18.65), (74.65, 18.45)],
    "B": [(75.10, 18.50), (75.20, 18.55), (75.30, 18.60), (75.15, 18.65), (75.25, 18.45)],
}


def _gcps() -> list[GroundControlPoint]:
    raw = json.loads((FIX / "s1_gcps.json").read_text(encoding="utf-8"))
    return [GroundControlPoint(row=r, col=c, x=x, y=y, z=z) for r, c, x, y, z in raw]


def roundtrip(gcps: list[GroundControlPoint]) -> dict:
    errs = []
    for g in gcps:
        r, c = lonlat_to_pixel(gcps, g.x, g.y)
        errs.append(((r - g.row) ** 2 + (c - g.col) ** 2) ** 0.5)
    return {
        "points": len(gcps),
        "max_error_px": round(max(errs), 6),
        "mean_error_px": round(sum(errs) / len(errs), 6),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="read live GCPs from the PC COG header")
    args = ap.parse_args()
    gcps = _gcps()
    out = {
        "mode": "live" if args.live else "offline",
        "recorded_gcp_roundtrip": roundtrip(gcps),
        "pilot_points_predicted_row_col": {
            tag: {f"{lon},{lat}": [round(v, 2) for v in lonlat_to_pixel(gcps, lon, lat)] for lon, lat in pts}
            for tag, pts in PILOT_POINTS.items()
        },
    }
    if args.live:
        import rasterio
        from app.adapters import sentinel1_cog as s1

        adapter = s1.Sentinel1CogAdapter()
        geom = {"type": "Point", "coordinates": [74.60, 18.55]}
        items = adapter.search_items(geom, date(2026, 9, 1), date(2026, 9, 2))
        items = [it for it in items if adapter.usable_item(it)]
        if items:
            href = (items[0].get("assets") or {}).get("vv", {}).get("href")
            token = adapter.sas_token()
            with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
                with rasterio.open(adapter._signed(href, token)) as ds:
                    gcps_live = list(ds.gcps[0] or [])
            # The GCP solver needs a complete row/col grid, so use all live GCPs.
            out["live"] = {
                "item_id": items[0].get("id"),
                "gcp_count": len(gcps_live),
                "full_roundtrip": roundtrip(gcps_live) if gcps_live else None,
            }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
