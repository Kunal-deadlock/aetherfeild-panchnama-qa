"""Manual CHIRPS climatology normal check and taluka warm-up (real CHIRPS data).

Run from ``backend/``:

    python -m app.tools.chirps_normal --point 18.5,74.5 --start 2026-08-01 --end 2026-08-31
    python -m app.tools.chirps_normal --grid 20 --center-lat 18.55 --center-lon 74.60 \
        --span 0.15 --start 2026-06-15 --end 2026-09-12 --cache-dir .cache_probe

What it does:
- Builds N Point geometries (default: a grid of plots in one taluka-sized block).
- Calls ChirpsLiveAdapter.compute_normal_batch(): ONE bounding block read per
  CHIRPS file for all plots, at most 4 parallel range reads (capped), normals
  cached on disk per 0.05-degree pixel with NO TTL.
- Prints JSON: elapsed time, per-plot normals (mm), summary and cache hits.

No credentials are needed. Only plot index and normal are printed.
Cached runs read only the local normal cache and make no network call.
To count range bytes, run with ``CPL_CURL_VERBOSE=YES`` and parse stderr.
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

from app.adapters.chirps_live import ChirpsLiveAdapter
from app.deps import settings


def _grid_points(n: int, center_lat: float, center_lon: float, span: float) -> list[dict]:
    """N Point geometries on a small grid inside a span (degrees) around the center."""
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


def run_normal_check(
    geometries: list[dict],
    start: date,
    end: date,
    *,
    cache_dir: Path | str | None = None,
) -> dict[str, Any]:
    adapter = ChirpsLiveAdapter(cache_dir=Path(cache_dir) if cache_dir is not None else None)
    t0 = time.perf_counter()
    results = adapter.compute_normal_batch(geometries, start, end)
    elapsed = time.perf_counter() - t0
    normals = [round(float(n), 3) for n, _prov in results]
    hits = sum(1 for _n, prov in results if prov.get("normal_cache") == "hit")
    missing: set[int] = set()
    statuses: set[str] = set()
    for _n, prov in results:
        missing.update(prov.get("baseline_missing_years") or [])
        if prov.get("baseline_data_status"):
            statuses.add(str(prov["baseline_data_status"]))
    first = results[0][1] if results else {}
    return {
        "ok": True,
        "plots": len(geometries),
        "window": f"{start.isoformat()} to {end.isoformat()}",
        "normal_period": first.get("baseline_period"),
        "normal_source": first.get("baseline_source"),
        "elapsed_s": round(elapsed, 3),
        "cache_hits": hits,
        "cache_misses": len(geometries) - hits,
        "normals_mm": normals,
        "summary_mm": {
            "min": min(normals) if normals else None,
            "max": max(normals) if normals else None,
            "mean": round(sum(normals) / len(normals), 3) if normals else None,
        },
        "missing_years_union": sorted(missing),
        "data_status": sorted(statuses),
        "parallel_workers": adapter.normal_workers,
        "cache_dir": str(adapter.cache_dir),
    }


def _parse_point(text: str) -> dict:
    lat_s, lon_s = text.split(",", 1)
    return {"type": "Point", "coordinates": [float(lon_s), float(lat_s)]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CHIRPS v3 climatology normal check (no credentials needed)")
    parser.add_argument("--point", action="append", default=[], help="LAT,LON (repeatable)")
    parser.add_argument("--grid", type=int, default=0, help="number of plots on a small grid around the center")
    parser.add_argument("--center-lat", type=float, default=18.5)
    parser.add_argument("--center-lon", type=float, default=74.5)
    parser.add_argument("--span", type=float, default=0.15, help="grid span in degrees (default 0.15)")
    parser.add_argument("--start", required=True, help="window start YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="window end YYYY-MM-DD")
    parser.add_argument("--cache-dir", default=None, help="cache directory (default: settings CACHE_DIR/chirps_v3)")
    parser.add_argument("--workers", type=int, default=None, help="parallel range reads (capped at 4)")
    args = parser.parse_args(argv)

    geometries = [_parse_point(p) for p in args.point]
    if args.grid:
        geometries.extend(_grid_points(args.grid, args.center_lat, args.center_lon, args.span))
    if not geometries:
        parser.error("give --point LAT,LON and/or --grid N")
    if args.workers is not None:
        settings.CHIRPS_NORMAL_MAX_WORKERS = args.workers

    try:
        result = run_normal_check(
            geometries,
            date.fromisoformat(args.start),
            date.fromisoformat(args.end),
            cache_dir=args.cache_dir,
        )
    except Exception as exc:  # noqa: BLE001 - report class/message only (no geometry)
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
