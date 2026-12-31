"""Manual Sentinel-2 L2A COG window check (Earth Search, no account needed).

Run from ``backend/``:

    python -m app.tools.s2_cog_check --point 18.55,74.60 --start 2026-06-15 --end 2026-09-12
    python -m app.tools.s2_cog_check --grid 20 --center-lat 18.55 --center-lon 74.60 \
        --span 0.15 --start 2026-06-15 --end 2026-09-12 --cache-dir .cache_probe

What it does:
- Builds Point geometries (repeatable ``--point LAT,LON`` and/or a grid).
- ONE STAC search on Earth Search for the union bbox, ONE least-cloudy scene,
  then a windowed COG read per band (red/nir/scl) per plot; windows are cached
  as ``.npz`` in the cache dir.
- Prints JSON: elapsed, per-plot NDVI/cloud fraction/quality, scene id, cache
  hits/misses. No geometry is printed.

To count bytes, run with ``CPL_CURL_VERBOSE=YES`` and parse stderr (Range
requests to sentinel-cogs). Cached rerun makes no network call.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

from app.adapters.sentinel2_cog import Sentinel2CogAdapter


def _grid_points(n: int, center_lat: float, center_lon: float, span: float) -> list[dict]:
    if n <= 0:
        return []
    if n == 1:
        return [{"type": "Point", "coordinates": [center_lon, center_lat]}]
    cols = min(5, n)
    rows = int(math.ceil(n / cols))
    lon_step = span / (cols - 1) if cols > 1 else 0.0
    lat_step = span / (rows - 1) if rows > 1 else 0.0
    points: list[dict] = []
    for i in range(n):
        r, c = divmod(i, cols)
        lon = center_lon - span / 2 + c * lon_step
        lat = center_lat + span / 2 - r * lat_step
        points.append({"type": "Point", "coordinates": [round(lon, 5), round(lat, 5)]})
    return points


def _parse_point(text: str) -> dict:
    lat_s, lon_s = text.split(",", 1)
    return {"type": "Point", "coordinates": [float(lon_s), float(lat_s)]}


def run_cog_check(
    geometries: list[dict],
    start: date,
    end: date,
    *,
    cache_dir: Path | str | None = None,
) -> dict[str, Any]:
    adapter = Sentinel2CogAdapter(cache_dir=Path(cache_dir) if cache_dir is not None else None)
    t0 = time.perf_counter()
    results = adapter.compute_many(geometries, start, end)
    elapsed = time.perf_counter() - t0
    ndvis = [round(float(r.value), 4) for r in results if not (r.provenance or {}).get("sample")]
    clouds: list[float] = []
    real_rows = 0
    for r in results:
        if (r.provenance or {}).get("sample"):
            continue
        real_rows += 1
        note = r.note or ""
        if "cloud_fraction=" in note:
            try:
                clouds.append(float(note.split("cloud_fraction=")[1].split(";")[0]))
            except ValueError:
                pass
    errors = [r.provenance.get("live_fallback_reason") for r in results if (r.provenance or {}).get("sample")]
    first = results[0] if results else None
    prov = (first.provenance if first else {}) or {}
    return {
        "ok": not errors,
        "plots": len(geometries),
        "real_plots": real_rows,
        "window": f"{start.isoformat()} to {end.isoformat()}",
        "route": "earth-search-cog",
        "elapsed_s": round(elapsed, 3),
        "cache_hits": adapter.cache_hits,
        "cache_misses": adapter.cache_misses,
        "scene_item_id": prov.get("item_id"),
        "acquisition_date": prov.get("acquisition_date"),
        "processing_baseline": prov.get("version"),
        "ndvi": ndvis,
        "cloud_fraction": clouds,
        "fallback_reasons": sorted({e for e in errors if e}),
        "cache_dir": str(adapter.cache_dir),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sentinel-2 L2A COG window check (no account needed)")
    parser.add_argument("--point", action="append", default=[], help="LAT,LON (repeatable)")
    parser.add_argument("--grid", type=int, default=0, help="number of plots on a small grid around the center")
    parser.add_argument("--center-lat", type=float, default=18.5)
    parser.add_argument("--center-lon", type=float, default=74.5)
    parser.add_argument("--span", type=float, default=0.15, help="grid span in degrees (default 0.15)")
    parser.add_argument("--start", required=True, help="window start YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="window end YYYY-MM-DD")
    parser.add_argument("--cache-dir", default=None, help="cache directory (default: settings CACHE_DIR/sentinel2_cog)")
    args = parser.parse_args(argv)

    geometries = [_parse_point(p) for p in args.point]
    if args.grid:
        geometries.extend(_grid_points(args.grid, args.center_lat, args.center_lon, args.span))
    if not geometries:
        parser.error("give --point LAT,LON and/or --grid N")

    try:
        result = run_cog_check(
            geometries,
            date.fromisoformat(args.start),
            date.fromisoformat(args.end),
            cache_dir=args.cache_dir,
        )
    except Exception as exc:  # noqa: BLE001 - class/message only (no geometry)
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
